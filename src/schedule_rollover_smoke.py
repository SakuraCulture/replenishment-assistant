"""Two offline Windows launches across a simulated year change and an independent receipt."""
from __future__ import annotations

import copy
import json
import time
import traceback
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from PySide6.QtCore import QPoint,QTimer,Qt
from PySide6.QtTest import QTest

from aoxiang_directory import atomic_json
from operating_schedule_smoke import configure,verify
from scheduled_smoke import ControlledCollection, RetryPlatforms, fixture
import scheduled_replenishment as sr
from version_info import diagnostic


class AfterMidnight(ControlledCollection):
    def request(self, action, **values):
        if action!='collection.retry_selected':
            if action=='reserve' and self.receipt is not None:
                raise AssertionError('已登记回执不得重新派发')
            return super().request(action,**values)
        assert self.receipt['id']==values['command_id'] and self.receipt['sequence']==values['sequence']
        assert values['indices']==[27,28] and not self.scopes
        self.scopes.append(values)
        accepted, pending=self.receipt['items'][-2:]
        assert accepted['task_id']=='original-R28' and pending.get('task_id') is None
        self.queries.append([self.accepted,accepted['task_id']])
        self.succeed(accepted)
        pending.update(state='FAILED',error=dict(code='NEW_DAY_REQUIRED',message='未提交项已跨日'))
        self.receipt['sequence']+=1
        return copy.deepcopy(self.receipt)


class Offline(RetryPlatforms):
    def check_saved(self, basis, *args, **kwargs):
        if len(basis['plan']['stores'])==1:
            raise ValueError('次日独立取数在隔离副本暂停，等待核实')
        return super().check_saved(basis,*args,**kwargs)


def run(app,win,root,second):
    mode='after' if second else 'before'
    report=dict(passed=False,version=diagnostic(),checks=[],live_platform=False)
    manager=win.scheduled
    repo=manager.repo
    location=root/'user'
    def read(name):
        return json.loads((root/name).read_text('utf-8'))
    def require(test,message):
        if not test:raise AssertionError(message)
        report['checks'].append(message)
    def wait(test,seconds=210):
        stop=time.monotonic()+seconds
        while not test():
            if time.monotonic()>stop:raise TimeoutError(manager.status.text())
            QTest.qWait(35)
    def visit(rid, label):
        manager.open_history()
        dlg=manager.dialog
        dlg.tabs.setCurrentIndex(1)
        wait(lambda:not dlg.worker)
        dlg.refresh()
        wait(lambda:not dlg.worker)
        dlg.select_run(rid)
        wait(lambda:not dlg.worker and dlg.current==rid)
        dlg.stores.scrollToBottom()
        QTest.qWait(200)
        assert dlg.grab().save(str(root/(label+'.png')))
        return dlg
    def execute():
        manager.timer.stop()
        manager.trigger_stop.set()
        if manager.trigger_thread:manager.trigger_thread.join(3)
        for owner in (win.timed_workbench,win.jst_generator,win.aoxiang_workflows):
            owner.timer.stop()
        wait(lambda:not manager.reader and not manager.worker)
        win.job_dirty=True
        first=datetime(2025,12,31,23,58,0,tzinfo=sr.TZ)
        when=[first+timedelta(minutes=5) if second else first]
        repo.clock=manager.dispatch.clock=manager.dispatch.plans.clock=lambda:when[0]
        report['clock']=when[0].isoformat()
        codes=tuple(f'R{i:02d}' for i in range(1,30))
        if second:
            old=read('before.json')
            manifest=old['manifest']
            catalogs={}
        else:
            plan,catalogs,manifest=fixture(location,codes,'跨年取数原单')
        client=AfterMidnight(location/'aoxiang',manifest)
        client.collected=(first+timedelta(minutes=1)).isoformat()
        activity={'calls':[],'warehouse_reads':[]}
        manager.platform=lambda cancel:Offline(repo,catalogs,manifest,cancel,activity,client)
        if not second:
            configure(location,client)
            task=dict(id='restock',name='跨年取数原单',kind='restock',enabled=True,retry=False,
                      presets={str(first.weekday()):plan},template={'workers':2})
            manager.dispatch.plans.save(dict(name='跨年定时安排',enabled=True,kind='once',date='2025-12-31',
                                             time='23:59',start='restock',tasks=[task]))
            desk=win.timed_workbench.open()
            when[0]+=timedelta(minutes=1)
            manager.dispatch.plans.due()
            manager.timer.start()
            manager.poll()
            wait(lambda:repo.list()['items'] and not manager.worker and repo.list()['items'][0]['state']=='REVIEW')
            desk.close()
            current,=repo.list()['items']
            rid=current['id']
            dlg=visit(rid,'01-年末未完')
        else:
            rid=old['run_id']
            client.receipt=old['receipt']
            dlg=visit(rid,'02-次日原记录')
            current=repo.get(rid)
            require(current['day']=='2025-12-31' and len(current['stores'])==29,'重开保留年末业务日')
            sales=repo.value(rid,'sales')
            require(not any(Path(x['file']).exists() for x in sales['files']),'旧批已完成下载全数隔离')
            require(read('challenge.json')['dataset'] not in old['versions'].values(),'次日另有同店建议，保持为独立版本')
            for index in (27,28):
                item=dlg.stores.item(index,0)
                dlg.stores.scrollToItem(item)
                QTest.qWait(65)
                rect=dlg.stores.visualItemRect(item)
                QTest.mouseClick(dlg.stores.viewport(),Qt.MouseButton.LeftButton,
                                 pos=QPoint(rect.left()+8,rect.center().y()))
            require(dlg.checked_stores=={'R28','R29'},'只核实原已受理及未轮到两店')
            action=dlg.run_actions['重试所选失败门店']
            require(action.isVisible() and action.isEnabled(),'沿原任务重试入口可操作')
            manager.timer.start()
            QTest.mouseClick(action,Qt.MouseButton.LeftButton)
            wait(lambda:repo.get(rid)['state']=='REVIEW' and not manager.worker and repo.get(rid)['epoch']>current['epoch'])
            current=repo.get(rid)
            wait(lambda:not manager.reader)
            dlg=visit(rid,'03-年末原号接回')
        files=repo.value(rid,'sales')['files']
        versions=verify(repo,rid,files,require)
        results={s:sr.signature(repo.value(rid,'result:'+s)) for s in versions}
        require(all(t['operating']['ref']['day']==current['day'] for t in files),'每店绑定均为原业务日')
        report.update(run_id=rid,run=current,results=results,versions=versions,receipt=client.receipt,
                      calls=activity,submits=client.submits,queries=client.queries,manifest=manifest)
        if not second:
            require(len(results)==25 and len(client.submits)==28,'已完成25，3店已有平台动作，1店未派发')
            require('本轮未取数' in current['stores'][-1]['message'],'未轮到的店明确显示本轮未取数')
        else:
            require(old['versions'].items()<=versions.items() and old['results'].items()<=results.items(),
                    '原25店结果和采用版本完全相同')
            require(len(results)==26 and client.queries==[['R28','original-R28']] and not client.submits,
                    '只核原R28，跨日零新派发')
            require(len(client.scopes)==1 and current['external']==old['run']['external'],'同一个原号，仅核实一次')
            later=repo.get(current['observation_steps']['2026-01-01'])
            report['later']=later
            require(later['rollover_from']==rid and later['day']=='2026-01-01'
                    and later['schedule']['observation_scope']==['R29'] and not later['external'],
                    '仅未派发店单独登记次日任务，保留原运行关联')
            require(current['stores'][-1]['state']=='TRANSFERRED' and not repo.value(rid,'result:R29'),
                    '未轮到店在原日无结果')
            require('R29' not in dlg.retryable_stores(current) and '本轮未取数' in dlg.stores.item(28,4).text(),
                    '转到次日的店不再冒充可重试失败店')
        dlg.close()
    def start():
        try:
            with patch('scheduled_platforms.stamp',lambda:repo.clock()):
                execute()
            report['passed']=True
        except Exception:
            report['error']=traceback.format_exc()
            (app.activeModalWidget() or manager.dialog or win).grab().save(str(root/(mode+'-failure.png')))
        finally:
            report['runs']=repo.list()['items']
            atomic_json(root/(mode+'.json'),report)
            if manager.dialog:manager.dialog.close()
            win.job_dirty=False
            win._discard_close=True
            app.setQuitOnLastWindowClosed(True)
            win.close()
            QTimer.singleShot(15000,app,lambda:app.exit(2))
    QTimer.singleShot(300,start)
