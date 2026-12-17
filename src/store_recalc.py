"""Read-only projection of automatic suggestions before and after a store recompute."""
from collections import Counter
from datetime import datetime
from decimal import Decimal
import math
import result_semantics as sem
from store_inputs import store_days


def _number(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        value = Decimal(str(value))
        return value if value.is_finite() else None
    except ArithmeticError:
        return None


def _value(value):
    if value is None:
        return None
    return int(value) if int(value) == value else float(value)


def capture(host, code):
    result = host.results[code]
    state = host.states[code]
    when = result.get('task', {}).get('finished') or state.get('finished_at') or result.get('created')
    if isinstance(when, (float, int)) and math.isfinite(when):
        when = datetime.fromtimestamp(when).astimezone().isoformat(timespec='milliseconds')
    edits = dict(result.get('preissue', {}).get('edits', {}))
    edits.update((host.preissue_drafts.get(code) or {}).get('edits', {}))
    lines = {}
    qty = money = Decimal(0)
    unknown_qty = unknown_money = 0
    for d in result['rows']:
        audit = d.get('_preissue') or {}
        q = _number(audit['automatic_quantity'] if 'automatic_quantity' in audit else sem.order_quantity(d))
        amount = _number(audit['automatic_amount'] if 'automatic_amount' in audit else sem.order_amount(d))
        sku, warehouse = str(d.get('E') or ''), str(d.get('AU') or '')
        if q == 0 and sku not in edits and not audit and amount in (None, 0):
            continue
        if q is None and d.get('AW') != '可计算' and sku not in edits and not audit:
            continue
        line = lines.setdefault((warehouse, sku), [warehouse, sku, d.get('D'), Decimal(0), Decimal(0)])
        if q is None:
            unknown_qty += 1
            line[3] = None
        else:
            qty += q
            if line[3] is not None:
                line[3] += q
        if amount is None:
            if q != 0:
                unknown_money += 1
                line[4] = None
        else:
            money += amount
            if line[4] is not None:
                line[4] += amount
    manual = [[str(sku), edit.get('warehouse'), edit.get('quantity'), edit.get('reason'), edit.get('edited_at')]
              for sku, edit in sorted(edits.items())]
    return dict(when=when or '未留存', days=store_days(host.loaded, code), quantity=_value(qty), amount=_value(money),
                unknown_qty=unknown_qty, unknown_amount=unknown_money, manual=manual,
                lines=[[*line[:3], _value(line[3]), _value(line[4])] for line in lines.values()])


def compare(before, after):
    old = {(w,s): (name,q,a) for w,s,name,q,a in before['lines']}
    new = {(w,s): (name,q,a) for w,s,name,q,a in after['lines']}
    rows = []
    for w,s in sorted(set(old) | set(new)):
        name, q, a = old.get((w,s), ('',0,0))
        current, n, b = new.get((w,s), ('',0,0))
        if q == n and a == b and None not in (q, a):
            continue
        kind = ('待核' if None in (q,n) else '新增' if not q and n else '取消' if q and not n
                else '增加' if n > q else '减少' if n < q else '待核' if None in (a,b) else '金额变化')
        rows.append([kind,w,s,current or name,q,n,a,b])
    return dict(before={k:v for k,v in before.items() if k!='lines'},
                after={k:v for k,v in after.items() if k!='lines'},
                counts=dict(Counter(r[0] for r in rows)), changes=rows)


def consequences(host, code):
    """Current child revisions and downstream facts only. No dispatch or registration here."""
    from contextlib import closing
    import warehouse_execution
    import order_lifecycle
    from jst_order_store import active, locked
    from order_tracking_refs import read_purchases, registrations
    from purchase_facts import active as active_purchases
    parent = host.orders.head(host.job_day, code)
    if not parent:
        return ['今日未签发 · 可重算并审核，不会自动签发。']
    messages = []
    with closing(host.work_repository.connect()) as db:
        heads = warehouse_execution.heads(db, [parent], with_names=False)
        jst = registrations(db, heads)
        purchases, missing = read_purchases(host.work_repository.path, heads)
        for head in heads:
            _, docs = order_lifecycle.read_documents(db, head, compact=True)
            facts = []
            if docs.get('return'):
                facts.append('原回传保留，修订后核对回传')
            if docs.get('operations'):
                facts.append('运营签发需复核')
            if active(db, head) or locked(db, head):
                facts.append('保留原分配及库存占用')
            if docs.get(order_lifecycle.JST_ORDER) or head['number'] in jst:
                facts.append('保留聚水潭原单，禁止重复下单')
            if docs.get('payment'):
                facts.append('已确认付款，沿原单更正')
            linked = active_purchases(purchases.get(head['number'], ()))
            if linked:
                facts.append('保留原采购 '+ '、'.join(p['number'] for p in linked))
            elif missing:
                facts.append('采购关联待核')
            if docs.get('receipt'):
                facts.append('保留原实收')
            if not facts:
                facts.append('如需改量，请按原单修订签发')
            messages.append(f"{head['number']} · V{head['revision']:03} · "+'，'.join(facts))
    return messages or [f"{parent['number']} · V{parent['revision']:03} · 请核对原单履约记录"]


def _summary(title, data):
    when = str(data['when']).replace('T',' ')
    days = '、'.join(data['days']) or '未提供'
    q = f"{data['quantity']:,}" + (f"（另 {data['unknown_qty']} 款待核）" if data['unknown_qty'] else '')
    a = f"¥{data['amount']:,.2f}" + (f"（另 {data['unknown_amount']} 款待核）" if data['unknown_amount'] else '')
    return f'{title} · 计算 {when} · 资料 {days} · 建议 {q} 件 · {a}'


def delta_summary(info):
    """Independent units: a count of price-only lines is never a change in yuan."""
    a, b = info['before'], info['after']
    qty, amount = '数量待核', '金额待核'
    if not (a['unknown_qty'] or b['unknown_qty']):
        delta = _number(b['quantity']) - _number(a['quantity'])
        qty = f'{_value(delta):+,} 件' if delta else '0 件'
    if not (a['unknown_amount'] or b['unknown_amount']):
        delta = _number(b['amount']).quantize(Decimal('0.01')) - _number(a['amount']).quantize(Decimal('0.01'))
        amount = f'{delta:+,.2f} 元' if delta else '0.00 元'
    return f'自动建议净变化  {qty} · {amount}'


def change_summary(info):
    counts = info['counts']
    return ' · '.join(f"{'仅金额变化' if k=='金额变化' else k} {counts.get(k, 0)} 款"
                      for k in ('新增', '增加', '减少', '取消', '金额变化', '待核'))


def show(host, code):
    import logging
    from PySide6.QtWidgets import QDialog, QVBoxLayout, QHBoxLayout, QTabWidget
    from business_ui import grid
    from ui_controls import label, button
    session = host.production.updates
    info = session.comparisons.get(code)
    dialog = QDialog(host)
    dialog.setObjectName('storeRecalculation')
    dialog.setWindowTitle('本店重算差异与原单影响')
    size = host.screen().availableGeometry()
    dialog.resize(min(1060, size.width()-44), min(690, size.height()-72))
    layout = QVBoxLayout(dialog)
    layout.addWidget(label(host.states[code]['name']+' · '+code+' · 仅核对本店，不自动签发或提交订单', 'section'))
    try:
        facts = consequences(host, code)
    except Exception:
        logging.exception('读取本店签发及履约记录失败')
        facts = ['签发与履约状态待核，请在订单跟踪中核对原单。重算不会更改履约事实。']
    for fact in facts:
        note = label(fact)
        note.setWordWrap(True)
        layout.addWidget(note)
    if info:
        layout.addWidget(label(_summary('原建议', info['before'])))
        layout.addWidget(label(_summary('新建议', info['after'])))
        layout.addWidget(label(delta_summary(info), 'storeNetChange'))
        layout.addWidget(label(change_summary(info)+' · 按供货仓和商品编码核对，原人工调整另列。', 'muted'))
    elif code in session.before:
        layout.addWidget(label(_summary('更新前', session.before[code])))
    elif code in host.results:
        layout.addWidget(label(_summary('当前', capture(host, code))))
    if info:
        tabs = QTabWidget()
        rows = [['待核' if v is None else v for v in line] for line in info['changes']]
        for row in rows:
            if row[0] == '金额变化':
                row[0] = '仅金额变化'
        table, _ = grid(dialog, ['变化','供货仓','商品编码','商品','原建议','新建议','原金额','新金额'], rows,
                        preferred_widths=(105,85,150,198,88,88,102,102))
        tabs.addTab(table, f'商品变化 {len(rows)}')
        manual = info['before']['manual']
        table, _ = grid(dialog, ['商品编码','供货仓','原调整数量','调整原因','调整时间'], manual)
        tabs.addTab(table, f'原人工调整 {len(manual)} · 请重新核对' if manual else '无原人工调整')
        layout.addWidget(tabs, 1)
    else:
        layout.addWidget(label('计算完成后可在此查看新旧数量与金额、商品变化及原人工调整。'))
        layout.addStretch(1)
    footer = QHBoxLayout()
    footer.addWidget(button('返回', dialog.reject))
    footer.addStretch()
    enabled = not host.worker and not host.readonly and not host.input_dirty
    if enabled and not host.store_widgets[code].get('invalid'):
        footer.addWidget(button('重新计算本店', lambda:dialog.done(2)))
    if enabled and host.states[code]['state'] == '已完成':
        footer.addWidget(button('继续审核本店', dialog.accept, True))
    layout.addLayout(footer)
    outcome = dialog.exec()
    dialog.deleteLater()
    if session is not host.production.updates:
        return
    if outcome == 2:
        session.recalculate([code])
    elif outcome == 1:
        host.open_product_decision([code], caption='本店重算审核')
