"""Isolated platform replies for the --store-resume-smoke regression only."""
from datetime import timedelta
from hashlib import sha256
from unittest.mock import patch
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QAbstractButton

from store_resume_cases import ready
from store_resume_smoke import TT
from store_resume_evidence import save


def setup(d):
    from aoxiang_jobs import Jobs
    from aoxiang_acquisition import prepare
    from aoxiang_fetch_ui import FetchDialog
    folder=d.root/'settings/aoxiang'
    folder.mkdir(parents=True,exist_ok=True)
    codes=['D03',TT] if d.case in ('axresume','restricted') else [TT]
    config=dict(configured=True,enabled=True,display_name='合成演练',
                account_binding=dict(account_id='testing',merchant_code='qa'),store_mapping_version='qa-123',
                targets=[dict(buyerWarehouseCode=c,displayName='合成-'+c) for c in codes])
    d.jobs=jobs=Jobs(folder/'jobs.sqlite3')
    job=prepare(jobs,config,codes,'reuse',day=d.h.job_day)
    d.command=job['id']
    d.task='OFFLINE-ACCEPTED-001'
    items=[]
    for i,c in enumerate(codes):
        raw=(d.source/('TT001_更新D03.xlsx' if c=='D03' else 'TT001.xlsx')).read_bytes()
        digest=sha256(raw).hexdigest()
        f=folder/'component-state/command-files'/job['id']/f'{i}-{digest}.xlsx'
        f.parent.mkdir(exist_ok=True,parents=True)
        f.write_bytes(raw if d.case!='tampered' else raw+b'altered-after-acceptance')
        result=dict(file=str(f.resolve()),sha256=digest,bytes=len(raw),warehouse_code=c,
                    account_binding=config['account_binding'],run_id='run-'+c,rows=8,reused=True)
        items.append(dict(index=i,warehouse_code=c,state='SUCCEEDED',run_id=result['run_id'],
                          task_id=d.task if c==TT else 'OFFLINE-OTHER',result=result,error=None))
    completed=dict(id=d.command,fingerprint=job['fingerprint'],request=job['command'],items=items,
                   state='SUCCEEDED',sequence=3)
    paused=dict(completed,sequence=2,state='PAUSED',items=[*items[:-1],dict(items[-1],result=None,state='PAUSED')])
    jobs.observe(d.command,paused if d.case=='axresume' else completed)
    save(d.out/'job-before.json',jobs.get(d.command))
    calls=d.report['calls']=[]
    class Client:
        running=False
        def start(self):self.running=True
        def close(self,**_):
            self.running=False
            return True
        def request(self,action,**kwargs):
            calls.append(dict(action=action,**kwargs))
            if action=='configuration':
                return config
            if kwargs.get('command_id')!=d.command:
                raise AssertionError(('非原任务',kwargs))
            if action=='resume':return completed
            if action=='events':return {'events':[]}
            if action=='status':return jobs.get(d.command)['record']
            raise AssertionError(('禁止派发',action))
    def isolated(view,*args,**kw):
        view.client=Client()
        view.client_factory=lambda *a:Client()
        view._control_only=True
        view._session_ticket=None
    d.patches.enter_context(patch.object(FetchDialog,'init_client',isolated))
    def forbidden(*a,**kw):
        calls.append({'action':'dispatch'})
        raise AssertionError('重复派发导出')
    d.patches.enter_context(patch.object(Jobs,'dispatch',forbidden))


def adopt(d,before):
    h=d.h
    repeat=d.case=='axresume'
    d.require(d.v.row_btn.text()==('恢复本店原任务' if repeat else '采用本店资料'),
              '识别已受理与验收通过的原任务',entry=d.v.row_btn.text())
    d.click(d.v.row_btn)
    if repeat:
        view=next(v for v in h.production_tasks.views.values() if getattr(v,'original',None)==d.command)
        d.wait(lambda:view.isVisible() and not view.worker and view.current and view.resume_btn.isEnabled())
        d.pump(200)
        d.shot('03-定位原任务',view)
        d.click(view.resume_btn)
        d.wait(lambda:not view.worker and view.current['state']=='SUCCEEDED' and view.adopt_btn.isEnabled())
        d.pump(180)
        d.shot('04-原任务验收',view)
        d.click(view.adopt_btn)
        d.wait(lambda:not view.worker and (h.worker or d.u.changed or d.u.errors))
        d.settled()
        view.close()
        d.pump(300)
    else:
        d.settled()
    calls=d.report['calls']
    current=d.jobs.get(d.command)
    save(d.out/'job-after.json',current)
    d.require(len(d.jobs.recent())==1 and current['record']['items'][-1]['task_id']==d.task
              and not any(i['action']=='dispatch' for i in calls)
              and [i['action'] for i in calls].count('resume')==int(repeat)
              and (repeat or not calls),'保留原命令与平台任务号，无新导出',commands=calls,task=d.task,command=d.command)
    if d.case=='tampered':
        d.require(not d.u.changed and d.u.errors and '变化' in d.u.note and
                  h.production_tasks.items[0].state=='FAILED','验收后文件遭改动，拒绝采用且不误报完成')
        d.shot('03-原件变化拒绝采用')
        return set()
    d.require(len(d.report['reads'])==1 and len(d.report['reads'][0])==1
              and d.v.records[TT]['source']=='翱象采集','原采集仅取目标门店，原任务同批其他门店不覆盖')
    ready(d,before)
    return {TT}


def scheduled(d):
    from scheduled_replenishment import Repository,stamp
    from scheduled_smoke import SyntheticPlatforms
    from replenishment_plans import Repository as Plans
    from scheduled_snapshots import Results,Rows
    h=d.h
    m=h.scheduled
    plan,=Plans(h.work_repository.path).list()
    codes=[s['code'] for s in plan['stores']]
    files=[]
    for c in codes:
        path=d.source/(c+'.xlsx')
        files.append(dict(warehouse_code=c,file=str(path),sha256=sha256(path.read_bytes()).hexdigest()))
    catalogs=h.catalog_repository.snapshots()[0]
    m.platform=lambda cancel:SyntheticPlatforms(m.repo,catalogs,dict(files=files),cancel,{'calls':[]})
    # Pre-populate a past due schedule. Only the scheduling fixture uses an earlier creation clock.
    due=stamp().replace(second=0,microsecond=0)-timedelta(minutes=1)
    scheduler=Repository(m.repo.path,lambda:due-timedelta(minutes=1))
    scheduler.ensure()
    scheduler.save_schedule(dict(plan_id=plan['id'],stores=plan['stores'],name='26家原定时作业·合成',kind='once',
                              date=due.date().isoformat(),time=due.strftime('%H:%M'),enabled=True,
                              reuse_verified_bindings=True,workers=2))
    d.event('已准备原定时安排，等待原调度执行',at=due.isoformat(),stores=codes)
    m.timer.start()
    m.poll()
    def finished():
        items=m.repo.list()['items']
        return items and not m.worker and items[0]['state'] in ('COMPLETE','REVIEW','FAILED','PAUSED')
    d.wait(finished,100)
    m.timer.stop()
    d.wait(lambda:not m.reader and not m.publisher)
    run=m.repo.list()['items'][0]
    save(d.out/'scheduled.json',run)
    d.require(run['state']=='COMPLETE','原定时任务按时点机制运行完成',id=run['id'],state=run['state'])
    d.nav('timed')
    window=h.timed_workbench.window
    bar=window.tabs.tabBar()
    QTest.mouseClick(bar,Qt.MouseButton.LeftButton,pos=bar.tabRect(2).center())
    d.wait(lambda:any(r[4]==run['id'] for r in getattr(window,'collect_rows',())))
    d.pump(200)
    grid=window.collect_runs
    i=next(i for i,r in enumerate(window.collect_rows) if r[4]==run['id'])
    QTest.mouseClick(grid.viewport(),Qt.MouseButton.LeftButton,pos=grid.visualRect(grid.model().index(i,0)).center())
    d.shot('00-定时工作台原运行',window)
    d.click(next(b for b in window.findChildren(QAbstractButton) if b.text()=='打开原工作页'))
    d.wait(lambda:m.dialog and not m.dialog.worker and m.dialog.run_actions['核对已完成门店'].isEnabled())
    d.require(m.dialog.runs.currentRow() >= 0 and m.dialog.selected()['id'] == run['id'],
              '核对按钮可用时已定位原定时作业', id=run['id'])
    d.shot('00-已完成门店',m.dialog)
    d.click(m.dialog.run_actions['核对已完成门店'])
    d.wait(lambda:h.loaded and not m.dialog)
    window.close()
    d.pump(260)
    d.require(isinstance(h.results,Results) and isinstance(h.loaded['normalized'],Rows) and
              len(h.results)==26,'从原定时记录恢复26店的冻结数据和结果')
    d.report['schedule_batches']=d.report['batches']
    d.report['batches']=[]
    d.report['schedule_reads']=d.report['reads']
    d.report['reads']=[]
    d.click(h.nav[0])
    d.pump(320)
