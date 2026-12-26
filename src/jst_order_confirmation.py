"""Record verified native order quantities apart from formal business payment."""
import jst_order_store as generations
import lifecycle_store as store
import work_repository as wr
from lifecycle_rules import DOCUMENT_SCHEMA, JST_ORDER


AUDITED = '已客审待财审'
AWAITING = '已付款待审核'
DELIVERING = '发货中(打单拣货)'
SHIPPED = '已发货'
SHIPPING = (DELIVERING, SHIPPED)
PAYMENT_STATES = frozenset((AWAITING, AUDITED, *SHIPPING))
REVERSED = frozenset(('待付款', '已取消', '被合并', '被拆分', '异常', '等供销商|外仓发货'))


def daily_read(order):
    """Derived from the saved order type. Not applicable to the manual handoff."""
    proof = order.get('proof') or {}
    return bool(order.get('_daily') and not any(proof.get(k) for k in
                ('manual_binding','manual_handoff','manual_proposal')))


def same_original(order, result):
    frozen = (order.get('proof') or {}).get('binding') or {}
    seen = result.get('binding') or {}
    if not isinstance(seen, dict) or not isinstance(frozen, dict):
        return False
    if not daily_read(order):
        return bool(frozen and frozen == seen and result.get('online') == order['online'])
    payload = order['payload']
    return bool(result.get('online') == order['online']
            and result.get('warehouse',payload['head']['warehouse']) == payload['head']['warehouse']
            and frozen.get('coid') and frozen['coid']==seen.get('coid')
            and frozen.get('warehouse') == seen.get('warehouse') == payload['head']['warehouse']
            and frozen.get('shop') == seen.get('shop') == payload['shop']['name']
            and frozen.get('shop_id') and frozen.get('shop_id') == seen.get('shop_id')
            and result.get('shop', frozen['shop']) == frozen['shop']
            and result.get('shop_id', frozen['shop_id']) == frozen['shop_id']
            and type(result.get('match_count',1)) is int and result.get('match_count', 1) == 1
            and not result.get('multiple'))


def buyer_issue(receipt):
    status = receipt.get('buyer_check')
    if status == 'mismatch':
        return '回查的完整买家账号与原任务不同'
    if status == 'masked_conflict':
        return '聚水潭隐号的可见部分与原任务资料不符，原单身份待核'
    if status == 'unavailable':
        return '聚水潭未返回可核验的完整买家账号，原单身份待核'
    if status not in (None, 'verified') or receipt.get('contact_ok') is not True:
        return '聚水潭原单买家身份待核'
    return ''


EXCEPTION_STATES = frozenset(('异常', '被合并', '被拆分'))


def observation(receipt):
    status = receipt.get('native_status')
    info = dict(internal=receipt['internal'], status=status)
    if status == '异常' and receipt.get('exception_kind') == 'waiting_merge':
        info['waiting_merge'] = True
    return info


def exception_title(info):
    return '等待订单合并' if info.get('waiting_merge') else info['status']


def exception_note(order, info, issue=''):
    head = order['payload']['head']
    title = '异常／等待订单合并' if info.get('waiting_merge') else info['status']
    action = {'被合并':'请核对合并去向和承接单，不能用承接单替换原单。',
              '被拆分':'请核对拆分去向及各子单，不能直接按原数量认定。'}.get(
                  info['status'], '请先在聚水潭处理合并等待。' if info.get('waiting_merge')
                  else '请先在聚水潭查看异常原因，如显示等待订单合并，请先核实合并去向。')
    company = ((order.get('proof') or {}).get('binding') or {}).get('company')
    location = ' · '.join(filter(None, (head['warehouse'], company, order['payload']['shop']['name'])))
    return (f"{location} · 聚水潭原单{title}。"
            f"在「订单 → 订单」查线上单号 {order['online']}，页面内部号 {info['internal']}。"
            + (issue + '。' if issue else '') + action +
            '原单恢复或取消后点「核对原平台订单」。暂不确认付款，不重复导入。')


def bound_cancelled_order(order, receipt):
    """An earlier verified internal number can anchor the native cancellation status."""
    binding = (order.get('proof') or {}).get('binding')
    internal = order.get('internal')
    return bool(binding and internal and receipt.get('found') is True
                and receipt.get('native_status') == '已取消' and receipt.get('buyer_check') == 'unavailable'
                and receipt.get('binding') == binding and receipt.get('online') == order['online']
                and receipt.get('internal') == internal and not receipt.get('detail_error'))


def record(db, task, status, *, rows=None, totals=None, source=None):
    if not (status in PAYMENT_STATES and (rows is not None or status == AUDITED)) and status not in REVERSED:
        return
    origin = task['payload']
    head = origin['head']
    old = store.decode(store.version_row(db, head, JST_ORDER)) if store.exists(db) else None
    reference = {'online': task['online'], 'internal': task['internal'], 'gid': task['gid'],
                 'order_digest': task['digest']}
    if status in PAYMENT_STATES:
        if rows is None and daily_read(task):
            return  # Binding is not evidence of actual goods.
        if not task['internal'] or generations.active(db, head) != task['gid']:
            raise wr.Conflict('原订单对应的仓单或生成版本已变化，请核对原单')
        generation, digest = generations.read_generation(db, task['gid'])
        if digest != origin['generation']['digest']:
            raise wr.Conflict('原订单对应的生成单摘要已变化，请核对原单')
        names = {row['sku']: row.get('name') for row in generation['rows']}
        if rows is None:
            rows=((task.get('proof') or {}).get('manual_binding') or {}).get('rows')
        quantities = [(r['sku'], r['quantity']) for r in rows] if rows is not None else [(sku, qty) for sku, qty, _ in origin['lines']]
        items = [{'sku': sku, 'name': names.get(sku), 'base_quantity': qty} for sku, qty in quantities]
        if rows is not None and totals:
            for item, row in zip(items, rows):
                item.update(price=row.get('price'), amount=row.get('amount'), currency=row.get('currency'))
        if (old and not old['payload']['pending'] and old['payload']['reference'] == reference
                and old['payload']['rows'] == items and old['payload'].get('totals') == totals):
            return
        payload = {
            'schema': DOCUMENT_SCHEMA, 'stage': JST_ORDER, 'pending': False,
            'head': {k: head[k] for k in ('oid','revision','warehouse','number','store','day','digest')},
            'basis': {'dependencies': generation['basis']['dependencies'], 'signed_digest': head['digest']},
            'reference': reference, 'native_status': status, 'files': [],
            'rows': items,
        }
        if totals:
            payload.update(totals=totals, source=source, differences=order_differences(task,rows))
    else:
        if not old or old['payload']['pending'] or old['payload']['reference'] != reference:
            return
        payload = {**old['payload'], 'pending': True, 'native_status': status, 'rows': []}
    version = (old['version'] if old else 0) + 1
    store.schema(db)
    store.insert_version(db, head, JST_ORDER, version, store.fingerprint(payload), wr.dumps(payload).encode('utf-8'))
    action = '计入聚水潭已核实原单' if status in PAYMENT_STATES else '聚水潭导入单依据失效'
    detail = wr.dumps({'internal':task['internal'], 'native_status':status, 'rows':len(payload['rows'])})
    store.insert_event(db, wr.now(), head, JST_ORDER, version, action, detail)


def order_differences(task, rows):
    from decimal import Decimal
    before = {sku: (Decimal(qty), Decimal(price)) for sku, qty, price in task['payload']['lines']}
    after = {r['sku']: (Decimal(r['quantity']), Decimal(r['price'])) for r in rows}
    result = []
    for sku in sorted(before.keys() | after.keys()):
        old, new = before.get(sku), after.get(sku)
        if old == new:
            continue
        reasons = ['新增'] if old is None else ['减少整行'] if new is None else []
        if old and new:
            if old[0] != new[0]:
                reasons.append('增量' if new[0] > old[0] else '减量')
            if old[1] != new[1]:
                reasons.append('调价')
        result.append(dict(sku=sku, reasons=reasons, allocated=list(map(str, old)) if old else None,
                           actual=list(map(str, new)) if new else None))
    return result
