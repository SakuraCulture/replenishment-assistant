"""Business facts shown in both the working dialog and the cross-page strip."""
from collections import Counter,defaultdict
import re

from work_progress import Pulse

_TITLES=(
    ('采购预览','prepare'), ('实付','pay'), ('保存实际付款','pay'), ('财务','finance'),
    ('签发导出','export'), ('日常补货计算','calc'), ('运营签发','issue'), ('回传','return'),
    ('制表','sheet'), ('库存并预览','stock'), ('分配库存','stock'), ('保存库存分配','allocate'),
    ('平台预览','preview'), ('导入聚水潭','import'), ('聚水潭下单','import'), ('提交平台订单','import'),
    ('核对原平台订单','query'), ('聚水潭原单','query'),
    ('收货同步','receipt'), ('采购上传','upload'))
AX_TITLES={'upload':'采购上传与核对','prepare':'采购预览','receipt':'收货同步'}
AX_LABELS={'upload':'已关联采购','prepare':'预览就绪','receipt':'已正式登记'}


def pool_of(warehouses):
    tags=set(warehouses)
    return {frozenset(['山东仓']):'SD',frozenset(['河北仓']):'HB',
            frozenset(['山东仓','河北仓']):'mixed'}.get(frozenset(tags),'')


def setup(item):
    stage=next((stage for term,stage in _TITLES if term in item.title),'')
    pulse=Pulse(item.created,stage)
    if stage=='calc':
        pulse.pool='stores'
        pulse.unit='家'
    elif stage=='export':
        pulse.unit='份'
    if stage:
        warehouses={ref[1] for ref in item.order_refs if isinstance(ref,tuple) and len(ref)>1 and ref[1] in ('山东仓','河北仓')}
        if warehouses:
            pulse.pool=pool_of(warehouses)
        else:
            pulse.pool=pool_of([w for w in ('山东仓','河北仓') if w in item.scope]) or pulse.pool
    return pulse


def process_note(pulse,text,now):
    """Text explains the wait. It is not in itself a completion or an acknowledgment."""
    pulse.beat(now)
    if pulse.mode=='stop' or pulse.ended is not None:
        return
    if any(word in text for word in ('等待写锁','等待内存','等待数据库','等待同类','正在等待本地写入','等待资源')):
        pulse.enter('resource',now,text)
    elif any(word in text for word in ('自动恢复','自动重试','恢复第','重连本仓','沿原采集','重新进入原','续取原文件')):
        pulse.enter('recover',now,text,next_check=pulse.next_check if '等待恢复' in text else None)
    elif '等待平台' in text or '等待原采购任务' in text:
        pulse.enter('platform',now,text,next_check=pulse.next_check if pulse.mode=='platform' else None)
    elif pulse.mode not in ('queue','resource','platform'):
        pulse.reason=text


def count_local(pulse,current,total,now):
    # Platform workers supply their own post-action evidence. Loop indexes
    # describe the item being inspected, never a successful submission.
    if not total or pulse.origins.get('typed'):
        return
    pulse.measure(current,total,now,label='已结束' if pulse.stage=='calc' else '已处理')


def event(pulse,data,now):
    if pulse.ended is not None:
        return
    kind=data['kind']
    pulse.beat(now,query=kind=='query')
    if kind in ('order-scope','order-result','lease','lease-ended'):
        return order_status(pulse,data,now)
    if kind=='query':
        if data.get('milestone'):
            pulse.advance(('platform',data['milestone']),now)
        if data.get('wait') and pulse.mode!='stop':
            pulse.enter('platform',now,data.get('reason') or '等待平台返回原任务结果',
                        next_check=data.get('next_check'))
        return
    if kind=='stock':
        wh=data['warehouse']
        scope=pulse.origins.setdefault('warehouses',{})
        if 'size' not in data and wh in scope:
            data=dict(data,size=scope[wh].get('size'))
        scope[wh]=dict(data)
        pulse.detail=tuple(f"{w} {r.get('size','')}张 · {r['text']}" if r.get('size') else
                           f"{w} · {r['text']}" for w,r in sorted(scope.items()))
        pulse.summary='　'.join(pulse.detail)
        pulse.origins['typed']=True
        if data['state']=='adopted':
            pulse.advance(('stock',wh),now)
        waits=[r for r in scope.values() if r.get('state')=='retry']
        if pulse.mode!='stop':
            if waits:
                next_at=min((r['next_check'] for r in waits if r.get('next_check')),default=None)
                pulse.enter('recover',now,waits[0]['text'],next_check=next_at)
            else:
                pulse.enter('run',now,data['text'])
    if kind=='done':
        pulse.origins['typed']=True
        if data.get('rows'):
            pulse.rows=data['rows']
        if data.get('pool'):
            pulse.pool=data['pool']
        if pulse.mode=='resource' and data['current']>pulse.current:
            pulse.enter('run',now)
        pulse.measure(data['current'],data['total'],now,label=data['label'],unit=data.get('unit','张'))
        pulse.summary=data.get('text','')
    if kind=='job':
        accept_job(pulse,data['facts'],now)
    if kind=='allocation':
        allocated(pulse,data,now)


def phase(job,item):
    from aoxiang_workflow_state import upload_phase,voided
    if job['kind']=='upload':
        return upload_phase(job,item)
    if voided(item):
        return '采购已作废'
    if item.get('source_deleted') or item.get('rebuild_to'):
        return '已结束或跳过'
    return {'PREPARED':'预览就绪','SYNCED':'已正式登记','RUNNING':'正在办理',
            'FAILED':'同步失败' if job['kind']=='receipt' else '预览失败','REVIEW':'资料待核',
            'OBSERVED':'已观察待到货或核对','VOIDED':'采购已作废','SKIPPED':'已结束或跳过',
            'PENDING':'等待执行','ACCEPTED':'已受理待核对'}.get(item['state'],'资料待核')


def breakdown(counts):
    return ' · '.join(f'{label} {n} 张' for label,n in counts.items() if n)


def ax_facts(job):
    """Derive exclusive buckets from the entire job, regardless of the selected rows."""
    kind=job['kind']
    goal=AX_LABELS[kind]
    by_wh=defaultdict(Counter)
    groups=Counter()
    markers=[]
    products=0
    for index,i in enumerate(job['items']):
        h=i.get('head') or i.get('basis') or {}
        wh=h.get('warehouse') or i.get('warehouse') or '合并或待核'
        phase_name=phase(job,i)
        groups[phase_name]+=1
        by_wh[wh][phase_name]+=1
        # Sequence, timers, repeated VERIFYING and RUNNING are not progress.
        obs=i.get('purchase_observation') or {}
        if obs.get('confirmedImportRequests'):
            markers.append((index,'sent'))
        if obs.get('taskId'):
            markers.append((index,'accepted'))
        if phase_name in (goal,'已观察待到货或核对','采购已作废','同步失败','预览失败','资料待核','需要人工处理','已结束或跳过'):
            markers.append((index,phase_name))
        metrics=i.get('summary')
        if not metrics and isinstance(i.get('package'),dict):
            metrics=i['package'].get('summary')
        if isinstance(metrics,dict) and type(metrics.get('sku_count')) is int:
            products+=metrics['sku_count']
    done,total=groups[goal],len(job['items'])
    manual=sum(groups[k] for k in ('需要人工处理','同步失败','预览失败','资料待核'))
    observed=groups['已观察待到货或核对']
    rest=groups.copy()
    rest.pop(goal,None)
    lead='实付已保存 · ' if kind=='prepare' and job.get('daily_preview') else ''
    count=f'{goal} {done}/{total} 张'
    if rest:
        count+=' · '+breakdown(rest)
    info=[f"{wh}共 {sum(c.values())} 张　{breakdown(c)}" for wh,c in sorted(by_wh.items())]
    if kind=='upload':
        from aoxiang_workflow_state import upload_totals
        _,sent,tasks,unknown=upload_totals(job)
        info.append(f'平台任务 {tasks} 个 · '+('实际上传次数待核' if unknown and not sent else f'有凭据的上传 {sent} 次')
                    +(f' · {unknown} 张缺发送次数记录' if unknown else ''))
        next_action=('按原任务核对，勿重复上传' if total>done else '等待实际到货，再按原采购单同步')
    elif kind=='prepare':
        next_action=('实付已保存，采购预览待恢复，回原批核对' if manual and lead else
                     '等待经办人核对并确认采购' if done else '正在准备，尚未上传')
    else:
        next_action=('在收货核对查看原单原因' if manual else '等待真实到货，观察不计入正式实收'
                     if observed else '在收货核对查看正式记录' if done==total else '继续按原采购单核对')
    return dict(id=job['id'],state=job['state'],stage=kind,groups=dict(groups),by_wh=dict(by_wh),
                title=AX_TITLES[kind],total=total,done=done,manual=manual,observed=observed,rows=products,
                label=goal,markers=tuple(markers),pool=pool_of(by_wh),summary=lead+count,
                next=next_action,detail=tuple(info),at=job.get('next_poll_at'),reason=job.get('message') or '')


def accept_job(pulse,facts,now):
    if pulse.ended is not None:
        return
    pulse.beat(now)
    pulse.origins['typed']=True
    pulse.origins['ax']=facts
    pulse.pool=facts['pool']
    pulse.rows=facts['rows']
    pulse.summary=facts['summary']
    pulse.detail=facts['detail']
    for mark in facts['markers']:
        pulse.advance(mark,now)
    if pulse.mode=='platform' and facts['done']>pulse.current:
        pulse.enter('run',now)
    pulse.measure(facts['done'],facts['total'],now,label=facts['label'])
    if facts['state'] in ('QUEUED','YIELDED'):
        pulse.enter('recover' if facts['at'] else 'queue',now,facts['reason'],next_check=facts['at'] or None)
    elif facts['state']=='RUNNING' and pulse.mode in ('queue','recover'):
        pulse.enter('run',now,facts['reason'])


def warehouse_size(text):
    match=re.search(r'(\d+)\s*张',text or '')
    return int(match.group(1)) if match else 0


def allocation_facts(v,saved):
    """No lookup, no copy of inventory, no reliance on the current loop position."""
    wh=defaultdict(Counter)
    rows=0
    for p in v['plans']:
        wh[p['head']['warehouse']]['已保存' if p['operation'] in saved else '未保存']+=1
        rows+=len(p.get('rows') or ())
    return dict(batch=v.get('batch_id'),pool=pool_of(wh),rows=rows,scope=dict(wh),
                total=len(v['plans']),done=sum(c['已保存'] for c in wh.values()))


def allocation_event(v,saved):
    from work_progress import report
    try:
        report('allocation',**allocation_facts(v,saved))
    except Exception:
        import logging
        logging.exception('本次未能显示分配进度，将保留原业务结果')


def allocated(pulse,data,now):
    pulse.origins['typed']=True
    pulse.origins['allocation']=data
    pulse.pool=data['pool']
    pulse.rows=data['rows']
    pulse.detail=tuple(f'{w} · 已保存 {c["已保存"]}/{sum(c.values())} 张 · 余 {c["未保存"]} 张'
                       for w,c in data['scope'].items())
    if pulse.mode in ('queue','resource','recover'):
        pulse.enter('run',now)
    pulse.measure(data['done'],data['total'],now,label='已保存')
    pulse.summary=(f"已保存 {data['done']}/{data['total']} 张 · 剩余 {data['total']-data['done']} 张"
                   +'　'+'　'.join(pulse.detail))


def order_status(pulse,data,now):
    """One bucket per original order. Independent leases can emit in either order."""
    kind=data['kind']
    p=pulse.origins
    p['typed']=True
    if kind=='order-scope':
        p['ordered']={key:w for w,keys in data['groups'].items() for key in keys}
        p['groups']=data['groups']
        p['checked']={}
        p['held']={}
        p['pools']={}
        pulse.total=len(p['ordered'])
        pulse.rows=sum(data['rows'].values())
        pulse.current=0
        pulse.summary=''
        pulse.prediction=None
        for wh,keys in p['groups'].items():
            if wh=='本批':
                continue
            rows=sum(data['rows'].get(k,0) for k in keys)
            sub=Pulse(now,pulse.stage,pool_of([wh]),rows,pulse.rates)
            sub.total=len(keys)
            p['pools'][wh]=sub
        if p['pools']:
            # Each independently leased warehouse has its own rate. Sharing
            # the whole-window average would incorrectly price parallel time.
            pulse.comparable=False
    elif kind=='lease':
        sub=p.get('pools',{}).get(data['warehouse'])
        if sub:
            sub.enter('run',now)
    elif kind=='lease-ended':
        wh=data['warehouse']
        p.setdefault('held',{})[wh]=data['reason']
        for key in p.get('groups',{}).get(wh,()):
            p['checked'].setdefault(key,False)
        if wh in p.get('pools',{}):
            p['pools'][wh].enter('manual',now)
    else:
        if 'ordered' not in p:
            p.update(ordered={},checked={},held={},pools={},groups={})
            pulse.total=data['total']
        key=data['key']
        wh=p['ordered'].get(key)
        p['checked'][key]=data['ok']
        pulse.label=data['label']
        p['preview']=data['only_preview']
        pulse.advance(('jst',key,data['label'],data['ok']),now)
        if wh in p['pools']:
            sub=p['pools'][wh]
            sub.measure(sum(p['checked'].get(k,False) for k in p['groups'][wh]),sub.total,now)
            if all(k in p['checked'] for k in p['groups'][wh]):
                sub.finish(now,success=sub.current==sub.total)
    checked=p.get('checked',{})
    done=sum(checked.values())
    total=pulse.total
    pulse.measure(done,total,now)
    pulse.summary=(f'{pulse.label} {done}/{total} 张 · {len(checked)-done} 张待核 · 剩余 {max(0,total-len(checked))} 张'
                   +(' · 仅预览，尚未导入' if p.get('preview') else ''))
    detail=[]
    for wh,keys in p.get('groups',{}).items():
        n=sum(checked.get(k,False) for k in keys)
        m=sum(k in checked for k in keys)
        sub=p['pools'].get(wh)
        point=(p.get('held',{}).get(wh,'') or ('等本仓会话' if sub and sub.mode=='queue' else ''))
        detail.append(f'{wh} · {pulse.label} {n}/{len(keys)} 张 · {m-n} 张待核 · 剩余 {len(keys)-m} 张'
                      +(' · '+point if point else ''))
    pulse.detail=tuple(detail)
