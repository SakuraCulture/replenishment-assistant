"""Decision-workbench projections of the frozen replenishment result."""
from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP

from coverage_metrics import DEFINITIONS, forecast_daily
from mandatory_holding import gap as mandatory_gap
import preissue
import product_holding as holding_policy
import product_stock_limits as stock_limits
import result_semantics as sem
from supply_review import EMPTY, Supply, assess, confirmed_no_sales, inventory_target
import daily_exclusions as exclusions
from store_consumables import CATEGORY, GROUP as CONSUMABLES, REASON as CONSUMABLE_REASON, is_row as is_consumable


import business_pool

GROUPS = {
    **business_pool.GROUPS,
    **exclusions.TITLES,
    'review_scope': '本次审核范围',
    'all': '全部工作商品',
    CONSUMABLES: CATEGORY,
    'auto': '有自动补货建议',
    'planned': '有拟签发数量',
    'out': '当前缺货',
    'out_unplanned': '缺货且未安排补货',
    'inbound_covered': '在途已覆盖，待到货',
    'inbound_short': '在途不足，本轮未补',
    'out_no_inbound': '无在途且本轮未补',
    'out_pending': '缺货保障待核',
    'under': '补后低于目标深度',
    'stock_shortage': '补后低于库存目标',
    'over': '补后超过目标深度',
    'fast_thin': '高动销薄库存',
    'slow_heavy': '低动销高库存',
    'high_value': '高货值补货商品',
    'pack_over': '箱规导致深度超标',
    'must_gap': '必采持有不足',
    'inbound_risk': '在途衔接风险',
    'budget_gap': '预算未满足',
    **holding_policy.GROUPS,
    **stock_limits.GROUPS,
    'new': '新品',
    'local': '地采商品',
    'excluded': '排除商品（不含耗材）',
    'admission': '商品准入问题',
    'uncomputed': '未计算商品',
    'unpriced': '补货未计价',
    'strategy_risk': '库存策略冲突',
    'edited': '已人工调整',
    'checked': '已勾选商品',
    'risk': '风险及待核商品',
    'planned_clear': '拟签发正常',
    'business_review': '经营待核',
    'execution_blocked': '商品阻断',
}

GROUP_HELP = {
    'review_scope': '含拟签发、待核和在途已覆盖的原审核商品。待到货提示单独列示，便于沿用原批量调整范围。',
    CONSUMABLES: CONSUMABLE_REASON,
    'planned_clear': '拟签发大于 0，且没有商品级待处理或经营核对提示。正式签发须通过所选仓单核对。',
    'business_review': '查看现有经营风险。选中商品可核对具体数量、金额及计算依据。',
    'execution_blocked': '资料异常的商品签发量按 0。选中可查看原因；同仓其他合规商品可继续签发。',
    'out': '可用库存小于或等于 0。到货之前，在途不等于现货。',
    'under': '预计持有天数低于商品当时的保护期（备货天数 + 到货天数）。',
    'out_unplanned': '有动销或动销待核，现货不足、未安排补货，且无在途或在途未覆盖目标。资料不足另列待核。',
    'inbound_covered': '可用库存加在途已达到有效库存目标。待到货为普通提示，其他经营风险仍单独核对。',
    'inbound_short': '可用库存加全部在途仍低于目标，本轮拟签发为 0。查看具体限制，缺口不能直接当作下单量。',
    'out_no_inbound': '可用库存不足、在途明确为 0 且本轮拟签发为 0。',
    'out_pending': '在途数量或有效库存目标缺失、异常，无法确认覆盖情况。',
    'stock_shortage': '有效库存目标减去补后净持有量，最低为 0。净持有量为可用库存（保留负数）加全部在途和拟签发量。',
    'over': '预计持有天数高于商品当时的保护期。',
    'fast_thin': '月销达到当时的低销量约束退出线，且现货覆盖短于到货周期。缺少口径的商品待核。',
    'slow_heavy': '月销不超过当时的严格约束上界，且现货加在途的覆盖已超过保护期。缺少口径的商品待核。',
    'high_value': '按「高级筛选」填写的最低拟签发货值筛选。',
    'pack_over': '按当时净需求或本次调整的理论量未超保护期，按箱规补货后才超出。',
    'must_gap': '沿用计算时留存的必采最低持有核验依据。',
}

GROUP_SECTIONS = (
    ('作业范围', ('review_scope', 'all', 'auto', 'planned', 'edited', 'checked')),
    ('作业排除', exclusions.VIEWS),
    ('基础商品池',tuple(business_pool.GROUPS)),
    ('待处理与建议核对', ('execution_blocked', 'business_review', 'risk', 'planned_clear', 'unpriced')),
    ('缺货与供应保障', ('out', 'out_unplanned', 'inbound_covered', 'inbound_short', 'out_no_inbound',
                   'out_pending', 'inbound_risk', 'stock_shortage', 'under', 'fast_thin', 'must_gap')),
    ('库存与资金', ('over', 'slow_heavy', 'high_value', 'pack_over', 'budget_gap')),
    ('商品经营策略', (*holding_policy.GROUPS, *stock_limits.GROUPS, 'strategy_risk')),
    ('特殊商品及资料', ('new', 'local', 'uncomputed')),
)
COMBINATION_GROUPS = (*business_pool.GROUPS, 'out', 'out_unplanned', 'inbound_covered', 'inbound_short', 'out_no_inbound', 'out_pending',
                      'fast_thin', 'slow_heavy', 'stock_shortage', 'under', 'over', 'planned',
                      'high_value', 'product_holding_gap', 'strategy_risk', 'inbound_risk', 'unpriced')

COVERAGE_HELP = (
    '以签发价加权汇总本次可核商品的补后覆盖，'
    '即 Σ(补后持有量 × 签发价) ÷ Σ(当时有效日均需求 × 签发价)。'
    + DEFINITIONS['forecast']
)

ZERO = Decimal(0)
CENT = Decimal('.01')
NO_SALES = '无动销'
INVENTORY_COLUMNS = (('库存目标量', 83), ('补后缺口量', 83), ('补后净持有量', 99))


def numeric(value):
    return Decimal(str(value)) if sem.numeric(value) else None


def effective_daily(row):
    """Same forecast basis as existing coverage and the full product detail."""
    base, trend = numeric(row.get('AN')), numeric(row.get('AM'))
    return forecast_daily(base, trend) if base is not None and trend is not None and base >= 0 and trend >= 0 else None


def holding(row):
    if all(sem.numeric(row.get(k)) for k in ('K', 'L')):
        return preissue.holding(row)
    return None


def depth(held, daily):
    return held / daily if held is not None and daily is not None and daily > 0 else None


def depth_display(held, daily, no_sales):
    return NO_SALES if no_sales and held is not None else depth(held, daily)


def planned_amount(row, quantity):
    if quantity == 0:
        return ZERO
    price = numeric(row.get('V'))
    return quantity * price if quantity is not None and price is not None and price > 0 else None


def warehouse_available(row):
    meta = row.get('_meta', {})
    available = numeric(meta.get('warehouse_available'))
    if available is not None:
        return available
    routing = meta.get('routing', {})
    if row.get('AU') and row['AU'] == routing.get('primary'):
        return numeric(routing.get('primary_stock'))
    if row.get('AU') and row['AU'] == routing.get('secondary'):
        return numeric(routing.get('secondary_stock'))
    return None


def protection_days(row):
    days, lead = numeric(row.get('AG')), numeric(row.get('AH'))
    return days + lead if days is not None and lead is not None and days >= 0 and lead >= 0 and days + lead > 0 else None


def effective_parameters(result, row):
    config = (result.get('effective_settings') or {}).get('parameter_config') or result.get('config') or {}
    profile = '快销' if row.get('U') == '无分类' else row.get('U')
    return {**config.get('parameters', {}), **config.get('profile_parameters', {}).get(profile, {})}


@dataclass(frozen=True, slots=True)
class Basis:
    work: bool
    center: bool
    available: Decimal | None
    inbound: Decimal | None
    holding: Decimal | None
    daily: Decimal | None
    no_sales: bool
    lead: Decimal | None
    target: Decimal | None
    price: Decimal | None
    automatic: Decimal | None
    fast_thin: bool
    slow_heavy: bool
    fresh: bool
    inventory_target: Decimal | None
    signing_block: str


def make_basis(result, row, original, focused, known, block_reason=None):
    eligible = not is_consumable(row) and sem.work_eligible(row)
    center = eligible and row.get('_source') == '资料匹配'
    available, inbound = numeric(row.get('K')), numeric(row.get('L'))
    held = holding(row)
    daily, target = effective_daily(row), protection_days(row)
    lead, sales, price = numeric(row.get('AH')), numeric(row.get('J')), numeric(row.get('V'))
    params = effective_parameters(result, row)
    fast, slow = numeric(params.get('exit_monthly')), numeric(params.get('strict_monthly'))
    cash_days = depth(max(ZERO, available), daily) if available is not None else None
    current_days = depth(held, daily)
    return Basis(eligible, center, available, inbound, held, daily, confirmed_no_sales(row), lead, target,
                 price if price is not None and price > 0 else None, numeric(sem.order_quantity(original)),
                 bool(fast is not None and sales is not None and sales >= fast
                      and cash_days is not None and lead is not None and lead >= 0 and cash_days < lead),
                 bool(slow is not None and sales is not None and 0 <= sales <= slow
                      and current_days is not None and target is not None and current_days > target),
                 center and sem.new_product_group(row, focused, known) in ('本月新品', '往期新品'),
                 inventory_target(row) if center else None, preissue.product_block(row, block_reason))


@dataclass(frozen=True, slots=True)
class Decision:
    quantity: Decimal | None
    held: Decimal | None
    days: Decimal | None
    amount: Decimal | None
    flags: frozenset
    risks: tuple
    supply: Supply = EMPTY

    @property
    def stock_shortage(self):
        return self.supply.gap


def decision(basis, row, quantity, edit, blocked, invalid=''):
    if not basis.work or (edit and edit.get('batch_skip')):
        return Decision(ZERO, basis.holding, depth(basis.holding, basis.daily), ZERO,
                        exclusions.groups(row, edit and edit.get('batch_skip')), ())
    q = ZERO if basis.signing_block else numeric(quantity)
    held = basis.holding + q if basis.holding is not None and q is not None else None
    days = depth(held, basis.daily)
    amount = ZERO if q == 0 else q * basis.price if q is not None and basis.price is not None else None
    flags, risks = business_pool.flags(row), []
    supply = assess(row, q, edit, basis=basis)
    if supply.gap:
        flags.add('stock_shortage')
    if basis.work:
        flags.add('all')
    else:
        flags.add('excluded')
    if row.get('_source') == '地采商品' and basis.work:
        flags.add('local')
    if row.get('_meta', {}).get('admission', {}).get('reasons'):
        flags.add('admission')
    if basis.automatic is not None and basis.automatic > 0:
        flags.add('auto')
    if q is not None and q > 0:
        flags.add('planned')
    if basis.work and basis.available is not None and basis.available <= 0:
        flags.add('out')
        if supply.group:
            flags.add(supply.group)
            if supply.unplanned:
                flags.add('out_unplanned')
            if supply.group != 'inbound_covered':
                risks.append(supply.text)
    if days is not None and basis.target is not None and basis.center:
        if days < basis.target:
            flags.add('under')
        elif days > basis.target:
            flags.add('over')
            rounding = edit.get('batch_adjustment', {}) if edit else {}
            raw = (preissue.decimal(rounding['theoretical']) if rounding.get('theoretical') is not None
                   else numeric(row.get('AQ')) if not edit and q == numeric(row.get('BJ')) else None)
            if raw is not None and q > raw and basis.holding + raw <= basis.daily * basis.target:
                flags.add('pack_over')
    if basis.fast_thin and basis.work:
        flags.add('fast_thin')
    if basis.slow_heavy and basis.work:
        flags.add('slow_heavy')
    if inbound := sem.inbound_risk(row):
        flags.add('inbound_risk')
        risks.append(inbound['text'])
    if mandatory_gap(row, quantity):
        flags.add('must_gap')
        risks.append('必采最低持有不足')
    if row.get('_product_holding'):
        flags.update(key for key in holding_policy.GROUPS if holding_policy.applies(row, key, quantity))
        if 'product_holding_gap' in flags:
            floor_gap, why = holding_policy.gap_info(row, quantity)
            if edit and floor_gap and basis.automatic is not None and q is not None and q < basis.automatic:
                why = '本次调整后，指定商品最低持有量目标未满足'
            risks.append(why or '指定商品最低持有量待核')
    if cap := row.get('_product_limit'):
        flags.update(stock_limits.flags(row, quantity))
        if cap['problem']:
            flags.add('strategy_risk')
            risks.append(cap['problem'])
        elif 'product_limit_manual' in flags:
            risks.append(stock_limits.value(row,'reason',quantity))
    if basis.center and row.get('_must_sell') and not row.get('_mandatory_holding'):
        risks.append('必采最低持有依据未留存')
    if basis.fresh and not edit.get('batch_skip') and not blocked:
        from daily_policy import contribution
        if not row.get('_daily_policy') or q is not None and not contribution(row,q):
            flags.add('new')
    if edit.get('kind') == 'manual':
        flags.add('edited')
    if invalid or (blocked and basis.work and row.get('_source') != '地采商品'):
        risks.append(invalid or blocked)
    if basis.center and (q is None or row.get('_preview')):
        flags.add('uncomputed')
    if basis.signing_block and basis.price is None and not sem.numeric(row.get('BV')):
        flags.add('unpriced')
    elif basis.center and q is not None and q > 0 and amount is None and (edit or not sem.numeric(sem.order_amount(row))):
        flags.add('unpriced')
    if basis.center and q is not None and q > 0 and (
            held is None or basis.target is None or (days is None and not basis.no_sales)):
        risks.append('补后深度或目标依据待核')
    budget_gap = numeric(row.get('_budget_gap')) or ZERO
    if row.get('_budget_overrun') or budget_gap > 0 and not edit:
        flags.add('budget_gap')
        risks.append('原预算安排存在超支或缺口')
    return Decision(q, held, days, amount, frozenset(flags), tuple(risks), supply)


def gap_text(value):
    if value is not None and ZERO < value < CENT:
        return '<0.01'
    return number_text(value)


def number_text(value, digits=2):
    if value is None:
        return '待核'
    if isinstance(value, Decimal):
        return format(value, f',.{digits}f').rstrip('0').rstrip('.') if digits else format(value, ',.0f')
    return sem.fmt(value, digits)


def amount_text(value, unknown=0):
    return f'¥{value:,.2f}' + (f' · {unknown:,}款待核' if unknown else '')


def budget_text(result, total, unknown=0):
    budget = result.get('budget', {})
    limit = numeric(budget.get('limit')) if budget.get('enabled') else None
    if limit is None:
        return '不限预算'
    rest = (limit - total).quantize(CENT, rounding=ROUND_HALF_UP)
    text = ('余 ' if rest >= 0 else '超 ') + amount_text(abs(rest))
    return f'{text}（已计价）' if unknown else text
