"""Opt-in frozen workbench regression. Offline, synthetic transports only."""
import json
import os
from pathlib import Path
import sys
import threading
import time
import traceback

from PySide6.QtCore import QEventLoop, QTimer
from PySide6.QtWidgets import QApplication, QLabel, QDialog
from browser_startup_fixture import AxFixture, JstFixture
from browser_startup_smoke import signature
from browser_startup_ui import start_application_connections
from version_info import diagnostic


def original_task_replay(out, check):
    """Synthetic receipts; count *requests* before any platform-side deduplication."""
    from aoxiang_client import ComponentError
    from aoxiang_workflows import Workflows
    from aoxiang_workflow_runner import Runner
    from unittest.mock import patch
    import copy
    now=[1000]
    work=Workflows(out/'original-tasks',clock=lambda:now[0])
    ids=[f'X{i:02d}' for i in range(21)]
    batch=work.prepare([dict(oid=p,day='2026-12-21',store=p,name='隔离店'+p,number='BH-'+p,
                             warehouse=('山东仓' if n%2 else '河北仓'),revision=1,current_revision=1,
                             digest='a'*64,visibility_token='visible') for n,p in enumerate(ids)])
    for n,p in enumerate(ids):
        work.update(batch['id'],position=n,changes={'state':'PREPARED','package':{'id':p}})
    ready=work.update(batch['id'],state='READY')
    job=work.upload(batch['id'],list(range(len(ids))),ready['sequence'])
    calls=[]
    class Platform:
        def __init__(self):
            self.records={p:dict(id=p,state='RESERVED',uploadAttempted=False,taskId=None,active=False) for p in ids}
            self.dropped=False
        def request(self,action,**values):
            if action=='configuration':return {'purchase_pipeline':True}
            p=values['purchase_id'];r=self.records[p]
            calls.append([action,p,values.get('expected_task_id')])
            if action=='purchase.status':
                if p=='X00' and r['uploadAttempted'] and not self.dropped:
                    self.dropped=True
                    raise ComponentError('COMPONENT_EXITED','仅首次原状态查询断开')
            elif action=='purchase.submit':
                if r['uploadAttempted']:raise AssertionError('重复上传 '+p)
                r.update(uploadAttempted=True,state='ACCEPTED',taskId='T-'+p)
                if p=='X20':
                    r.update(taskId=None,state='NEEDS_REVIEW')
                if p in ('X00','X01','X20'):raise ComponentError('RESPONSE_UNKNOWN','模拟回执丢失')
            elif action=='purchase.start':
                assert values['expected_task_id']==r['taskId'] and r['taskId']=='T-'+p
                if p=='X02' and calls.count(calls[-1])==1:raise ComponentError('COMPONENT_DISCONNECTED','模拟核对时中断')
                r.update(state='BOUND',binding={'orderId':'PO-'+p})
            else:raise AssertionError(action)
            return copy.deepcopy(r)
    platform=Platform()
    with patch('aoxiang_upload_pipeline.require_orders'),patch('aoxiang_upload_pipeline.validate_for_upload'),patch('aoxiang_upload_pipeline.Directory'):
        for turn in range(4):
            work=Workflows(out/'original-tasks',clock=lambda:now[0])
            result=Runner(work,platform,out,out/'unused.sqlite3',cancel=threading.Event(),delay=.001).run(job['id'])
            if result['state']!='QUEUED':break
            now[0]=result['next_poll_at']
    rows=[]
    for i in result['items']:
        p=i['package']['id']
        rows.append({'id':p,'state':i['state'],'uploads':calls.count(['purchase.submit',p,None]),
                     'order':((i.get('result') or {}).get('binding') or {}).get('orderId'),
                     'checks':[task for op,key,task in calls if op=='purchase.start' and key==p]})
    (out/'original-results.json').write_text(json.dumps({'orders':rows,'calls':calls},indent=2),encoding='utf8')
    check(len(rows)==21 and all(r['uploads']==1 for r in rows),'21 张模拟双仓单，逐张统计原始提交请求，均仅 1 次')
    check(all(r['order']=='PO-'+r['id'] and r['state']=='BOUND' and r['checks'] and
              set(r['checks'])=={'T-'+r['id']} for r in rows if r['id']!='X20'),'20 张唯一受理号逐单一致，断线后仅查原任务')
    check(any(r['id']=='X20' and r['state']=='REVIEW' and not r['order'] and not r['checks'] for r in rows),
          '1 张缺少唯一受理号，保留待核，无补传')
    check(turn>0 and platform.dropped,'回执丢失且首次查回中断，按原批次持久化接续')


def start_smoke(app, win, args):
    out=Path(args[0]).resolve()
    marker=json.loads((out/'synthetic.json').read_text(encoding='utf8'))
    if (marker.get('synthetic') is not True or marker.get('live_platform') is not False or
            Path(os.environ.get('REPLENISHMENT_DATA_DIR','')).resolve()!=out/'settings' or
            win.work_repository.path.resolve()!=out/'settings/workbench.sqlite3' or
            (out/'settings/aoxiang/component-state/config/machine.binding.json').exists()):
        raise ValueError('仅可使用未绑定的隔离资料')
    seconds=int(args[1]) if len(args)>1 else 0
    app.setQuitOnLastWindowClosed(False)
    startup=win.browser_startup
    manager=win.aoxiang_workflows
    bar=win.browser_status
    checks=[]
    events=[]
    started=time.monotonic()

    def wait(predicate,timeout=20):
        until=time.monotonic()+timeout
        while not predicate() and time.monotonic()<until:
            loop=QEventLoop();QTimer.singleShot(25,loop.quit);loop.exec()
        if not predicate():
            raise TimeoutError(str((bar.labels['翱象'].text(),startup.records.get('翱象',{}).get('state'),checks[-2:])))

    def check(condition,text):
        if not condition:raise AssertionError(text)
        checks.append(text)
        events.append({'s':round(time.monotonic()-started,3),'check':text,'footer':bar.labels['翱象'].text()})
        (out/'trace.json').write_text(json.dumps(events,ensure_ascii=False,indent=2),encoding='utf8')

    class AX(AxFixture):
        def __init__(self):
            super().__init__()
            self.starts=self.exits=self.restores=self.health=0
            self.fault=None
            self.deny=None
            self.hold=False
            self.entered=threading.Event()

        def start(self):
            self.starts+=1
            return super().start()

        def close(self,timeout=.5):
            self.exits+=1
            return super().close(timeout)

        def request(self,action,**values):
            if action=='session.health':
                self.health+=1
                if self.fault:return {'state':'DISCONNECTED','reason':self.fault,'login_state':'VERIFIED'}
                return {'state':'CONNECTED','login_state':'VERIFIED'}
            if action=='configuration':
                return {'configured':True,'enabled':True,'login_policy':'current_edge'}
            if action=='setup.restore_login':
                self.restores+=1
                if self.deny:
                    return {'id':'offline','state':'FAILED','error':{'code':self.deny,'message':'请检查原商家及许可'}}
                self.fault=None
            if action=='setup.check_login' and self.hold:
                self.entered.set()
                return {'id':'handoff','state':'RUNNING'}
            if action=='setup.status' and values.get('setup_id')=='handoff':
                return {'id':'handoff','state':'RUNNING' if self.hold else 'VERIFIED'}
            return super().request(action,**values)

    def run():
        ax=AX();jst=JstFixture();report={'passed':False,**diagnostic(),'frozen':bool(getattr(sys,'frozen',False)),
          'live_platform':False,'checks':checks,'requested_seconds':seconds}
        def settled():
            return not startup.workers and not bar.workers
        def ready():
            return settled() and '登录已核验' in bar.labels['翱象'].text()
        def poll():
            wait(settled);bar.refresh();wait(settled)
        def fail(reason):
            wait(settled);ax.fault=reason;poll()
            check('等待恢复' in bar.labels['翱象'].text(),reason+' 断线不沿用旧登录绿灯')
        def snap(name):
            win.grab().save(str(out/(name+'.png')))
        try:
            win.jst_generator.timer.stop();manager.timer.stop();win.scheduled.timer.stop()
            wait(lambda:not win.jst_generator.worker and settled())
            owner=manager.session
            if owner.client or win.catalog_sessions.session.client:raise ValueError('禁止使用已连接实例')
            owner.factory=lambda:ax;win.catalog_sessions.session.factory=lambda _:jst
            before=signature(win.work_repository.path)
            start_application_connections(win,['补货助手.exe'])
            wait(settled);poll();wait(ready);win.resize(1250,820)
            check(ax.starts==1,'隔离工作台启动核验');snap('01-ready')
            from aoxiang_current_login import current_configuration
            from runtime_support import Cancelled
            result=[]
            token=manager.gate.claim_background()
            if not token:raise RuntimeError('未取得隔离后台连接')
            ax.hold=True
            def handoff():
                lease=owner.lease()
                try:
                    lease.start();current_configuration(lease,cancel=token)
                except Cancelled:
                    result.append('yield')
                finally:
                    while not lease.close():time.sleep(.02)
                    manager.gate.release_background(token)
            thread=threading.Thread(target=handoff,daemon=True);thread.start()
            wait(ax.entered.is_set)
            ticket=manager.gate.request_foreground()
            try:
                time.sleep(.02);ax.hold=False;wait(lambda:not thread.is_alive())
                front=owner.lease(ticket);front.start();front.request('configuration');front.close()
            finally:
                ticket.release()
            check(result==['yield'] and not ax.stopped and ax.exits==0 and ax.starts==1,'后台登录核验向人工操作交接，复用原组件，无取消或重启')
            fail('JOB_PAGE_CLOSED');snap('02-wait')
            wait(ready)
            check(ax.restores==1 and ax.exits==0,'原页面丢失后自动恢复，未关闭共享组件')
            fail('EDGE_DISCONNECTED');wait(ready)
            check(ax.restores==2 and ax.starts==1,'浏览器通道中断后自动复核原绑定')
            ax.running=False;poll();wait(ready)
            check(ax.starts==2 and ax.restores==3,'组件退出后只恢复一次，未重复启动')
            ax.deny='WRONG_IDENTITY';fail('EDGE_DISCONNECTED')
            wait(lambda:settled() and '账号不符' in bar.labels['翱象'].text())
            count=ax.restores;poll()
            check(ax.restores==count and startup.recovery.due is None,'商家不符，停在人工核对，不接管新账号')
            status=[]
            def inspect():
                dialog=QApplication.activeModalWidget()
                if isinstance(dialog,QDialog):
                    status.append(' '.join(x.text() for x in dialog.findChildren(QLabel)))
                    dialog.grab().save(str(out/'03-identity.png'));dialog.accept()
            QTimer.singleShot(700,inspect);bar.labels['翱象'].click()
            check(status and 'WRONG_IDENTITY' in status[0],'通过底栏直接查看连接原因和处置入口')
            ax.deny=None;ax.fault=None;startup.retry(['翱象']);wait(ready);snap('04-repaired')
            original_task_replay(out,check)
            if seconds:
                began=time.monotonic()
                for i,pct in enumerate((.12,.51,.86)):
                    wait(lambda:time.monotonic()-began>=seconds*pct,seconds+10)
                    count=ax.restores
                    fail('EDGE_DISCONNECTED' if i==1 else 'JOB_PAGE_CLOSED');wait(ready)
                    check(ax.restores==count+1,f'持续运行故障 {i+1} 自动恢复一次')
                wait(lambda:time.monotonic()-began>=seconds,seconds+10)
                report['soak_seconds']=round(time.monotonic()-began,2)
                check(ax.health>=seconds//5 and ax.starts==2 and ax.exits==1,'定时观察持续运行，空闲不回收连接')
            check(signature(win.work_repository.path)==before,'连接检查前后业务表内容一致')
            check(all(a in {'setup.check_login','setup.restore_login','setup.status','session.release'} for a,v in ax.calls),
                  '连接恢复没有任何业务派发')
            snap('05-final')
            report['passed']=True
        except Exception:
            report['error']=traceback.format_exc()
        finally:
            report.update(host_starts=ax.starts,host_exits=ax.exits,health_reads=ax.health,restore_checks=ax.restores,
                          elapsed_s=round(time.monotonic()-started,3))
            (out/'report.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf8')
            ax.hold=False;startup.prepare_close();bar.prepare_close();wait(settled)
            win._discard_close=True;win.close();QTimer.singleShot(300,lambda:app.exit(0 if report['passed'] else 1))
    QTimer.singleShot(200,run)
