"""Same-name signed exports replace only after a complete successful write."""
import copy
import sqlite3
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from contextlib import closing

from test_archive_orders import seed
import normal_exports as exports
import normal_delivery as delivery
import lifecycle_batch
import purchases
import work_repository as wr
from runtime_support import Cancelled
import openpyxl


def snapshot(path):
    book = openpyxl.load_workbook(path)
    try:
        return [(ws.title, [(cell.coordinate, cell.value, cell.data_type,
                            str(cell._style), cell.comment.text if cell.comment else None)
                           for row in ws for cell in row]) for ws in book]
    finally:
        book.close()


class SignedOverwriteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.work, self.repo, _ = seed(self.root)
        self.order = self.repo.get(wr.today(), 'T')
        self.before = copy.deepcopy(self.order)
        self.target = self.root / 'signed.xlsx'
        self.target.write_bytes(b'previous complete export')
        self.old = self.target.read_bytes()

    def tearDown(self):
        self.assertEqual(self.order, self.before)
        self.assertEqual(list(self.root.glob('.normal-*')), [])
        self.tmp.cleanup()

    def write(self, **kwargs):
        return exports.export(self.order, self.target, warehouse='河北仓', **kwargs)

    def test_overwrite_has_exactly_same_cells_types_styles_and_order_as_new_file(self):
        fresh = self.root / 'fresh.xlsx'
        exports.export(self.order, fresh, warehouse='河北仓')
        self.write()
        self.assertEqual(snapshot(self.target), snapshot(fresh))
        self.write()
        self.assertEqual(snapshot(self.target), snapshot(fresh))

    def test_cancel_during_rows_keeps_previous_file(self):
        event = threading.Event()
        with self.assertRaises(Cancelled):
            self.write(cancel=event, progress=lambda _: event.set())
        self.assertEqual(self.target.read_bytes(), self.old)

    def test_cancel_after_compression_before_replace_keeps_previous_file(self):
        event = threading.Event()
        save = exports.Workbook.save
        def finish_then_cancel(book, path):
            save(book, path)
            event.set()
        with patch.object(exports.Workbook, 'save', finish_then_cancel):
            with self.assertRaises(Cancelled): self.write(cancel=event)
        self.assertEqual(self.target.read_bytes(), self.old)
        event.clear()
        self.write(cancel=event)

    def test_partial_save_failure_keeps_previous_file(self):
        def broken_save(book, path):
            Path(path).write_bytes(b'incomplete zip')
            raise OSError('injected disk failure')
        with patch.object(exports.Workbook, 'save', broken_save):
            with self.assertRaisesRegex(OSError, 'disk failure'): self.write()
        self.assertEqual(self.target.read_bytes(), self.old)

    def test_replace_failure_is_actionable_and_retry_succeeds(self):
        with patch.object(exports.os, 'replace', side_effect=PermissionError('locked')):
            with self.assertRaisesRegex(PermissionError, '关闭.*Excel/WPS'): self.write()
        self.assertEqual(self.target.read_bytes(), self.old)
        self.write()

    @unittest.skipUnless(os.name == 'nt', 'Windows sharing semantics')
    def test_real_windows_open_file_lock_retains_old_then_retry(self):
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                      ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        kernel.CreateFileW.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel.CreateFileW(str(self.target), 0x80000000, 0, None, 3, 0, None)
        if handle == wintypes.HANDLE(-1).value: raise ctypes.WinError(ctypes.get_last_error())
        try:
            with self.assertRaisesRegex(PermissionError, '关闭.*Excel/WPS'): self.write()
        finally:
            kernel.CloseHandle(handle)
        self.assertEqual(self.target.read_bytes(), self.old)
        self.write()

    def test_batch_and_history_reexport_preserve_order_and_archive(self):
        folder = self.root / 'exports'
        folder.mkdir()
        whs = ['河北仓', '山东仓']
        files = [{'warehouse': w, 'filename': exports.filename(self.order, w)} for w in whs]
        paths = [folder / f['filename'] for f in files]
        for p in paths: p.write_bytes(b'previous')
        batch = {'plans': [{'same': True, 'store': 'T', 'old': self.order, 'files': files}],
                 'payload': {'day': wr.today()}, 'head': None}
        receipt = delivery.execute_batch(self.repo, batch, folder)
        self.assertEqual(receipt['paths'], [str(p) for p in paths])
        self.assertFalse(receipt['signed'])
        values = [snapshot(p) for p in paths]
        self.assertEqual(delivery.export_signed(self.repo, self.order, folder, whs), [str(p) for p in paths])
        heads = purchases.targets(self.work.path)
        original_bytes = [p.read_bytes() for p in paths]
        retained = [Path(p) for p in lifecycle_batch.export_signed(self.work.path, heads, folder)]
        self.assertEqual([p.name for p in retained], [p.name for p in paths])
        self.assertEqual([p.read_bytes() for p in paths], original_bytes)
        self.assertEqual(len({p.parent for p in retained}),1)
        self.assertTrue(all(p.parent.parent==folder and p.parent.name.startswith('补导-') for p in retained))
        import order_identity
        for path, head in zip(retained, heads, strict=True):
            with closing(openpyxl.load_workbook(path,read_only=True)) as book:
                identities=order_identity.read(book)
                self.assertEqual({(item['number'],item['warehouse'],item['revision']) for item in identities},
                                 {(head['number'],head['warehouse'],head['revision'])})
        self.assertEqual([snapshot(p) for p in paths], values)
        self.assertEqual(self.repo.get(wr.today(), 'T'), self.before)
        with closing(sqlite3.connect(self.work.path)) as db:
            logs = db.execute('SELECT oid,revision,action,detail FROM normal_events ORDER BY id').fetchall()
        self.assertEqual(len(logs), 6)
        self.assertEqual([wr.loads(r[3])['warehouse'] for r in logs], whs * 3)
        self.assertTrue(all(r[:3] == ('oid', 1, '带号导出') for r in logs))

    def test_archive_reuse_only_when_the_requested_protection_matches(self):
        import export_receipts
        import export_settings as settings
        import normal_orders
        import order_identity
        from test_signing_row_blocks import signing_fixture

        work = wr.Repository(self.root/'managed')
        repo = normal_orders.Repository(work)
        payload = signing_fixture([('A', ('河北仓',), 12)], count=2)
        repo.confirm(payload, ['A'], None, {}, headers_only=True)
        head, = purchases.targets(work.path)
        folder = self.root/'managed-output'
        folder.mkdir()
        original, = map(Path, lifecycle_batch.export_signed(work.path, [head], folder))
        before = original.read_bytes()
        same, = lifecycle_batch.export_signed(work.path, [head], folder)
        self.assertEqual(Path(same), original)
        chosen = {**settings.DEFAULT_ISSUED_PROTECTION, 'lock_structure': False,
                  '中心仓动销补货清单': settings.QUANTITY_ONLY}
        settings.save(work.path.parent/settings.FILENAME, '', issued_protection=chosen)
        changed, = map(Path, lifecycle_batch.export_signed(work.path, [head], folder))
        self.assertNotEqual(changed, original)
        self.assertEqual(original.read_bytes(), before)
        with closing(openpyxl.load_workbook(changed)) as book:
            self.assertFalse(book.security.lockStructure)
            self.assertTrue(book['中心仓动销补货清单'].protection.sheet)
            self.assertEqual({(e['number'], e['revision']) for e in order_identity.read(book)},
                             {(head['number'], head['revision'])})
        methods = {task['files'][0]['delivery_method'] for task in export_receipts.recent(work.path)}
        self.assertEqual(methods, {'原地复用', '按原修订重建'})

    def test_intra_batch_name_collision_still_rejected_before_replacement(self):
        files = [{'warehouse': w, 'filename': self.target.name} for w in ['河北仓', '山东仓']]
        batch = {'plans': [{'same': True, 'store': 'T', 'old': self.order, 'files': files}],
                 'payload': {'day': wr.today()}, 'head': None}
        with self.assertRaisesRegex(ValueError, '文件名重复'):
            delivery.execute_batch(self.repo, batch, self.root)
        self.assertEqual(self.target.read_bytes(), self.old)

    def test_tracking_repeated_target_does_not_replace_first_output_again(self):
        head = purchases.targets(self.work.path)[0]
        with self.assertRaisesRegex(RuntimeError, '本批次门店文件名重复'):
            lifecycle_batch.export_signed(self.work.path, [head, head], self.root)
        with closing(sqlite3.connect(self.work.path)) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM normal_events').fetchone()[0], 1)

    def test_second_file_cancel_keeps_first_completed_and_second_previous(self):
        folder = self.root / 'partial'
        folder.mkdir()
        paths = [folder / exports.filename(self.order, w) for w in ['河北仓', '山东仓']]
        for p in paths: p.write_bytes(self.old)
        event = threading.Event()
        def progress(text):
            if '文件 2/2' in str(text): event.set()
        with self.assertRaisesRegex(RuntimeError, '未生成'):
            delivery.export_signed(self.repo, self.order, folder, ['河北仓', '山东仓'], progress, event)
        self.assertNotEqual(paths[0].read_bytes(), self.old)
        self.assertEqual(paths[1].read_bytes(), self.old)
        event.clear()
        delivery.export_signed(self.repo, self.order, folder, ['河北仓', '山东仓'], cancel=event)


if __name__ == '__main__': unittest.main()
