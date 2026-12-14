"""Read-only supply labels for a saved result or an in-progress review.

Keep net inventory used to explain a shortage separate from the nonnegative
holding used for order sizing, bulk edits, valuation and coverage days.
"""
from dataclasses import dataclass
from decimal import Decimal

import result_semantics as sem
from model import floor_reason
from store_consumables import is_row as is_consumable


ZERO = Decimal(0)
COVERED = '在途已覆盖，待到货'
SHORT = '在途不足，本轮未补'
UNPLANNED = '当前缺货，未安排补货'
PENDING = '缺货保障待核'


def numeric(value):
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    return Decimal(str(value)) if sem.numeric(value) else None


def confirmed_no_sales(row):
    """Identify recorded zero sales with a valid, zero base forecast."""
    if row.get('_source') != '资料匹配':
        return False
    sales_and_forecast = (row.get(key) for key in ('H', 'I', 'J', 'AN'))
    trend = row.get('AM')
    return all(sem.numeric(value) and value == 0 for value in sales_and_forecast) and sem.numeric(trend) and trend >= 0


def inventory_target(row):
    """Use the frozen policy target, or the model target before outbound rounding."""
    cap = row.get('_product_limit') or {}
    floor = row.get('_product_holding') or {}
    if cap.get('problem'):
        return None
    if cap:
        target = numeric(cap.get('effective_target'))
    elif floor:
        target = numeric(floor.get('effective_target'))
    else:
        target = numeric(sem.pre_round_target(row))
    if target is None:
        return None
    required = row.get('_mandatory_holding') or {}
    if required.get('state') == '已核验':
        target = max(target, numeric(required.get('minimum')) or ZERO)
    ceiling = numeric(cap.get('upper'))
    return max(ZERO, min(target, ceiling) if ceiling is not None else target)


@dataclass(frozen=True, slots=True)
class Supply:
    target: Decimal | None = None
    position: Decimal | None = None
    gap: Decimal | None = None
    group: str = ''
    text: str = ''

    @property
    def unplanned(self):
        return self.group in ('inbound_short', 'out_no_inbound')


EMPTY = Supply()


def _reason(row, edit):
    """Explain only recorded constraints. A residual gap is not an order."""
    if row.get('_signing_block'):
        return '商品阻断'
    if edit.get('kind') == 'manual':
        return '人工不补'
    if (numeric(row.get('_budget_gap')) or ZERO) > 0:
        return '门店预算未满足'
    if row.get('AW') == '极端缺货自动拉回' and (row.get('_extreme_restore') or {}).get('enabled') is False:
        return '极端恢复已关闭'
    # Use the frozen model reason in its original priority order. Do not
    # recalculate BI or infer single-item limits from the store budget.
    if row.get('AS') == 0 and (numeric(row.get('AQ')) or ZERO) > 0:
        reason = floor_reason(row)
        if reason in ('普通补货资格未通过', '库存额度限制', '资金约束未安排'):
            return '单品资金限制' if reason == '资金约束未安排' else reason
    if row.get('_product_limit'):
        return '核对指定商品库存限制'
    if row.get('_product_holding') or row.get('_mandatory_holding'):
        return '核对最低持有依据'
    return '请核对补货依据'


def assess(row, quantity, edit=None, *, basis=None):
    """Use this draft's quantity, or the actual saved quantity supplied by the caller."""
    if basis is None:
        if row.get('_source') != '资料匹配' or is_consumable(row) or not sem.work_eligible(row):
            return EMPTY
        available, inbound = numeric(row.get('K')), numeric(row.get('L'))
        target = inventory_target(row)
    else:
        if not basis.center:
            return EMPTY
        available, inbound, target = basis.available, basis.inbound, basis.inventory_target
    q = numeric(quantity)
    if available is None or q is None or row.get('_preview'):
        return Supply(target)
    position = available + inbound + q if inbound is not None and inbound >= 0 else None
    gap = max(ZERO, target - position) if target is not None and position is not None else None
    if available > 0 or q != 0 or (basis.no_sales if basis is not None else confirmed_no_sales(row)):
        return Supply(target, position, gap)
    if position is None or (inbound > 0 and target is None):
        why = '在途数量缺失或异常' if position is None else '缺少有效库存目标'
        return Supply(target, position, gap, 'out_pending', PENDING + ' · ' + why)
    if inbound > 0 and gap == 0:
        return Supply(target, position, gap, 'inbound_covered', COVERED)
    change = (row.get('_preissue') or {}) if edit is None else edit
    reason = _reason(row, change)
    if inbound > 0:
        return Supply(target, position, gap, 'inbound_short', SHORT + ' · ' + reason)
    return Supply(target, position, gap, 'out_no_inbound', UNPLANNED + ' · 无在途 · ' + reason)


SUPPLY_HEADERS = ('缺货归因', '库存目标量', '补后净持有量', '补后缺口量', '在途衔接风险')
REVIEW_HEADERS = (*SUPPLY_HEADERS, '拟签发数量', '拟签发货值')


def supply_values(row, supply):
    def value(number):
        if number is None:
            return None if supply is EMPTY else '待核'
        return float(number)

    bridge = sem.inbound_risk(row)
    return [supply.text, value(supply.target), value(supply.position), value(supply.gap),
            bridge['text'] if bridge else '']


def review_values(row, choice=None):
    """Append the displayed review snapshot, never overwrite the saved execution fields."""
    if choice is None:
        qty, amount = sem.order_quantity(row), sem.order_amount(row)
        supply = assess(row, qty)
    else:
        qty, amount, supply = choice.quantity, choice.amount, choice.supply
    return [*supply_values(row, supply), qty, amount]
