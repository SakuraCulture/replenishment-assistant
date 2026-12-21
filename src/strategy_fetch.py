"""Plan and continue only explicitly selected strategy collections on the existing AX job ledger."""
from collections import defaultdict
from contextlib import contextmanager
from time import monotonic
from threading import Lock

from aoxiang_acquisition import ACTIVE, configuration_for_new, export_intent
from aoxiang_client import ComponentError
from aoxiang_jobs import Jobs
from runtime_support import Cancelled, checkpoint
from store_originals import _records
from strategy_reference import Advice
from strategy_trial_store import signature, save
from strategy_sources import group, TITLES
from work_repository import today

LOCK=Lock()
LOCAL='复核本地原件'
PENDING='沿原编号查回'
ISSUE='核对原请求'
NEW='补取本日建议'
BLOCK='仅核对缺项'
ACTIONS=('补取无资料','补齐今日库存','检查精算缺项')


def scopes(r):
    sets=[[],[],[]]
    for s,info in r['coverage'].items():
        category=group(info)
        if category==TITLES[3]:
            sets[0].append(s)
        if category in TITLES[2:] or info.get('missing'):
            sets[1].append(s)
        if category!=TITLES[0] or s in r.get('model_errors',{}):
            sets[2].append(s)
    return sets


def lookup(path,day,stores):
    root=path.parent/'aoxiang'
    records=defaultdict(list)
    for job in _records(root,day):
        if job['state'] in ('ENDED','CANCELLED'):
            continue
        ended=set(job['context'].get('local_ended_codes',()))
        items={i['warehouse_code']:i for i in job['record'].get('items',())}
        for s in set(stores).intersection(job['command']['scope']['warehouse_codes'])-ended:
            item=items.get(s,{})
            if item.get('state') not in ('ENDED','CANCELLED'):
                records[s].append((job,item))
    return records


def plan(path,day,report,stores,cancel,*,update=False):
    """No client, account lookup or task dispatch during preview."""
    inventory=lookup(path,day,stores)
    result={}
    for s in stores:
        checkpoint(cancel)
        v=report['coverage'][s]
        issue=report.get('model_errors',{}).get(s) or v.get('reason') or '缺本店核对日库存'
        item=dict(store=s,day=day,source=v.get('source') or '无资料',reason=issue,
                  command='',task='',action=BLOCK,detail='',update=update)
        result[s]=item
        records=inventory[s]
        ongoing=[(j,i) for j,i in records if i.get('state')!='SUCCEEDED']
        finished=[(j,i) for j,i in records if i.get('state')=='SUCCEEDED']
        if s in report.get('blocked',set()):
            item.update(detail='先修正本店策略')
        elif '不同版本' in issue or '重选' in issue or '正在更新' in issue:
            item.update(detail='请先从本地资料选定依据')
        elif v.get('known') and not v.get('missing') and not update:
            item.update(detail='库存已齐，核对参数、原始输入或精算问题，无需取数')
        elif not update and finished and not ongoing:
            job,i=finished[0]
            item.update(action=LOCAL,command=job['id'],task=i.get('task_id') or '',detail='只验已下载原件')
        elif len(ongoing)>1:
            item.update(detail='存在多个原任务，请先从翱象取数记录核实')
        elif ongoing:
            job,i=ongoing[0]
            action=ISSUE if job['state']=='PREPARED' and not job['record'] else PENDING
            item.update(action=action,command=job['id'],task=i.get('task_id') or '',
                detail='查询原请求，证实未派发且范围相同才继续' if action==ISSUE else
                       '只续原任务，不重发已受理导出')
        elif not v.get('known') or v.get('missing') or update:
            item.update(action=NEW,detail='只在策略页使用，不接管正式日常')
    return result


@contextmanager
def control(manager,cancel,progress):
    """Reuse the app-owned control channel. Never quit the user's browser session."""
    manager.ensure_owner()
    client=manager.session.lease(cancelled=cancel.is_set,control_only=True)
    try:
        client.start()
        yield client
    finally:
        while not client.close(timeout=.5):
            progress('等待原连接安全释放')


def continue_original(jobs,client,cid,stores,day,*,strict=False):
    local=jobs.get(cid)
    original=local['command']['scope']['warehouse_codes']
    if (local['context'].get('day')!=day or local['state'] in ('CANCELLED','ENDED')
        or not stores<=set(original) or stores.intersection(local['context'].get('local_ended_codes',()))):
        raise ValueError('原任务日期、状态或范围变化，未派发')
    try:
        job=jobs.refresh(client,cid)
    except ComponentError as exc:
        # Absence on a different account is not proof. Never replay a previously accepted request.
        if (exc.code!='COMMAND_NOT_FOUND' or local['state']!='PREPARED' or local['record']
             or local.get('sequence') or set(original)!=stores or day!=today()
             or local['context'].get('local_ended_codes')):
            raise
        if strict and (local.get('last_error') or {}).get('code')!='EXPORT_NOT_DISPATCHED':
            raise ValueError('上次结果未明，原请求未查清，不重发')
        current=client.request('configuration')
        cmd=local['command']
        if (not current.get('enabled') or current.get('account_binding')!=cmd['account_binding'] or
                current.get('store_mapping_version')!=cmd['basis_versions']['store_mapping']):
            raise ValueError('账号、授权或目录已变，请核对原请求，未重新发出')
        return jobs.dispatch(client,cid)
    if job['state'] not in ('PAUSED','INTERRUPTED','NEEDS_REVIEW','COMPLETED_WITH_ERRORS'):
        return job
    # Never turn an ambiguous send into a new export. Only selected accepted IDs or
    # definite non-dispatches are resumable via the component's existing selected-retry contract.
    targets=[i for i in job['record']['items'] if i['warehouse_code'] in stores
         and i['state'] not in ('SUCCEEDED','ENDED','CANCELLED') and
         (i.get('task_id') or (day==today() and (i.get('error') or {}).get('code')=='EXPORT_NOT_DISPATCHED'))]
    if targets:
        idx=sorted(i['index'] for i in targets)
        retry=signature(cid,idx,job['sequence'],'strategy')[:32]
        reply=client.request('collection.retry_selected',command_id=cid,indices=idx,
                             sequence=job['sequence'],retry_id=retry)
        jobs.observe(cid,reply)
        return jobs.get(cid)
    return job

def perform(path,home,uid,day,confirmed,manager,progress,cancel,*,window=18,observer=None):
    """After explicit authorization. Each result contains its original link or missing prerequisite."""
    if day!=today() or not confirmed or any(s!=a['store'] or a['day']!=day for s,a in confirmed.items()):
        raise ValueError('需核对本日及本次实际选择的门店')
    if not LOCK.acquire(blocking=False):
        raise ValueError('正在办理一批策略取数，请查看原作业')
    try:
        return collect(path,home,uid,day,confirmed,manager,progress,cancel,window,observer=observer)
    finally:
        LOCK.release()


def collect(path,home,uid,day,confirmed,manager,progress,cancel,window,*,observer=None):
    groups=defaultdict(set)
    requested=[]
    result={s:dict(info,state='未办理') for s,info in confirmed.items()}
    def status():
        save(home,'fetch',signature(uid),dict(job=uid,day=day,items=result))
        if observer:observer.changed(result)
        progress(f"已核实 {sum(i['state']=='已核实' for i in result.values())}/{len(result)} 店，"
                 f"待核 {sum(i['state']=='待核' for i in result.values())} 店。可停止等待，保留已受理编号")
    def fail(stores,msg):
        for s in stores:
            result[s].update(state='待核',message=str(msg)[:180])
    def inspect(job,stores):
        items={i['warehouse_code']:i for i in (job.get('record') or {}).get('items',())}
        for s in stores:
            checkpoint(cancel)
            it=items.get(s,{})
            task=it.get('task_id') or ''
            if result[s]['task'] and task and result[s]['task']!=task:
                fail([s],'原导出任务号变化，请核实原单')
                continue
            result[s].update(command=job['id'],task=task or result[s]['task'])
            if it.get('state')=='SUCCEEDED':
                if result[s]['state']=='已核实':
                    continue
                try:
                    digest=it['result']['sha256']
                    raw=Advice(path,day,s,job['id'],digest).read()
                    if observer:observer.capture(s,job,it,raw)
                    choice=dict(id='ax:'+job['id'],sha=digest)
                    result[s].update(state='已核实',message='原件通过核验，可用于本次库存测算',choice=choice)
                except Cancelled:
                    raise
                except Exception as error:
                    fail([s],'复核已下载原件 · '+str(error))
            elif job['state'] in ACTIVE:
                result[s].update(state='等原任务',message='原任务已受理，继续查回该编号')
            else:
                fail([s],(it.get('error') or {}).get('message') or '结果未明，请从原记录核对，不重新派发')
    for s,info in confirmed.items():
        if info['action']==NEW:
            requested.append(s)
        elif info['action'] in (ISSUE,PENDING,LOCAL):
            groups[info['command']].add(s)
        else:
            fail([s],info['detail'])
    status()
    active={}
    root=path.parent/'aoxiang'
    for cid,stores in groups.items():
        if all(result[s]['action']==LOCAL for s in stores):
            job=next(_records(root,day,cid),None)
            if job:
                inspect(job,stores)
            else:
                fail(stores,'原件已变化，请重新核对')
            status()
        else:
            active[cid]=stores
    if not active and not requested:
        return result
    checkpoint(cancel)
    jobs=Jobs(root/'jobs.sqlite3')
    try:
        with control(manager,cancel,progress) as client:
            waiting={}
            if observer and active:
                observer.guard(configuration_for_new(client,progress,cancel),active,jobs)
            def receive(job,stores):
                inspect(job,stores)
                if job['state'] in ACTIVE:
                    waiting[job['id']]=stores
                status()
            for cid,stores in active.items():
                checkpoint(cancel)
                try:
                    receive(continue_original(jobs,client,cid,stores,day,strict=observer is not None),stores)
                except Cancelled:
                    raise
                except Exception as exc:
                    fail(stores,exc)
                    status()
            if requested:
                checkpoint(cancel)
                pending={s for r in jobs.unfinished() if r.get('purpose')=='replenishment'
                         for s in r['command']['scope']['warehouse_codes']}
                available=lookup(path,day,requested)
                config=configuration_for_new(client,progress,cancel)
                if observer:observer.guard(config,{},jobs)
                allowed={x['buyerWarehouseCode'] for x in config.get('targets',[])}
                need=[]
                for s in requested:
                    if s in pending or available.get(s) and not confirmed[s].get('update'):
                        fail([s],'检测到已有任务，请重新查看原记录，未新建导出')
                    elif s not in allowed or day!=today():
                        fail([s],'核对日期或当前账号本店权限，请切换账号后核对')
                    else:
                        need.append(s)
                for offset in range(0,len(need),256):
                    checkpoint(cancel)
                    scope=need[offset:offset+256]
                    try:
                        if observer:observer.guard(config,{},jobs)
                        cmd,ctx=export_intent(jobs,config,scope,'refresh' if any(confirmed[s].get('update')
                                                          for s in scope) else 'reuse',day=day)
                        ctx.update(strategy_job=uid)
                        current=jobs.register(cmd,ctx)
                        cid=current['id']
                        for s in scope:
                            result[s].update(command=cid,state='已登记')
                        status()
                        checkpoint(cancel)
                        receive(jobs.dispatch(client,cid),set(scope))
                    except Cancelled:
                        raise
                    except Exception as exc:
                        fail(scope,exc)
                        status()
            until=monotonic()+window
            interval=.7
            while waiting and monotonic()<until:
                cancel.wait(interval)
                interval=min(4,interval*1.6)
                checkpoint(cancel)
                for cid in list(waiting):
                    stores=waiting.pop(cid)
                    try:
                        receive(jobs.refresh(client,cid),stores)
                    except Cancelled:
                        raise
                    except Exception as exc:
                        fail(stores,exc)
                        status()
    except Cancelled:
        raise
    except Exception as exc:
        fail([s for s,r in result.items() if r['state'] not in ('待核','已核实')],exc)
    status()
    return result
