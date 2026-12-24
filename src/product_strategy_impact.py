"""Read-only impact estimates from a matching, already retained calculation."""
from decimal import Decimal

from product_holding import evaluate
from product_stock_limits import facts, packed_limit
from product_strategy_identity import unit_names
from result_semantics import numeric
from runtime_support import checkpoint


def source_day(result, store):
    days = set()
    for report in result.get('import_audit', {}).get('files', ()):
        proof = (report.get('verified_stores') or {}).get(store) or {}
        days.update(proof.get('days', ()))
    return next(iter(days)) if len(days) == 1 else None


def impact_row(row, related, pair, day, identity):
    if not all(numeric(row.get(key)) for key in ('K','L','AQ','BD','V')) or row['V'] <= 0 or row['BD'] <= 0:
        return None
    units = unit_names(p.get('unit') for p in related)
    if not related or len(units) > 1:
        return None
    source = row.get('_product_holding') or {}
    before, after = pair['before'], pair['after']
    if any(v is not None and not numeric(v) for v in (before,after)):
        return None
    reference = {**related[0], 'unit': next(iter(units), '')}
    model_row = dict(row)
    if 'candidate_before' in source:
        model_row['_candidate_qty'] = source['candidate_before']
    if not numeric(model_row.get('_candidate_qty')):
        return None
    estimates = [evaluate(model_row,[{**reference,'minimum':floor if floor is not None else 0}],day,identity)[0]
                 for floor in (before,after)]
    old,new = estimates
    required = ('floor_gap','extra_theory','extra_value')
    if any(not all(numeric(v.get(key)) for key in required) for v in estimates):
        return None
    extra = Decimal(str(new['extra_theory']))-Decimal(str(old['extra_theory']))
    cost = Decimal(str(new['extra_value']))-Decimal(str(old['extra_value']))
    limit = new.get('reason') or ('可能受整箱步长影响' if new.get('rounded_extra') else '按现有模型口径估算')
    return new['floor_gap'], str(extra), f'{cost:,.2f}', limit


def upper_impact(row, related, pair, identity):
    upper = pair.get('upper_after')
    if upper is None:
        return ('—','—','—','—','—','有效上限未设置')
    effective = [{**entry, 'minimum':pair['after'], 'maximum':upper} for entry in related]
    basis = facts((row,), effective, identity or '')
    if reason := basis['problem']:
        return ('—','—','—','—','—',reason)
    position = Decimal(str(basis['position']))
    excess = max(Decimal(0),position-Decimal(str(upper)))
    from product_stock_limits import step_limit
    details,box_reason=step_limit(dict(basis,upper_mode=pair.get('upper_mode',basis['upper_mode'])),row)
    legal=details.get('legal')
    price = row.get('V')
    value = f'{excess*Decimal(str(price)):,.2f}' if numeric(price) and price>0 else '—'
    return (basis['position'],str(excess),basis['room'],legal,value,box_reason or '按库存位置估算')


def preview(proposal, job_day, results, progress, cancel):
    pairs = proposal['pairs']
    day = proposal['day']
    related = {}
    for change in proposal['changes']:
        p = change['values']
        related.setdefault((p['store'],p['sku']), []).append(p)
    rows = []
    wanted = {}
    for pair in pairs:
        if pair['before'] != pair['after'] or pair['upper_before'] != pair['upper_after']:
            wanted.setdefault(pair['store'], {})[pair['sku']] = pair
    if not wanted:
        return [('—',)*13+('当前业务日的有效库存区间无变化。',)]
    progress('复用当前留存作业的库存、有效在途及计算依据')
    for store, products in wanted.items():
        checkpoint(cancel)
        result = results.get(store) if job_day == day else None
        date = source_day(result,store) if result else None
        saved = {}
        if date:
            for i, row in enumerate(result['rows']):
                if i % 256 == 0:
                    checkpoint(cancel)
                if row['E'] in products:
                    saved[row['E']] = row
        for sku,pair in products.items():
            row = saved.get(sku)
            revision = (row or {}).get('_meta',{}).get('product_revision')
            source = related[store,sku]
            identity = result.get('product_holding_identity',{}).get(sku) if result else None
            has_floor = pair['before'] is not None or pair['after'] is not None
            floor = impact_row(row,source,pair,day,identity) if row and revision and has_floor else None
            upper = upper_impact(row,source,pair,identity) if row and revision else None
            rows.append((store,sku,date or '—',revision or '—',
                         *(floor or ('—','—','—','缺少保障估算依据' if has_floor else '')),
                         *(upper or ('—','—','—','—','—','暂不可计算 · 缺少可核对的库存或在途依据'))))
    return rows
