"""Policy applied after the normal store budget. No I/O or external actions."""
from collections import defaultdict
from decimal import Decimal, ROUND_CEILING
import copy

import result_semantics as sem
from runtime_support import checkpoint

SHEET = '政策单'
FIELDS = ('_candidate_qty','_candidate_amount','_allocated_qty','_allocated_amount',
          '_allocated_amount_exact','_budget_gap','_budget_reason','_execution_qty','_execution_amount')


def dec(x):
    return Decimal(str(x))


def carton(q, step):
    return (q/step).to_integral_value(rounding=ROUND_CEILING)*step


def contribution(d, quantity=None):
    info = d.get('_daily_policy')
    if not info or not info.get('leader'):
        return Decimal(0)
    q = sem.order_quantity(d) if quantity is None else quantity
    return max(Decimal(0), min(dec(q), dec(info['applied']), dec(info['goal']))-dec(info['daily']))


def _qty_text(value):
    # Keep the precision of the saved quantity, including fractional SKUs.
    text = format(dec(value), 'f')
    return text.rstrip('0').rstrip('.') if '.' in text else text


def note(d, *, quantity_label=None):
    info = d.get('_daily_policy')
    if not info:
        return ''
    extra = contribution(d)
    q = dec(sem.order_quantity(d))
    primary = '政策主导' if extra else '日常覆盖政策' if q>=dec(info['goal']) else '日常主导'
    labels={'increment':'新增数量','holding':'持有下限','extra':'额外新增'}
    policies=[]
    for a in info['targets']:
        text=a['title']+('（主因）' if extra and a['plan']==info['leader'] else '')
        label=labels.get(a.get('kind'))
        if label and a.get('chosen') is not None:
            text+=' · '+label+' '+_qty_text(a['chosen'])+str(d.get('G') or '')
        if a.get('policy_reason'):
            text+=' · '+a['policy_reason']
        if a.get('version_reason') and a['version_reason']!=a.get('policy_reason'):
            text+=' · 发布或修订依据 '+a['version_reason']
        policies.append(text)
    names='；'.join(policies)
    daily, goal = dec(info['daily']), dec(info['goal'])
    parts = [primary, '日常基准 '+_qty_text(daily), '政策净增 '+_qty_text(extra)]
    if quantity_label:
        quantity = f"{quantity_label} {_qty_text(q)} {d.get('G') or ''}".rstrip()
        parts.insert(0, quantity)
    if info.get('leader'):
        rounding = min(q, dec(info['applied'])) - max(goal, daily)
        if rounding > 0:
            parts.append('箱规补齐 '+_qty_text(rounding))
    if q < goal:
        parts.append('距政策目标尚差 '+_qty_text(goal-q))
    return ' · '.join([*parts, names])


def restore(result):
    """Remove just the overlay on an owned copy before changing first-fill."""
    state = result.pop('daily_policy', None)
    if not state:
        return
    for d in result['rows']:
        link = d.pop('_daily_policy',None)
        if link and 'before' in link:
            for k in FIELDS:d.pop(k,None)
            d.update(link['before'])
        if link and 'stock_limit_before' in link:
            d['_product_limit'] = link['stock_limit_before']
    result['budget']=state['original_budget']
    result['summary']=sem.summarize(result['rows'])


def _target(line, d):
    if line.get('hold'):
        raise ValueError(line['hold'])
    if d and line.get('auto_warehouse'):
        line={**line,'warehouse':d['AU']}
    if not d or d.get('AU')!=line['warehouse']:
        raise ValueError('日常资料缺少商品或实际供货仓不符')
    if d.get('_source')!='资料匹配' or sem.exclusion_reason(d) or sem.issue_text(d):
        raise ValueError(sem.exclusion_reason(d) or sem.issue_text(d) or '商品准入待核')
    # Frozen older policies still use their original contract until explicitly revised.
    if line.get('quantity_basis')!='sku_min' and line.get('unit') and d.get('G')!=line['unit']:
        raise ValueError('旧版政策规格与日常资料不符，请核对后修订政策')
    if not all(sem.numeric(d.get(k)) and d[k]>0 for k in ('BD','V')):
        raise ValueError('价格或出库箱规待核')
    if not all(sem.numeric(x) and x>=0 for x in (d.get('_candidate_qty'),sem.order_quantity(d))):
        raise ValueError('日常基准待核')
    target,used=dec(line['chosen']),dec(line['used'])
    daily=dec(d['_candidate_qty'])
    remaining=max(Decimal(0),target-used)
    observed=None
    if line['kind']=='holding':
        if not all(sem.numeric(d.get(k)) for k in ('K','L')):
            raise ValueError('可用或在途待核')
        observed=dec(d['K'])+dec(d['L'])
        remaining=max(Decimal(0),target-observed)
        if not line['maintain'] and line['reached']:
            remaining=Decimal(0)
        if remaining and line['pending']:
            raise ValueError('已有本款在办量，与现货或在途是否重合待核')
    goal = daily+remaining if line['kind']=='extra' and remaining else remaining
    return {**line, 'observed':float(observed) if observed is not None else None,
            'goal':float(goal),'remaining':float(remaining)}


def apply(result, cancel=None, *, _trial_rows_only=False):
    lines=result.get('effective_settings',{}).get('daily_policies')
    if not lines:return result
    if 'daily_policy' in result:raise ValueError('请从日常原始结果重新计算政策')
    budget=result['budget']
    state=result['daily_policy']={'original_budget':copy.deepcopy(budget),'issues':[]}
    by_sku={d['E']:d for d in result['rows']}
    if len(by_sku)!=len(result['rows']):raise ValueError('门店存在重复商品，请先核对供货仓')
    proposals=defaultdict(list)
    def issue(line,msg):
        wh=by_sku.get(line['sku'],{}).get('AU') if line.get('auto_warehouse') else line['warehouse']
        state['issues'].append(dict(sku=line['sku'],warehouse=wh or line['warehouse'],title=line['title'],
                                    plan=line['plan'],reason=msg))
    for line in lines:
        checkpoint(cancel)
        try:
            if line.get('kit'):raise ValueError('齐套要求需人工核对，暂不追加')
            a=_target(line,by_sku.get(line['sku']))
            proposals[a['plan']].append(a)
        except ValueError as exc:issue(line,str(exc))
    goals=defaultdict(list)
    for items in proposals.values():
        if items[0]['mode']=='任选款':
            items.sort(key=lambda x:(x['goal']>0,x['goal']>sem.order_quantity(by_sku[x['sku']]),x['source_row']))
            for x in items[items[0]['k']:]:issue(x,'本轮未选此款')
            items=items[:items[0]['k']]
        for item in items:goals[item['sku']].append(item)
    limits=budget.get('enabled')
    spent=dec(budget['spent_exact']) if limits else Decimal(0)
    added=must=Decimal(0)
    for sku,targets in goals.items():
        checkpoint(cancel)
        d=by_sku[sku]
        if (len({tuple(x['binding']) for x in targets})>1 or
                sum(x['kind']=='extra' and x['remaining']>0 for x in targets)>1):
            for x in targets:issue(x,'同款结算归属冲突或多条额外量需分别核定')
            continue
        targets.sort(key=lambda x:(-x['goal'],x['plan'],x['id']))
        top=targets[0]
        daily,base,goal=dec(d['_candidate_qty']),dec(sem.order_quantity(d)),dec(top['goal'])
        info=d['_daily_policy']=dict(daily=float(daily),base=float(base),goal=float(goal),
                                     leader=None,targets=targets,applied=float(base))
        if goal<=daily or d.get('_preissue'):continue
        step,price=dec(d['BD']),dec(d['V'])
        wanted=carton(goal,step)
        if top.get('strict') and not top.get('round_up') and wanted>goal:
            issue(top,'整箱超过批准量，暂不追加')
            continue
        cap=d.get('_product_limit')
        if cap and wanted>dec(cap.get('ordinary',cap['legal'])):
            from product_stock_limits import update_theory
            wanted_before=wanted
            wanted=dec(cap.get('ordinary',cap['legal']))
            info['stock_limit_before']=cap
            d['_product_limit']=cap={**cap,'later_cut':float(wanted_before-wanted)}
            update_theory(d,top['goal'])
            issue(top,cap['reason'])
            if wanted<=daily:
                continue
        extra=wanted-base
        if limits:
            room=max(Decimal(0),dec(budget['limit'])-spent-added)
            extra=min(extra,(room//(step*price))*step)
        if extra<=0 or base+extra<=daily:
            issue(top,'剩余门店预算不足，保留原日常量')
            continue
        info.update(leader=top['plan'],applied=float(base+extra),
                    before={k:d[k] for k in FIELDS if k in d})
        amount=(base+extra)*price
        if wanted>base+extra:issue(top,'剩余预算仅能满足部分政策量')
        d.update(_candidate_qty=float(wanted),_candidate_amount=float(wanted*price),
                 _execution_qty=float(base+extra),_execution_amount=float(amount))
        if limits:
            d.update(_allocated_qty=float(base+extra),_allocated_amount=float(amount),
                     _allocated_amount_exact=str(amount),_budget_gap=float(wanted-base-extra),
                     _budget_reason='日常优先，政策仅用剩余预算')
            added+=extra*price
            if d.get('_must_sell'):must+=extra*price
    if limits and added:
        actual=sum((dec(d.get('_allocated_amount_exact','0')) for d in result['rows']),Decimal(0))
        if actual!=spent+added or actual>dec(budget['limit']):raise ValueError('合单金额与预算不一致')
        budget.update(spent=float(spent+added),spent_exact=str(spent+added),
                      remaining=float(dec(budget['limit'])-spent-added),
                      must_spent=float(dec(budget['must_spent'])+must),
                      other_spent=float(spent+added-dec(budget['must_spent'])-must),
                      deferred=sum(d.get('_budget_gap',0)>0 for d in result['rows']))
    if not _trial_rows_only:
        result['summary']=sem.summarize(result['rows'])
    return result
