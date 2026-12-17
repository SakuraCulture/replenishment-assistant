"""Independent facts and a read-only, reversible interpretation of old payment evidence.

No historical row, hash, approval, order, payment lock or receipt is rewritten.
'projection' belongs to the read result only, never to the sealed payload.
"""
from decimal import Decimal
from hashlib import sha256

import lifecycle_store as store
import work_repository as wr

WAIT = '待导入付款单'
CONFIRM = '待确认付款'
PAID = '已确认付款'
DIFF = '已确认付款·有差异'
VERIFY = '付款资料待核'
CORRECT = '付款更正待核'
CANCEL = '原单取消待重核'
RULE = 'complete-financial-document-v2'


def _history(db, head, document):
    payload = document['payload']
    if (not payload.get('pending') or not payload.get('missing') or payload.get('schema') != 2
            or not payload.get('basis', {}).get('ready')):
        return
    missing = {r['sku'] for r in payload['rows'] if r.get('quantity_origin') == 'missing'}
    if not missing:
        return
    hold = {'rule': RULE, 'held': True, 'reason': '历史付款缺行，原件或完整范围尚不能核实'}
    from daily_order_rounds import daily
    if not daily(db,head):
        return
    from aoxiang_payment_preflight import payment_row_status
    if payment_row_status(document)[0] == 'PAYMENT_PENDING':
        return hold
    # The generic "confirmed document" event alone does not prove the file
    # was complete. Verify exact scope, source rows, missing SKUs and bytes.
    raw = payload.get('raw_rows', [])
    if (not raw or set(payload['missing']) != missing or payload.get('manual_correction')
            or payload.get('explicit_zero') or payload.get('finance_document')
            or len(raw) != len({r.get('sku') for r in raw})
            or any(r.get('quantity_origin') == 'blank' or r.get('base_quantity') is None for r in raw)):
        return hold
    original = {r['sku']:r for r in raw}
    if missing != set(payload['basis']['products'])-original.keys():
        return hold
    if len(payload['rows']) != len(missing)+len(raw):
        return hold
    for row in payload['rows']:
        if row['sku'] in missing:
            if row.get('base_quantity') is not None or row.get('amount') is not None or row.get('sources'):
                return hold
        elif (row['sku'] not in original or
              any(row.get(k)!=original[row['sku']].get(k) for k in ('base_quantity','amount','currency'))):
            return hold
    import archive_orders as ao
    source=payload.get('head',{})
    if (any(source.get(k)!=head.get(k) for k in ('oid','revision','warehouse')) or
            source.get('number') not in (head.get('number'),ao.number(head.get('parent_number') or head.get('number',''),head['warehouse']))):
        return hold
    observed = wr.dumps({'number':source['number'], 'rows':len(payload['rows']),
                         'missing':payload['missing'], 'extra':payload.get('extra',[])})
    if not store.event_exists(db,head,'payment',document['version'],'确认完整单据',observed):
        return hold
    files = {f['sha'] for f in payload.get('files', [])}
    if not files or any(not r.get('sources') for r in raw):
        return hold
    if {s.get('sha') for r in raw for s in r['sources']} != files:
        return hold
    for digest in files:
        saved = store.file_row(db,digest)
        if not saved or sha256(saved[0]).hexdigest()!=digest:
            return hold
    return {'rule':RULE,'missing':sorted(missing),'files':sorted(files),
            'version':document['version'],'digest':document['digest'],
            'reason':f'历史完整付款单已核实，缺少 {len(missing)} 款按未付款计。保留原件、原版本及确认记录。'}


def project(db, head, document):
    if not document or not document['payload'].get('pending'):
        return document
    audit = _history(db,head,document)
    return dict(document,payment_projection=audit) if audit else document


def effective_pending(document):
    result = document.get('payment_projection') or {}
    return bool(document['payload'].get('pending') and not result.get('missing'))


def effective_rows(document):
    rows = document['payload']['rows']
    if not (document.get('payment_projection') or {}).get('missing'):
        return rows
    values = []
    for r in rows:
        if r.get('quantity_origin') == 'missing':
            old = r.get('upstream_quantity')
            r = dict(r,base_quantity='0',difference=str(-Decimal(old)) if old is not None else None,
                     processing_note='已确认完整付款范围，缺行未付款（历史原件已核实）')
        values.append(r)
    return values


def status(row):
    """One source of payment labels for grids, details, filters and exports."""
    tracking = row.get('platform_tracking') or {}
    present = row.get('present',{}).get('payment')
    if row.get('cancelled_payment_hold') or tracking.get('native_cancelled'):
        return CANCEL
    if row.get('payment_correction') or tracking.get('purchase_basis_changed'):
        return CORRECT
    intake = row.get('finance_review') or {}
    if intake:
        if present:
            return CORRECT
        return VERIFY if intake.get('issue') else CONFIRM
    if (tracking.get('purchase_issue_code') == 'PAYMENT_PENDING' or
            present and not (row.get('health',{}).get('payment') or row.get('reviewed_payment'))):
        return VERIFY
    if not present:
        return VERIFY if tracking.get('linked_purchase') else WAIT
    return DIFF if row.get('paid_difference') else PAID


def attach(db, records, cancel=None):
    """Overlay only current, same-execution observations. Never advance a task."""
    import jst_auto_order_store as orders
    from runtime_support import checkpoint
    candidates={(r['oid'],r['warehouse']):r for r in records if r.get('kind','normal_model')=='normal_model'}
    if not candidates:
        return
    if orders.exists(db,'daily_finance_reviews'):
        from finance_payments import pending
        for key, review in pending(db,candidates.values()).items():
            row=candidates[key]
            row['finance_review']=review
            row['note']=review['issue'] or ('更正付款需重新核对原采购' if row['present'].get('payment')
                                         else '财务付款单已匹配，请核对并确认付款')
    if orders.exists(db):
        import daily_jst_reads
        reads=orders.exists(db,daily_jst_reads.TABLE)
        query='''SELECT j.oid,j.warehouse,j.online,j.gid,j.stage,j.internal,''' + (
            '''r.outcome FROM jst_auto_orders j LEFT JOIN daily_jst_original_reads r
            ON r.online=j.online AND r.gid=j.gid AND r.digest=j.digest''' if reads else
            '''NULL FROM jst_auto_orders j''')
        for oid,wh,online,gid,stage,internal,outcome in db.execute(query):
            checkpoint(cancel)
            row=candidates.get((oid,wh))
            if not row or gid!=row.get('gid'):
                continue
            t=row['platform_tracking']
            t.update(native_stage=stage, native_online=online, original_read=outcome,
                     native_cancelled=stage=='CANCELLED' and not row.get('reviewed_payment'))
            if internal:
                t['jst_numbers']=[internal]
                t['jst_source']='聚水潭原单回绑'
            if outcome and outcome in ('WAIT','REVIEW') and not row.get('finance_review') and not row['present'].get('payment'):
                row['note']=daily_jst_reads.description(db,online)
    for row in candidates.values():
        if row['platform_tracking'].get('purchase_basis_changed') and not row.get('cancelled_payment_hold'):
            row['note']='付款依据与已关联原采购不同，请核对原采购及实收，勿重复上传。'
        row['payment_state']=status(row)
        audit=row.get('payment_projection') or {}
        if audit.get('held') and row['payment_state']==VERIFY and audit.get('reason'):
            why=audit['reason']
            current=row.get('note') or ''
            if why not in current:
                row['note']=' · '.join(filter(None,(why,current)))


def attention(row):
    return row.get('kind','normal_model')=='normal_model' and status(row) in (VERIFY,CORRECT,CANCEL)


def next_label(row):
    state = status(row)
    t=row.get('platform_tracking') or {}
    if state==CANCEL:
        return '原款重核'
    if state==CORRECT:
        return '核对付款更正'
    if state==VERIFY:
        return '核对付款凭据'
    if state==CONFIRM:
        return '核对并确认付款'
    if state==WAIT:
        if t.get('jst_numbers'):
            return '导入财务付款单'
        if t.get('original_read')=='WAIT':
            return '系统正查原号'
        if t.get('native_stage') in ('PREPARED','PREVIEWED'):
            return '核对聚水潭预览'
    if t.get('await_binding'):
        return '核对原采购'
    if row.get('purchase_preview_ready'):
        return '核对采购预览'
    if state in (PAID,DIFF) and row.get('next')=='payment':
        return '核对采购进度'
    return ''


def owner(row):
    """A single current actor per warehouse order. Milestones are not actors."""
    t=row.get('platform_tracking') or {}
    if attention(row) or row.get('execution_conflict'):
        return 'human'
    if row.get('next')=='receipt' and t.get('linked_purchase') and t.get('receipt_owner') in ('system','external'):
        return t['receipt_owner']
    if t.get('receipt_needs_review'):
        return 'human'
    p=row.get('receipt_progress') or {}
    if t.get('linked_purchase') and (p.get('short') or p.get('extra') or p.get('quantity_conflict') or p.get('amount_conflict')):
        return 'human'
    if row.get('next') is None:
        return 'complete'
    if row.get('upload_running'):
        return 'system'
    if row.get('finance_review') or row.get('purchase_preview_ready'):
        return 'human'
    if row.get('automatic_handoff') or (t.get('original_read')=='WAIT' and not row.get('present',{}).get('payment')):
        return 'system'
    if row.get('next')=='receipt' and t.get('linked_purchase'):
        return 'external'
    if row.get('next') in ('payment','jst_payment') and t.get('jst_numbers') and status(row)==WAIT:
        return 'external'
    if row.get('next')=='return' and not row.get('present',{}).get('return'):
        return 'external'
    return 'human'


def overview(scope, *, human_count=None):
    from collections import Counter
    counter=Counter()
    for row in scope:
        t=row.get('platform_tracking') or {}
        state=status(row)
        assigned=owner(row) if human_count is None else None
        bound=bool(t.get('jst_numbers'))
        counter.update({'bound':bound, 'intake':bool(bound and state==WAIT),
                        'verify':state==CONFIRM,'paid':state in (PAID,DIFF),
                        'ready':bool(row.get('purchase_preview_ready')),
                        'po':bool(t.get('linked_purchase')),
                        'delivery':bool(t.get('linked_purchase') and row.get('next')=='receipt' and
                                        not t.get('receipt_needs_review')),
                        'human':assigned=='human'})
    if human_count is not None:
        counter['human']=human_count
    return (f"本批 {len(scope)} 张   ·   已回绑 {counter['bound']}   待导入财务单 {counter['intake']}   待确认付款 {counter['verify']}"
            f"   已确认付款 {counter['paid']}   ·   预览就绪 {counter['ready']}   已关联采购 {counter['po']}"
            f"   待到货 {counter['delivery']}   ·   需我处理 {counter['human']}")
