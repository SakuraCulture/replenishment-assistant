"""A read-only view of the operating target. Never allocates stock or writes into a calculation."""
from collections import defaultdict
from decimal import Decimal, ROUND_HALF_UP
from hashlib import sha256
import pickle

from product_holding import exact_pack
from product_stock_limits import stock_position, packed_limit
from product_strategy_batch import warehouse_evidence
from product_strategy_identity import row_units, unit_names
from product_strategy_impact import source_day
from result_semantics import numeric, exclusion_reason
from runtime_support import checkpoint
from scheduled_snapshots import identity_for

ZERO = Decimal(0)
CENT = Decimal('0.01')


def fixed(value):
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    return Decimal(str(value)) if numeric(value) else None


def money(q, p):
    if p is None or q is None:
        return None
    return (q * p).quantize(CENT, rounding=ROUND_HALF_UP)


def take(results, keys):
    """Private, single-reader lazy maps. A scheduled Results has a mutable one-store cursor."""
    from final_list_preparation import captured_results
    available=set(results)
    return captured_results(results,tuple(s for s in keys if s in available))


def live_key(results, store):
    # Only an inexpensive UI publication guard. Reuse requires a content check.
    obj = identity_for(results, store)
    if isinstance(obj, dict):
        return id(obj), id(obj.get('rows')), (obj.get('task') or {}).get('finished')
    return obj


def digest(value):
    # Fingerprint only, never deserialize external pickles.
    return sha256(pickle.dumps(value, protocol=5)).hexdigest()


def group_rows(rows, store, skus, cancel):
    groups = defaultdict(list)
    for n, row in enumerate(rows):
        if n % 1024 == 0:
            checkpoint(cancel)
        if row.get('B') == store and row.get('E') in skus:
            groups[row['E']].append(row)
    return groups


def facts_for(groups, identities, store, catalog, day, cancel, *, valid=None):
    if not groups:
        return {}
    from strategy_valuation import valuation_rows
    slim = {'rows':valuation_rows(groups,valid or {},catalog)}
    routes = warehouse_evidence(store, slim, groups, catalog, cancel) if catalog else {}
    facts = {}
    for n, (sku, rows) in enumerate(groups.items()):
        if n % 256 == 0:
            checkpoint(cancel)
        item = catalog.products.get(sku) if catalog else None
        reason = identities.get(sku)
        if not item or item.identity_issue:
            reason = reason or '商品身份待核'
        elif any(r.get('_source') != '资料匹配' or len(row_units(r) | unit_names([item.unit])) > 1 for r in rows):
            reason = reason or '来源或商品单位待核'
        if reason:
            facts[sku] = dict(stock_issue=str(reason), date=day)
            continue
        row = rows[0]
        a, t, month, step = (fixed(row.get(k)) for k in ('K','L','J','BD'))
        if len(rows) > 1:
            # Duplicate source lines or multiple routes are never added or overwritten.
            if any((fixed(r.get('K')), fixed(r.get('L'))) != (a, t) for r in rows[1:]):
                facts[sku] = dict(stock_issue='多条来源库存或在途冲突', date=day)
                continue
            if any(fixed(r.get('J')) != month for r in rows[1:]):
                month = None
            if any(fixed(r.get('BD')) != step for r in rows[1:]):
                step = None
        f = dict(available=a, transit=t, month=month, date=day, unit=item.unit,
                 position=stock_position(row) if a is not None and t is not None else None)
        excluded = [exclusion_reason(r) for r in rows]
        if all(excluded):
            f['denied'] = '、'.join(dict.fromkeys(excluded))
        if len(rows) > 1:
            f['stock_issue'] = '多条来源需核对，库存只取相同值一次'
        wh = routes.get(sku)
        if wh and wh not in getattr(catalog, 'errors', {}):
            site = item.sites[wh]
            f.update(wh=wh, price=fixed(site.purchase.amount), why_price=site.purchase.source,
                     sale=fixed(site.sale_price.amount), step=step, box=site.box,
                     step_basis='日常有效出库步长 BD' if step and step > 0 else '出库步长待核',
                     revision=catalog.meta[wh].get('revision',''))
        facts[sku] = f
    return facts


def evidence(result, store, skus, catalog, day, cancel, *, valid=None):
    if not result or source_day(result, store) != day:
        return {}
    groups = group_rows(result.get('rows', ()), store, skus, cancel)
    return facts_for(groups, result.get('product_holding_identity', {}), store, catalog, day, cancel, valid=valid)


def coverage(bounds, fact, mode=None):
    """Mathematical gap, whole steps required, room, feasible floor, unmet target, reason."""
    low, high = map(fixed, bounds)
    p = fact.get('position')
    step = fact.get('step')
    gap = None if low is None or p is None else max(ZERO, low - max(ZERO,p))
    cap = ZERO if high == 0 else None
    if low is not None and high is not None and low > high:
        return gap, None, None, None, None, '上下限冲突'
    if p is not None and high is not None and high > 0:
        room = max(ZERO, high - p)
        if not room:
            cap = ZERO
        elif step and step > 0:
            from pack_limits import bounds as calculate
            cap = calculate(low,high,p,step,mode)['legal']
    if low is None or low == 0:
        return gap, ZERO, cap, ZERO, ZERO, '未设下限' if low is None else '零下限不追加'
    if p is None:
        return None, None, cap, None, None, '库存或有效在途待核'
    if not gap:
        return gap, ZERO, cap, ZERO, ZERO, '已满足'
    need = exact_pack(gap, step) if step and step > 0 else None
    if fact.get('denied'):
        return gap, need, cap, ZERO, gap, '准入排除 · ' + fact['denied']
    if not fact.get('wh') or fact.get('stock_issue'):
        return gap, need, cap, None, None, fact.get('stock_issue') or '实际供货仓待核'
    if need is None or (high is not None and cap is None):
        return gap, need, cap, None, None, '有效出库步长待核'
    qty = min(need, cap) if cap is not None else need
    missed = max(ZERO, gap - qty)
    return gap, need, cap, qty, missed, '上限与出库步长限制' if missed else '按步长保障'


def inbound_text(after, f):
    gap = f['gap']
    if gap is None:
        f['inbound'] = '未设下限' if after[0] is None else '待核'
    elif f.get('available') is not None:
        raw = max(ZERO, fixed(after[0]) - f['available'])
        f['inbound'] = ('可用已满足' if not raw and not gap else '在途覆盖' if not gap else
                        '在途部分抵扣' if raw > gap else '仍有缺口')


def estimate(before, after, f):
    a, b = coverage(before, f, f.get('old_mode')), coverage(after, f, f.get('upper_mode'))
    f.update(old_gap=a[0], old_required=a[1], old_capacity=a[2], old_cover=a[3],
             gap=b[0], required=b[1], capacity=b[2], cover=b[3], missed=b[4], risk=b[5])
    sale = f.get('sale')
    if a[3] is not None and b[3] is not None and f.get('position') is not None:
        delta = b[3] - a[3]
        f.update(cover_delta=delta, cover_before=money(a[3],sale), cover_after=money(b[3],sale),
                 cover_value=money(delta,sale), cover_add=money(max(delta,ZERO),sale),
                 cover_cut=money(max(-delta,ZERO),sale))
    if f.get('position') is not None and b[3] is not None:
        f['projected'] = f['position'] + b[3]
    inbound_text(after, f)
    f['pack_risk'] = bool(b[4] and b[4] > 0)
    if f.get('position') is None and after[0] and after[1] is not None:
        f['risk'] = '缺库存，暂无法判断步长限制'
    if f.get('position') is not None and sale is None:
        f['sale_issue'] = '基本售价待核'
    return f
