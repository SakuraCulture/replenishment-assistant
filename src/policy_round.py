"""Read-only policy-day projection shared by the target list and execution history."""
import policy_progress as pp
from daily_policy import dec
from policy_purchase import DONE, REVIEW
from runtime_support import checkpoint

FIELDS=(('store_name','门店名称'),('name','商品名称'),('goal_type','目标类型'),
        ('target','目标量'),('need','本轮需覆盖'),('credit','已覆盖'),('gap','还差多少'),
        ('status','最新阶段'),('round_state','本轮分配'),('warehouse','供货仓'),
        ('po','翱象采购单号'),('platform','平台状态'),('quantity','阶段数量'),
        ('observed','可用＋在途'),('daily','日常基准'),('signed','签发量'),('gain','政策净增'),
        ('cause','归因'),('store','门店编码'),('sku','商品编码'),('number','补货单号'),
        ('day','业务日'),('version','政策版本'),('reason','说明'))


def qty(v):
    if v is None:return '待核'
    s=format(dec(v),'f')
    return s.rstrip('0').rstrip('.') if '.' in s else s


def project(h,sku,a,stage,q,credit,info):
    need=dec(a['remaining'])
    gain=min(max(0,dec(q)-dec(info['daily'])),dec(info['increment'])) if q is not None else None
    main=info['leader']==a['plan']
    return dict(store_name=a.get('store_name') or h['store'],name=a.get('name') or sku,
                store=h['store'],sku=sku,id=a['id'],day=h['day'],version='V'+str(a['version']),
                number=h['number'],warehouse=h['warehouse'],goal_type=a.get('goal_type',a['mode']),
                target=qty(a['chosen']),need=qty(need),credit=qty(credit),
                gap=qty(max(0,need-credit) if credit is not None else None),
                status='已关联 PO' if stage==DONE else stage,
                round_state=h['policy_state'] if credit is not None or h.get('policy_issue') else REVIEW,
                po=h.get('policy_po') or '—',platform=h.get('policy_platform','—'),quantity=qty(q),
                observed='—' if a.get('observed') is None else qty(a['observed']),
                daily=qty(info['daily']),signed=qty(info['signed']),gain=qty(gain) if main else '0',
                cause='待核' if gain is None else '日常' if not gain else '主因' if main else '共同覆盖',
                reason=h.get('policy_issue') or ('按关联 PO' if stage==DONE else '按当前阶段暂计'))


def records(path,body,latest,progress=lambda _:None,cancel=None):
    progress('读取已签发仓单及本机关联的翱象采购单')
    with pp.plans.connection(path) as db:
        rows=[]
        for event in pp.history(db,body['stores'],plan=body['plan'],
                                version=body['version'] if latest else None,latest=latest):
            checkpoint(cancel)
            rows.append(project(*event))
    return rows


def snapshot(body,events,issue=''):
    by_id={}
    for row in events:by_id.setdefault(row['id'],[]).append(row)
    orders={}
    rows=[]
    missing=0
    for line in body['lines']:
        matches=by_id.get(line['id'],[])
        row=dict(line,warehouse='随日常' if line.get('auto_warehouse') else line['warehouse'],
                 store_name=line.get('store_name') or line['store'],name=line.get('name') or line['sku'],
                 goal_type=line.get('goal_type',body['mode']),version='V'+str(body['version']))
        if not dec(line['target']):
            row.update(status='本版取消',round_state='不参与',gap='—')
        elif len(matches)==1:
            row.update(matches[0])
            number=row['number']
            orders[number]=orders.get(number,True) and row['round_state']==DONE
        else:
            missing+=1
            unknown=bool(issue or matches)
            row.update(status=REVIEW if unknown else '本轮未签发',round_state='待核' if unknown else '未参与',
                       gap='待核' if unknown else '待计算',reason=issue or ('同款多张仓单待核' if matches else '无本轮签发依据'))
        row['_policy_round']=True
        rows.append(row)
    completed=sum(orders.values())
    done=bool(orders) and completed==len(orders) and not missing and not issue
    if issue:summary='进度待核 · '+issue
    elif events:
        label='本轮分配完毕' if done else '本轮分配进度'
        summary=f'{events[0]["day"]} · {label} · 已关联有效 PO {completed}/{len(orders)} 张参与仓单'
        if missing:summary+=f' · {missing} 条目标无本轮有效记录'
    else:summary='当前版本尚无日常签发记录'
    active=[r for r in rows if r['gap']!='—']
    unsigned=sum(r['gap']=='待计算' for r in active)
    review=sum(r['gap']=='待核' or '待核' in r['round_state'] for r in active)
    known=[r for r in active if r['gap'] not in ('待核','待计算') and '待核' not in r['round_state']]
    covered=sum(dec(r['gap'])==0 for r in known)
    stages={r.get('status','') for r in known}
    stats=dict(day=events[0]['day'] if events else '', orders=len(orders),linked=completed,done=done,
               targets=len(active),unsigned=unsigned,review=review,covered=covered,gaps=len(known)-covered,
               provisional=any(r['round_state']!=DONE for r in known),
               stage=next(iter(stages)) if len(stages)==1 else '',issue=issue)
    return rows,summary,stats


def current(body,events,issue=''):
    return snapshot(body,events,issue)[:2]
