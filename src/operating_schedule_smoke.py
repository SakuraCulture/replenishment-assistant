"""Extra checks for the synthetic scheduled UI driver only."""
import json
from pathlib import Path

from operating_data.audit import token
from operating_data.identity import Access
from operating_data.schedules import check
from operating_data.store import Center


def configure(root,collection):
    if not (root.parent/'synthetic.json').is_file():
        raise ValueError('需要隔离标记')
    marker=json.loads((root.parent/'synthetic.json').read_text('utf-8'))
    if marker.get('synthetic') is not True or marker.get('live_platform') is not False:
        raise ValueError('只支持合成的本地验收')
    center=Center.create(root)
    for code in collection.codes:
        access=Access('ax',token(collection.config['account_binding']),code,'replenishment')
        center.configure(access,{'capture':True,'scheduled':True},actor='离线验收',reason='按门店验收后续办')
    return center


def verify(repo,run_id,files,require):
    run=repo.get(run_id)
    check(repo,run)
    applied=run['operating']
    sales=applied['sales']['store_sources']
    require(len(sales)==len(files),'已采用份数与已完成门店相同')
    for file in files:
        code=file['warehouse_code']
        dataset=file['operating']['ref']['dataset']
        if (file['operating']['mode']!='active' or file['operating']['use']!='scheduled'
                or sales[code]!=dataset or any(applied[prefix+code]['store_sources']!={code:dataset}
                                                for prefix in ('input:','result:'))):
            raise AssertionError(code+' 的定时建议、输入、结果采用版不同')
    return sales


def hold_sources(repo,run_id,out,wait,require):
    """Pause while the outside fault controller makes original files unavailable."""
    bundle=repo.value(run_id,'sales')
    files=bundle['files']
    old=verify(repo,run_id,files,require)
    (out/'freeze-pins.json').write_text(json.dumps(bundle,ensure_ascii=False,indent=2),'utf-8')
    wait(lambda:(out/'held.json').is_file(),90)
    external=json.loads((out/'held.json').read_text('utf-8'))
    require(len(files)==25 and external['moved']==25 and not any(Path(x['file']).exists() for x in files),
            '已完成门店的原始下载均不可用')
    require(external['scope'] in old and external['newer'] not in old.values(),
            '另一批同店已有新版，与在办任务保持独立')
    return old


def final_check(repo,run_id,prior,require):
    bundle=repo.value(run_id,'sales')
    files=bundle['files']
    now=verify(repo,run_id,files,require)
    require(len(now)==29 and prior.items()<=now.items(),'续作前后25店采用版相同，四家补齐，原门店未转向他版')
    from aoxiang_jobs import Jobs
    jobs=Jobs(repo.path.parent/'aoxiang/jobs.sqlite3')
    record=jobs.get(bundle['command_id'])
    jobs.observe(bundle['command_id'],record['record'])
    require(jobs.get(bundle['command_id'])['sequence']==record['sequence'],'相同回调只沿原记录核对')
    check(repo,repo.get(run_id))
    return dict(before=prior,after=now,command=bundle['command_id'],sequence=record['sequence'])

class OfflineExports:
    """Exchange only JSON receipts with the isolated test controller. No transport."""
    def __init__(self,out):
        self.out=out
        self.folder=out/'user/aoxiang'
        self.config=json.loads((out/'offline-config.json').read_text('utf-8'))
        self.codes=['U01','U02','U03','U04','U05']
        if [i['buyerWarehouseCode'] for i in self.config['targets']]!=self.codes:
            raise ValueError('合成门店范围不符')
        self.calls=[]
        self.last=None

    def request(self,action,**values):
        import time
        self.calls.append(action)
        if action=='configuration':
            return self.config
        if action=='status':
            if not self.last or self.last['id']!=values['command_id']:
                raise ValueError('须先取得本轮原命令')
            return self.last
        stage={'reserve':'reserve','collection.retry_selected':'retry'}[action]
        target=self.out/(stage+'.json')
        with target.with_suffix('.tmp').open('x',encoding='utf-8') as f:
            json.dump(values,f,ensure_ascii=False)
        target.with_suffix('.tmp').rename(target)
        ready=self.out/(stage+'-ready.json')
        deadline=time.monotonic()+45
        while not ready.is_file():
            if time.monotonic()>deadline:
                raise ValueError('未收到隔离组件回执，本轮不重派')
            time.sleep(.04)
        result=json.loads(ready.read_text('utf-8'))
        if 'id' not in result:
            raise ValueError('隔离组件故障 '+str(result.get('error')))
        self.last=result
        return {'record':result} if stage=='reserve' else result


def component(app,win,out):
    from datetime import timedelta
    import traceback
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QMessageBox
    from joint_export_smoke import press
    from PySide6.QtCore import QEventLoop
    import time
    def wait(test,timeout=90):
        end=time.monotonic()+timeout
        while not test():
            if time.monotonic()>end:raise TimeoutError('工作台结果尚未就绪')
            loop=QEventLoop()
            QTimer.singleShot(30,loop.quit)
            loop.exec()
    from timed_task_plan_ui import ScheduleEditor,TaskSettings
    from scheduled_smoke import fixture,RetryPlatforms
    import scheduled_replenishment as sr
    report=dict(passed=False,live_platform=False,checks=[])
    def require(test,label):
        if not test:raise AssertionError(label)
        report['checks'].append(label)
    def shot(widget,label):
        name=label+'.png'
        if not widget.grab().save(str(out/name)):raise RuntimeError(name)
    manager=win.scheduled
    timed=win.timed_workbench
    def exercise():
        manager.trigger_stop.set()
        if manager.trigger_thread:manager.trigger_thread.join(3)
        manager.timer.stop()
        timed.timer.stop()
        win.jst_generator.timer.stop()
        win.aoxiang_workflows.timer.stop()
        wait(lambda:not manager.reader)
        when=[sr.stamp().replace(hour=6,minute=29,second=0,microsecond=0)]
        manager.repo.clock=manager.dispatch.clock=manager.dispatch.plans.clock=timed.repo.clock=lambda:when[0]
        client=OfflineExports(out)
        settings=out/'user'
        plan,catalogs,manifest=fixture(settings,tuple(client.codes),'原回执续办')
        configure(settings,client)
        readers={'calls':[],'warehouse_reads':[]}
        manager.platform=lambda cancel:RetryPlatforms(manager.repo,catalogs,manifest,cancel,readers,client)
        window=timed.open()
        panel=window.plan_panel
        errors=[]
        selected=set()
        def edit():
            dlg=app.activeModalWidget()
            try:
                if isinstance(dlg,ScheduleEditor) and 'plan' not in selected:
                    selected.add('plan')
                    dlg.name.setText('离线导出故障核对')
                    for day in dlg.days:day.setChecked(True)
                    dlg.add_selector.setCurrentIndex(dlg.add_selector.findData('restock'))
                    QTimer.singleShot(60,edit)
                    press(dlg,'添加任务')
                    if errors:raise AssertionError(errors)
                    shot(dlg,'01-按计划取数')
                    press(dlg,'保存并启用')
                elif isinstance(dlg,TaskSettings) and 'scope' not in selected:
                    selected.add('scope')
                    for box in dlg.days:box.setCurrentIndex(box.findData(plan['id']))
                    dlg.retry.setChecked(False)
                    press(dlg,'确定')
                elif isinstance(dlg,QMessageBox):
                    errors.append(dlg.text())
                    dlg.reject()
                elif isinstance(dlg,(ScheduleEditor,TaskSettings)) and dlg.message.text():
                    errors.append(dlg.message.text())
                    dlg.reject()
            except Exception:
                errors.append(traceback.format_exc())
                if dlg:dlg.reject()
        timer=QTimer(win)
        timer.setInterval(55)
        timer.timeout.connect(edit)
        timer.start()
        try:press(panel,'新建计划')
        finally:timer.stop()
        require(not errors and len(manager.dispatch.plans.specs())==1,'已用工作台创建计划 '+str(errors)[:250])
        when[0]+=timedelta(minutes=1)
        manager.dispatch.plans.due()
        manager.timer.start()
        manager.poll()
        def completed(state):
            if manager.worker:return False
            items=manager.repo.list()['items']
            return len(items)==1 and items[0]['state']==state
        wait(lambda:completed('REVIEW'),100)
        first=manager.repo.list()['items'][0]
        rid=first['id']
        report['first']=first
        r=manager.repo
        if not r.value(rid,'sales'):
            raise ValueError('未保存采集结果 '+str(first['message']))
        pinned=verify(r,rid,r.value(rid,'sales')['files'],require)
        require(set(pinned)=={'U01','U02','U05'},'连续两次超时和已受理断线均待续办，后续门店成功')
        saved={code:r.digests(rid)['result:'+code] for code in pinned}
        window.tabs.setCurrentIndex(2)
        window.refresh_collections()
        wait(lambda:any(row[4]==rid for row in window.collect_rows) and not window.collect_filter.session.pending)
        window.collect_runs.selectRow(next(i for i,row in enumerate(window.collect_rows) if row[4]==rid))
        shot(window,'02-补货运行')
        def unexpected():
            active=app.activeModalWidget()
            if isinstance(active,QMessageBox):
                errors.append(active.text())
                report['unexpected']=list(errors)
                shot(active,'异常对话框')
                active.reject()
        watch=QTimer(win)
        watch.setInterval(100)
        watch.timeout.connect(unexpected)
        watch.start()
        press(window,'打开原工作页')
        wait(lambda:manager.dialog and not manager.dialog.worker and
             any(row['id']==rid for row in manager.dialog.records),18)
        dialog=manager.dialog
        dialog.runs.selectRow(next(i for i,r in enumerate(dialog.records) if r['id']==rid))
        wait(lambda:dialog.current==rid and dialog.check_failures.isEnabled() and not dialog.worker,10)
        press(dialog,'勾选全部未完成门店')
        require(dialog.checked_stores=={'U03','U04'},'真实重试入口只勾选未完成门店')
        shot(dialog,'03-两家待核')
        press(dialog,'重试所选失败门店')
        wait(lambda:completed('COMPLETE'),100)
        last=r.get(rid)
        final=verify(r,rid,r.value(rid,'sales')['files'],require)
        require(len(final)==5 and pinned.items()<=final.items() and
                all(r.digests(rid)['result:'+k]==v for k,v in saved.items()),'按原号补齐，三家已完成结果与版本未变')
        require(first['external']['ax']==last['external']['ax']==client.last['id'] and
                client.calls.count('reserve')==1 and client.calls.count('collection.retry_selected')==1,
                '总共一个采集命令，沿原命令继续两家')
        dialog.refresh()
        wait(lambda:not dialog.worker)
        shot(dialog,'04-沿原编号完成')
        watch.stop()
        require(not errors,'无额外对话框 '+str(errors)[:250])
        report.update(passed=True,result=last,collection=client.calls,reads=readers)
        dialog.close()
        window.close()
    def run():
        try:exercise()
        except Exception:
            report['error']=traceback.format_exc()
            shot(app.activeModalWidget() or manager.dialog or win,'99-等待现场')
        finally:
            report['runs']=manager.repo.list()['items']
            report['status']=manager.status.text()
            (out/'report.json').write_text(json.dumps(report,ensure_ascii=False,indent=2,default=str),'utf-8')
            win._discard_close=True
            win.job_dirty=False
            app.setQuitOnLastWindowClosed(True)
            win.close()
            QTimer.singleShot(15000,app,lambda:app.exit(2))
    QTimer.singleShot(300,run)
