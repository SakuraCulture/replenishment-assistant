"""Cheap live local eligibility for receipt UI, queue, schedules and dispatch."""
import json
import sqlite3
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from lifecycle_store import decode, latest_version, version_row
from purchase_io import number


PAYMENT_REVIEW = '待人工核对：正式付款金额已更正，请对照原采购与现款后沿原采购保存实收。'
PAYMENT_CHANGED = '原付款版本已变化，暂停沿用原采购关联'
PAYMENT_SCOPE_REVIEW = '付款商品或数量已变化。原采购和已登记实收可继续查询，请在原采购核对差额及收货凭据。'


def _payment_rows(document):
    from aoxiang_payment_preflight import payment_row_status, provided_rows
    if payment_row_status(document)[0]:
        return None
    values = {}
    zero = set()
    for row in provided_rows(document):
        sku = row['sku']
        quantity = Decimal(number(row['base_quantity']))
        amount = number(row.get('amount'), optional=True)
        values[sku] = ((quantity, row.get('unit')), Decimal(amount) if amount is not None else None)
        if (quantity == 0 and amount is not None and Decimal(amount) == 0
                and row.get('quantity_origin') == 'zero' and row.get('quantity') is not None
                and Decimal(number(row['quantity'])) == 0 and len(row.get('sources', ())) == 1):
            zero.add(sku)
    return values, zero


def _original_execution(db, head, paid):
    from jst_cancellation import latest_review, payment_state, read
    case = read(db,head)
    if not case:
        return []
    if case.get('legacy'):
        return None
    online, execution = case['online'], case['successor'] or case['online']
    latest = latest_review(db,online)
    if latest and latest['execution_online'] == execution and latest['revision'] == head['revision'] and latest['decision'] == 'stop':
        return None
    _, authorization = payment_state(db,head,paid)
    if authorization or (latest and db.execute('''SELECT 1 FROM jst_cancellation_reviews
            WHERE cancelled_online=? AND execution_online=? AND oid=? AND warehouse=? AND revision=?
              AND decision IN ('reuse','correct') AND payment_version=? AND payment_digest=? LIMIT 1''',
            (online,execution,head['oid'],head['warehouse'],head['revision'],paid['version'],paid['digest'])).fetchone()):
        return [online,execution]
    return None


def amount_review(db, head, original, current=None):
    """Only a formal amount-only correction can use the original receipt path."""
    current = latest_version(db,head,'payment',effective=True) if current is None else current
    if not current or tuple(current) == (original['version'],original['digest']):
        return None
    old = decode(version_row(db,head,'payment',original['version']))
    new = decode(version_row(db,head,'payment',current[0]))
    if not old or old['digest'] != original['digest'] or not new or new['digest'] != current[1]:
        return None
    execution = _original_execution(db,head,old)
    if execution is None:
        return None
    old_rows, new_rows = _payment_rows(old), _payment_rows(new)
    if not old_rows or not new_rows:
        return None
    before, _ = old_rows
    after, explicit_zero = new_rows
    added = after.keys() - before.keys()
    if not before or not before.keys() <= after.keys() or not added <= explicit_zero:
        return None
    delta = []
    for sku, (identity, old_amount) in before.items():
        new_identity, new_amount = after[sku]
        if identity != new_identity:
            return None
        if old_amount != new_amount:
            if old_amount is None or new_amount is None:
                return None
            delta.append([sku, str(identity[0]), str(old_amount), str(new_amount), str(new_amount-old_amount)])
    if not delta:
        return None
    totals = [sum((v[1] for v in rows.values() if v[1] is not None),Decimal(0)) for rows in (before,after)]
    return {'original':original, 'current':{'version':current[0],'digest':current[1]},
            **({'execution':execution} if execution else {}),
            'old_amount':str(totals[0]), 'new_amount':str(totals[1]), 'difference':str(totals[1]-totals[0]),
            'rows':delta, 'added_zero_skus':sorted(added)}


def review_stamp(change, purchase_id, order_id, manifest_sha):
    return {'original':change['original'], 'current':change['current'], 'purchase_id':purchase_id,
            'order_id':order_id, 'observation_sha':manifest_sha,
            **({'execution':change['execution']} if 'execution' in change else {})}


def validate_review(db, head, review):
    """Final write-lock check of the specific original and current paid facts."""
    from work_repository import Conflict
    change = amount_review(db,head,review['original'])
    if (not change or change['current'] != review['current']
            or change.get('execution') != review.get('execution')):
        raise Conflict('原采购或付款版本在实收核对后变化，请重新核对')


def manual_purchase(path, head, rows, cancel=None):
    """Resolve the PO recorded on a manual receipt against this warehouse's saved binding."""
    from analytics_identifiers import external
    linked = [p for p in external(path,[head],cancel)[head['number']] if p['state'] == 'BOUND']
    if not linked:
        return None
    numbers = {row.get('document_number') for row in rows}
    matches = [p for p in linked if numbers == {p['number']} and p['status'] != '已作废']
    if len(matches) != 1:
        raise ValueError('请填写本仓单已关联且未作废的翱象采购单号，再登记实收')
    purchase = matches[0]
    if purchase['payment_version'] is None or not purchase['payment_digest']:
        raise ValueError('原采购缺少可复核的付款版本，请从原翱象采购进入收货核对')
    return {'purchase_id':purchase['purchase_id'], 'order_id':purchase['number'],
            'payment':{'version':purchase['payment_version'], 'digest':purchase['payment_digest']}}


def check_manual_payment(db, head, purchase, basis):
    current = basis['dependencies'].get('payment')
    if not basis['ready']:
        from aoxiang_payment_preflight import require_payment
        from lifecycle_facts import current as document
        require_payment(head,document(db,head,'payment'),require_quantity=True)
        raise ValueError('请先保存本仓单的实际付款，再登记原采购实收')
    if current != purchase['payment']:
        change = amount_review(db,head,purchase['payment'])
        if not change or change['current'] != current:
            raise ValueError('原采购的付款商品或数量已改变，请按原采购核对收货与付款依据')


def assess(path, items, *, require_payment=True):
    path=Path(path).resolve();out={}
    if not path.is_file():
        return {r.get('key',r.get('id')):{'eligible':False,'reason':'本机订单数据库不存在'} for r in items}
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True,timeout=.2)) as db:
        db.execute('PRAGMA query_only=ON');db.execute('BEGIN')
        tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for item in items:
            key=item.get('key',item.get('id'));basis=item.get('head') or item.get('basis') or {};reason='';head=None
            try:
                import warehouse_orders as wo
                original=basis
                if not basis.get('oid'):
                    # Legacy component intents have a frozen host package. Read
                    # one at a time; never identify a recreated order by number alone.
                    import json
                    from aoxiang_purchase import fingerprint
                    id=item.get('purchase_id') or item.get('id') or item.get('key')
                    if not id or '/' in id or '\\' in id:raise ValueError('原采购缺少有效本机身份')
                    proof=path.parent/'aoxiang/purchase-packages'/id/'付款采购依据.json'
                    try:plan=json.loads(proof.read_text('utf-8'))
                    except (OSError,ValueError):raise ValueError('旧采购缺少原冻结订单身份，不能按同号新订单继续') from None
                    if fingerprint(plan)!=original.get('planFingerprint'):raise ValueError('原冻结采购依据摘要不符')
                    h=plan['head']
                    if any(h[k]!=original.get(k) for k in ('number','store','warehouse')):raise ValueError('原冻结订单与采购身份不符')
                    basis={**original,'oid':h['oid'],'revision':h['revision'],'signedDigest':h['digest'],'visibilityToken':h.get('visibility_token',0)}
                if 'normal_orders' not in tables:raise ValueError('本机原订单已删除')
                parent,warehouse=wo.resolve(db,basis.get('number',''))
                if warehouse!=basis.get('warehouse') or parent[1]!=basis.get('store'):raise ValueError('原采购关联的门店或仓单身份不符')
                row=db.execute('SELECT oid,current FROM normal_orders WHERE number=?',(parent[2],)).fetchone()
                oid,revision=row
                if basis.get('oid') and basis['oid']!=oid:raise ValueError('原订单身份已失效，不能按同号重建的订单继续')
                import warehouse_execution as execution
                child=execution.state(db,oid,warehouse)
                if child is not None:
                    if child['state']!='active':raise ValueError('本机原仓单已删除或本轮未参与')
                    revision=child['source_revision']
                if basis.get('revision') is not None and basis['revision']!=revision:raise ValueError('原签发修订已失效')
                if 'archive_visibility' in tables:
                    deleted=db.execute('SELECT deleted,token FROM archive_visibility WHERE oid=? AND warehouse=?',(oid,warehouse)).fetchone()
                    if deleted and deleted[0]:raise ValueError('本机原仓单已移入回收站')
                    if basis.get('visibilityToken') is not None and (deleted[1] if deleted else 0)!=basis['visibilityToken']:raise ValueError('原仓单可见性已改变，请重新核对原关联')
                digest=db.execute('SELECT identity_digest FROM warehouse_execution_revisions WHERE oid=? AND warehouse=? AND source_revision=?',(oid,warehouse,revision)).fetchone() if child is not None else db.execute('SELECT digest FROM normal_revisions WHERE oid=? AND revision=?',(oid,revision)).fetchone()
                if not digest or basis.get('signedDigest') and digest[0]!=basis['signedDigest']:raise ValueError('原签发快照已改变')
                head={'oid':oid,'revision':revision,'warehouse':warehouse,'store':parent[1],'number':basis['number'],'day':parent[0],
                      'current_revision':revision,'digest':digest[0],
                      **({'execution_epoch':basis.get('executionEpoch',child['epoch'])} if child is not None else {}),
                      **{k:basis[k] for k in ('signedDigest','visibilityToken') if k in basis}}
                from work_repository import Conflict
                from deletion_barrier import SourceDeleted
                try:execution.validate(db,head)
                except (Conflict,SourceDeleted) as exc:raise ValueError(str(exc)) from exc
                if require_payment:
                    if 'lifecycle_versions' not in tables:raise ValueError('原已确认付款依据不存在')
                    payment=latest_version(db,head,'payment',effective=True)
                    pv=basis.get('paymentVersion');pd=basis.get('paymentDigest')
                    if not payment or pv is None or not pd:raise ValueError('原采购缺少可复核的付款版本，需核对原任务')
                    if tuple(payment)!=(pv,pd):
                        review = amount_review(db,head,{'version':pv,'digest':pd},payment)
                        if review:
                            out[key]={'eligible':True,'head':head,'payment_review':review,'reason':PAYMENT_REVIEW}
                            continue
                        from jst_cancellation import read as cancellation_case
                        if cancellation_case(db,head):
                            out[key]={'eligible':False,'head':head,'retain_receipt':True,
                                      'reason':'原采购对应的付款版本已变化。原单与实收待办保留，请按原采购和原付款核对实收。'}
                            continue
                        original=version_row(db,head,'payment',pv)
                        latest=decode(version_row(db,head,'payment',payment[0]))
                        if original and original[2]==pd and latest and latest['payload'].get('manual_correction'):
                            out[key]={'eligible':False,'head':head,'retain_receipt':True,'reason':PAYMENT_SCOPE_REVIEW}
                            continue
                        raise ValueError(PAYMENT_CHANGED)
            except (KeyError,TypeError,IndexError):reason='原关联身份资料不完整，请核对原任务，不能按同号新单继续'
            except ValueError as exc:reason=str(exc)
            out[key]={'eligible':not reason,'reason':reason,'head':head}
    return out


def require(path, items):
    states=assess(path,items)
    missing=[str(k)+'：'+v['reason'] for k,v in states.items() if not v['eligible']]
    if missing:raise ValueError('以下采购单的本地依据不再有效，未执行同步：\n'+'\n'.join(missing))
    return states


def latest(record, receipt=None):
    """Latest verified observation wins; failed queries never replace evidence."""
    receipt=receipt or {};summary=receipt.get('summary') or {}
    status=summary.get('status') or (record.get('binding') or {}).get('status') or '尚未查询'
    # A completed D16 latches the stop on periodic monitoring. The in-flight
    # D17 or a verified, not yet posted manifest still belongs to the original PO.
    final_only=(receipt.get('terminal') and status!='已作废' and receipt.get('terminalKind')!='VOIDED'
                and (receipt.get('state')=='READY' or
                     (receipt.get('activeRunId') and receipt.get('state') in ('RUNNING','NEEDS_REVIEW','PAUSED'))))
    return {**record,'receipt_terminal':bool(receipt.get('terminal')) or status in ('已完成','已作废'),
            'receipt_sequence':receipt.get('sequence'),'final_only':bool(final_only),
            'receipt_state':receipt.get('state','未查询'),'platform_status':status,
            'observed_at':summary.get('observedAt') or (record.get('binding') or {}).get('verifiedAt'),
            'receipt_summary':summary}


def formal_receipt_exists(path,basis):
    state=assess(path,[{'key':'item','basis':basis}]).get('item')
    if not state or not (state['eligible'] or state.get('retain_receipt')):return False
    h=state['head'];path=Path(path).resolve()
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True,timeout=.2)) as db:
        return db.execute("SELECT 1 FROM lifecycle_versions WHERE oid=? AND revision=? AND warehouse=? AND stage='receipt' LIMIT 1",(h['oid'],h['revision'],h['warehouse'])).fetchone() is not None


def saved_observations(folder,ids):
    """Small local projection, shared by batch/status views; never opens a browser."""
    import json
    path=Path(folder)/'component-state/state.sqlite';out={}
    if not path.is_file() or not ids:return out
    with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True,timeout=.2)) as db:
        tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'purchase_receipts' not in tables:return out
        for id,raw in db.execute('SELECT id,payload FROM purchase_receipts WHERE id IN (SELECT value FROM json_each(?))',
                                 (json.dumps(list(set(ids))),)):
            record=json.loads(raw)
            if record.get('summary'):
                from aoxiang_rebuild_guard import receiving_hold
                conflict=record['state']=='VOIDED' and receiving_hold(db,path,tables,id,record)
                out[id]={**record['summary'],'receipt_state':record['state'],'hostConflict':record.get('hostConflict'),
                         'hasReceivingEvidence':bool(conflict or record.get('receivingEvidence') or record.get('hostReceipt'))}
    return out


def historic_read_failures(folder):
    """Manual reads on older clients may only have the component ledger."""
    path=Path(folder)/'component-state/state.sqlite'
    if not path.is_file():return []
    with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True,timeout=.2)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='purchase_receipts'").fetchone():
            return []
        rows=db.execute("""SELECT id,payload FROM purchase_receipts
                        WHERE json_extract(payload,'$.state') IN ('NEEDS_REVIEW','PAUSED') ORDER BY rowid""")
        missing=[]
        for key,data in rows:
            r=json.loads(data)
            if r['state']=='PAUSED' and (r.get('error') or {}).get('code')!='PROCESS_INTERRUPTED':continue
            if not r.get('basis') or not (r.get('scope') or {}).get('orderId'):continue
            missing.append(dict(id=key,basis=r['basis'],order_id=r['scope']['orderId'],last_error=r.get('error'),
                                last_state=r['state'],component_only=True))
        return missing


def restorable_payment_receipts(folder, schedules, *, check_retired=True):
    """Confirm old source-retirement projections against the same native PO."""
    path = Path(folder)/'component-state/state.sqlite'
    if not schedules or not path.is_file():
        return {}
    observed = {}
    with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True,timeout=.2)) as db:
        db.execute('BEGIN')
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {'purchase_creates','purchase_receipts'} <= tables:
            return {}
        for schedule in schedules:
            last_error = schedule.get('last_error') or {}
            retired = (schedule.get('retired_reason') == PAYMENT_CHANGED if schedule.get('retired') else
                       (last_error.get('code'),last_error.get('message')) == ('RECEIPT_SOURCE_RETIRED',PAYMENT_CHANGED))
            if ((check_retired and not retired) or schedule.get('last_state') in ('SYNCED','VOIDED','VOIDED_REVIEW')
                    or (schedule.get('summary') or {}).get('status') == '已作废'):
                continue
            row = db.execute('''SELECT p.payload,r.payload FROM purchase_creates p
                JOIN purchase_receipts r ON r.id=p.id
                WHERE p.id=? AND p.state='BOUND' AND p.platform_order=?''',
                             (schedule['id'],schedule['order_id'])).fetchone()
            if not row:
                continue
            original, receipt = map(json.loads,row)
            intent, scope = original.get('intent') or {}, receipt.get('scope') or {}
            if (original.get('id') != schedule['id'] or receipt.get('id') != schedule['id']
                    or intent.get('basis') != schedule['basis'] or receipt.get('basis') != schedule['basis']
                    or (original.get('binding') or {}).get('orderId') != schedule['order_id']
                    or scope.get('orderId') != schedule['order_id'] or scope.get('store') != schedule['basis']['store']
                    or scope.get('identity') != intent.get('identity') or scope.get('supplier') != intent.get('supplierCode')
                    or receipt.get('state') in ('SYNCED','VOIDED','VOIDED_REVIEW')
                    or receipt.get('terminalKind') == 'VOIDED' or (receipt.get('summary') or {}).get('status') == '已作废'
                    or receipt.get('hostReceipt') or receipt.get('hostConflict')):
                continue
            if not check_retired and (original.get('binding',{}).get('status')=='已作废'
                    or original.get('additionalTaskIds') or (receipt.get('state')=='PAUSED' and
                       (receipt.get('error') or {}).get('code')!='PROCESS_INTERRUPTED')):
                continue
            observed[schedule['id']] = receipt
    return observed


def tracking_observations(path,heads):
    """Read the tiny host projection; never scan component intents or snapshots."""
    import json
    file=Path(path).parent/'aoxiang/workflows.sqlite3';out={}
    if not file.is_file() or not heads:return out
    by_key={(h['oid'],h['revision'],h['warehouse']):h for h in heads}
    with closing(sqlite3.connect(file.resolve().as_uri()+'?mode=ro',uri=True,timeout=.2)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='ax_schedules'").fetchone():return out
        for row in db.execute('SELECT payload FROM ax_schedules'):
            value=json.loads(row[0]);h=value.get('local_head') or {};key=(h.get('oid'),h.get('revision'),h.get('warehouse'))
            if key not in by_key or value.get('retired') or not (value.get('summary') or value.get('payment_review')):continue
            tracking=by_key[key].get('platform_tracking') or {}
            if 'receipt_binding' in tracking and tracking['receipt_binding'] != {
                    'purchase_id':value['id'], 'orderId':value['order_id']}:
                continue
            summary=value.get('summary') or {};old=out.get(key)
            rank = lambda r: (bool(r.get('payment_review')),r.get('observedAt') or '')
            if not old or rank({**summary,'payment_review':value.get('payment_review')}) > rank(old):
                out[key]={'status':'尚未查询',**summary,'orderId':value['order_id'],'receipt_state':value.get('last_state'),
                          'payment_review':bool(value.get('payment_review')), 'purchase_id':value['id']}
    return out
