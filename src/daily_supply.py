"""Read-only projections of a confirmed daily warehouse decision. No synthetic receipt."""
from decimal import Decimal
import json

import jst_order_store as store
from lifecycle_rules import JST_ORDER


def shortage(rows):
    """Only an evidenced lack of supply can close an otherwise positive order."""
    return bool(rows) and all(
        not r.get('issue') and r.get('before') is not None and r.get('stock') is not None
        and (Decimal(r['before']) == 0 or 'ordinary_reserved' in r and '库存不足' in r['reason']) and Decimal(r['quantity']) == 0 and Decimal(r['demand']) > 0
        for r in rows)


def saved_zero(db, head, tokens, cache=None):
    if not store.exists(db):
        return None
    identity = (head['oid'], head['warehouse'])
    row = db.execute("""SELECT action,detail,at FROM jst_events
        WHERE day=? AND oid=? AND warehouse=? AND action IN
        ('生成聚水潭订单','库存不足未生成','手动确认为零分配','撤销未下单生成单')
        ORDER BY id DESC LIMIT 1""", (head['day'], *identity)).fetchone()
    if not row or row[0] not in ('库存不足未生成','手动确认为零分配'):
        return None
    runid = json.loads(row[1]).get('runid')
    if cache is None:
        cache = {}
    if runid not in cache:
        run = store.decode(db.execute('SELECT payload,digest FROM jst_runs WHERE runid=?', (runid,)).fetchone())
        if len(cache) >= 4:
            cache.clear()
        cache[runid] = {(p['head']['oid'], p['head']['warehouse']):p for p in (run or {}).get('plans', ())}
    p = cache[runid].get(identity)
    if (not p or p['head']['revision'] != head['revision'] or p['head']['number'] != head['number']
            or p['basis'].get('signed_digest') != head['digest'] or not p['basis'].get('ready')
            or not all(tokens.values()) or p['basis']['dependencies'] != tokens or p['summary']['positive']):
        return None
    return {'rows':p['rows'], 'at':row[2], 'runid':runid,
            'shortage':row[0]=='库存不足未生成' and shortage(p['rows'])}


def external(db, head):
    from jst_auto_order_store import exists
    from lifecycle_store import has_formal_document
    key = (head['oid'], head['warehouse'])
    if store.locked(db, head) or any(has_formal_document(db,*key,s) for s in ('payment','receipt')):
        return True
    if exists(db):
        rec = db.execute('SELECT stage,internal FROM jst_auto_orders WHERE oid=? AND warehouse=?',key).fetchone()
        if rec and (rec[1] or rec[0] not in ('PREPARED','IMPORT_FAILED')):
            return True
    return False


def review_zero(db, head, rows, *, manual=False):
    """The historical zero bucket means no export file, not necessarily no stock."""
    if head.get('kind','normal_model') != 'normal_model':
        return ''
    if external(db, head):
        return '原执行待核，请先核对原单及款货记录'
    if manual:
        return '人工调整为零，请核对调整依据'
    if not shortage(rows):
        return '分配待核，补齐商品和库存资料后，勾选原仓单重新分配'
    return ''


def project(db, row, tokens, *, cache=None):
    """The same routing is used in the queue and order detail. Leave old fulfilment facts intact."""
    head = row.get('head') or row
    if head.get('kind','normal_model') != 'normal_model' or row['next'] != 'payment':
        return
    health, present = row['health'], row['present']
    tracked = row.get('platform_tracking') or {}
    if not (present.get('payment') or present.get('receipt') or health.get(JST_ORDER)):
        from jst_auto_order_store import exists
        if exists(db):
            original = db.execute("SELECT stage,online,json_extract(proof,'$.original_exception') "
                                  "FROM jst_auto_orders WHERE oid=? AND warehouse=?",
                                  (head['oid'],head['warehouse'])).fetchone()
            if original and original[0] in ('IMPORT_UNKNOWN','AUDIT_UNKNOWN','MANUAL_HANDOFF'):
                note = '请在自动下单任务核对原线上号 '+original[1]+'，不可重复提交'
                if original[2]:
                    from jst_order_confirmation import exception_title
                    import json
                    info = json.loads(original[2])
                    note = (f"聚水潭原单{exception_title(info)} · 页面内部号 {info['internal']} 待核。"
                            f"在「订单 → 订单」查 {original[1]}，处理后核对原单，暂不付款，勿重复导入。")
                row.update(status='原执行待核',next='jst_generate',note=note)
                return
    if (any(present.get(k) or health.get(k) for k in ('payment','receipt',JST_ORDER))
            or row.get('shipment') or row.get('cancelled_payment_hold') or row.get('locked')
            or tracked.get('jst_numbers') or tracked.get('linked_purchase')):
        return
    route = ('return','operations') if row['flow_version']==2 else ('return',)
    if not all(health.get(k) for k in route):
        return
    from daily_order_rounds import daily
    if not daily(db,head):
        return
    demand = {k:tokens.get(k) for k in route}
    gid = row['gid'] if 'gid' in row else store.active(db,head)
    if gid:
        current = row.get('generation_current')
        if current is None:
            generation, _ = store.read_generation(db,gid)
            current = bool(generation and generation['head']['revision']==head['revision']
                           and generation['basis']['dependencies']==demand)
        if current:
            row.update(status='待下单',next='jst_generate',note='已分配，核对本仓单后办理聚水潭下单')
            return
    else:
        zero = saved_zero(db,head,demand,cache)
        if zero:
            if external(db,head):
                row.update(status='原执行待核',note='本轮分配为零，先核实原单及款货记录')
            elif zero['shortage']:
                row.update(status='已结束',next=None,note='本轮无可供，缺口已留存，不结转',supply_end='本轮无可供')
                row.setdefault('fulfilment_facts',{})['allocation'] = dict(
                    skus=0,quantity='0',value='0',unpriced=0,saved=zero['at'])
            else:
                row.update(status='分配待核',next='jst_generate',note='请核对商品、库存资料或人工调整依据，未按无货结束')
            return
    row.update(status='待分配',next='jst_generate',note='回传或签发依据已变化，核对原单后重新分配' if gid else '需求已确认，请预览库存分配')
