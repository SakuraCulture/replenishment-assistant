"""Table and task state must agree when a warehouse refresh fails."""
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
from time import monotonic
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import openpyxl
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMainWindow

from jst_orders import active, get
from jst_ui import generate
from production_tasks import Center
from test_order_redo_p1 import Dual
from warehouse_catalog import Repository, REQUIRED


class AllocationPreviewUI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.case = Dual(Path(folder), operations=True)
        for warehouse in self.case.heads:
            self.case.manual(warehouse, 'return', 24)
            self.case.manual(warehouse, 'operations', 24)

        self.host = QMainWindow()
        self.host.work_repository = self.case.work
        self.host.repository = SimpleNamespace(folder=self.case.path.parent)
        self.host.closing = False
        self.center = self.host.production_tasks = Center(self.host)
        self.saved = []
        self.requests = []
        self.unavailable = {'山东仓'}
        self.enterContext(patch('catalog_session_ui.manager', return_value=SimpleNamespace(session=object())))
        self.enterContext(patch('catalog_sync_ui.collect_scoped', side_effect=self.collect))
        self.enterContext(patch('export_locations.initial_directory', return_value=folder))

    def tearDown(self):
        for dialog in tuple(self.center.views.values()):
            dialog.reject()
        self.host.close()
        self.app.processEvents()

    def collect(self, owner, folder, path, warehouses, purpose, resume, scope, progress, cancel, *, allocation_preview):
        warehouse, = warehouses
        self.assertEqual(scope, warehouses)
        self.assertTrue(allocation_preview)
        self.requests.append(warehouse)
        item = {'account': {'warehouse': warehouse}}
        if warehouse in self.unavailable:
            item.update(error={'code': 'CONTROL_NOT_READY', 'message': '网页控件未就绪，未执行操作'})
        else:
            catalog = self.case.catalogs[warehouse]
            item.update(adoption=dict(warehouse=warehouse, purpose=purpose, apply_id='test-adoption',
                                      revision=catalog['revision'], source_sha256=catalog['source_sha256']))
        return {'batch': {'purpose': purpose, 'items': [item]}, 'stopped': False}

    def wait(self, condition):
        # Match the application event loop. Repeated QTest.qWait calls can keep
        # the GIL for every sqlite round-trip on the Windows worker.
        from PySide6.QtCore import QEventLoop, QTimer
        deadline = monotonic() + 8
        loop = QEventLoop()
        while not condition() and monotonic() < deadline:
            QTimer.singleShot(10, loop.quit)
            loop.exec()
        self.assertTrue(condition())

    def preview_task(self):
        return next(item for item in self.center.items if item.title == '刷新聚水潭库存并预览分配')

    def test_failed_refresh_can_be_replaced_with_a_local_file_without_publishing_it(self):
        warehouse = '山东仓'
        head = self.case.heads[warehouse]
        dialog = generate(self.host, self.host, [head], fresh=True, guided=True, on_receipt=self.saved.append)
        self.wait(lambda: bool(self.center.items) and not dialog.previewing)
        task = self.preview_task()
        self.assertEqual(task.state, 'FAILED')
        self.assertIn('山东仓：网页控件未就绪', task.message)
        self.assertIsNone(dialog.plan)
        self.assertFalse(dialog.generate_btn.isEnabled())
        self.assertTrue(dialog.manual_btn.isVisible() and dialog.manual_btn.isEnabled())

        dialog.manual_btn.click()
        folder = self.case.root
        source = folder / '山东仓本次库存.xlsx'
        product = {**self.case.catalogs[warehouse]['items']['00000'], '可用数': 14}
        book = openpyxl.Workbook()
        fields = [*REQUIRED, '商品名称', '商品标签']
        book.active.append(fields)
        book.active.append([product[field] for field in fields])
        book.save(source)
        book.close()
        with patch('PySide6.QtWidgets.QFileDialog.getOpenFileName', return_value=(str(source), '')):
            dialog.update_btn.click()
        self.assertIn(source.name, dialog.source.text())

        current = Repository(self.case.path.parent)
        before = current.current_digest(warehouse)
        dialog.preview_btn.click()
        plan, = dialog.plan['payload']['plans']
        self.assertEqual(plan['rows'][0]['quantity'], '14')
        with closing(sqlite3.connect(self.case.path)) as db:
            self.assertIsNone(active(db, head))
        self.assertEqual(self.requests, [warehouse])
        dialog.generate_btn.click()
        self.wait(lambda: bool(self.saved) and dialog.worker is None)
        receipt, = self.saved
        gid, = receipt['generated']
        self.assertFalse(receipt.get('prepare_platform'))
        self.assertIn('已保存分配 1 张', dialog.scope_hint.text())
        self.assertEqual(get(self.case.path, gid)['rows'][0]['quantity'], '14')
        self.assertEqual(current.current_digest(warehouse), before)
        self.assertEqual(self.requests, [warehouse])

    def test_automatic_list_takeover_keeps_order_scope_versions_and_partial_receipts(self):
        from allocation_visit import shared_preview
        from lifecycle_store import latest_version
        from order_keys import current_demand_basis
        heads=list(self.case.heads.values())
        with closing(sqlite3.connect(self.case.path)) as db:
            versions=tuple((h['oid'],h['warehouse'],latest_version(db,h,'operations',effective=True)[0])
                           for h in heads)
            picked=[dict(h,demand_basis=current_demand_basis(db,h)) for h in reversed(heads)]
        d=generate(self.host,self.host,heads,fresh=True,guided=True,on_receipt=self.saved.append,
                   automatic_versions=versions)
        self.wait(lambda: bool(self.center.items) and not d.previewing)
        self.assertFalse(d.isVisible())
        self.assertIsNone(shared_preview(self.center,picked[:1]))
        self.assertIsNone(shared_preview(self.center,[*picked,picked[1]]))
        self.assertIsNone(shared_preview(self.center,[dict(picked[0],revision=999),picked[1]]))
        self.assertIsNone(shared_preview(self.center,picked,tuple((*x[:2],99) for x in versions)))
        self.assertIsNone(shared_preview(self.center,picked,replacements={versions[0][:2]:(1,)}))
        another=generate(self.host,self.host,picked,fresh=True,guided=True,on_receipt=self.saved.append)
        self.assertIs(another,d)
        self.assertTrue(d.isVisible())
        self.assertEqual(len(self.requests),2)
        self.assertEqual(d.preview_btn.text(),'仅重试待刷新仓')
        self.unavailable.clear()
        d.preview_btn.click()
        self.assertEqual(self.requests.count('山东仓'),2)
        self.assertEqual(self.requests.count('河北仓'),1)
        self.assertEqual(len(d.plan['payload']['plans']),2)
        self.assertEqual(len(self.center.views),1)
        self.assertFalse(self.saved)

    def test_partial_preview_keeps_ready_warehouse_and_retries_only_failed_one(self):
        heads = [self.case.heads[wh] for wh in ('河北仓', '山东仓')]
        dialog = generate(self.host, self.host, heads, fresh=True, guided=True, on_receipt=self.saved.append)
        self.wait(lambda: bool(self.center.items) and not dialog.previewing)
        self.assertEqual(self.preview_task().state, 'PARTIAL')
        self.assertIn('山东仓：网页控件未就绪', self.preview_task().message)
        self.assertEqual([p['head']['warehouse'] for p in dialog.plan['payload']['plans']], ['河北仓'])
        self.assertTrue(dialog.generate_btn.isEnabled())

        self.unavailable.clear()
        dialog.preview_btn.click()
        task = self.preview_task()
        self.assertEqual(task.state, 'REVIEW')
        self.assertIn('2 张仓单', task.message)
        self.assertEqual(self.requests, ['河北仓', '山东仓', '山东仓'])
        with closing(sqlite3.connect(self.case.path)) as db:
            self.assertTrue(all(active(db, head) is None for head in heads))

    def test_partial_retire_keeps_peer_and_original_scope(self):
        from lifecycle_store import latest_version
        from jst_ui import retire_automatic_previews
        from allocation_visit import shared_preview
        self.unavailable.clear()
        heads=list(self.case.heads.values())
        with closing(sqlite3.connect(self.case.path)) as db:
            versions=tuple((h['oid'],h['warehouse'],latest_version(db,h,'operations',effective=True)[0])
                           for h in heads)
        d=generate(self.host,self.host,heads,fresh=True,guided=True,on_receipt=self.saved.append,
                   automatic_versions=versions)
        self.wait(lambda: bool(self.center.items) and not d.previewing)
        self.assertEqual(len(d.plan['payload']['plans']),2)
        lost,live=versions[0][:2],versions[1][:2]
        before=next(p for p in d.plan['payload']['plans'] if p['head']['warehouse']==live[1])
        self.case.manual(lost[1],'operations',12)
        retire_automatic_previews(self.center,{lost})
        self.assertEqual(set(self.center.allocation_pending),{live})
        self.assertFalse(d.preview_scope.retired.is_set())
        self.assertTrue(d.generate_btn.isEnabled())
        self.assertEqual(d.plan['payload']['plans'],[before])
        self.assertEqual(d.plan['payload']['skipped'][0]['head']['warehouse'],lost[1])
        self.assertIn('已更新',d.plan['payload']['skipped'][0]['reason'])
        self.assertIs(shared_preview(self.center,heads[1:]),d)
        self.assertIsNone(shared_preview(self.center,heads))
        self.assertIs(generate(self.host,self.host,heads[1:],fresh=True,guided=True,
                               on_receipt=self.saved.append),d)
        self.assertEqual(len(self.requests),2)
        self.assertFalse(self.saved)
        retire_automatic_previews(self.center,{live})
        self.assertFalse(self.center.allocation_pending)
        self.assertTrue(d.preview_scope.retired.is_set())
        self.assertFalse(d.generate_btn.isEnabled())

    def test_cancel_during_recovery_does_not_claim_or_pause_the_other_warehouse(self):
        import jst_batches as b
        heads=self.case.heads
        plan=b.preview_new(self.case.path,list(heads.values()),self.case.catalogs,True)
        b.register(self.case.path,plan)
        with closing(sqlite3.connect(self.case.path)) as db,db:
            b.cancel_member(db,heads['河北仓'])
        receipt,=b.drain(self.case.path)
        with closing(sqlite3.connect(self.case.path)) as db:
            self.assertIsNone(active(db,heads['河北仓']))
            self.assertTrue(active(db,heads['山东仓']),receipt)
            self.assertEqual(receipt['generated'],[active(db,heads['山东仓'])])
        self.assertFalse(b.drain(self.case.path))
