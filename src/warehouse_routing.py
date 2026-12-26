"""Warehouse ownership for signing and retained availability-based analysis."""

from jst_allocation import ORDERABLE_STATES
from model import number
from quantity_contract import default_outbound_step

MATCHED = '商品编码精确匹配'
UNMATCHED = '资料未匹配'
DEMAND_ROUTING_VERSION = '0.6.2'
PREVIOUS_NOTE = '按商品编码归仓。主仓缺档则查从仓，主仓确认缺货且从仓有货时可切从仓。仓可用数在签发前只用于选仓，签发后按实际库存分配。'


DEMAND_ROUTING_NOTE = '先排除本店商品禁供仓。主仓商品禁用且从仓资料有效时转从仓，从仓零库存仍保留需求。' + PREVIOUS_NOTE


def demand_routing_note(version):
    if version == '0.6.1':
        return PREVIOUS_NOTE
    if version == DEMAND_ROUTING_VERSION:
        return DEMAND_ROUTING_NOTE
    if version == '0.6.0':
        return '按商品编码归仓，主仓有档案归主仓，主仓无档案时查从仓。仓可用数用于签发后的库存分配。'
    return '归属依据为当时的资料匹配、商品状态及仓库余量。'


def disabled_obstacle(main, other):
    if main[1]['match'] != MATCHED or str(main[0].get('S') or '').strip() != '禁用':
        return ''
    if other is None:
        return '未配置从仓'
    row, meta = other
    if meta.get('warehouse_pending') or main[1].get('warehouse_pending'):
        return '从仓或主仓资料待核'
    if meta['match'] == UNMATCHED:
        return '从仓无该商品档案'
    if meta.get('blocking') or meta['match'] != MATCHED or (row.get('E') and main[0].get('E') and row['E'] != main[0]['E']):
        return '从仓商品编码待核'
    state = str(row.get('S') or '').strip()
    if state == '禁用':
        return '从仓商品也禁用'
    stock = meta.get('warehouse_available')
    price, step = row.get('V'), default_outbound_step(row.get('O'))
    if state not in ORDERABLE_STATES:
        return '从仓商品状态待核'
    if not number(stock) or stock < 0:
        return '从仓可用库存待核'
    if not number(price) or price <= 0 or not number(step) or step <= 0:
        return '从仓售价或出库箱规待核'
    return ''


def select_demand_warehouse(primary, secondary, main, other):
    if other is None:
        return primary
    main_row, main_meta = main
    other_row, other_meta = other
    main_match, other_match = main_meta['match'], other_meta['match']
    if main_match == UNMATCHED and other_match != UNMATCHED:
        return secondary
    if main_match == MATCHED and str(main_row.get('S') or '').strip() == '禁用':
        return primary if disabled_obstacle(main, other) else secondary
    main_stock, other_stock = main_meta.get('warehouse_available'), other_meta.get('warehouse_available')
    other_price, other_step = other_row.get('V'), default_outbound_step(other_row.get('O'))
    if (main_match == other_match == MATCHED
            and number(main_stock) and main_stock == 0
            and number(other_stock) and other_stock > 0
            and str(main_row.get('S') or '').strip() in ORDERABLE_STATES
            and str(other_row.get('S') or '').strip() in ORDERABLE_STATES
            and number(other_price) and other_price > 0
            and number(other_step) and other_step > 0
            and not other_meta.get('blocking')):
        return secondary
    return primary


def select_warehouse(primary, secondary, primary_state, primary_match, secondary_match):
    # Frozen stockout tasks from before 0.6.2 retain their original comparison.
    target = secondary if secondary and primary_state in {'禁用', '无货', '无该商品'} else primary
    retain_primary = (target != primary and primary_match == '商品编码精确匹配'
                      and secondary_match == '资料未匹配')
    return (primary if retain_primary else target), retain_primary
