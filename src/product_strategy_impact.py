"""Read-only impact estimates from a matching, already retained calculation."""
from decimal import Decimal

from product_holding import evaluate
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
    if not related or len({p['unit'] for p in related}) != 1:
        return None
    source = row.get('_product_holding') or {}
    before, after = pair['before'], pair['after']
    if any(v is not None and not numeric(v) for v in (before,after)):
        return None
    reference = related[0]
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
        if pair['before'] != pair['after']:
            wanted.setdefault(pair['store'], {})[pair['sku']] = pair
    if not wanted:
        return [('—','—','—','—','—','—','—','当前业务日的有效下限无变化。')]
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
            estimate = impact_row(row, related.get((store,sku)), pair, day,
                                  result.get('product_holding_identity',{}).get(sku)) if row and revision else None
            rows.append((store,sku,date or '—',revision or '—',*(estimate or (
                '—','—','—','暂不可计算 · 缺少可核对的库存、在途、价格或模型依据'))))
    return rows
