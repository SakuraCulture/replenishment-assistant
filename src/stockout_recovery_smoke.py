"""Synthetic workbench replay. Invoked only under --stockout-hub-smoke --recovery."""
import json
import os
from pathlib import Path


def _isolated(folder):
    folder=Path(folder).resolve()
    if (folder!=Path(os.environ['REPLENISHMENT_DATA_DIR']).resolve() or folder.name!='settings'
            or json.loads((folder.parent/'synthetic.json').read_text('utf8'))!={'synthetic':True,'live_platform':False}):
        raise ValueError('仅供独立验收资料使用')


def _worker(connection,folder,operation,args,cancel):
    _isolated(folder)
    import stockout_acquisition
    from stockout_hub_worker import serve
    # Only accelerate the export wait in this spawned QA process.
    if operation=='hub_scheduled' and args['trigger'].endswith(':deadline'):
        stockout_acquisition.EXPORT_WAIT_SECONDS=0
    serve(connection,folder,operation,args,cancel)


def exercise(win,out,store,require):
    from copy import deepcopy
    import shutil
    import time
    from unittest.mock import patch
    from uuid import uuid4
    from PySide6.QtWidgets import QPushButton
    from PySide6.QtTest import QTest
    from stockout_common import today,now,file_hash
    from stockout_hub_service import Journal,create,preview
    from stockout_task import Bridge
    from aoxiang_jobs import fingerprint
    import stockout_hub_worker
    settings=out/'settings'
    _isolated(settings)
    root=win.stockout_hub
    manager=win.scheduled
    q=manager.dispatch.queue
    journal=Journal(settings)
    records={};events=[];snapshots=[]
    def rpc(_,payload):
        service=payload['service']
        if service=='release_ax':return True
        if service=='ax_root':return str(out/'ax')
        if service!='ax':raise AssertionError(service)
        action=payload['action'];v=payload['values']
        if action=='configuration':
            return {'configured':True,'enabled':True,'account_binding':{'account_id':'A','merchant_code':'M'},
                    'store_mapping_version':'m1','targets':[{'buyerWarehouseCode':'S','displayName':'测试门店S'}]}
        cid=v['command']['command_id'] if action=='reserve' else v['command_id']
        events.append({'time':now(),'action':action,'id':cid})
        if action=='reserve':
            if cid in records:raise AssertionError('重复提交')
            command=v['command']
            item={'index':0,'warehouse_code':'S','run_id':'native-'+cid,'task_id':'accepted-'+cid,
                  'state':'RUNNING','result':None,'error':None}
            records[cid]={'id':cid,'fingerprint':fingerprint(command),'request':command,'sequence':1,
                          'state':'RUNNING','items':[item]}
            return {'record':deepcopy(records[cid])}
        rec=records[cid];item=rec['items'][0]
        events[-1]['task_id']=item['task_id']
        if action=='status':return deepcopy(rec)
        if action not in ('resume','pause'):raise AssertionError(action)
        rec['sequence']+=1
        rec['state']=item['state']='PAUSED' if action=='pause' else 'SUCCEEDED'
        if action=='resume':
            source=out/'inputs/store.xlsx';sha=file_hash(source)
            dest=out/'ax/command-files'/cid/('0-'+sha+'.xlsx')
            dest.parent.mkdir(parents=True);shutil.copy2(source,dest)
            item['result']={'warehouse_code':'S','run_id':item['run_id'],'file':str(dest.resolve()),'sha256':sha,
                            'bytes':dest.stat().st_size,'rows':4,'account_binding':rec['request']['account_binding'],
                            'collected_at':today()+'T08:00:00+08:00'}
        return deepcopy(rec)
    def until(predicate,label):
        end=time.monotonic()+35
        while not predicate() and time.monotonic()<end:QTest.qWait(20)
        require(bool(predicate()),label+' · '+root.message[:140])
    def idle():return manager.reader is None and not root.worker and not root.queued
    def entry():return next(r for r in q.entries() if r['id']==rid)
    def settled():return idle() and entry()['state'] not in ('CLAIMED','QUEUED')
    def capture(title,state):
        panel.refresh_collections()
        def index():
            return next((i for i,r in enumerate(panel.collect_rows) if r[4]==rid and r[2]==state),None)
        until(lambda:index() is not None and not panel.collect_filter.session.pending,title+' · '+state)
        i=index();panel.collect_runs.selectRow(i);QTest.qWait(60)
        detail=panel.collect_rows[i][3]
        snapshots.append({'title':title,'run':rid,'state':state,'detail':detail,'epoch':entry()['epoch']})
        require(panel.grab().save(str(out/(title+'.png'))),title+'已留图')
        return detail
    def click(title):
        btn,=[b for b in panel.findChildren(QPushButton) if b.text()==title and b.isVisible()]
        require(btn.isEnabled(),title+'可操作')
        btn.click()
    def save():
        (out/'recovery.json').write_text(json.dumps({'synthetic':True,'platform_calls':0,'simulated':events,
            'screens':snapshots,'runs':q.entries(),'message':root.message,'manager':manager.status.text()},
            ensure_ascii=False,indent=2),'utf8')
    manager.timer.stop();win.timed_workbench.timer.stop()
    poll=manager.poll
    try:
        until(idle,'队列可用')
        panel=win.timed_workbench.open();panel.tabs.setCurrentIndex(2)
        require(manager.owner,'隔离工作台持有调度权')
        with patch.object(stockout_hub_worker,'serve',_worker),patch.object(Bridge,'request',rpc):
            for i,case in enumerate(('deadline','operator')):
                slot=today()+f'T01:0{i}:00+08:00';trigger='schedule:'+slot+':'+case
                rid=uuid4().hex
                row=create(journal,preview(settings,'store',[]),trigger=trigger,run_id=rid,planned_at=slot)
                journal.change(rid,external={'catalogs_frozen':True},catalogs=store['catalogs'])
                q.accept_workbench(rid,rid,slot,now(),{'mode':'store','warehouses':[],'trigger':trigger},
                                   {'plan':'night','retry':True})
                # Hold only the immediate follow-up wake while capturing the first state.
                with patch.object(manager,'poll'):
                    poll()
                    until(lambda:len(records)==i+1,'原任务已受理')
                    if case=='operator':
                        capture('03-运行中','执行中')
                        click('暂停本次')
                    until(settled,'首次处理落账')
                info=entry()
                if case=='deadline':
                    require(info['state']=='REVIEW' and journal.run(rid)['state']=='REVIEW','超时单进入待核而非人工暂停')
                    detail=capture('01-等待原任务补跑','待自动补跑')
                    require('整批安全时限' in detail and '原任务' in detail and '已取件' in detail,'显示等待超时和恢复依据')
                else:
                    require(info['state']=='PAUSED' and journal.run(rid)['state']=='PAUSED','人工暂停双端持久化')
                    q.recover();poll()
                    until(idle,'重查队列')
                    require(entry()['state']=='PAUSED' and not q.workbench_candidates(manager.repo.clock()),'保持人工暂停')
                    capture('04-人工暂停','已暂停')
                    click('继续原运行')
                # A refresh may still own a read slot on the first tick. Allow the
                # normal 2-second scheduler to run, just as it does in production.
                manager.timer.start()
                poll()
                until(lambda:settled() and entry()['state']=='COMPLETE','原任务恢复完成')
                manager.timer.stop()
                require(entry()['state']=='COMPLETE' and journal.run(rid)['state']=='COMPLETE','原任务完成并登记')
                require(bool(entry().get('dispatch_retry'))==(case=='deadline'),'自动补跑与手工继续分开')
                capture('02-自动补跑完成' if not i else '05-主动继续完成','已完成')
                require(row['store_run']==journal.run(rid)['store_run'],'原门店分析任务号未变')
            require(len(records)==2,'两次业务运行各有一条命令')
            for cid in records:
                actions=[e['action'] for e in events if e['id']==cid]
                require(actions.count('reserve')==actions.count('pause')==actions.count('resume')==1
                        and 'status' in actions[actions.index('pause')+1:actions.index('resume')],'同号先查后续，未重复提交')
    finally:save()
