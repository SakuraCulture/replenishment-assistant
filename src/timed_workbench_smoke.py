"""Isolated Windows UI acceptance of the common timed plan and dispatch."""
from datetime import datetime,timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import sys
import traceback

from PySide6.QtCore import QTimer
from PySide6.QtTest import QTest

from joint_export_smoke import isolated,press,write


def exercise(app,win,root):
    from replenishment_plans import Repository
    from scheduled_replenishment import TZ
    from store_parameter_import import base
    from timed_task_plan_ui import ScheduleEditor,TaskSettings

    manager=win.timed_workbench
    scheduled=win.scheduled
    scheduled.trigger_stop.set()
    if scheduled.trigger_thread:
        scheduled.trigger_thread.join()
    manager.timer.stop()
    clock=[datetime(2026,11,30,6,29,tzinfo=TZ)]
    scheduled.repo.clock=scheduled.dispatch.clock=scheduled.dispatch.plans.clock=manager.repo.clock=lambda:clock[0]
    repository=Repository(win.work_repository.path)
    presets=[repository.save({'name':name,'stores':[{'code':code,'name':code} for code in codes],
                              'config':base()['preset']['config'],'parameter_fields':[]})
             for name,codes in [('周一预案',['A']),('周二预案',['B','C'])]]
    window=manager.open()
    assert window.tabs.tabText(window.tabs.currentIndex())=='执行计划'
    panel=window.plan_panel
    errors=[]
    seen=set()

    def configure():
        modal=app.activeModalWidget()
        try:
            if isinstance(modal,ScheduleEditor) and 'plan' not in seen:
                seen.add('plan')
                modal.name.setText('工作台验收')
                modal.days[0].setChecked(True);modal.days[1].setChecked(True)
                for day in modal.days[2:]:day.setChecked(False)
                modal.add_selector.setCurrentIndex(modal.add_selector.findData('stockout'))
                QTimer.singleShot(40,configure)
                press(modal,'添加任务')
                modal.add_selector.setCurrentIndex(modal.add_selector.findData('restock'))
                QTimer.singleShot(40,configure)
                press(modal,'添加任务')
                modal.list.setCurrentRow(1)
                press(modal,'上移')
                modal.start.setCurrentIndex(0)
                contents=[[modal.preview.item(i,j).text() for j in range(5)]
                          for i in range(modal.preview.rowCount())]
                assert [row[1] for row in contents[:4]]==['日常补货','缺货率','日常补货','缺货率'],contents
                assert '1 店' in contents[0][2] and '2 店' in contents[2][2],contents
                modal.grab().save(str(root/'任务清单与预览.png'))
                press(modal,'保存并启用')
            elif isinstance(modal,TaskSettings):
                if modal.task['kind']=='stockout':
                    modal.mode.setCurrentIndex(modal.mode.findData('warehouse'))
                    modal.retry.setChecked(True)
                else:
                    for selector,preset in zip(modal.days,presets):
                        selector.setCurrentIndex(selector.findData(preset['id']))
                press(modal,'确定')
        except Exception:
            errors.append(traceback.format_exc())
            if modal:modal.reject()

    timer=QTimer(win);timer.setInterval(20);timer.timeout.connect(configure);timer.start()
    try:
        press(panel,'新建计划')
    finally:
        timer.stop()
    assert not errors,errors
    plans=scheduled.dispatch.plans.specs()
    assert len(plans)==1 and plans[0]['tasks'][1]['retry']
    window.grab().save(str(root/'执行计划.png'))
    clock[0]+=timedelta(minutes=1)
    with patch.object(scheduled,'poll'):
        scheduled.dispatch.plans.due()
        scheduled.dispatch.recover_and_handoff(manager.repo)
        with patch.object(scheduled.dispatch,'prepare_restock',side_effect=ValueError('缺山东仓当天资料')), \
             patch.object(scheduled.dispatch,'prepare_stockout',return_value={}):
            ready=scheduled.dispatch.ready(manager.repo,manager.backend,None)
        assert ready and ready[0]=='stockout' and not ready[-1]
        held=scheduled.repo.list(limit=5)['items'][0]
        assert held['epoch']==0 and held['state']=='WAITING' and '缺山东仓' in held['message']
        queue=scheduled.dispatch.queue
        claim=queue.claim(clock[0],rid=ready[1]['id'])
        queue.finish(claim['id'],claim['epoch'],'PARTIAL','受控采集失败')
        clock[0]+=timedelta(days=1)
        scheduled.dispatch.plans.due()
        scheduled.dispatch.recover_and_handoff(manager.repo)
        with patch.object(scheduled.dispatch,'prepare_restock',return_value={}), \
             patch.object(scheduled.dispatch,'prepare_stockout',return_value={}):
            pending=scheduled.dispatch.ready(manager.repo,manager.backend,None)
        assert pending[0]=='restock' and not pending[-1]
        restocks=sorted(scheduled.repo.list(limit=5)['items'],key=lambda row:row['planned_day'])
        assert [len(row['schedule']['stores']) for row in restocks]==[1,2]
        from timed_task_dispatch import Dispatch
        restarted=Dispatch(scheduled.repo)
        restarted.plans.due()
        restarted.recover_and_handoff(manager.repo)
        assert [row['id'] for row in sorted(scheduled.repo.list(limit=5)['items'],key=lambda row:row['planned_day'])]==[r['id'] for r in restocks]
        window.tabs.setCurrentIndex(2)
        window.refresh_collections()
        QTest.qWait(70)
        window.grab().save(str(root/'前置等待与待补跑.png'))
    return {'计划':plans[0]['name'],'周一与周二':[len(row['schedule']['stores']) for row in restocks],
            '等待先于认领':{'id':held['id'],'epoch':held['epoch'],'message':held['message']},
            '待补跑原号':claim['id'],'正常作业优先':pending[1]['id'],
            '重开后原编号':[row['id'] for row in restocks],'platform_requests':0}


def start_smoke(app,win,args):
    root=Path(args[0]).resolve()
    isolated(win,root)
    def run():
        from version_info import diagnostic
        output={'passed':False,'frozen':bool(getattr(sys,'frozen',False)),'version':diagnostic()}
        try:
            output.update(passed=True,actual=exercise(app,win,root))
        except Exception:
            output.update(passed=False,error=traceback.format_exc())
        finally:
            write(root/'report.json',output)
            win.job_dirty=False;win._discard_close=True;win.close()
            QTimer.singleShot(300,lambda:app.exit(0 if output['passed'] else 1))
    app.setQuitOnLastWindowClosed(False)
    QTimer.singleShot(300,run)
