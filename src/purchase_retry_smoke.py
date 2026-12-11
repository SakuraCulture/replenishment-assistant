"""Exercise the Windows batch UI and real queue with a closed synthetic platform."""
import copy
import json
import os
import sqlite3
import time
import traceback
from collections import Counter
from contextlib import ExitStack, closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PySide6.QtCore import QTimer, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QWidget

from version_info import diagnostic


def start_smoke(app, win, args):
    out = Path(args[0]).resolve()
    fixture = json.loads((out/'fixture.json').read_text('utf-8'))
    if fixture != {'synthetic': True, 'live_platform': False} or Path(os.environ['REPLENISHMENT_DATA_DIR']).resolve() != out/'settings':
        raise ValueError('Requires isolated synthetic settings')

    def exercise():
        from aoxiang_workflow_ui import Manager, QueueDialog

        report = {'passed': False, **diagnostic(), **fixture}
        checks, beats = [], []
        manager = dialog = None
        timer = QTimer()
        timer.timeout.connect(lambda: beats.append(time.monotonic()))
        timer.start(25)
        clock = [time.time()]
        records, submissions, verifications, prechecks = {}, Counter(), Counter(), Counter()
        lock = {'code': 'ERR_SQLITE_ERROR', 'message': 'database is locked'}

        def require(condition, label):
            if not condition:
                raise AssertionError(label)
            checks.append(label)

        def wait(predicate, seconds=20):
            until = time.monotonic() + seconds
            while not predicate() and time.monotonic() < until:
                app.processEvents()
                time.sleep(.01)
            if not predicate():
                raise TimeoutError('Isolated queue condition timed out')

        class Platform:
            def __init__(self, *_):
                self.running = False

            def start(self):
                self.running = True

            def close(self, timeout):
                self.running = False
                return True

            def request(self, action, **values):
                if action == 'configuration':
                    return {'purchase_pipeline': True}
                if action == 'session.release':
                    return {'idle': True}
                pid = values['purchase_id']
                record = records[pid]
                n = int(pid.split('-')[-1])
                if action == 'purchase.status':
                    return copy.deepcopy(record)
                if action == 'purchase.submit':
                    assert not record['uploadAttempted'], 'One native upload per durable package'
                    if n == 27 and record['state'] == 'RESERVED':
                        record.update(state='FAILED_PRECHECK', error=lock)
                        return {}
                    submissions[pid] += 1
                    record.update(state='ACCEPTED', uploadAttempted=True, taskId='TASK-'+pid, error=None)
                    if n == 30:
                        record.update(state='NEEDS_REVIEW', taskId=None,
                                      error={'code':'SUBMISSION_UNKNOWN', 'message':'合成无回执'})
                    return {}
                if action == 'purchase.start':
                    assert record['uploadAttempted'] and values['expected_task_id'] == record['taskId']
                    verifications[pid] += 1
                    if n in (28, 29):
                        kind = 'failed' if n == 28 else 'partial'
                        code = 'IMPORT_TASK_FAILED' if n == 28 else 'IMPORT_TASK_PARTIAL'
                        record.update(state='NEEDS_REVIEW', error={'code':code,'message':'平台原导入终态'},
                                      importResult={'taskId':record['taskId'], 'kind':kind, 'errorCode':code,
                                                    'successCount':int(n==29), 'failCount':2-int(n==29)})
                        return {}
                    if verifications[pid] == 1:
                        error = (lock if 14 <= n <= 18 else {'code':'TASK_PENDING','message':'原任务处理中'}
                                 if 19 <= n <= 22 else {'code':'TASK_NOT_FOUND','message':'原任务暂未查到'}
                                 if n == 23 else {'code':'PURCHASE_NOT_UNIQUE','message':'采购单暂未出现','details':{'orderIds':[]}}
                                 if n == 24 else {'code':'SUBMISSION_UNKNOWN','message':'原单主表导出缺回执',
                                                   'details':{'sourceId':'D16','runId':'QA-EXPORT'}} if n == 25 else None)
                        if error:
                            record.update(state='NEEDS_REVIEW', error=error)
                            return {}
                    record.update(state='BOUND', binding={'orderId':'PO-'+pid,'status':'待提交'}, error=None)
                    return {}
                raise AssertionError('Unexpected platform action '+action)

        def validate(path, package, configuration, suppliers, *, cancel):
            pid = package['id']
            prechecks[pid] += 1
            if pid == 'purchase-26' and prechecks[pid] == 1:
                raise sqlite3.OperationalError('database is locked')

        try:
            win.auto_check.stop()
            win.jst_generator.stopped = True
            win.jst_generator.timer.stop()
            win.aoxiang_workflows.stopping = True
            win.aoxiang_workflows.timer.stop()
            host = QWidget(win)
            host.closing = False
            host.repository = SimpleNamespace(folder=out/'queue')
            host.work_repository = SimpleNamespace(path=out/'business.sqlite3')
            heads = [dict(oid='QA-'+str(n), store='QA-'+str(n), warehouse='河北仓', name='测试门店 '+str(n+1),
                          day=win.job_day, number=f'BH-QA-{n+1:02}', revision=1, current_revision=1,
                          digest='0'*64, visibility_token=None) for n in range(31)]
            with closing(sqlite3.connect(host.work_repository.path)) as db, db:
                db.execute("CREATE TABLE normal_orders(oid TEXT PRIMARY KEY,day TEXT,store TEXT,kind TEXT DEFAULT 'normal_model')")
                db.executemany('INSERT INTO normal_orders(oid,day,store) VALUES(?,?,?)',
                               [(h['oid'],h['day'],h['store']) for h in heads])
            manager = Manager(host, client_factory=Platform)
            manager.store.clock = lambda: clock[0]
            manager.timer.setInterval(100)
            preview = manager.store.prepare(heads)
            for n in range(len(heads)):
                pid = 'purchase-'+str(n)
                manager.store.update(preview['id'], position=n, changes={
                    'state':'PREPARED', 'package':{'id':pid}, 'summary':{'quantity':12,'amount':'100.00'}})
                records[pid] = {'id':pid, 'state':'RESERVED', 'uploadAttempted':False, 'active':False}
            preview = manager.store.update(preview['id'], state='READY')
            with ExitStack() as resources:
                resources.enter_context(patch('aoxiang_upload_pipeline.validate_for_upload', side_effect=validate))
                dialog = QueueDialog(host, manager, preview['id'])
                dialog.resize(1400, 850)
                dialog.show()
                QTest.mouseClick(dialog.select_all_btn, Qt.MouseButton.LeftButton)
                require(dialog.upload_btn.isEnabled(), '31 张预览可从实际界面勾选确认')
                QTest.mouseClick(dialog.upload_btn, Qt.MouseButton.LeftButton)
                job_id = dialog.id
                require(job_id != preview['id'], '确认按钮建立原上传批次')
                read = lambda: manager.store.get(job_id)
                wait(lambda: manager.worker is None and read()['state']=='QUEUED', seconds=55)
                first = read()
                require(sum(i['state']=='BOUND' for i in first['items'])==14,
                        '31 单首轮中，14 单已关联，临时异常未阻塞其他订单')
                require(first['items'][14]['purchase_retry']['mode']=='verify' and manager.gate.background is None,
                        '有受理号的数据库锁定项排队再查原单，等待时会话已释放')
                dialog.refresh()
                dialog.table.scrollToItem(dialog.table.item(14,4))
                require(dialog.table.item(14,4).text()=='等待自动核对' and '本地资料暂被占用' in dialog.table.item(14,7).text(),
                        '界面提示自动核对及数据库占用原因')
                dialog.grab().save(str(out/'01-采购批次等待自动核对.png'))
                dialog.accept()
                dialog.deleteLater()
                dialog = None
                wait(lambda: len(beats)>3)
                for _ in range(4):
                    pending = read()
                    if pending['state'] != 'QUEUED':
                        break
                    clock[0] = pending['next_poll_at']
                    wait(lambda: manager.worker is None and read()['sequence']!=pending['sequence'])
                after = read()
                require(after['state']=='COMPLETED_WITH_ERRORS' and sum(i['state']=='BOUND' for i in after['items'])==28,
                        '关闭批次窗口后，14 单可恢复异常由后台继续并完成关联')
                require(after['items'][:14]==first['items'][:14], '首轮成功项逐字段保留')
                require(set(submissions.values())=={1} and len(submissions)==31,
                        '所有采购意图只越过一次模拟上传边界')
                require([i['error']['code'] for i in after['items'][28:]]==
                        ['IMPORT_TASK_FAILED','IMPORT_TASK_PARTIAL','SUBMISSION_UNKNOWN']
                        and all(verifications['purchase-'+str(n)]==1 for n in (28,29))
                        and not verifications['purchase-30'],
                        '导入失败、部分成功和无唯一回执分别保留，未重复上传或扩大查单')
                dialog = QueueDialog(host, manager, job_id)
                dialog.resize(1400, 850)
                dialog.show()
                dialog.table.scrollToItem(dialog.table.item(30,4))
                require([dialog.table.item(n,4).text() for n in (27,28,29,30)]==
                        ['已关联采购单','导入失败','部分成功','采购结果需核对'],
                        '重新打开批次可见恢复成功及三类真实异常')
                dialog.grab().save(str(out/'02-采购批次自动续跑完成.png'))
            report.update(passed=True, checks=checks, submissions=dict(submissions), verifications=dict(verifications),
                          final_counts=Counter(i['state'] for i in after['items']))
        except Exception:
            report.update(checks=checks, error=traceback.format_exc())
        finally:
            timer.stop()
            if dialog:
                dialog.close()
                dialog.deleteLater()
            if manager:
                manager.prepare_close()
                try:
                    wait(lambda: manager.worker is None and manager.session_closer is None)
                    manager.shutdown()
                except Exception:
                    report.update(passed=False, close_error=traceback.format_exc())
            win.job_dirty = False
            win._discard_close = True
            win.close()
            report['heartbeat_ticks'] = len(beats)
            (out/'report.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
            QTimer.singleShot(100, lambda: app.exit(0 if report['passed'] else 1))

    QTimer.singleShot(150, exercise)
