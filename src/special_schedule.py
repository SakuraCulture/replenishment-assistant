"""Durable, explicitly approved local allocation tickets for manual, bulk and timed entry points."""
import json
from threading import Event
from PySide6.QtCore import QTimer

from runtime_support import Cancelled, checkpoint
import special_plans as sp
import special_waves as waves
import work_repository as wr

BEFORE_RESCHEDULE = '定时分配原安排'


def register(path,preview,*,due=None):
    view=preview['view']
    with sp.connection(path,True) as db:
        sp.require_active(db,view['plan'])
        plan=sp.read(db,view['plan'])
        sp.require_executable(plan)
        if plan.get('execution')=='daily':raise ValueError('此政策随日常执行，不能登记独立任务')
        if not sp.enabled(db,plan['kind']) or plan['version']!=view['version']:
            raise ValueError('请核对专项开关和已发布版本')
        if not view['packets']:
            raise ValueError('本轮没有已核对的可执行数量')
        if due is not None:
            due=sp.instant(due)
            if not sp.in_window(plan,{},due) or any(not sp.in_window(plan,r,due)
                    for r in view['rows'] if sp.number(r['quantity'],'数量')):
                raise ValueError('触发时间须在本轮可执行行的共同有效时段内')
            preview={**preview,'due':due.isoformat()}
        row=db.execute('SELECT sha,state,body,message FROM special_tickets WHERE plan=? AND wave=?',(view['plan'],view['wave'])).fetchone()
        if row and row[1] not in ('待复核','错过有效时段') and (row[0]!=preview['sha'] or wr.loads(row[2]).get('due')!=preview.get('due')):
            raise wr.Conflict('同轮已有不同的原定时任务')
        if row and row[1] in ('待复核','错过有效时段') and plan['kind']=='policy':
            sp.record(db,view['plan'],BEFORE_RESCHEDULE,
                      {'wave':view['wave'],'ticket':wr.loads(row[2]),'state':row[1],'message':row[3]},'定时分配复核')
        db.execute("""INSERT INTO special_tickets VALUES(?,?,?,?,'等待','') ON CONFLICT(plan,wave)
                   DO UPDATE SET sha=excluded.sha,body=excluded.body,state='等待',message=''
                   WHERE special_tickets.state IN ('待复核','错过有效时段')""",
                   (view['plan'],view['wave'],preview['sha'],wr.dumps(preview)))


def dispatch(path, *, manager=None, application=False, cancel=None):
    with sp.connection(path) as db:
        if not sp.exists(db,'special_tickets'):
            return []
        tickets=list(db.execute("SELECT plan,wave,body FROM special_tickets WHERE state='等待' ORDER BY rowid"))
    done=[]
    for plan,wave,raw in tickets:
        checkpoint(cancel)
        preview=json.loads(raw)
        view=preview['view']
        with sp.connection(path) as db:
            if sp.is_deleted(db,plan):
                continue
            obj=sp.read(db,plan)
            if not sp.enabled(db,obj['kind']):
                continue
            previous=db.execute('SELECT sha,body FROM special_runs WHERE plan=? AND wave=?',(plan,wave)).fetchone()
        state,message=None,None
        if obj.get('execution')=='daily':
            state,message='待复核','政策随日常补货执行，不再单独分配'
        elif previous:
            stored=wr.loads(previous[1])
            same=previous[0]==preview['sha']
            if not same and stored.get('approved_effect'):
                from policy_calculation import payload
                same=stored['approved_effect']==payload(view)
            if same:
                state,message='已处理','已查回原轮次 '+str(len(stored['orders']))+' 张执行仓单'
            else:
                state,message='待复核','该轮已按另一范围生成，请查看原轮次'
        if state is None:
            at=sp.instant(sp.now())
            included=[r for r in view['rows'] if sp.number(r['quantity'],'数量')]
            if obj['version']!=view['version']:
                state,message='待复核','政策修订已变化，请重新预览原范围'
            elif sp.execution_state(obj) != '执行中':
                state,message='待复核','政策'+sp.execution_state(obj)+'，保留原任务范围'
            elif at>=sp.instant(obj['end']) or any(at>=sp.instant(r.get('end',obj['end'])) for r in included):
                state='错过有效时段' if application else '待复核'
                message='已过有效时段，原任务可查'
            elif (at<sp.instant(preview.get('due',obj['start']))
                  or at<sp.instant(obj['start']) or any(at<sp.instant(r.get('start',obj['start'])) for r in included)):
                continue
        if state is None:
            try:
                requires_advice=application and obj['kind']=='policy' and obj['mode'] in ('持有下限','任选款')
                if requires_advice:
                    if 'advice' not in view:
                        raise ValueError('原定时安排缺少最新补货建议依据，请重新预览确认')
                    from policy_calculation import payload, preview as policy_preview
                    current=policy_preview(path,manager,plan,view.get('selection'),expected=view['version'],
                                           wave=wave,channel='定时',cancel=cancel)
                    if payload(current['view'])!=payload(view):
                        changes=quantity_changes(view,current['view'])
                        raise ValueError('到点资料或可配范围已变化，请复核差额'+changes)
                    preview=current
                result=waves.claim(path,preview)
                state,message='已处理','原轮次含 '+str(len(result))+' 张执行仓单'
            except Cancelled:
                break
            except sp.PolicyDeleted:
                continue
            except (ValueError,wr.Conflict) as exc:
                state,message='待复核',str(exc)
        with sp.connection(path,True) as db:
            db.execute("UPDATE special_tickets SET state=?,message=? WHERE plan=? AND wave=? AND body=? AND state='等待'",
                       (state,message,plan,wave,raw))
        done.append((plan,wave,state,message))
    return done


def records(path,plan):
    with sp.connection(path) as db:
        if not sp.exists(db,'special_tickets'):
            return []
        current = [(wave,wr.loads(raw),state,message) for wave,raw,state,message in db.execute(
            'SELECT wave,body,state,message FROM special_tickets WHERE plan=? ORDER BY wave DESC',(plan,))]
        prior = [sp.latest(db,plan,BEFORE_RESCHEDULE,v)['body'] for v, in db.execute(
            'SELECT version FROM special_records WHERE object=? AND stage=? ORDER BY version DESC',
            (plan,BEFORE_RESCHEDULE))]
        return current+[(r['wave'],r['ticket'],'原安排已留档',r['state']+' · '+r['message']) for r in prior]


def review_scope(body, original):
    if original['version'] == body['version']:
        return original.get('selection')
    planned = {r['id'] for r in original['rows']}
    current = [r['id'] for r in body['lines'] if r['id'] in planned and sp.number(r['target'],'目标量')]
    if not current:
        raise ValueError('原定时范围在本版没有可继续的目标')
    return current


def quantity_changes(previous, current):
    before={r['id']:r['quantity'] for r in previous['rows']}
    old, new=sum(sp.number(r['quantity'],'原数量') for r in previous['rows']),sum(
        sp.number(r['quantity'],'当前数量') for r in current['rows'])
    changed=[]
    for row in current['rows']:
        quantity=before.pop(row['id'],'0')
        if quantity!=row['quantity']:
            changed.append(f"{row['store']}/{row['sku']} {quantity}→{row['quantity']}")
    result=f' · 合计 {old}→{new} · {len(changed)+sum(v!="0" for v in before.values())} 行数量变化'
    return result + (' · ' + '；'.join(changed[:5]) if changed else '')


def daily(path,manager,cancel):
    """Refresh observation facts once per configured business day without creating orders."""
    if manager is None:
        return
    from policy_calculation import current_bodies, next_wave
    from policy_advice import collect, save_observations
    at=sp.instant(sp.now())
    day=at.date().isoformat()
    with sp.connection(path) as db:
        if not sp.exists(db) or not sp.enabled(db,'policy'):
            return
        work=[]
        for body in current_bodies(db):
            if body.get('execution')=='daily':continue
            if (not body.get('policy_editor') or not body['maintain']
                    or body['mode'] not in ('持有下限','任选款') or not sp.in_window(body,{},at)
                    or at.strftime('%H:%M')<body['observation_time']):
                continue
            key=sp.uid('policy-daily',body['plan'],body['version'],day)
            if sp.latest(db,key,'每日核对') is None:
                work.append((body,next_wave(db,body['plan']),key))
    for body,wave,key in work:
        checkpoint(cancel)
        try:
            with sp.connection(path) as db:
                sp.require_active(db,body['plan'])
                if sp.read(db,body['plan'])['version'] != body['version']:
                    continue
            facts=collect(path,manager,body,wave,body['lines'],channel='每日核对',cancel=cancel)
            save_observations(path,body,facts)
            with sp.connection(path,True) as db:
                sp.require_active(db,body['plan'])
                if sp.read(db,body['plan'])['version'] != body['version']:
                    continue
                sp.record(db,key,'每日核对',{'plan':body['plan'],'version':body['version'],'day':day,
                                           'stores':{c:f.get('error') or '资料已采集' for c,f in facts['stores'].items()}},
                          '政策每日核对')
        except sp.PolicyDeleted:
            continue


def install(host):
    from concurrent.futures import ThreadPoolExecutor
    import logging
    timer=QTimer(host)
    pool=ThreadPoolExecutor(max_workers=1,thread_name_prefix='special-wave')
    cancellation=Event()
    path=host.work_repository.path
    future=None
    def run(manager):
        try:
            dispatch(path,manager=manager,application=True,cancel=cancellation)
            daily(path,manager,cancellation)
        except Cancelled:
            return
        except Exception:
            logging.exception('专项到期任务继续失败')
    def tick():
        nonlocal future
        if not getattr(host,'closing',False) and (future is None or future.done()):
            future=pool.submit(run,getattr(host,'aoxiang_workflows',None))
    def shutdown():
        cancellation.set()
        pool.shutdown(wait=False,cancel_futures=True)
    timer.timeout.connect(tick)
    timer.start(15000)
    host.destroyed.connect(shutdown)
    host.special_scheduler=timer
