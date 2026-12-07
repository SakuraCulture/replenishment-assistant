"""Translate approved changes in supply into one net adjustment to the ordinary row."""
from datetime import date, timedelta
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR

import model
import result_semantics as sem
from runtime_support import checkpoint


def decimal(value):
    return Decimal(str(value))


def project(row, entries, day, rules, exception):
    start = date.fromisoformat(day)
    daily = row.get('_candidate_qty')
    info = dict(ordinary=daily,parts=[],target=daily,delta=0,gain=0)
    for entry in entries:
        first = date.fromisoformat(entry['start'])
        last = date.fromisoformat(entry['end'])
        duration = sum(row[k] for k in ('AG','AH')) if all(sem.numeric(row.get(k)) for k in ('AG','AH')) else 0
        if duration <= 0:
            info['reason'] = '备货和到货天数待核'
            continue
        # Fractional last day carries the corresponding fraction of its demand.
        span = [(start+timedelta(days=i),min(1,duration-i)) for i in range(int(decimal(duration).to_integral_value(rounding=ROUND_CEILING)))]
        covered = [(d,f) for d,f in span if first <= d <= last]
        if not covered:
            continue
        part = dict(id=entry['id'],version=entry['version'],title=entry['title'],pct=entry['pct'],
                    days=sum(f for _,f in covered),prior=entry.get('prior',{}).get(row.get('AU'),[]))
        info['parts'].append(part)
        reason = sem.exclusion_reason(row) or sem.issue_text(row)
        if reason or row.get('_source')!='资料匹配' or not all(sem.numeric(row.get(k)) for k in ('K','L','V','BD','AM','AO','AP','_candidate_qty')) or row['BD']<=0 or row['V']<=0:
            part['reason']=reason or '销量、库存、价格或箱规待核'
            continue
        if row.get('BI')!=1 or row.get('_monthly_first_fill') or row.get('AW')!='可计算':
            part['reason']='沿用原资格、首铺或恢复规则'
            continue
        rates=entry['rates']
        if any(rates[d.weekday()] is None for d,_ in span):
            part['reason']='缺少覆盖期同星期的平日销量'
            continue
        gross=sum(decimal(rates[d.weekday()])*decimal(f) for d,f in span)
        covered_gross=sum(decimal(rates[d.weekday()])*decimal(f) for d,f in covered)
        rate=float(gross/decimal(duration))
        ref=model.calculate({**row,'H':rate,'I':rate*7,'J':rate*30,'N':0},rules)
        base=ref.get('AS')
        if not sem.numeric(base):
            part['reason']='平日参考供货待核'
            continue
        weight=covered_gross/gross if gross else decimal(part['days'])/decimal(duration)
        pct=decimal(entry['pct'])
        gap=(decimal(base)*(1+pct/100)-decimal(daily))*weight
        gap=max(0,gap) if pct>0 else min(0,gap)
        part.update(reference=base,share=float(weight),full_target=float(decimal(base)*(1+pct/100)),
                    prior_used=0,raw_delta=float(gap))
        if gap>0 and part['prior']:
            if row['L']>0:
                part['reason']='原单已在办，与本次在途是否重合待核，暂缓此次追加'
                gap=0
            else:
                credited=min(gap,sum(decimal(p['used']) for p in part['prior']))
                part['prior_used']=float(credited)
                gap-=credited
        part['delta']=float(gap)
    if not info['parts']:
        return None
    info.update(trend=row.get('AM'),trend_demand=(row['AP']-row['AO'] if all(sem.numeric(row.get(k)) for k in ('AP','AO')) else None))
    if not sem.numeric(daily) or not any('delta' in p for p in info['parts']):
        return info
    # Replay only the trend switch, with the same live stocks, thresholds, floors and pack size.
    from one_box_exception import apply_one_box_exception
    neutral=model.calculate(row,rules,neutral_trend=True)
    neutral,_=apply_one_box_exception(neutral,row['_meta'],enabled=exception)
    if sem.numeric(neutral.get('AS')):
        floor=(row.get('_mandatory_holding') or {}).get('required_quantity',0)
        info['neutral_supply']=max(floor,neutral['AS'])
        info['trend_supply']=daily-info['neutral_supply']
    step=decimal(row['BD'])
    gap=sum(decimal(p.get('delta',0)) for p in info['parts'])
    target=decimal(daily)+gap
    floor=decimal((row.get('_mandatory_holding') or {}).get('required_quantity',0))
    if row.get('_audit',{}).get('applied') or sem.numeric(row.get('BQ')) and row['BQ']>0:
        floor=max(floor,step)
    rounding=ROUND_CEILING if gap>0 else ROUND_FLOOR
    q=max(floor,0,(target/step).to_integral_value(rounding=rounding)*step)
    info.update(target=float(q),delta=float(q-decimal(daily)),gain=float(max(0,q-decimal(daily))))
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
