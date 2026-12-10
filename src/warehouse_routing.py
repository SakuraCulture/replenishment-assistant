"""Warehouse ownership for signing and retained availability-based analysis."""

MATCHED = '商品编码精确匹配'
UNMATCHED = '资料未匹配'
DEMAND_ROUTING_VERSION = '0.6.0'
DEMAND_ROUTING_NOTE = '按商品编码归仓，主仓有档案归主仓，主仓无档案时查从仓。仓可用数用于签发后的库存分配。'


def select_demand_warehouse(primary, secondary, primary_match, secondary_match):
    if secondary and primary_match == UNMATCHED and secondary_match not in (None, UNMATCHED):
        return secondary
    return primary


def select_warehouse(primary, secondary, primary_state, primary_match, secondary_match):
    # Stockout observation keeps its existing availability-based comparison.
    target = secondary if secondary and primary_state in {'禁用', '无货', '无该商品'} else primary
    retain_primary = (target != primary and primary_match == '商品编码精确匹配'
                      and secondary_match == '资料未匹配')
    return (primary if retain_primary else target), retain_primary
