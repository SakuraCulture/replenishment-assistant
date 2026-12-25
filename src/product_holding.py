"""A store/SKU inventory-position floor applied over the ordinary calculation."""
from collections import Counter
from decimal import Decimal, ROUND_CEILING

import allocation
import result_semantics as sem
import product_stock_limits as stock_limits
from preissue import exact_amount, money_value, quantity, scalar
from product_strategy_identity import row_units, unit_label, unit_names
from quantity_contract import packs
from runtime_support import checkpoint

FIELDS = ('_candidate_qty', '_candidate_amount', '_allocated_qty', '_allocated_amount',
          '_allocated_amount_exact', '_budget_gap', '_budget_reason', '_execution_qty', '_execution_amount')
SOFT = ('无动销', '周转超阈值')
GROUPS = {
    'product_holding': '命中指定最低持有量',
    'product_holding_extra': '因策略产生额外补货',
    'product_holding_covered': '策略目标已覆盖',
    'product_holding_gap': '策略需求未满足',
}
AUDIT_FIELDS = (
    ('model_target', '原模型库存目标'), ('minimum', '指定最低持有量'), ('effective_target', '有效库存目标'),
    ('model_demand', '原模型净需求'), ('demand', '策略介入后需求'), ('extra_theory', '策略额外理论需求'),
    ('extra_value', '额外理论货值'), ('floor_gap', '指定下限理论缺口'), ('rounded_floor', '箱规调整后保障量'),
    ('rounded_extra', '箱规增加量'), ('supply_limited', '供货限制量'), ('budget_limited', '预算限制量'),
    ('budget_limited_value', '预算未满足货值'), ('arranged_extra', '实际策略增量'),
    ('arranged_value', '实际策略增量货值'), ('automatic', '自动安排总量'),
)
MONEY = {'extra_value', 'budget_limited_value', 'arranged_value'}
FINAL_COLUMNS = (
    ('model_target','原模型目标',106), ('minimum','指定最低持有量',127), ('effective_target','有效库存目标',116),
    ('model_demand','原模型净需求',106), ('demand','策略介入后需求',122), ('extra_theory','额外理论需求',116),
    ('extra_value','额外理论货值',116), ('rounded_floor','箱规调整后保障量',132),
    ('arranged_extra','实际策略增量',115), ('gap','策略未满足数量',124), ('unmet','策略未满足原因',190),
)


def dec(number):
    return Decimal(str(number))


def exact_pack(count, step):
    return (count / step).to_integral_value(rounding=ROUND_CEILING) * step


def bounded_float(value):
    return money_value(value)  # All diagnostic numeric nodes must be finite.


def evaluate(row, entries, day, identity_problem=None, *, current=True, used=0):
    entries = [p for p in entries if p.get('minimum') is not None]
    minimum = max(p['minimum'] for p in entries)
    units = row_units(row) | unit_names(p.get('unit') for p in entries)
    model_target = sem.pre_round_target(row)
    cap = row.get('_product_limit')
    basis = {'day': day, 'warehouse': row.get('AU'), 'policies': entries,
             'minimum': minimum, 'unit': unit_label(units), 'model_target': model_target,
             'effective_target': max(model_target, minimum) if model_target is not None else None,
             'model_demand': row.get('AQ') if sem.numeric(row.get('AQ')) else None,
             'qualification': row.get('_qualification_reason'), 'reason': '',
             'arranged_extra': 0, 'arranged_value': 0}
    if cap and basis['effective_target'] is not None:
        basis['effective_target'] = min(basis['effective_target'], cap['upper'])
    k, inbound = row.get('K'), row.get('L')
    from business_pool import lower_block
    if minimum and (blocked:=lower_block(row)):
        basis.update(reason=identity_problem or blocked, pool_skipped=True, effective_target=min(model_target,cap['upper']) if cap and model_target is not None else model_target)
        return basis, Decimal(0)
    if minimum == 0:
        basis.update(floor_gap=0, extra_theory=0, extra_value=0)
        return basis, Decimal(0)
    if not all(sem.numeric(v) for v in (k, inbound)):
        basis['reason'] = identity_problem or sem.exclusion_reason(row) or '本店可用库存或有效在途待核'
        return basis, Decimal(0)
    position = dec(k) + dec(inbound)
    base = max(Decimal(0), position) if current else position
    gap = max(Decimal(0), dec(minimum) - base - dec(used))
    basis.update(holding_base=bounded_float(base),used=bounded_float(used))
    basis.update(position=bounded_float(position), floor_gap=bounded_float(gap))
    reason = identity_problem or sem.exclusion_reason(row) or (cap or {}).get('problem')
    if identity_problem or len(units) > 1:
        reason = reason or '库存单位与策略不一致，待核'
        basis.pop('position', None)
        basis.pop('floor_gap', None)
    if not reason and row.get('_source') != '资料匹配':
        reason = '无已匹配的有效供货来源'
    if not reason:
        reason = sem.issue_text(row)
    if not reason and row.get('AW') not in ('可计算', '极端缺货自动拉回'):
        reason = '原计算资料或参数待核'
    if not reason and row.get('AW') == '可计算' and not sem.numeric(row.get('AQ')):
        reason = '原模型库存目标待核'
    if not reason and row.get('BI') != 1 and row.get('_qualification_reason') not in SOFT:
        reason = '常规补货资格依据待核'
    if reason:
        basis['reason'] = reason
        return basis, Decimal(0)
    candidate, price, step = (row.get(key) for key in ('_candidate_qty', 'V', 'BD'))
    if not all(sem.numeric(v) for v in (candidate, price, step)) or min(price, step) <= 0:
        basis['reason'] = '基本售价、原候选量或出库箱规待核'
        return basis, Decimal(0)

    price, step = dec(price), dec(step)
    candidate = packs(candidate, step) * step
    # Retain quantity already protected by ordinary rules, must-sell, first-fill,
    # holiday and policy orders. A soft rejection contributes only this SKU's gap.
    original = basis['model_demand']
    eligible = (dec(original) if row.get('BI') == 1 and row.get('AW') == '可计算' and original is not None
                else candidate)
    demand = max(eligible, gap)
    if cap:
        demand = min(demand,dec(cap['room']))
    extra = max(Decimal(0),demand - eligible)
    try:
        rounded = exact_pack(gap, step)
        if cap and rounded > dec(cap['legal']):
            rounded = dec(cap['legal'])
            basis['reason'] = '指定最高持有量与箱规限制，保障下限本次未满足'
        quantity(rounded, step)
    except (ValueError, ArithmeticError) as exc:
        basis['reason'] = '策略箱规数量待核 · ' + str(exc)
        return basis, Decimal(0)
    wanted = max(Decimal(0), rounded - candidate)
    basis.update(eligible_demand=bounded_float(eligible), demand=bounded_float(demand),
                 extra_theory=bounded_float(extra), extra_value=money_value(extra * price),
                 candidate_before=bounded_float(candidate), rounded_floor=bounded_float(rounded),
                 rounded_extra=bounded_float(max(Decimal(0),rounded-gap)) if wanted else 0,
                 requested_extra=bounded_float(wanted), budget_limited=0,
                 budget_limited_value=0)
    return basis, wanted


def gap_info(row, final=None):
    info = row.get('_product_holding')
    if not info:
        return None, ''
    if info.get('pool_skipped'):return None, info['reason']
    if info['minimum'] == 0:
        return 0, ''
    q = sem.order_quantity(row) if final is None else final
    if 'position' not in info or not sem.numeric(q):
        return None, info.get('reason') or '预计库存位置待核'
    shortage = max(Decimal(0), dec(info['minimum']) - dec(info.get('holding_base',info['position'])) - dec(info.get('used',0)) - dec(q))
    if not shortage:
        return 0, ''
    reason = info.get('reason') or '本次安排低于保障目标'
    if row.get('_preissue', {}).get('delta', 0) < 0:
        reason = '人工减量 · ' + row['_preissue']['reason']
    return bounded_float(shortage), reason


def applies(row, key, final=None):
    info = row.get('_product_holding')
    if key in stock_limits.GROUPS:
        return key in stock_limits.flags(row, final)
    if not info or key not in GROUPS:
        return False
    if key == 'product_holding':
        return True
    if info.get('pool_skipped'):return False
    if key == 'product_holding_extra':
        return bool(info.get('extra_theory') or info.get('requested_extra'))
    gap, _ = gap_info(row, final)
    return gap == 0 if key == 'product_holding_covered' else gap is None or gap > 0


def apply(result, cancel=None, *, _trial_rows_only=False):
    frozen = result.get('effective_settings', {}).get('product_holding')
    if not frozen:
        return result
    if 'product_holding' in result:
        raise ValueError('请从原计算结果重新应用商品经营策略')
    issues = result.get('product_holding_identity', {})
    items = frozen['items']
    if frozen.get('schema') != 1 or any(
            p['store'] != result['store'] or p['sku'] != sku for sku, rules in items.items() for p in rules):
        raise ValueError('商品经营策略快照与本店商品范围不一致')
    from restock_policy import guard_new
    budget = result['budget']
    reserved = dec(budget['spent_exact']) if budget.get('enabled') else None
    ledger, extras, matched = [], [], set()
    duplicates = {sku for sku, count in Counter(d['E'] for d in result['rows'] if d['E'] in items).items() if count > 1}
    shared = {}
    if frozen.get('pack_rule')==2 and duplicates:
        groups = {sku:[] for sku in duplicates}
        for r in result['rows']:
            if r['E'] in groups:groups[r['E']].append(r)
        route=result.get('supply_route',{})
        priority={route.get(k):i for i,k in enumerate(('primary','secondary')) if route.get(k)}
        for sku, peers in groups.items():
            if (sku in issues or len(peers)!=2 or len({v.get('AU') for v in peers})!=2
                    or any(v.get('AU') not in priority or v.get('_source')!='资料匹配' for v in peers)
                    or len({(v.get('K'),v.get('L')) for v in peers})!=1
                    or any(not sem.numeric(v.get('_candidate_qty')) or v['_candidate_qty']<0 for v in peers)
                    or len(set().union(*(row_units(v) for v in peers)))>1):
                continue
            a,b=sorted(peers,key=lambda r:priority[r['AU']])
            shared[sku]=a,b
    for d in result['rows']:
        sku = d['E']
        if sku not in items:
            continue
        checkpoint(cancel)
        matched.add(sku)
        if not any(p.get('minimum') is not None for p in items[sku]):
            continue
        issue = '门店商品来源重复，商品身份待核' if sku in duplicates else issues.get(sku)
        split=shared.get(sku)
        used=0
        if split:
            issue=None
            used=(split[1] if d is split[0] else split[0])['_candidate_qty']
        audit, addition = evaluate(d, items[sku], frozen['day'], issue, used=used, current=frozen.get('pack_rule')==2 or any(p.get('upper_mode') for p in items[sku]))
        if split and d is not split[0]:
            addition=0
            audit.update(requested_extra=0,reason='同一店品仅由优先仓保障下限')
        executed = sem.order_quantity(d)
        d['_product_holding'] = audit
        audit['automatic'] = executed if sem.numeric(executed) else None
        audit['before_automatic'] = audit['automatic']
        ledger.append((d, audit))
        if addition > 0 and sem.numeric(executed):
            requested = quantity(addition, d['BD'])
            try:
                guard_new(result, d, quantity=requested)
            except ValueError as exc:
                audit['reason'] = str(exc)
                continue
            # The existing budget priority uses holdings, including already arranged units.
            proxy = {key: d.get(key) for key in ('E', 'H', 'I', 'J', 'L', 'AN', 'AM', 'AH', 'V', 'BD', '_must_sell')}
            proxy['K'] = max(d['K'], 0) + executed
            proxy.update(_candidate_qty=requested, _candidate_amount=money_value(addition * dec(d['V'])))
            extras.append((d, audit, proxy))
    state = result['product_holding'] = {
        'day': frozen['day'],
        'unmatched': {sku: {'policies': rules, 'reason': '商品未出现在本次门店资料'}
                      for sku, rules in items.items() if sku not in matched},
    }
    if reserved is not None and extras:
        allocation.apply([proxy for _, _, proxy in extras], budget['limit'],
                         lambda: checkpoint(cancel), allow_overrun=False, reserved=reserved)
    spent, must = Decimal(0), Decimal(0)
    for d, audit, proxy in extras:
        checkpoint(cancel)
        step = dec(d['BD'])
        current = packs(sem.order_quantity(d), step) * step
        price = dec(d['V'])
        allowed = dec(proxy['_candidate_qty'])
        placed = dec(proxy['_allocated_qty']) if reserved is not None else allowed
        after = current + placed
        candidate = packs(d['_candidate_qty'], step) * step + allowed
        limited = allowed - placed
        audit.update(arranged_extra=scalar(placed), arranged_value=money_value(placed * price),
                     supply_candidate=scalar(candidate), supply_arrangement=scalar(current+allowed), automatic=scalar(after),
                     budget_limited=scalar(limited), budget_limited_value=money_value(limited * price))
        if limited:
            audit['reason'] = '；'.join(filter(None, (audit['reason'], '剩余预算不足')))
        audit['before'] = {key: d[key] for key in FIELDS if key in d}
        d.update(_candidate_qty=quantity(candidate, d['BD']), _candidate_amount=money_value(candidate * price))
        if reserved is None:
            d.update(_execution_qty=quantity(after, d['BD']), _execution_amount=money_value(after * price))
        else:
            amount = exact_amount(d) + placed * price
            if '_execution_qty' in d:
                d.update(_execution_qty=quantity(after, d['BD']), _execution_amount=money_value(amount))
            d.update(_allocated_qty=quantity(after, d['BD']), _allocated_amount=money_value(amount),
                     _allocated_amount_exact=str(amount), _budget_gap=scalar(candidate-after),
                     _budget_reason='；'.join(filter(None, (d.get('_budget_reason'), '指定下限余款安排' if placed else '指定下限待预算'))))
            spent += (placed * price)
            if d.get('_must_sell'):
                must += placed * price
    if reserved is not None and extras:
        state['original_budget'] = dict(budget)
        total = reserved + spent
        if spent and total > dec(budget['limit']):
            raise ValueError('商品策略增量超过门店预算')
        must_total = dec(budget['must_spent']) + must
        result['budget'] = {**budget, 'spent': money_value(total), 'spent_exact': str(total),
                            'remaining': money_value(dec(budget['limit'])-total),
                            'must_spent': money_value(must_total), 'other_spent': money_value(total-must_total),
                            'deferred': sum(d.get('_budget_gap', 0) > 0 for d in result['rows'])}
    for d, audit in ledger:
        if not audit['reason'] and sem.numeric(d.get('_budget_gap')) and d['_budget_gap'] and gap_info(d)[0]:
            audit['reason'] = '剩余预算不足'
    stock_limits.validate(result,cancel=cancel)
    if not _trial_rows_only:
        result['summary'] = sem.summarize(result['rows'])
    return result


def restore(result):
    """Restore the exact quantities/budget before redoing existing first-fill."""
    state = result.pop('product_holding', None)
    if not state:
        return
    for d in result['rows']:
        audit = d.pop('_product_holding', None)
        if audit and 'before' in audit:
            for key in FIELDS:
                d.pop(key, None)
            d.update(audit['before'])
    if 'original_budget' in state:
        result['budget'] = state['original_budget']
    result['summary'] = sem.summarize(result['rows'])


def explain(row):
    origin=(row.get('_strategy_origin') or {}).get('text')
    return ' · '.join(filter(None,(origin,explanation(row))))


def explanation(row):
    info = row.get('_product_holding')
    if not info:
        return stock_limits.explain(row)
    start, target = info['model_target'], info['effective_target']
    title = '指定最低持有量 ' + sem.fmt(info['minimum']) + info['unit']
    if start is not None and target is not None and target > start:
        title += f" · 库存目标由 {sem.fmt(start)} 提高至 {sem.fmt(target)}{info['unit']}"
    shortage, detail = gap_info(row)
    parts = [title]
    if shortage:
        parts.append(f'尚差 {sem.fmt(shortage)}{info["unit"]}')
    if detail:
        parts.append(detail)
    if limit := stock_limits.explain(row):
        parts.append(limit)
    return ' · '.join(parts)


def evidence(row):
    info = row.get('_product_holding')
    if not info:
        return stock_limits.evidence(row)
    known = [(title, sem.fmt(info[key]), '元' if key in MONEY else info['unit'], '当时留存')
             for key, title in AUDIT_FIELDS if info.get(key) is not None]
    reasons = [(f"{policy['name']} V{policy['revision']:03d}", sem.fmt(policy['minimum']), policy.get('unit') or info['unit'],
                f"{policy['id']} · {policy['start']} 至 {policy['end'] or '长期有效'} · {policy['reason']}")
               for policy in info['policies']]
    gap, why = gap_info(row)
    pending = [('策略未满足', sem.fmt(gap), info['unit'], why)] if why else []
    return [*reasons, *known, *pending, *stock_limits.evidence(row)]


def impact(result):
    rows = [d for d in result['rows'] if d.get('_product_holding')]
    audits = [d['_product_holding'] for d in rows]
    unknown = result.get('product_holding', {}).get('unmatched', {})
    counts = Counter()
    for row in rows:
        shortage, reason = gap_info(row)
        if shortage is None or shortage > 0:
            counts[reason] += 1
    for x in unknown.values():
        counts[x['reason']] += 1
    capped = [d for d in result['rows'] if d.get('_product_limit')]
    limits = [d['_product_limit'] for d in capped]
    flags = Counter(flag for _,flag in {(d['E'],flag) for d in capped for flag in stock_limits.flags(d)})
    automatic = [d.get('_preissue',{}).get('automatic_quantity',sem.order_quantity(d)) for d in capped]
    automatic_value = [d.get('_preissue',{}).get('automatic_amount',sem.order_amount(d)) for d in capped]
    manual_delta = [d.get('_preissue',{}).get('delta') for d in capped]
    manual_value = []
    for row in capped:
        edit = row.get('_preissue',{})
        if sem.numeric(edit.get('amount')) and sem.numeric(edit.get('automatic_amount')):
            manual_value.append(edit['amount']-edit['automatic_amount'])
    counts.update(a['problem'] for a in limits if a['problem'])
    def total(values):
        return sum(value for value in values if sem.numeric(value))
    return {
        'ceilings':len({d['E'] for d in capped}),
        'reduced':len({d['E'] for d in capped if d['_product_limit'].get('theoretical_cut')}),
        'candidate_reduced':flags['product_limit_reduced'],
        'theoretical_cut':sum(a.get('theoretical_cut',0) for a in limits),
        'theoretical_cut_value':sum(a.get('theoretical_cut_value') or 0 for a in limits),
        'candidate_cut':sum(a.get('candidate_cut',0)+a.get('later_cut',0) for a in limits),
        'over':flags['product_limit_over'], 'carton':flags['product_limit_carton'],
        'stop':flags['product_limit_stop'], 'conflicts':flags['product_limit_conflict'],
        'manual':flags['product_limit_manual'],
        'capped_automatic':total(automatic), 'capped_automatic_value':total(automatic_value),
        'manual_delta':total(manual_delta), 'manual_delta_value':total(manual_value),
        'capped_final':total(sem.order_quantity(d) for d in capped),
        'capped_final_value':total(sem.order_amount(d) for d in capped),
        'hits': len(audits),
        'raised': sum(a['model_target'] is not None and a['effective_target'] > a['model_target'] for a in audits),
        'extra': sum(bool(a.get('extra_theory')) for a in audits),
        'extra_theory': sum(a.get('extra_theory', 0) for a in audits),
        'extra_value': sum(a.get('extra_value', 0) for a in audits),
        'arranged_extra': sum(a['arranged_extra'] for a in audits),
        'arranged_value': sum(a['arranged_value'] for a in audits),
        'budget_limited_value': sum(a.get('budget_limited_value', 0) for a in audits),
        'final_qty': sum(sem.order_quantity(d) for d in rows if sem.numeric(sem.order_quantity(d))),
        'final_value': sum(sem.order_amount(d) for d in rows if sem.numeric(sem.order_amount(d))),
        'unmet': sum(counts.values()),
        'reasons': dict(counts),
    }
