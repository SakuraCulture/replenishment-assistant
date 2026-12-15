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


LABELS={'PENDING':'等待','READY':'可核对','RUNNING':'计算中','FAILED':'需处理','WAITING_MEMORY':'等待内存'}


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
