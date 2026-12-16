"""Read-only store/SKU projections of frozen execution rows. No rule writes."""
from decimal import Decimal, InvalidOperation


def number(value):
    if value is None or value=='':return None
    try:
        n=Decimal(str(value))
        return n if n.is_finite() and n>=0 else None
    except (InvalidOperation,ValueError):return None


def verified_quantity(row):
    # An allocation issue uses a non-executable zero in the stored plan.
    # It supplies no evidence that an item is out of stock.
    return None if row.get('issue') else number(row.get('quantity'))


def quantities(entries):
    totals = dict.fromkeys(('demand', 'quantity', 'missing'), Decimal(0))
    stock, reasons = {}, {}
    pending = known = 0
    unresolved = Decimal(0)
    for head, row in entries:
        demand = number(row.get('demand'))
        actual = verified_quantity(row)
        if demand is not None:
            totals['demand'] += demand
        if demand is None or actual is None:
            pending += 1
            unresolved += demand or Decimal(0)
        else:
            known += 1
            totals['quantity'] += actual
            totals['missing'] += max(demand-actual, Decimal(0))
        key = head['warehouse'], row['sku']
        before = number(row.get('before'))
        if before is not None:
            stock.setdefault(key, before)
        if row.get('issue') or (number(row.get('missing')) or 0) > 0:
            reason = (row.get('reason') or '待核').split('；', 1)[0]
            reasons[reason] = reasons.get(reason, 0) + 1
    if pending and not known:
        totals['quantity'] = totals['missing'] = None
    totals.update(pending=pending, pending_demand=unresolved)
    totals['available'] = sum(stock.values(), Decimal(0)) if stock else None
    totals['stock_partial'] = len(stock) < len({(h['warehouse'], r['sku']) for h, r in entries})
    totals['reasons'] = sorted(reasons.items(), key=lambda item: -item[1])
    return totals


def qty_text(value):
    if value is None:
        return '待核'
    return f'{value:,.0f}' if value == value.to_integral_value() else f'{value.normalize():,f}'


def metrics(entries):
    demand=Decimal(0);allocated=Decimal(0);reduced=Decimal(0);increased=Decimal(0);skus={};unknown=set();priced=0
    for head,row in entries:
        sku=(head['store'],row['sku']);q=verified_quantity(row);want=number(row.get('demand'));price=number(row.get('price'));amount=number(row.get('amount'))
        counts=skus.setdefault(sku,{'arranged':False,'reduced':False,'pending':False})
        counts['pending'] |= want is None or q is None
        counts['arranged'] |= q is not None and q>0
        counts['reduced'] |= want is not None and q is not None and q<want
        if want is None or q is None or price is None or amount is None:
            unknown.add(sku);continue
        delta=want*price-amount
        priced+=1;demand+=want*price;allocated+=amount;reduced+=max(delta,Decimal(0));increased+=max(-delta,Decimal(0))
    return {'demand':demand,'allocated':allocated,'reduced':reduced,'increased':increased,'rate':allocated/demand if demand else None,
            'sku':len(skus),'arranged':sum(r['arranged'] for r in skus.values()),'reduced_sku':sum(r['reduced'] for r in skus.values()),
            'unallocated':sum(not r['arranged'] and not r['pending'] for r in skus.values()),'unknown':len(unknown),'priced_rows':priced}


def stores(plans):
    grouped={}
    for p in plans:
        h=p['head'];g=grouped.setdefault(h['store'],{'store':h['store'],'name':h.get('name') or h['store'],'plans':[],'entries':[]})
        g['plans'].append(p);g['entries'].extend((h,r) for r in p['rows'])
    for g in grouped.values():g['metrics']=metrics(g['entries'])
    return list(grouped.values())


def money(value):return f'{value:,.2f}'


def amount_text(m,key):
    return '待核' if m['sku'] and not m['priced_rows'] else money(m[key])+('（部分）' if m['unknown'] else '')


def caption(m):
    rate=f"{m['rate']:.1%}" if m['rate'] is not None else '—'
    extra=f"  ·  箱规增配 {amount_text(m,'increased')} 元" if m.get('increased',0) else ''
    return (f"分配依据金额 {amount_text(m,'demand')} 元  →  已分配 {amount_text(m,'allocated')} 元  ·  减少 {amount_text(m,'reduced')} 元{extra}  ·  金额满足率 {rate}\n"
            f"涉及 {m['sku']} 款次；已安排 {m['arranged']}，有减量 {m['reduced_sku']}，完全未安排 {m['unallocated']}；金额待核 {m['unknown']}。")
