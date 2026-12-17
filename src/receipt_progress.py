"""Read-only SKU observation of a bound PO. Never produces lifecycle documents.

Quantities are in native base units. All public values are JSON-safe, including
the scope of the proof used for the detail drill-down. A checked D16 total and
a subtotal of available D17 rows have different meanings.
"""
from decimal import Decimal, InvalidOperation, localcontext

from purchase_facts import native, number, RETIRED

ZERO = Decimal(0)
GROUPS = (
    ('missing','尚未收货'), ('partial','部分入库'), ('received_all','已全部入库'),
    ('received_short','已完成但存在少收'), ('received_extra','存在多收或商品差异'),
    ('receipt_review','同步失败或资料待核'),
)


def text(value):
    if value is None:
        return None
    return format(value, 'f')


def known(values):
    return sum(values, ZERO) if values and None not in values else None


def counted(rows, field):
    return known([number(line.get(field)) for line in rows.values()])


def summary_amount(main, sku_values, label, notes, *, incomplete=False):
    """Return total, known subtotal, and whether totals disagree."""
    valid = [v for v in sku_values if v is not None]
    subtotal = sum(valid, ZERO) if valid else None
    if main is not None:
        complete = len(valid)==len(sku_values) and not incomplete
        if subtotal is not None and (subtotal>main or (complete and subtotal!=main)):
            notes.append('主单与逐款'+label+'不一致')
            return None,None,True
        return main,subtotal,False
    if incomplete or len(valid)!=len(sku_values):
        return None,subtotal,False
    return subtotal,subtotal,False


def warning(row, reason, *, stale=False):
    row['review'] = True
    row['reason'] = ' · '.join(dict.fromkeys(filter(None,(row.get('reason'),reason))))
    row['stale'] = bool(stale or row.get('stale'))
    return row


def sync_failure(row,error):
    from receipt_continuity import reason,describe
    from aoxiang_purchase_messages import business_note
    if isinstance(error,dict):
        row.update(sync_code=error.get('code',''),sync_filter=reason(error))
    why=business_note(describe(error) if isinstance(error,dict) else str(error),
                      '平台连接中断，请按原单继续同步')
    return warning(row,'最近同步失败 · '+why+(' · 数据可能滞后' if row.get('observed_at') else ''),stale=True)


def empty(po, status='尚未同步', reason=''):
    result = dict(po=po, status=status, reason=reason, review=bool(reason), observed_at=None,
                  full=False,partial=False,missing=False,extra=False,final=False,short=False,
                  pending=0,amount_pending=0,lines=[],quantity=None,received=None,amount=None,
                  known_received=None,known_amount=None,remaining=None,shortage=None,
                  over=None,percent=None,stale=False,source='')
    return result


def verify_scope(intent, binding, record, observation):
    o = observation
    scope = record.get('scope') or {}
    main = o['main']
    po = binding['orderId']
    store = intent['basis']['store']
    supplier = intent['supplierCode']
    summary = record.get('summary') or {}
    if (o.get('schema')!=1 or o.get('operation')!='purchase.receipt.observation'
            or not po or o.get('orderId')!=po or record.get('id')!=intent['id']
            or o.get('purchaseId')!=intent['id'] or o.get('basis')!=intent['basis']
            or record.get('basis',intent['basis'])!=intent['basis']
            or o.get('identity')!=intent['identity'] or o.get('supplierCode')!=supplier
            or scope.get('orderId')!=po or scope.get('identity',intent['identity'])!=intent['identity']
            or scope.get('store',store)!=store or scope.get('supplier',supplier)!=supplier
            or not main.get('status') or not o.get('observedAt')
            or summary.get('observedAt',o['observedAt'])!=o['observedAt']
            or summary.get('runId',o.get('runId'))!=o.get('runId')
            or summary.get('status',main['status'])!=main['status']):
        raise ValueError('观察记录与原采购号、账号或当前仓单版本不符')
    if any(line.get('orderId')!=po or line.get('store')!=store or line.get('supplier')!=supplier
           or line.get('status')!=main['status'] for line in [main,*o['rows']]):
        raise ValueError('平台主单与明细身份或状态不一致')
    if o.get('quantityBasis')!='native_actual_inventory_quantity_no_conversion':
        raise ValueError('平台入库数量的基础单位待核')
    for field in ('receivedQuantity','receivedAmount'):
        if field in summary and number(summary[field])!=number(main.get(field)):
            raise ValueError('观察摘要与本次平台主单不一致')


def _from_binding(lines):
    return [dict(sku=s, name=v.get('name') or '',quantity=v['quantity'],unit=v.get('unit') or '',
                 received=None,amount=None,difference=None,reason='尚未同步') for s,v in lines.items()]


def project(intent, binding, record=None, observation=None):
    """Return current PO observations only. 'final' means credible closed PO, not host booking."""
    record = record or {}
    po = binding['orderId']
    status=(record.get('summary') or {}).get('status') or binding.get('status','')
    void = any(x in str(status) for x in ('取消','终止','关闭','作废'))
    if (void or binding.get('status') in RETIRED or record.get('state') in ('VOIDED','VOIDED_REVIEW')
            or record.get('terminalKind')=='VOIDED'):
        return empty(po,'原采购已失效','按有效采购单继续核对')
    result=empty(po)
    lines=native(intent,binding)
    if lines:
        result.update(quantity=text(counted(lines,'quantity')),lines=_from_binding(lines),
                      source='已核实采购明细')
    unit_bad=bool(binding.get('unitDifferences') or (binding.get('manualRevision') or {}).get('unverifiedUnits'))
    if unit_bad:
        result.update(quantity=None,status='单位待核')
        return warning(result,'采购明细的基础单位不一致，需核实换算')
    if not observation:
        if not lines:
            warning(result,'尚无已核实的采购商品明细')
        if status=='部分入库':
            result.update(status='部分入库·未最终结算',partial=True)
            warning(result,'平台明细尚未同步')
    else:
        try:
            verify_scope(intent,binding,record,observation)
            result=calculate(intent,binding,observation,lines)
        except (KeyError,ValueError,TypeError,IndexError,AttributeError,InvalidOperation) as exc:
            why=str(exc) if isinstance(exc,ValueError) and str(exc).startswith(('观察','平台','采购')) else '平台观察文件格式或商品明细待核'
            result.update(status='资料待核')
            warning(result,why)
    error=record.get('error')
    if error:
        sync_failure(result,error)
    if record.get('state')=='NEEDS_REVIEW' and not result['review']:
        warning(result,'平台同步待核，请检查原采购与商品明细')
    return result


def calculate(intent,binding,o,verified):
    from aoxiang_receipts import validate_observation
    main=o['main']
    status=main['status']
    result=empty(o['orderId'])
    notes=[]
    rows={}
    for row in o['rows']:
        sku=row.get('sku')
        if not isinstance(sku,str) or not sku.strip() or sku in rows:
            raise ValueError('平台商品编码重复或缺失')
        rows[sku]=row
    origin=(binding.get('manualRevision') or intent)
    expected=verified or {v['sku']:v for v in origin.get('rows',[])}
    if len(expected)!=len(origin.get('rows',[])):
        raise ValueError('采购商品重复，明细待核')
    codes=dict.fromkeys([*expected,*rows])
    missing=set(expected)-set(rows)
    additional=set(rows)-set(expected)
    if missing:
        notes.append(f'{len(missing)} 款采购商品未见平台明细')
    if additional:
        notes.append(f'平台另有 {len(additional)} 款商品')
    mismatch=bool(missing or additional)
    q_main=number(main.get('quantity'))
    q_lines=counted(rows,'quantity')
    sku_count=number(main.get('skuCount'))
    bad_total=q_main is not None and q_lines is not None and q_main!=q_lines
    if sku_count is not None and sku_count!=len(rows):
        mismatch=True
        notes.append('主单与明细款数不一致')
    q_base=counted(verified,'quantity')
    if q_base is not None and q_main is not None and q_main!=q_base:
        bad_total=True
    q=q_base if q_base is not None else q_lines if not mismatch and q_main==q_lines else None
    # The original native PO may be the only place with a verified unit.
    # Its conflicts survive in the manifest even if the legacy intent has no unit field.
    issues=o.get('issues') or []
    unit_issues={t.get('sku') for t in issues
                 if t.get('code') in ('RECEIPT_UNIT_CHANGED','RECEIPT_UNIT_UNKNOWN')}
    unit_failure=bool(unit_issues)
    if not rows:
        notes.append('缺少平台商品明细')
    for sku in codes:
        actual=rows.get(sku,{})
        ref=verified.get(sku,{})
        nq=number(actual.get('quantity'))
        pq=number(ref.get('quantity'))
        if sku in expected and nq is not None and nq!=number(expected[sku].get('quantity')):
            bad_total=True
        if pq is None:
            pq=nq if sku not in additional else None
        unit=str(actual.get('unit') or '').strip()
        raw=number(actual.get('receivedQuantity'))
        money=number(actual.get('receivedAmount'))
        reason=''
        if sku in missing:
            reason='未见该款，不能按零入库'
        elif actual and (sku in unit_issues or None in unit_issues or not unit
                         or (ref.get('unit') and ref['unit']!=unit)):
            unit_failure=True
            raw=None
            unit=ref.get('unit') or '待核'
            reason='平台基础单位待核'
        elif sku in additional:
            reason='非原采购商品'
        elif raw is None:
            reason='入库数量待核'
        elif money is None:
            reason='入库金额待核'
        if pq is None:
            reason=reason or '采购数量待核'
        result['lines'].append(dict(sku=sku,name=actual.get('name') or ref.get('name') or '',
            unit=unit,quantity=text(pq),received=text(raw),amount=text(money),
            difference=text(raw-pq) if None not in (raw,pq) else None,reason=reason))
    item=result['lines']
    received=[number(v['received']) for v in item]
    amounts=[number(v['amount']) for v in item]
    amount,subtotal,bad_amount=summary_amount(number(main.get('receivedAmount')),amounts,'入库金额',notes,incomplete=mismatch)
    rq,subq,bad_receipt=summary_amount(number(main.get('receivedQuantity')),received,'入库数量',notes,incomplete=mismatch)
    if unit_failure:
        notes.append('基础单位无法核实')
        rq=None
    if bad_total:
        q=None
        notes.append('平台采购数量与已核实明细不一致')
    if bad_total or bad_receipt or unit_failure or mismatch:
        # Never use an unassigned whole-PO total as a local order total.
        rq=None
    if mismatch or bad_amount:
        amount=None
    pending=received.count(None)
    missing_amount=amounts.count(None)
    if pending:
        notes.append(f'{pending} 款入库数量待核')
    if missing_amount:
        notes.append(f'{missing_amount} 款入库金额待核')
    for issue in issues:
        if issue.get('code')!='RECEIPT_NUMBER_UNKNOWN':
            notes.append(issue.get('message') or '原始资料待核')
    basis_issue=any(t.get('code') in ('RECEIPT_PURCHASE_CHANGED','RECEIPT_SKU_CONFLICT','RECEIPT_UNIT_UNKNOWN',
                                      'RECEIPT_UNIT_CHANGED')
                    for t in issues)
    if basis_issue:
        rq=None
        subq=None
    if q is None or q<=0:
        notes.append('采购基础数量待核')
    final=False
    if status=='已完成':
        try:
            effective={**intent,**{k:v for k,v in (binding.get('manualRevision') or {}).items()
                                   if k in ('rows','totalQuantity','totalAmount')}}
            validate_observation(o,effective)
            final=not (bad_total or bad_receipt or bad_amount or unit_failure or mismatch or basis_issue)
        except (KeyError,TypeError,ValueError,InvalidOperation):
            notes.append('平台已完成，最终收货依据待核')
    gaps=[Decimal(v['difference']) if v['difference'] is not None else None for v in item]
    remaining=known([max(-v,ZERO) if v is not None else None for v in gaps])
    excess=known([max(v,ZERO) if v is not None else None for v in gaps])
    if rq is None or q is None:
        remaining=excess=None
    if rq==ZERO and q is not None and not mismatch and status!='已完成':
        remaining=q
    extra=any(v is not None and v>0 for v in gaps) or bool(rq is not None and q is not None and rq>q)
    if extra:
        notes.append('存在多收，逐款核对，未冲抵其他商品少收')
    if status=='部分入库' and rq==0:
        notes.append('平台状态与入库数量不符')
    short=bool(final and remaining is not None and remaining>0)
    full=bool(final and not short and not extra and not mismatch)
    partial=status=='部分入库' or (status!='已完成' and rq is not None and rq>0)
    not_yet=bool(status!='已完成' and not partial and rq==0)
    title=('已完成·有少收' if short else '已完成·有多收' if final and extra else
           '已全部入库' if full else '已完成·依据待核' if status=='已完成' else
           '部分入库·未最终结算' if partial else '尚未收货' if not_yet else '入库待核')
    if extra and short:
        title='已完成·有少收及多收'
    # A split may expose known lines when other items lack values. It must
    # never reconstruct a total explicitly rejected at the PO level or turn
    # an already closed, unverified PO back into an in-progress delivery.
    result.update(status=title,source='平台主单及逐款明细',observed_at=o['observedAt'],
        platform_complete=status=='已完成',
        quantity_conflict=bool(bad_total or bad_receipt or unit_failure or mismatch or basis_issue),
        amount_conflict=bool(bad_amount or mismatch),
        quantity=text(q),received=text(rq),amount=text(amount),pending=pending,amount_pending=missing_amount,
        known_received=text(subq) if pending and not (bad_receipt or mismatch) else None,
        known_amount=text(subtotal) if missing_amount and not (bad_amount or mismatch) else None,
        remaining=text(ZERO if final else remaining if status!='已完成' else None),
        shortage=text(remaining) if final else None,over=text(excess),
        percent=text(rq*100/q) if rq is not None and q else None,
        partial=partial,full=full,short=short,missing=not_yet,extra=extra or mismatch,final=final,
        review=bool(notes or pending or missing_amount or not q or rq is None or amount is None),
        reason=' · '.join(dict.fromkeys(notes)))
    return result


COLUMNS=(
    ('receipt_state','收货状态',185),('purchase_qty','采购数量',87),
    ('receipt_qty','已入库数量',98),('receipt_value','平台入库金额',115),
    ('receipt_rate','收货进度',90),('receipt_remaining','待入库数量',98),
    ('receipt_gap','最终少收数量',108),('receipt_sync','最近同步时间',152),
)
METRICS={'purchase_qty':'quantity','receipt_qty':'received','receipt_value':'amount','receipt_rate':'percent',
         'receipt_gap':'shortage','receipt_remaining':'remaining','receipt_sync':'observed_at'}
FLAGS={'missing':'missing','partial':'partial','received_all':'full','received_short':'short',
       'received_extra':'extra','receipt_review':'review'}


def view(head):
    """Use archived totals only for this order's verified native receipt."""
    p=head.get('receipt_progress')
    tr=head.get('platform_tracking') or {}
    receipt=(head.get('fulfilment_facts') or {}).get('receipt') or {}
    po=receipt.get('receipt_order_id')
    archived=bool(head.get('health',{}).get('receipt') and not head.get('retained_receipt'))
    # A valid historical booking is not evidence that a conflicting current
    # binding, execution epoch, unit or split belongs to it. Keep the booking
    # available in history without reintroducing its figures in this view.
    if p and (p.get('observed_at') or not archived or p.get('review')):
        return p
    if tr.get('void_numbers') and not tr.get('linked_purchase'):
        return empty('','原采购已失效','请核对当前有效采购关联')
    if tr.get('receipt_needs_review') or tr.get('purchase_unavailable') or tr.get('await_binding'):
        return p or empty('',tr.get('receipt_status') or '关联待核','请核对当前采购与收货依据')
    if p and (not po or p['po']!=po or p.get('group')):
        return p
    if not archived or not receipt.get('purchase') or not po:
        return p
    if tr.get('ax_numbers') and po not in tr['ax_numbers']:
        return empty('','关联待核','实收原件与当前采购号不一致')
    q=number(receipt['purchase'].get('quantity'))
    if p and p.get('quantity') is not None and number(p['quantity'])!=q:
        return empty(po,'资料待核','已核实采购数量与实收归档依据不一致')
    r=number(receipt.get('quantity'))
    s=receipt.get('receipt_breakdown') or {}
    if not q or r is None or s.get('pending',True):
        return p
    v=empty(po,'实收已归档')
    short,over=number(s.get('short')),number(s.get('extra'))
    v.update(quantity=text(q),received=text(r),amount=text(number(receipt.get('value'))),
             percent=text(r*100/q),remaining='0',shortage=text(short),over=text(over),
             observed_at=tr.get('receipt_observed_at') or receipt.get('receipt_observed_at'),
             full=short==over==0,short=bool(short),extra=bool(over),final=True,source='正式实收归档')
    if p and p.get('reason'):
        warning(v,p['reason'],stale=p.get('stale'))
    return v


def show(n,money=False):
    v=number(n)
    return (f'{v:,.2f}' if money else format(v.normalize(),'f')) if v is not None else '待核'


def fields(p,stamp):
    def metric(field,known_field,pending,money=False):
        v=p.get(field)
        if not p.get('observed_at') and v is None:
            return '待核' if p.get('review') else '尚未同步'
        partial=p.get(pending,0)
        label=show(v,money)
        if partial:
            if v is None and p.get(known_field) is not None:
                label='已知 '+show(p[known_field],money)
            if v is None and label=='待核':
                return f'{partial} 款待核'
            return f'{label} · {partial} 款待核'
        return label
    # Put a failed sync first so that even a narrowed column shows the warning.
    prefix=('可能滞后 · ' if p.get('observed_at') else '同步失败 · ') if p['stale'] else ''
    if p.get('sync_action'):
        prefix=p['sync_action']+' · '
    note=' · 待核' if not prefix and p['review'] and '待核' not in p['status'] else ''
    missing='尚未同步' if not p['observed_at'] and not p['review'] else '待核'
    pct=number(p.get('percent'))
    if pct is not None:
        with localcontext() as ctx:
            ctx.prec=max(ctx.prec,pct.adjusted()+5)
            rate=show(pct.quantize(Decimal('.01')))+'%'
    else:
        rate=missing
    return dict(receipt_state=prefix+p['status']+note,purchase_qty=show(p['quantity']),
                receipt_qty=metric('received','known_received','pending'),
                receipt_value=metric('amount','known_amount','amount_pending',True),
                receipt_rate=rate,
                receipt_remaining=show(p['remaining']) if p['remaining'] is not None else missing,
                receipt_gap=show(p['shortage']) if p['final'] else '—',
                receipt_sync=stamp(p['observed_at']) if p['observed_at'] else missing)


def summary(scope):
    n=received=quantity=short=ZERO
    total=complete=0
    for head in scope:
        total+=1
        p=view(head)
        if not p:
            continue
        if p['shortage'] is not None and p['final']:
            complete+=1
            short+=number(p['shortage'])
        if not number(p['quantity']) or p['received'] is None:
            continue
        n+=1
        received+=number(p['received'])
        quantity+=number(p['quantity'])
    return dict(rate=text(received*100/quantity) if quantity else None,
                shortage=text(short) if complete else None,known=int(n),closed=complete,scope=total)
