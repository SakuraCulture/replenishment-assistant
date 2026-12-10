"""Explain the impact of revised demand using the retained order facts."""
from contextlib import closing
from decimal import Decimal

import jst_auto_order_store as originals
import jst_order_store as allocation
import order_lifecycle as lifecycle
from jst_order_guards import guard_operations
from runtime_support import checkpoint
from work_repository import Conflict, read_connection


def total(rows, field):
    if rows is None or any(row.get(field) in (None, '') for row in rows):
        return None
    return sum((Decimal(str(row[field])) for row in rows), Decimal(0))


def impact(path, plan, progress=lambda _: None, cancel=None):
    incoming = [item for item in plan['plans'] if item['stage'] == 'operations' and item['changed']]
    if not incoming:
        return plan
    effects, holds = [], set()
    with closing(read_connection(path)) as db:
        db.execute('BEGIN')
        for item in incoming:
            checkpoint(cancel)
            head = item['head']
            if not item.get('expected'):
                old = None
            else:
                old = lifecycle.current(db, head, 'operations', include_superseded=True)
            gid = allocation.active(db, head)
            original = originals.read_warehouse_order(db, head)
            if not old and not gid and not original:
                continue
            generation = allocation.read_generation(db, gid)[0] if gid else None
            allocated = total(generation['rows'], 'quantity') if generation else None
            payment = lifecycle.current(db, head, 'payment', include_superseded=True)
            receipt = lifecycle.current(db, head, 'receipt', include_superseded=True)
            ordered = None
            if original and original['internal'] and original['stage'] in ('IMPORTED','AUDITED','AUDIT_UNKNOWN','REVIEW'):
                value = original['payload'].get('stats', {}).get('quantity')
                if value is not None:
                    ordered = Decimal(str(value))
            before = total(old['payload']['rows'], 'base_quantity') if old else None
            after = total(item['payload']['rows'], 'base_quantity')
            paid = total(payment['payload']['rows'], 'base_quantity') if payment else None
            received = total(receipt['payload']['rows'], 'base_quantity') if receipt else None
            try:
                guard_operations(db, head)
                reason = '保存新需求后重新预览。确认新分配时更新本仓库存占用。' if gid else '保存新需求后自动准备库存分配预览。'
                held = False
            except Conflict as exc:
                reason, held = str(exc), True
                holds.add((head['oid'], head['warehouse']))
            effects.append({'head': head, 'held': held, 'online': original['online'] if original else None,
                            'values': (head['number'], head['warehouse'], before, after, allocated,
                                       ordered, paid, received, reason)})
    eligible = [item for item in plan['plans'] if (item['head']['oid'], item['head']['warehouse']) not in holds]
    files = {file['sha'] for item in eligible for file in item['payload']['files']}
    return {**plan, 'plans': eligible, 'operations_effects':effects,
            'files': [file for file in plan['files'] if file['sha'] in files] if holds else plan['files']}


def show_review(parent, review, plan):
    from readable_ui import details
    from ui_controls import button, label

    effects = plan.get('operations_effects', ())
    if not effects:
        return
    held = [item for item in effects if item['held']]
    review.layout().insertWidget(1, label(f'需求变更涉及 {len(effects)} 张仓单 · {len(held)} 张需先核对原业务。', 'section'))
    review.layout().insertWidget(2, button('查看原需求和下游影响', lambda: details(
        parent, '运营需求修订影响', ['补货单号','仓','原需求','新需求','本地分配','平台原单数量','实付数量','已登记实收','下一步'],
        [item['values'] for item in effects], '未确认的执行数量显示待核')))
    keys = tuple(item['online'] for item in held if item['online'])
    if keys:
        def review_orders():
            from jst_auto_order_ui import open_background_orders
            host = parent
            while host is not None and not hasattr(host, 'production_tasks'):
                host = host.parentWidget()
            if host is not None:
                open_background_orders(parent, host, keys)
        review.layout().insertWidget(3, button('核对受影响的原平台订单', review_orders))
    if not plan['plans']:
        review.complete.setEnabled(False)
