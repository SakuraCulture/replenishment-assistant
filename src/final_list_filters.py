"""Read-only final-list filters. A missing value never matches a numeric interval."""
from decimal import Decimal
from operator import eq, ge, gt, le, lt

import final_list_insights as insights
import daily_exclusions as exclusions
import preissue
from store_consumables import CATEGORY, is_row as is_consumable

FILTER_TITLE = '高级组合筛选'
FIELDS = {
    'week': '周销', 'month': '月销', 'available': '可用库存', 'inbound': '在途库存',
    'price': '基本售价（元）', 'before_depth': '补前深度（天）', 'after_depth': '补后深度（天）',
    'held': '拟签发后持有量', 'amount': '拟签发货值（元）', 'warehouse_available': '计算时归属仓可供',
    'inventory_target': '有效库存目标（数量）', 'stock_shortage': '补后库存缺口（数量）',
}
OPS = {'any': '不限', 'ge': '大于等于', 'gt': '大于', 'le': '小于等于', 'lt': '小于',
       'eq': '等于', 'between': '区间（含端点）', 'missing': '资料缺失'}
COMPARISONS = {'ge': ge, 'gt': gt, 'le': le, 'lt': lt, 'eq': eq}
STATES = {
    'must': {'': '全部', 'yes': '必采', 'no': '非必采', 'missing': '必采状态待核'},
    'risk': {'': '全部', 'yes': '风险及待核', 'no': '无风险标记'},
}
RAW = {'week': 'I', 'month': 'J', 'available': 'K', 'inbound': 'L', 'price': 'V'}


def category(row, model=False):
    if not model and is_consumable(row):
        return CATEGORY
    value = row.get('U' if model else '_category')
    return str(value).strip() if value is not None and str(value).strip() else None


def value(row, key, quantity, view=None, basis=None):
    if key in RAW:
        return insights.numeric(row.get(RAW[key]))
    if key == 'warehouse_available':
        return insights.warehouse_available(row)
    if key == 'inventory_target':
        return basis.inventory_target if basis is not None else insights.inventory_target(row)
    if view is not None:
        if key == 'before_depth':
            return insights.depth_display(basis.holding, basis.daily, basis.no_sales)
        if key == 'after_depth':
            return insights.depth_display(view.held, basis.daily, basis.no_sales)
        return getattr(view, key)
    signing_block = preissue.product_block(row)
    q = Decimal(0) if signing_block else quantity if isinstance(quantity, Decimal) else insights.numeric(quantity)
    held = insights.holding(row)
    if key == 'amount':
        return insights.planned_amount(row, q)
    daily = insights.effective_daily(row)
    if key == 'before_depth':
        return insights.depth_display(held, daily, insights.confirmed_no_sales(row))
    if held is None or q is None or (not signing_block and preissue.blocked(row)):
        return None
    if key == 'after_depth':
        return insights.depth_display(held + q, daily, insights.confirmed_no_sales(row))
    if key == 'stock_shortage':
        return insights.assess(row, q).gap
    return held + q


def validate_numbers(numbers, fields):
    for key, rule in numbers.items():
        if key not in fields or rule.get('op') not in OPS:
            raise ValueError('未知筛选条件')
        op = rule['op']
        if op in ('any', 'missing'):
            continue
        low = preissue.decimal(rule.get('low'), fields[key] + '筛选值')
        if op == 'between' and low > preissue.decimal(rule.get('high'), fields[key] + '上限'):
            raise ValueError(fields[key] + '区间下限不能大于上限')


def validate(spec):
    validate_numbers(spec.get('numbers', {}), FIELDS)
    if not set(spec.get('groups', ())) <= set(insights.COMBINATION_GROUPS):
        raise ValueError('未知业务条件')
    for key, labels in STATES.items():
        if spec.get(key, '') not in labels:
            raise ValueError('未知状态筛选条件')
    threshold = spec.get('high_value_threshold')
    if threshold not in (None, '') and preissue.decimal(threshold, '高货值门槛') <= 0:
        raise ValueError('高货值门槛须大于0')
    return spec


def compile_spec(spec):
    ready = {**spec, 'numbers': {}}
    ready['tags'] = frozenset(spec.get('tags', ()))
    ready['groups'] = frozenset(spec.get('groups', ()))
    for key, rule in spec.get('numbers', {}).items():
        op = rule['op']
        if op == 'any':
            continue
        if op == 'missing':
            ready['numbers'][key] = rule
            continue
        parsed = {**rule, 'low': preissue.decimal(rule['low'])}
        if op == 'between':
            parsed['high'] = preissue.decimal(rule['high'])
        ready['numbers'][key] = parsed
    threshold = spec.get('high_value_threshold')
    ready['high_value_threshold'] = preissue.decimal(threshold) if threshold not in (None, '') else None
    return ready


def numeric_accepts(candidate, rule):
    op = rule['op']
    if op == 'any':
        return True
    if op == 'missing':
        return candidate is None
    if candidate is None or candidate == insights.NO_SALES:
        return False
    low = rule['low'] if isinstance(rule['low'], Decimal) else Decimal(str(rule['low']))
    if op == 'between':
        high = rule['high'] if isinstance(rule['high'], Decimal) else Decimal(str(rule['high']))
        return low <= candidate <= high
    return COMPARISONS[op](candidate, low)


def accepts(row, quantity, spec, *, view=None, basis=None, risk=None, groups=()):
    if any(key not in groups for key in spec.get('groups', ())):
        return False
    selected_tags = spec.get('tags')
    if selected_tags and not any(value in selected_tags for value in exclusions.tag_choices(row)):
        return False
    for key, model in (('categories', False), ('profiles', True)):
        selected = spec.get(key)
        if selected and category(row, model) not in selected:
            return False
    must = spec.get('must')
    if must and must != {True: 'yes', False: 'no'}.get(row.get('_must_sell'), 'missing'):
        return False
    status = spec.get('risk')
    if status and status != ('yes' if risk else 'no'):
        return False
    for key, rule in spec.get('numbers', {}).items():
        if rule['op'] != 'any' and not numeric_accepts(value(row, key, quantity, view, basis), rule):
            return False
    return True


def conditions(spec, fields=FIELDS):
    parts = []
    if spec.get('tags'):
        captions = ['标签资料缺失' if v is None else v or '无标签' for v in spec['tags']]
        parts.append(('tags', None, '商品标签（' + ' 或 '.join(captions) + '）'))
    for key, title in (('categories', '商品类目'), ('profiles', '模型分类')):
        if spec.get(key):
            parts.append((key, None, title + '（' + ' 或 '.join('资料缺失' if x is None else x for x in spec[key]) + '）'))
    for key, rule in spec.get('numbers', {}).items():
        op = rule['op']
        if op == 'any':
            continue
        text = fields[key] + OPS[op]
        if op != 'missing':
            text += str(rule['low']) + ('～' + str(rule['high']) if op == 'between' else '')
        parts.append(('numbers', key, text))
    parts.extend((key, None, STATES[key][spec[key]]) for key in STATES if spec.get(key))
    parts.extend(('groups', key, insights.GROUPS[key]) for key in spec.get('groups', ()))
    if spec.get('high_value_threshold'):
        parts.append(('high_value_threshold', None, f'高货值门槛 {spec["high_value_threshold"]} 元'))
    return parts


def description(spec, fields=FIELDS):
    return ' 且 '.join(title for _, _, title in conditions(spec, fields))


def adjusted_quantity(row, current, mode, amount):
    """Exact quantity operations inherited from the previous final list."""
    step = preissue.decimal(row['BD'], '箱规')
    n = preissue.decimal(amount)
    if n < 0:
        raise ValueError('调整数不能为负数')
    if mode in ('add', 'subtract', 'packs') and n != n.to_integral_value():
        raise ValueError('最小出库单位个数须为非负整数')
    if mode == 'add':
        quantity = preissue.decimal(current) + n * step
    elif mode == 'subtract':
        quantity = max(Decimal(0), preissue.decimal(current) - n * step)
    elif mode == 'packs':
        quantity = n * step
    elif mode == 'quantity':
        quantity = n
    elif mode == 'zero':
        quantity = Decimal(0)
    else:
        raise ValueError('未知批量调整方式')
    return preissue.quantity(quantity, step)
