"""Regression for a saved payment while warehouse previews are still committing."""
from contextlib import closing
from pathlib import Path
import pickle
import sqlite3
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from tracking_query import Query, _SnapshotChanged
from runtime_support import Cancelled


class SnapshotTests(unittest.TestCase):
    def test_multiple_commits_one_stable_projection_and_original_selection(self):
        request = dict(_fulfillment=True, page=1, scope_refs=['HB', 'SD'], search='原仓单')
        seen = []
        notices = []
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/'workbench.sqlite3'
            with closing(sqlite3.connect(path, isolation_level=None)) as writer, closing(Query(path,None)) as reader:
                writer.execute('CREATE TABLE observed(i)')
                def write():
                    writer.execute('INSERT INTO observed VALUES(1)')
                def project_row(*args, **kw):
                    if len(seen) < 3:
                        write()
                    return {'total': writer.execute('SELECT COUNT(*) FROM observed').fetchone()[0]}
                def simulated_delay(t):
                    if t == .2 and len(seen) == 3 and writer.total_changes < 9:
                        write()
                def page(path, query, rows):
                    seen.append((query['page'],tuple(query['scope_refs']),query['search']))
                    return dict(rows, page=query['page'])
                with patch('tracking_query.time.sleep', simulated_delay), \
                     patch('daily_batch.project', project_row), \
                     patch('daily_batch.read', lambda *_,projection,**kw:dict(count=projection['total'],records=[])), \
                     patch('daily_batch.page', page):
                    answer = reader.read(request,None,notices.append)
                self.assertEqual(answer['count'],9)
                self.assertEqual(answer['tracking_metrics']['snapshot_retries'],3)
                self.assertEqual(answer['tracking_metrics']['quiet_probes'],8)
                self.assertEqual(seen,[(1, ('HB','SD'),'原仓单')]*4)
                self.assertEqual([p['tracking_settling'] for p in notices],[True])

    def test_real_commits_past_six_seconds_reserve_last_read_for_quiet(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/'workbench.sqlite3'
            with closing(sqlite3.connect(path, isolation_level=None)) as writer, closing(Query(path,None)) as q:
                writer.execute('CREATE TABLE lines(i)')
                seen = []
                def write():
                    writer.execute('INSERT INTO lines VALUES(1)')
                def read(*args):
                    seen.append(writer.total_changes)
                    if len(seen) < 4:
                        write()
                        raise _SnapshotChanged('写入中')
                    return dict(tracking_metrics={},count=writer.total_changes,records=[],page=0)
                def delay(t):
                    if t == .2 and writer.total_changes < 38:
                        write()
                notes = []
                with patch.object(q, '_read_once', read), patch('tracking_query.time.sleep',delay):
                    answer = q.read(dict(_fulfillment=True),None,notes.append)
                self.assertEqual(seen,[0,1,2,38])
                self.assertEqual(answer['count'],38)
                self.assertEqual(answer['tracking_metrics']['quiet_probes'],35)
                self.assertEqual(len(notes),1)

    def test_continuous_commits_remain_bounded_and_cancellable(self):
        for stop in (False,True):
            with self.subTest(stop=stop), closing(Query('unused',None)) as q:
                ticks = []
                cancel = threading.Event()
                def sleep(t):
                    if t == .2:
                        ticks.append(t)
                        if stop and len(ticks)==33:
                            cancel.set()
                with patch.object(q,'_read_once',side_effect=_SnapshotChanged('写入中')) as read, \
                     patch.object(q,'_version',side_effect=lambda:(len(ticks),)), \
                     patch('tracking_query.time.sleep',sleep), \
                     patch('tracking_query.time.monotonic',return_value=0):
                    with self.assertRaises(Cancelled if stop else _SnapshotChanged):
                        q.read(dict(_fulfillment=True),cancel,lambda _:None)
                self.assertEqual((len(ticks),read.call_count),(33,3) if stop else (150,4))

    def test_cancel_during_quiet_does_not_run_fourth_read(self):
        stopped = threading.Event()
        with closing(Query('unused',None)) as q, patch.object(q,'_version',return_value=(1,)), \
                patch.object(q,'_read_once',side_effect=_SnapshotChanged('更新中')) as read, \
                patch('tracking_query.time.sleep',lambda t: stopped.set() if t==.2 else None):
            with self.assertRaises(Cancelled):
                q.read(dict(_fulfillment=True),stopped,lambda _:None)
            self.assertEqual(read.call_count,3)

    def test_no_indefinite_wait_or_cached_stale_result(self):
        with closing(Query('unused',None)) as q, patch.object(q,'_version',return_value=None), \
                patch.object(q,'_read_once',side_effect=_SnapshotChanged('变化')) as read, \
                patch('tracking_query.time.sleep') as sleep:
            q.result = q.projection = object()
            with self.assertRaisesRegex(_SnapshotChanged,'变化'):
                q.read(dict(_fulfillment=True),None,lambda _:None)
            self.assertEqual(read.call_count,4)
            self.assertEqual(sleep.call_count,32)
            self.assertIsNone(q.result)
            self.assertIsNone(q.projection)

    def test_business_selection_and_real_error_do_not_settle(self):
        with closing(Query('unused',None)) as q, patch.object(q,'_wait_for_quiet') as wait, \
                patch.object(q,'_read_once',side_effect=_SnapshotChanged('更新中')) as read, \
                patch('tracking_query.time.sleep'):
            with self.assertRaises(_SnapshotChanged):
                q.read(dict(_fulfillment=True,_fulfillment_selection=True),None,lambda _:None)
            read.side_effect = sqlite3.OperationalError('磁盘错误')
            with self.assertRaisesRegex(sqlite3.OperationalError,'磁盘错误'):
                q.read(dict(_fulfillment=True),None,lambda _:None)
            self.assertEqual(read.call_count,5)
            wait.assert_not_called()

    def test_worker_reports_snapshot_drift_separately_from_io_failure(self):
        import history_read
        conn = Mock()
        conn.recv.side_effect = [(i,{'kind':'daily_batch'}) for i in (1,2)] + [None]
        with patch.object(Query,'read',side_effect=[_SnapshotChanged('变化'),OSError('只读错误')]):
            history_read.worker_main(conn,None,'unused',None)
        drift,error = [pickle.loads(pickle.dumps(c.args[0])) for c in conn.send.call_args_list]
        self.assertIsInstance(drift[2],history_read.TrackingChanged)
        self.assertEqual(drift,(1,'error','变化'))
        self.assertIs(type(error[2]),str)
        self.assertEqual(error,(2,'error','只读错误'))
        from fulfillment_layout import OrderLayout
        desk=Mock()
        desk.page.view='payment'
        desk.paid_refresh={'SD'}
        OrderLayout.settling(desk)
        self.assertEqual(desk.show_empty.call_args.args[0],'实付已保存')
        OrderLayout.failed(desk,drift[2])
        self.assertIn('实付已保存',desk.show_empty.call_args.args[0])
        OrderLayout.failed(desk,error[2])
        self.assertEqual(desk.show_empty.call_args.args[0],'查询失败')


class ProgressTests(unittest.TestCase):
    def test_current_clean_run_only_offers_signing_review(self):
        from business_decision_ui import can_review_run
        import work_repository as wr
        results = {'SD': {'summary': {}}, 'HB': {'summary': {}}}
        day = wr.today()
        host = SimpleNamespace(job_day=day, results=results, readonly=False, worker=None,
            input_dirty=False, preissue_drafts={}, run_codes=['HB','SD'],
            states={s:dict(state='已完成') for s in results},
            production=SimpleNamespace(signed={},reviewed={}))
        key = ('restock-review',(day,tuple((s,id(r)) for s,r in results.items())))
        self.assertTrue(can_review_run(host,key))
        self.assertFalse(can_review_run(host,('restock-sign',key[1])))
        for attr, value in [('worker',object()),('input_dirty',True),('readonly',True),
                            ('run_codes',['SD']),('run_codes',['SD','SD']),('job_day','2000-01-01'),
                            ('preissue_drafts',{'SD':{}}),('states',{'HB':dict(state='待重算')}),
                            ('results',dict(results,SD={'summary':{}}))]:
            with self.subTest(attr=attr), patch.object(host,attr,value):
                self.assertFalse(can_review_run(host,key))
        for risk in ('issues','unpriced','holding_gaps'):
            with patch.dict(results['HB']['summary'],{risk:1}):
                self.assertFalse(can_review_run(host,key))
        with patch.dict(host.production.signed,{'SD':(results['SD'],{'山东仓'},False)}):
            self.assertFalse(can_review_run(host,key))
        with patch.dict(host.production.reviewed,{'HB':results['HB']}):
            self.assertFalse(can_review_run(host,key))

    def test_notice_preserves_detail_route_and_rechecks_on_click(self):
        from PySide6.QtWidgets import QApplication, QMainWindow
        from business_decision_ui import Notice, Decision
        import work_repository as wr
        app = QApplication.instance() or QApplication([])
        host = QMainWindow()
        host.job_day, host.worker, host.readonly, host.input_dirty = wr.today(),None,False,False
        host.states = {'S':dict(state='已完成')}
        host.preissue_drafts = {}
        host.results = {'S':{'summary':{}}}
        host.production = SimpleNamespace(signed={},reviewed={})
        host.run_codes = ['S']
        host.show_section,host.daily_desk,host.home_console = Mock(),Mock(),Mock()
        key = ('restock-review',(host.job_day,(('S',id(host.results['S'])),)))
        decision = Decision(key,'补货结果待审核','已计算','审核补货结果',None)
        detail = Mock()
        popup = Notice(host,detail)
        try:
            popup.show_decision(decision)
            app.processEvents()
            self.assertEqual(popup.action.text(),'审核本轮并签发')
            self.assertTrue(popup.detail.isVisible())
            self.assertLess(popup.detail.geometry().right(),popup.action.geometry().left())
            self.assertGreaterEqual(popup.action.width(),popup.action.minimumSizeHint().width())
            popup.detail.click()
            detail.assert_called_once_with(key)
            host.preissue_drafts['S'] = {'edits':{}}
            popup.action.click()
            host.home_console.refresh_decisions.assert_called_once()
            host.daily_desk.execution.review_run.assert_not_called()
            popup.show_decision(decision)
            self.assertTrue(popup.detail.isHidden())
            self.assertEqual(popup.action.text(),'审核补货结果')
            host.preissue_drafts.clear()
            popup.show_decision(decision)
            popup.action.click()
            host.show_section.assert_called_once_with(1)
            host.daily_desk.execution.review_run.assert_called_once()
            self.assertFalse(popup.isVisible())
        finally:
            popup.close()
            host.close()
            host.deleteLater()

    def test_import_preview_disables_duplicate_action_and_restores_retry(self):
        from PySide6.QtWidgets import QApplication,QPushButton
        from lifecycle_batch_ui import BatchImport
        app = QApplication.instance() or QApplication([])
        view = SimpleNamespace(read_ready=True,busy=False,issues=[],capture=Mock(),documents=[],
            preview_btn=QPushButton(),refresh_demand=False,checking_sources=False,
            joined_files=SimpleNamespace(plan=None),payment_index=None,note=Mock(),
            host=Mock(),scope=(),source_company=Mock(),remember_matching=Mock())
        view.source_count=lambda:BatchImport.source_count(view)
        seen=[]
        def cancel(*args):
            seen.append((view.preview_btn.isEnabled(),view.preview_btn.text()))
            BatchImport.preview(view)
            raise Cancelled('用户停止')
        with patch('lifecycle_batch_ui.run',cancel):
            BatchImport.preview(view)
        self.assertEqual(seen,[(False,'正在核对，完成后显示预览')])
        self.assertTrue(view.preview_btn.isEnabled())
        self.assertEqual(view.preview_btn.text(),'核对并准备保存')
        view.refresh_demand=True
        view.source_count()
        self.assertEqual(view.preview_btn.text(),'刷新原仓单并核对')

    def test_operating_note_footer_and_progress_bar_change_together(self):
        from PySide6.QtWidgets import QApplication
        from business_ui import Task
        app=QApplication.instance() or QApplication([])
        dialog=Task(None,lambda:None,(),'核对运营签发')
        try:
            for n in (1,51,52,60):
                before=dialog.health.text()
                dialog.worker.row_progress.emit(n,60)
                self.assertEqual(dialog.health.text(),before)
                dialog.worker.status.emit(f'已核对 {n}/60 张')
                app.processEvents()
                self.assertIn(f'{n}/60',dialog.note.text())
                self.assertIn(f'已处理 {n}/60',dialog.health.text())
                self.assertEqual((dialog.bar.value(),dialog.bar.maximum()),(n,60))
        finally:
            dialog.clock.stop()
            dialog.deleteLater()

    def test_upload_facts_supersede_startup_without_hiding_wait(self):
        from work_feedback_ui import WorkStrip,heading
        from work_feedback import ax_facts
        strip=SimpleNamespace(entries={},update_ax=Mock(),note_ax=Mock(),publish=Mock(),schedule=Mock())
        items=[dict(state='BOUND',head={'warehouse':'山东仓'}) for _ in range(22)]
        items.extend(dict(state='ACCEPTED',head={'warehouse':'河北仓'}) for _ in range(38))
        job=dict(id='P',kind='upload',state='RUNNING',items=items)
        WorkStrip.watch_ax(strip,Mock(),Mock(),job)
        item=strip.publish.call_args.args[0]
        self.assertIn('22/60',heading(item))
        self.assertNotIn('正在启动',heading(item))
        WorkStrip.note_ax(strip,item,'正在复核')
        items[-1]['state']='BOUND'
        WorkStrip.update_ax(strip,item,dict(kind='job',facts=ax_facts(job)))
        self.assertIn('23/60',heading(item))
        self.assertNotIn('正在复核',heading(item))
        WorkStrip.note_ax(strip,item,'等待平台返回原任务')
        WorkStrip.update_ax(strip,item,dict(kind='job',facts=ax_facts(job)))
        self.assertIn('等待平台',heading(item))
