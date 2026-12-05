"""Reserve ordinary quantities across the selected orders before policy increments."""
from collections import defaultdict
from decimal import Decimal
from daily_policy import dec, carton
from policy_progress import signed, TABLE
from special_plans import exists
from jst_allocation import totals, text
from runtime_support import checkpoint


def prioritize(db, plans, cancel):
    if not exists(db,TABLE):return
    policies=[signed(db,p['head']) for p in plans]
    keys={(p['head']['warehouse'],sku) for p,links in zip(plans,policies)
          for sku,a in links.items() if dec(a['increment'])>0}
    if not keys:return
    groups=defaultdict(list)
    changed=set()
    for index,(plan,links) in enumerate(zip(plans,policies)):
        for r in plan['rows']:
            key=plan['head']['warehouse'],r['sku']
            if key not in keys or r['issue']:continue
            checkpoint(cancel)
            info=links.get(r['sku'])
            total=dec(r['carton_demand'])
            base=total
            if info and dec(info['increment']):
                base=min(total,carton(min(dec(info['daily']),dec(r['demand'])),dec(r['step'])))
            groups[key].append((r,base,total,info))
            changed.add(index)
    for items in groups.values():
        checkpoint(cancel)
        initial=left=dec(items[0][0]['before'])
        ordinary=[]
        for r,base,total,info in items:
            n=min(left,base)
            ordinary.append(n)
            left-=n
        balance=initial
        for (r,base,total,info),n in zip(items,ordinary):
            more=min(left,total-base)
            left-=more
            q=n+more
            missing=max(Decimal(0),dec(r['demand'])-q)
            gain=(min(max(Decimal(0),min(q,dec(r['demand']))-dec(info['daily'])),
                      dec(info['increment'])) if info else Decimal(0))
            reason='日常优先 · 实配 '+text(q)+' · 政策净增 '+text(gain)
            if total>q:reason+=' · 库存不足'
            if dec(r['carton_increment']):reason+=' · 箱规目标 '+text(total)
            r.update(before=text(balance),quantity=text(q),amount=text(q*dec(r['price'])),
                     missing=text(missing),after=text(balance-q),reason=reason,
                     ordinary_reserved=text(n),policy_gain=text(gain))
            balance-=q
        if balance!=left or balance<0:raise ValueError('日常与政策配货余额不一致')
    for index in changed:plans[index]['summary']=totals(plans[index]['rows'])
