"""Allocation UI freshness, selection and late completion regressions (offline)."""
import os
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from PySide6.QtWidgets import QApplication, QLabel, QWidget, QPushButton

from allocation_result_refresh import AllocationRefresh
from history_read import AllocationSnapshot
from jst_preparation_notice import PreparationNotice, active_orders, preparation_outcome
from tracking_query import Query


class Snapshots(unittest.TestCase):
    def test_requires_accepted_page_and_identical_scope(self):
        snapshot = AllocationSnapshot(lambda: ('v1',))
        load = Mock(return_value={'records': []})
        request = {'kind':'jst_results', 'scope':[['A', '河北仓']]}
        self.assertIsNotNone(snapshot.read(1, request, load))
        for n in (2, 3):
            self.assertIsNone(snapshot.read(n, {**request, '_if_current':1}, load))
        self.assertEqual(load.call_count, 1)
        self.assertIsNotNone(snapshot.read(4, {**request, '_if_current':1, 'scope':[]}, load))
        # A cancelled read was never accepted. It cannot suppress the next request.
        self.assertIsNotNone(snapshot.read(5, {**request, '_if_current':1, 'scope':[]}, load))
        self.assertIsNotNone(snapshot.read(6, {**request, '_if_current':None, 'scope':[]}, load))
        snapshot.version = lambda: None
        for n in (7, 8):
            self.assertIsNotNone(snapshot.read(n, {**request, '_if_current':n-1}, load))

    def test_commit_during_read_and_appearance_of_a_second_database(self):
        with TemporaryDirectory() as root:
            path = Path(root)/'data.sqlite3'
            reader = Query(path, Path(root)/'cache.sqlite')
            with closing(reader), closing(sqlite3.connect(path)) as other:
                other.execute('CREATE TABLE saved (gid TEXT)')
                def load():
                    result = other.execute('SELECT * FROM saved').fetchall()
                    if not result:
                        other.execute("INSERT INTO saved VALUES ('g1')")
                        other.commit()
                    return result

                snapshot = AllocationSnapshot(reader._version)
                self.assertEqual(snapshot.read(1, {}, load), [])
                self.assertEqual(snapshot.read(2, {'_if_current':1}, load), [('g1',)])
                self.assertIsNone(snapshot.read(3, {'_if_current':2}, load))
                aux = reader.sources[1]
                aux.parent.mkdir(parents=True)
                with closing(sqlite3.connect(aux)) as second:
                    second.execute('CREATE TABLE activity (id INTEGER)')
                    self.assertIsNotNone(snapshot.read(4, {'_if_current':2}, load))
                    self.assertIsNone(snapshot.read(5, {'_if_current':4}, load))
                    second.execute('INSERT INTO activity VALUES (1)')
                    second.commit()
                    self.assertIsNotNone(snapshot.read(6, {'_if_current':4}, load))


class PageRefresh(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        p = self.page = QWidget()
        import shiboken6
        self.addCleanup(shiboken6.delete, p)
        p.host = SimpleNamespace(closing=False)
        p.closing = p.reading = p.reviewing = False
        p.worker = None
        p.reader = Mock(generation=1)
        p.ready = Mock()
        p.result_query = lambda: {'kind':'jst_results'}
        p.isVisible = Mock(return_value=True)
        p.data = {'rows': ['original']}
        p.chosen = {('A', '河北仓')}
        p.own_generations = {}
        p.status = QLabel('上次结果', p)
        p.refresh_btn = QPushButton('刷新',p)
        self.updates = AllocationRefresh(p)
        self.addCleanup(self.updates.visible, False)

    def test_manual_read_reports_once_and_does_not_clear_selection_or_hide_errors(self):
        p, u = self.page, self.updates
        u.poll()
        _, first_done, _=p.reader.request.call_args.args
        self.assertEqual(p.refresh_btn.text(),'刷新')
        u.manual()
        self.assertEqual(p.refresh_btn.text(),'刷新中')
        first_done(None)
        self.assertEqual(p.refresh_btn.text(),'刷新中')
        u.flush()
        u.manual()
        self.assertFalse(u.pending or p.reading)
        self.assertEqual(p.reader.request.call_count,2)
        p.reader.request.call_args.args[2]('读取超时')
        self.assertIn('读取超时',p.status.text())
        self.assertEqual(p.refresh_btn.text(),'刷新')
        self.assertEqual(p.chosen,{('A','河北仓')})
        u.manual()
        u.flush()
        u.cancel()
        p.reader.request.call_args.args[1]({'rows':['stale']})
        self.assertEqual(p.refresh_btn.text(),'刷新')
        p.ready.assert_not_called()

    def test_burst_during_read_hides_no_selection_and_equal_data_never_repaints(self):
        p, u = self.page, self.updates
        u.poll()
        request, done, _ = p.reader.request.call_args.args
        self.assertIsNone(request['_if_current'])
        for n in range(20):
            u.committed(dict(oid='A', warehouse='河北仓', positive=True, gid=n), p)
            u.poll()
        self.assertEqual(p.own_generations, {('A','河北仓'):19})
        self.assertFalse(p.reading)
        p.reader.request.assert_called_once()
        done(dict(p.data))
        p.ready.assert_not_called()
        self.assertTrue(u.coalesce.isActive())
        u.flush()
        self.assertEqual(p.reader.request.call_count, 2)
        req, done, _ = p.reader.request.call_args.args
        self.assertEqual(req['_if_current'], 1)
        done(None)
        p.ready.assert_not_called()
        self.assertFalse(u.in_flight or u.pending)
        self.assertEqual(p.chosen, {('A', '河北仓')})

    def test_hidden_page_and_dialog_resume_once_without_automatic_action(self):
        p, u = self.page, self.updates
        p.isVisible.return_value = False
        u.visible(False)
        for n in range(10):
            u.committed({}, None)
            u.poll()
        p.reader.request.assert_not_called()
        self.assertFalse(u.timer.isActive())
        p.isVisible.return_value = True
        u.visible(True)
        u.flush()
        _, done, _ = p.reader.request.call_args.args
        p.reviewing = True
        done({'rows':['late']})
        p.ready.assert_not_called()
        p.reviewing = False
        u.resume()
        u.flush()
        self.assertEqual(p.reader.request.call_count, 2)
        p.reader.request.call_args.args[1]({'rows':['current']})
        p.ready.assert_called_once_with({'rows':['current']}, passive=True)

    def test_cancelled_callback_cannot_update_new_scope_or_unlock_new_request(self):
        p, u = self.page, self.updates
        u.poll()
        _, stale, stale_error = p.reader.request.call_args.args
        u.cancel()
        u.poll()
        stale({'rows':['stale']})
        stale_error('stale error')
        self.assertTrue(u.in_flight)
        p.ready.assert_not_called()
        self.assertEqual(p.status.text(), '上次结果')
        p.reader.request.call_args.args[1](None)
        self.assertFalse(u.in_flight)

    def test_silent_failure_preserves_page_and_does_not_overwrite_later_status(self):
        p, u = self.page, self.updates
        u.poll()
        p.reader.request.call_args.args[2]('暂时锁定')
        self.assertIn('保留上次结果', p.status.text())
        self.assertEqual(p.data, {'rows':['original']})
        self.assertTrue(p.chosen)
        u.poll()
        p.reader.request.call_args.args[1](dict(p.data))
        self.assertEqual(p.status.text(), '上次结果')
        u.poll()
        p.reader.request.call_args.args[2]('暂时锁定')
        p.status.setText('其他操作已保存')
        u.poll()
        p.reader.request.call_args.args[1](dict(p.data))
        self.assertEqual(p.status.text(), '其他操作已保存')

    def test_failure_notice_follows_gid_and_only_selects_visible_failures(self):
        p = self.page
        p.render, p.controls = Mock(), Mock()
        scope = {('A','河北仓'), ('B','山东仓')}
        p.chosen = scope | {('H','河北仓')}
        p.effective_keys = lambda: scope & p.chosen
        rows = [dict(head=dict(oid=k, warehouse=w, number=k), state='ready', gid=k+'-1')
                for k,w in sorted(scope)]
        result = dict(ready=['ok'], failed=[dict(number='A', warehouse='河北仓', reason='缺少买家')])
        self.assertEqual(preparation_outcome(result)[0], 'PARTIAL')
        note = PreparationNotice(p)
        note.record(rows, result)
        note.display(rows)
        self.assertIn('缺少买家', note.note.text())
        self.assertFalse(note.profile.isHidden())
        note.select_affected()
        self.assertEqual(p.chosen, {('A','河北仓'), ('H','河北仓')})
        note.display([{**rows[0], 'gid':'A-2'}])
        self.assertTrue(note.isHidden())

    def test_cross_stage_never_falls_back_to_all_tasks_when_filter_empty(self):
        from jst_results_ui import ResultsPage
        p = self.page
        p.open_tasks_for = Mock()
        source = Mock(matched_keys={('A','河北仓')})
        source.input_scope.return_value = None
        ResultsPage.auto_tasks(p, source=source)
        p.open_tasks_for.assert_called_with({('A','河北仓')})
        source.input_scope.return_value = [dict(oid='B', warehouse='山东仓')]
        ResultsPage.auto_tasks(p, source=source)
        p.open_tasks_for.assert_called_with(set())
        source.table.isEnabled.return_value = False
        source.input_scope.return_value = None
        ResultsPage.auto_tasks(p, source=source)
        p.open_tasks_for.assert_called_with(set())

    def test_queue_probe_alone_never_changes_resume_and_stop_buttons(self):
        from PySide6.QtWidgets import QHBoxLayout
        from jst_task_ui import Generator
        host = self.page
        root = Path(self.enterContext(TemporaryDirectory()))
        host.work_repository = SimpleNamespace(path=root/'offline.sqlite3')
        host.repository = SimpleNamespace(folder=root)
        gen = Generator(host, QHBoxLayout(host))
        gen.timer.stop()
        with patch('jst_task_ui.Worker') as worker:
            gen.tick()
            worker.return_value.start.assert_called_once()
            self.assertFalse(gen.stop.isEnabled())
            self.assertTrue(gen.resume.isEnabled())
            with patch('jst_tasks.drain', side_effect=lambda *a, before_work: before_work()):
                gen.drain(None, None, None, None)
            self.assertTrue(gen.stop.isEnabled())
            self.assertFalse(gen.resume.isEnabled())
            gen.boundary(True)
            self.assertFalse(gen.stop.isEnabled())
            gen.finished()
            self.assertTrue(gen.resume.isEnabled())

    def test_duplicate_protection_only_counts_pending_preparation_and_preview(self):
        def item(key, oid, worker=True):
            return SimpleNamespace(key=key, worker=worker, order_refs={(oid, '河北仓')})
        tasks = [item(('jst-prepare',1),'A'), item(('jst-order-preview',2),'B'),
                 item(('jst-prepare',3),'C',False), item('export','D'), item(None,'E')]
        self.assertEqual(active_orders(SimpleNamespace(items=tasks)), {('A','河北仓'),('B','河北仓')})
