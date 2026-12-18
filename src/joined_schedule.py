"""Scheduled run selection is a read-only view, never a run instruction."""
from joined_filter import Field,Outcome
from joined_filter_ui import FilterBar,inspect_grid


def bind(w,arrangements,runs):
    w.arrange_filter=inspect_grid('scheduled.plans',w,arrangements,w.arrangements,'只查安排 · 不更新执行计划')
    fields=(Field('day','业务日','date',column=0),Field('plan','安排名称'),
            Field('state','运行状态','enum',column=1),Field('stage','当前阶段',column=2),
            Field('done','完成门店数','number',column=3),Field('total','任务门店数','number'),
            Field('message','最新情况',column=4),Field('id','原运行号','code'),
            Field('store','门店名称'),Field('code','门店编码','code'),Field('shop_state','门店处理状态','enum'))
    bar=FilterBar('scheduled.history',fields,w,table=w.runs,scope_note='按原任务去重 · 店名与状态在同一店判断',
                  deferred=True,compact=True,pins=('day','state'))
    runs.insertWidget(runs.indexOf(w.runs),bar)
    bar.changed.connect(w.search)
    w.joined=bar
    w.stores_filter=inspect_grid('scheduled.shops',w,runs,w.stores,'本轮明细 · 重试按所勾选门店，含筛选外',skip=(0,))


LABELS={'PENDING':'等待','READY':'可核对','RUNNING':'计算中','FAILED':'需处理','WAITING_MEMORY':'等待内存','TRANSFERRED':'已转次日'}


def predicate(plan,states,hits,pending):
    def accept(r):
        record=dict(day=r['day'],id=r['id'],plan=r['schedule']['name'],state=states[r['state']],stage=r['stage'],
                    message=r['message'],done=sum(s['state']=='READY' for s in r['stores']),total=len(r['stores']))
        if plan.used.intersection(('code','store','shop_state')):
            ok=plan.related([dict(record,store=s['name'],code=s['code'],shop_state=LABELS.get(s['state'],s['state']))
                             for s in r['stores']] or [record])
        else: ok=plan.test(record)
        if ok is None: pending.append(r['id'])
        if ok is True: hits.append(r['id'])
        return ok is True
    return accept


def collections(root,schedule,reports,claimed,plan,cancel=None):
    # Worker receives repositories and plain values only.
    from scheduled_replenishment import STATES as schedule_states, transferred_only
    from stockout_schedule_queue import Queue
    from stockout_hub_service import Journal
    from runtime_support import Cancelled
    from timed_exports import STATES
    if not schedule.exists(): scheduled=[]
    elif not plan: scheduled=schedule.list(limit=50)['items']
    else:
        # Reuse the repository's read transaction, never trigger a refresh.
        scheduled=[]
        def collect(record):
            if cancel and cancel.is_set(): raise Cancelled()
            scheduled.append(record)
            return False
        schedule.list(projection=collect)
    journal={r['id']:r for r in Journal(root).recent(limit=None if plan else 100)}
    status={'QUEUED':'已排队','CLAIMED':'执行中','PAUSED':'已暂停','PARTIAL':'部分完成',
            'REVIEW':'待核','COMPLETE':'已完成','MISSED':'错过','ENDED':'已结束','RUNNING':'执行中','PREPARED':'待开始'}
    rows=[]
    for r in scheduled:
        summary=str(sum(s['state']=='READY' for s in r['stores']))+'/'+str(len(r['stores']))+' 店 · '
        planned=(r.get('planned_at') or r['day'])[:16].replace('T',' ')
        detail=summary+'业务日 '+r['day']+' · '+r['message']
        pending_retry=r['state']=='REVIEW' and not transferred_only(r) and r['schedule'].get('_dispatch',{}).get('retry') and not r.get('dispatch_retry')
        rows.append(('补货',planned,'待自动补跑' if pending_retry else schedule_states[r['state']],detail,r['id'],r))
    known={r['id'] for r in scheduled}
    from timed_task_plan import Plans
    pending = [(rid, at) for _,at,rid,_,_ in schedule.triggers.pending()]
    pending.extend(Plans(schedule.path).pending_restock())
    for rid,when in pending:
        if rid not in known:
            rows.append(('补货登记',when[:16].replace('T',' '),'已排队','等待业务库写入名额',rid,{}))
            known.add(rid)
    for r in Queue(root).entries(limit=-1 if plan else 50):
        orig=journal.pop(r['id'],None)
        detail=r.get('message') or ('等待执行槽或同仓浏览器' if r['state']=='QUEUED' else '查看原运行')
        if r['state']=='CLAIMED' and claimed:
            detail=claimed
        if orig and orig.get('errors') and r['state'] not in ('QUEUED','CLAIMED'):detail='；'.join(orig['errors'].values())
        if orig:detail='业务日 '+orig['day']+' · '+detail
        pending_retry=r['state'] in ('PARTIAL','REVIEW') and r.get('dispatch',{}).get('retry') and not r.get('dispatch_retry')
        rows.append(('缺货定时',r['slot'][:16].replace('T',' '),'待自动补跑' if pending_retry else
                     status.get(r['state'],r['state']),detail,r['id'],r))
    for r in reports.runs(limit=-1 if plan else 50):
        pending_retry=r['state']=='REVIEW' and r['plan'].get('_dispatch',{}).get('retry') and not r.get('dispatch_retry')
        rows.append(('报表',r['scheduled_at'][:16].replace('T',' '),'待自动补跑' if pending_retry else STATES[r['state']],
                     r['plan']['name']+' · '+r['message'],r['id'],r))
    for r in journal.values():
        rows.append(('缺货手动',r['day'],status.get(r['state'],r['state']),'；'.join(r.get('errors',{}).values()),r['id'],r))
    rows.sort(key=lambda row:row[1],reverse=True)
    if not plan:return rows,None
    from joined_fields import fact
    fields=tuple(plan.fields.values())
    keys=[(r[0],r[4]) for r in rows]
    result=plan.select(((key,fact(fields,r[:5],needed=plan.used)) for key,r in zip(keys,rows)))
    wanted=set(result.hits)
    return [r for key,r in zip(keys,rows) if key in wanted],result
