"""Stock-target bounds. Quantities in stock units, never binary float rounding."""
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR

STRICT = '严格上限'
FLEX = '箱规兼容'
VERSION = 2
ZERO = Decimal(0)


def mode(value):
    if value in (None, '', STRICT):
        return STRICT
    if value == FLEX:
        return FLEX
    raise ValueError('上限执行方式待核，请选择严格上限或箱规兼容')


def source(entries):
    rules = [r for r in entries if r.get('maximum') is not None]
    if not rules:
        return STRICT, False
    high = min(r['maximum'] for r in rules)
    modes = {mode(r.get('upper_mode')) for r in rules if r['maximum']==high}
    return (STRICT if STRICT in modes else FLEX), len(modes)>1


def number(v):
    try:n = Decimal(str(v))
    except ArithmeticError as exc:raise ValueError('数量待核') from exc
    if not n.is_finite():
        raise ValueError('数量待核')
    return n


def bounds(low, high, position, step, execution=STRICT, used=0, *, current=True):
    """used is the ordered prefix for this SKU. Never restart an allowance at a later warehouse."""
    i, p, t = map(number, (position, step, used))
    l = number(low) if low is not None else ZERO
    u = number(high) if high is not None else None
    if p <= 0 or t < 0 or l < 0 or (u is not None and l > u):
        raise ValueError('请核对出库量和上下限')
    h = max(ZERO, i) if current else i
    gap = max(ZERO, l-h-t) if l else ZERO
    b = (gap/p).to_integral_value(rounding=ROUND_CEILING)*p
    room = None if u is None else max(ZERO, u-i-t) if u else ZERO
    full = None if room is None else (room/p).to_integral_value(rounding=ROUND_FLOOR)*p
    normal = legal = full
    if mode(execution)==FLEX and room:
        normal = max(p, full) if not t else full
        legal = max(normal, b)
    return dict(holding_base=h, floor_gap=gap, guarantee=b, remaining=room,
                full=full, ordinary=normal, legal=legal, used=t)


def attribution(target, fact, position, over):
    # Only an independently reconciled, complete movement chain may accompany a
    # stock observation. Aggregate stock and proposed orders cannot establish it.
    chain=fact.get('_reconciled_pack_movements')
    if not chain or target.get('upper_mode')!=FLEX or target.get('mode_conflict'):
        return ZERO
    try:
        if not chain['complete'] or not chain['merchant'] or chain['merchant']!=target['merchant']:
            return ZERO
        if any(not target[k] or chain[k]!=target[k] for k in ('store','sku','unit','rules')):
            return ZERO
        if chain['snapshot']!=fact['observation_id'] or not chain['snapshot']:return ZERO
        balance=number(chain['opening'])
        high=number(target['high'])
        seen=set()
        credit={}
        for index,event in enumerate(chain['events'],1):
            if event['sequence']!=index or not event['event'] or event['event'] in seen:return ZERO
            seen.add(event['event'])
            line=event['line']
            q=number(event['delta'])
            if event['kind']=='执行':
                if (not line or line in credit or not event['po'] or q<=0 or
                        event['stage'] not in ('在途','实收') or not event['verified']):return ZERO
                credit[line]=ZERO
                if (not event['override'] and event['rules']==target['rules'] and
                        event['mode']==FLEX and event['version']==VERSION and
                        number(event['high'])==high and number(event['low'] or 0)==number(target['low'] or 0)
                        and number(event['before'])==balance and number(event['signed'])==q):
                    step=number(event['step'])
                    cap=bounds(target['low'],high,balance,step,FLEX)
                    if q<=cap['legal'] and not q%step:
                        credit[line]=excess(balance,high,q)
            elif event['kind']=='在途转实收':
                if q or line not in credit:return ZERO
            elif event['kind'] in ('取消','退回','动销','调减'):
                if q>=0:return ZERO
                left=-q
                if event['kind']!='动销' and line not in credit:return ZERO
                for key in (list(credit) if event['kind']=='动销' else [line]):
                    amount=min(left,credit[key])
                    credit[key]-=amount
                    left-=amount
            elif event['kind']!='其他入库' or q<=0:return ZERO
            balance+=q
            if balance<=high:credit=dict.fromkeys(credit,ZERO)
        if balance==position:return min(over,sum(credit.values(),ZERO))
    except (ArithmeticError,KeyError,TypeError,ValueError):
        pass
    return ZERO


def excess(i, u, q):
    if u is None:
        return ZERO
    raw = number(i)-number(u)
    return max(ZERO, raw+number(q))-max(ZERO, raw)
