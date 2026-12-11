"""Read-only final-list filters. A missing value never matches a numeric interval."""
from decimal import Decimal

import final_list_insights as insights
import preissue

FILTER_TITLE = '高级组合筛选'
FIELDS = {
    'week': '周销', 'month': '月销', 'available': '可用库存', 'inbound': '在途库存',
    'price': '基本售价（元）', 'before_depth': '补前深度（天）', 'after_depth': '补后深度（天）',
    'held': '拟签发后持有量', 'amount': '拟签发货值（元）',
}
OPS = {'any': '不限', 'ge': '大于等于', 'gt': '大于', 'le': '小于等于', 'lt': '小于',
       'eq': '等于', 'between': '区间（含端点）', 'missing': '资料缺失'}
STATES = {
    'must': {'': '全部', 'yes': '必采', 'no': '非必采', 'missing': '必采状态待核'},
    'risk': {'': '全部', 'yes': '风险及待核', 'no': '无风险标记'},
}
RAW = {'week': 'I', 'month': 'J', 'available': 'K', 'inbound': 'L', 'price': 'V'}


def category(row, model=False):
    value = row.get('U' if model else '_category')
    return str(value).strip() if value is not None and str(value).strip() else None


def value(row, key, quantity, view=None, basis=None):
    if key in RAW:
        return insights.numeric(row.get(RAW[key]))
    if view is not None:
        if key == 'before_depth':
            return insights.depth_display(basis.holding, basis.daily, basis.no_sales)
        if key == 'after_depth':
            return insights.depth_display(view.held, basis.daily, basis.no_sales)
        return getattr(view, key)
    q = quantity if isinstance(quantity, Decimal) else insights.numeric(quantity)
    held = insights.holding(row)
    if key == 'amount':
        return insights.planned_amount(row, q)
    daily = insights.effective_daily(row)
    if key == 'before_depth':
        return insights.depth_display(held, daily, insights.confirmed_no_sales(row))
    if held is None or q is None or preissue.blocked(row):
        return None
    if key == 'after_depth':
        return insights.depth_display(held + q, daily, insights.confirmed_no_sales(row))
    return held + q


def validate(spec):
    for key, rule in spec.get('numbers', {}).items():
        if key not in FIELDS or rule.get('op') not in OPS:
            raise ValueError('未知筛选条件')
        op = rule['op']
        if op in ('any', 'missing'):
            continue
        low = preissue.decimal(rule.get('low'), FIELDS[key] + '筛选值')
        if op == 'between' and low > preissue.decimal(rule.get('high'), FIELDS[key] + '上限'):
            raise ValueError(FIELDS[key] + '区间下限不能大于上限')
    for key, labels in STATES.items():
        if spec.get(key, '') not in labels:
            raise ValueError('未知状态筛选条件')
    threshold = spec.get('high_value_threshold')
    if threshold not in (None, '') and preissue.decimal(threshold, '高货值门槛') <= 0:
        raise ValueError('高货值门槛须大于0')
    return spec


def compile_spec(spec):
    ready = {**spec, 'numbers': {}}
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


def accepts(row, quantity, spec, *, view=None, basis=None, risk=None):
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
        op = rule['op']
        if op == 'any':
            continue
        candidate = value(row, key, quantity, view, basis)
        if op == 'missing':
            if candidate is not None:
                return False
            continue
        if candidate is None or candidate == insights.NO_SALES:
            return False
        low = rule['low'] if isinstance(rule['low'], Decimal) else Decimal(str(rule['low']))
        if op == 'between':
            high = rule['high'] if isinstance(rule['high'], Decimal) else Decimal(str(rule['high']))
            if not low <= candidate <= high:
                return False
        elif op == 'ge' and candidate < low or op == 'gt' and candidate <= low or op == 'le' and candidate > low or op == 'lt' and candidate >= low or op == 'eq' and candidate != low:
            return False
    return True


def description(spec):
    parts = []
    for key, title in (('categories', '商品类目'), ('profiles', '模型分类')):
        if spec.get(key):
            parts.append(title + '：' + '、'.join('资料缺失' if x is None else x for x in spec[key]))
    for key, rule in spec.get('numbers', {}).items():
        op = rule['op']
        if op == 'any':
            continue
        text = FIELDS[key] + OPS[op]
        if op != 'missing':
            text += str(rule['low']) + ('～' + str(rule['high']) if op == 'between' else '')
        parts.append(text)
    parts.extend(STATES[key][spec[key]] for key in STATES if spec.get(key))
    return '；'.join(parts)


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
