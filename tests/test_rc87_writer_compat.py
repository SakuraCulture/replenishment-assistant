"""Regression checks on protected copies, using the normal business entry points."""
from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from aoxiang_workflows import Workflows
import daily_order_rounds as rounds
from jst_order_layout_smoke import guard_stock_database
from jst_order_store import active
import jst_auto_order as automatic
import jst_orders
import order_lifecycle as lifecycle
import payment_references
import work_repository as wr
from workbench_writer import transaction
from test_aoxiang_workflows import head as workflow_head
import test_jst_auto_order as jst_fixture


class ProtectedWorkflows(unittest.TestCase):
    def fixture(self):
        sample = jst_fixture.AutoOrders()
        sample.setUp()
        self.addCleanup(sample.doCleanups)
        return sample

    def test_host_fence_allows_return_payment_and_internal_number(self):
        sample = self.fixture()
        path, head = sample.path, sample.head
        guard_stock_database(path, 'host')
        _, result = sample.f.f.save('return', [{'门店确认数量': 18}])
        self.assertEqual(result[0]['version'], 2)
        _, result = sample.f.f.save('payment', [{'付款单商品数量': 18}])
        self.assertTrue(result[0]['changed'])
        payment_references.save(path, payment_references.read(path, head), '6001')
        self.assertEqual(payment_references.read(path, head)['number'], '6001')
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(db.execute('PRAGMA quick_check').fetchone(), ('ok',))
            with self.assertRaisesRegex(sqlite3.OperationalError, 'host_writer_version'):
                db.execute('DELETE FROM lifecycle_versions')

    def test_late_jst_reply_stays_with_archived_warehouse_round(self):
        sample = self.fixture()
        path, head = sample.path, sample.head
        guard_stock_database(path, 'daily')
        original = sample.prepared()[0]
        automatic.process(path,[original],sample.portal,'preview')
        sample.portal.disconnected = True
        reply = automatic.process(path,[original],sample.portal,'submit')[0]
        self.assertEqual(reply['stage'], 'IMPORT_UNKNOWN')
        with closing(wr.read_connection(path)) as db:
            stock = active(db, head)
            self.assertIsNotNone(stock)
            self.assertIsNone(rounds.hold(db, stock))
            count = db.execute('SELECT count(*) FROM warehouse_actions').fetchone()[0]
            sibling = rounds.document_basis(db, {**head, 'warehouse': '山东仓'})
        _, result = sample.f.f.save('return', [{'门店确认数量':18}])
        self.assertEqual(result[0]['version'], 2)
        self.assertTrue(sample.read(original)['historical'])
        with closing(wr.read_connection(path)) as db:
            held = rounds.hold(db, stock)
            self.assertTrue(held and held['hold_token'])
        recovered = automatic.process(path,[original],sample.portal,'recover')[0]
        self.assertEqual(recovered['internal'], '6001')
        self.assertEqual([key for action,key in sample.portal.calls if action=='import'], [original])
        with closing(wr.read_connection(path)) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM warehouse_actions').fetchone(), (count,))
            self.assertEqual(db.execute('SELECT historical,status FROM warehouse_actions WHERE external_key=?',(original,)).fetchone(), (1,'IMPORTED'))
            # V1.1 retains the same stock until an explicit handover. A late
            # receipt must neither revive the current execution nor release stock.
            self.assertEqual(active(db, head), stock)
            self.assertEqual(rounds.hold(db, stock), held)
            self.assertIsNone(rounds.current(db,head,'jst')['ref'])
            self.assertEqual(rounds.document_basis(db, {**head, 'warehouse': '山东仓'}), sibling)
            self.assertEqual(lifecycle.current(db,head,'return')['version'], 2)
            self.assertEqual(db.execute('PRAGMA quick_check').fetchone(), ('ok',))

    def test_unknown_writer_version_does_not_change_original(self):
        with TemporaryDirectory() as root:
            path=wr.Repository(root).path
            with closing(sqlite3.connect(path)) as db, db:
                db.execute('CREATE TABLE host_format(version INTEGER PRIMARY KEY)')
                db.execute('INSERT INTO host_format VALUES(2)')
            with self.assertRaisesRegex(wr.Conflict, '超出本修复版'):
                with transaction(path) as db:
                    db.execute('INSERT INTO stores VALUES(?,?)',('forbidden','{}'))
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(db.execute('SELECT * FROM stores').fetchall(), [])

    def test_withdraw_unsubmitted_generation_clears_the_same_allocation_reference(self):
        sample = self.fixture()
        head, gid = sample.head, sample.gid
        guard_stock_database(sample.path, 'daily')
        with transaction(sample.path) as db:
            db.execute('INSERT INTO warehouse_stage_heads VALUES(?,?,?,?,?,?,?,?,?,?)',
                       (head['oid'],head['warehouse'],'allocation',head['revision'],1,'basis',None,gid,0,0))
        self.assertEqual(jst_orders.cancel_generated(sample.path,[gid],'撤销未下单测试单'),[gid])
        with closing(wr.read_connection(sample.path)) as db:
            self.assertIsNone(active(db,head))
            self.assertIsNone(rounds.current(db,head,'allocation')['ref'])
            self.assertEqual(rounds.current(db,head,'allocation')['generation'],1)

    def test_ax_workflow_queue_keeps_durable_batch_identity(self):
        with TemporaryDirectory() as root:
            queue = Workflows(Path(root))
            job = queue.prepare([workflow_head(1)])
            with closing(sqlite3.connect(queue.path)) as db, db:
                for table in ('ax_workflows','ax_workflow_events','ax_schedules','ax_workflow_meta'):
                    for verb in ('INSERT','UPDATE','DELETE'):
                        db.execute(f'CREATE TRIGGER daily_format_{table}_{verb} BEFORE {verb} ON {table} '
                                   "BEGIN SELECT CASE WHEN daily_writer_version()<>1 THEN RAISE(ABORT,'guarded write') END; END")
            with closing(sqlite3.connect(queue.path)) as db:
                with self.assertRaisesRegex(sqlite3.OperationalError, 'daily_writer_version'):
                    db.execute("UPDATE ax_workflows SET state='READY'")
            queue.update(job['id'], state='YIELDED', message='继续原任务')
            restored=Workflows(queue.folder).get(job['id'])
            self.assertEqual(restored['sequence'],job['sequence']+1)
            self.assertEqual(restored['items'],job['items'])
            self.assertEqual(restored['state'],'YIELDED')
