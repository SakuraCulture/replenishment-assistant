"""Translate approved changes in supply into one net adjustment to the ordinary row."""
from datetime import date, timedelta
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR

import model
import result_semantics as sem
from runtime_support import checkpoint


def decimal(value):
    return Decimal(str(value))


def history_reference(row, entry, span, covered, duration, rules):
    rates = entry.get('rates') or [None] * 7
    if any(rates[d.weekday()] is None for d, _ in span):
        return None, None, '缺少覆盖期同星期的平日销量'
    gross = sum(decimal(rates[d.weekday()]) * decimal(f) for d, f in span)
    inside = sum(decimal(rates[d.weekday()]) * decimal(f) for d, f in covered)
    rate = float(gross / duration)
    ref = model.calculate({**row, 'H': rate, 'I': rate*7, 'J': rate*30, 'N': 0}, rules)
    share = inside / gross if gross else sum(decimal(f) for _, f in covered) / duration
    return ref.get('AS'), share, '平日参考供货待核'


def percent_change(row, part, base, share, daily):
    pct = decimal(part['pct'])
    target = decimal(base) * (1 + pct/100)
    gap = (target - daily) * share
    gap = max(0, gap) if pct > 0 else min(0, gap)
    part.update(reference=base, share=float(share), full_target=float(target),
                raw_delta=float(gap), prior_used=0)
    if gap > 0 and part['prior']:
        if row['L'] > 0:
            part['reason'] = '原单已在办，与本次在途是否重合待核，暂缓此次追加'
            return Decimal(0)
        credited = min(gap, sum(decimal(p['used']) for p in part['prior']))
        part['prior_used'] = float(credited)
        gap -= credited
    return gap


def project(row, entries, day, rules, exception):
    start = date.fromisoformat(day)
    daily = row.get('_candidate_qty')
    info = dict(ordinary=daily, parts=[], target=daily, delta=0, gain=0, calculation_version=2)
    if not all(sem.numeric(row.get(k)) for k in ('AG', 'AH')):
        return None
    duration = decimal(row['AG']) + decimal(row['AH'])
    if duration <= 0:
        return None
    span = [(start + timedelta(days=i), min(1, duration-i))
            for i in range(int(duration.to_integral_value(rounding=ROUND_CEILING)))]
    reason = sem.exclusion_reason(row) or sem.issue_text(row)
    if (row.get('_business_pool') or {}).get('state') in ('未经营','仅在途'):
        reason=reason or '未经营或仅在途，保留原保障，不追加场景量'
    if not reason and (row.get('_source') != '资料匹配' or
                       not all(sem.numeric(row.get(k)) for k in ('K','L','V','BD','AM','AO','AP','_candidate_qty')) or
                       row['BD'] <= 0 or row['V'] <= 0):
        reason = '销量、库存、价格或箱规待核'
    if not reason and (row.get('BI') != 1 or row.get('_monthly_first_fill') or row.get('AW') != '可计算'):
        reason = '沿用原资格、首铺或恢复规则'
    protected = decimal((row.get('_mandatory_holding') or {}).get('required_quantity', 0))
    change = Decimal(0)
    warehouse = row.get('AU')
    for entry in entries:
        first, last = (date.fromisoformat(entry[k]) for k in ('start','end'))
        covered = [(d,f) for d,f in span if first <= d <= last]
        if not covered:
            continue
        days = sum(f for _,f in covered)
        part = dict(id=entry['id'], version=entry['version'], title=entry['title'], pct=entry['pct'],
                    basis=entry.get('basis','history'), minimum=entry.get('minimum',0), note=entry.get('note',''),
                    days=float(days), duration=float(duration), prior=entry.get('prior',{}).get(warehouse,[]))
        info['parts'].append(part)
        if reason:
            part['reason'] = reason
            continue
        if 'neutral_supply' not in info:
            from one_box_exception import apply_one_box_exception
            neutral = model.calculate(row, rules, neutral_trend=True)
            neutral, _ = apply_one_box_exception(neutral, row['_meta'], enabled=exception)
            base = neutral.get('AS')
            info['neutral_supply'] = max(float(protected), base) if sem.numeric(base) else None
            if info['neutral_supply'] is not None:
                info['trend_supply'] = daily - info['neutral_supply']
        if part['pct']:
            if part['basis'] == 'history':
                base, share, missing = history_reference(row, entry, span, covered, duration, rules)
            else:
                base, share, missing = info['neutral_supply'], days / duration, '去趋势日常建议待核'
            if sem.numeric(base):
                gap = percent_change(row, part, base, share, decimal(daily))
                change += gap
                part['delta'] = float(gap)
            else:
                part['reason'] = missing
        if part['minimum']:
            open_orders = entry.get('holding_prior',{}).get(warehouse,[])
            part['holding_prior'] = open_orders
            committed = sum(decimal(p['quantity']) for p in open_orders if p['quantity'] is not None)
            ambiguous = any(p['quantity'] is None for p in open_orders) or (committed > 0 and row['L'] > 0)
            held = max(0, decimal(row['K'])) + max(0, decimal(row['L']))
            required = max(0, decimal(part['minimum']) - held - committed)
            part.update(stock=row['K'], inbound=row['L'], open_quantity=float(committed), floor_added=0)
            if ambiguous:
                part['floor_reason'] = '原单在办量与本轮库存待核，暂缓最低持有补量'
            else:
                part['required_supply'] = float(required)
                part.setdefault('delta',0)
    if not info['parts']:
        return None
    info.update(trend=row.get('AM'), trend_demand=(row['AP'] - row['AO']
                if all(sem.numeric(row.get(k)) for k in ('AP','AO')) else None))
    if not any('delta' in p for p in info['parts']):
        return info
    step = decimal(row['BD'])
    if row.get('_audit',{}).get('applied') or sem.numeric(row.get('BQ')) and row['BQ'] > 0:
        protected = max(protected, step)
    rounding = ROUND_CEILING if change > 0 else ROUND_FLOOR
    after_pct = max(protected, 0, ((decimal(daily) + change)/step).to_integral_value(rounding=rounding)*step)
    target = after_pct
    with_floor = [p for p in info['parts'] if 'required_supply' in p]
    if with_floor:
        owner = max(with_floor, key=lambda p: p['required_supply'])
        needed = decimal(owner['required_supply'])
        target = max(target, (needed / step).to_integral_value(rounding=ROUND_CEILING)*step)
        owner['floor_added'] = float(target - after_pct)
    info.update(after_pct=float(after_pct), floor_added=float(target-after_pct), target=float(target),
                delta=float(target-decimal(daily)), gain=float(max(0,target-decimal(daily))))
    return info


def apply(result, frozen, cancel=None):
    if not frozen:
        return
    cfg=result['config']
    profiles={key:model.Rules(**{**cfg['parameters'],**p}) for key,p in cfg.get('profile_parameters',{}).items()}
    default=model.Rules(**cfg['parameters'])
    matches=0
    for row in result['rows']:
        entries=frozen['items'].get(row['E'])
        if not entries:
            continue
        checkpoint(cancel)
        name='快销' if row.get('U')=='无分类' else row.get('U')
        info=project(row,entries,frozen['day'],profiles.get(name,default),result['enabled'])
        if info is None:
            continue
        matches+=1
        row['_holiday_scene']=info
        if info['delta']:
            q=info['target']
            money=float(decimal(q)*decimal(row['V']))
            row.update(_candidate_qty=q,_candidate_amount=money,_execution_qty=q,_execution_amount=money)
    if matches:
        result['holiday_scene']={'day':frozen['day'],'matched':matches}
