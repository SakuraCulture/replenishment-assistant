"""Daily flow invariants. No platform, production credentials or user data."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import aoxiang_preview_scope as scope
from aoxiang_workflows import Workflows
from business_decisions import allocation_groups
import daily_purchase_continuity as handoff
import jst_batches as batches
import jst_fulfillment as service
from jst_fulfillment_ui import recheck_shipped_payments
import jst_orders
import lifecycle_home
import order_lifecycle as lifecycle
import test_aoxiang_workflows as queue
import test_jst as orders
import test_jst_order_payment as payments
from work_repository import Conflict


class PaymentHandoff(unittest.TestCase):
    def setUp(self):
        case = self.source = payments.OrderPayment()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.path = case.path
        case.submit()
        self.plan = service.prepare_review(self.path, case.keys)[0]

    def confirm(self):
        return lifecycle.commit(self.path, dict(self.plan, continue_purchase=True))

    def payment_view(self, plan, overview):
        import os
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from PySide6.QtWidgets import QApplication
        from jst_fulfillment_ui import make_review
        self.app = QApplication.instance() or QApplication([])
        dialog = make_review(None,plan,overview)
        self.addCleanup(dialog.close)
        return dialog

    def test_payment_difference_first_with_freight_and_explicit_decision(self):
        plan, overview = service.prepare_review(self.path,self.source.keys)
        d = self.payment_view(plan,overview)
        self.assertIn('平台应付 ¥35.00',d.payment_total.text())
        self.assertIn('运费 ¥2.00',d.payment_total.text())
        self.assertFalse(d.complete.isChecked())
        self.assertFalse(d.save.isEnabled())
        self.assertEqual(d.model.rows[0][3:10],['40','12','-28','33.00','-47.00','0001','80.00'])
        d.category.setCurrentText('实配与付款差异')
        self.assertEqual(d.model.rowCount(),1)
        d.search.setText('abc-none')
        self.assertEqual(d.model.rowCount(),0)
        self.assertIn('本批全部 1 份',d.view_scope.text())
        self.assertEqual(plan,self.plan)

    def test_manual_binding_never_hides_unmatched_allocation(self):
        plan, overview = service.prepare_review(self.path,self.source.keys)
        overview[0]['allocated_lines'] = [['OLD','12','2.75']]
        d = self.payment_view(plan,overview)
        d.category.setCurrentText('实配与付款差异')
        self.assertEqual({r[8] for r in d.model.rows},{'0001','OLD'})
        self.assertTrue(all(r[5]=='待核' and r[7]=='待核' for r in d.model.rows))
        self.assertEqual(len(plan['plans'][0]['differences']),1)
        self.assertFalse(d.save.isEnabled())

    def test_durable_same_version_and_exact_online(self):
        saved = self.confirm()
        heads = scope.payment_heads(saved)
        pending, = handoff.pending(self.path)
        self.assertEqual(handoff.request_key(heads), handoff.request_key(pending))
        self.assertEqual(pending[0]['payment_online'], self.source.online)
        self.assertEqual(pending[0]['visibility_token'], heads[0]['visibility_token'])
        self.assertNotIn('products', pending[0])
        self.assertNotIn('payload', pending[0])
        with self.assertRaises(Conflict):
            self.confirm()
        with closing(sqlite3.connect(self.path)) as db, db:
            handoff.register(db,saved)
        self.assertEqual(handoff.pending(self.path), [pending])
        self.assertEqual(len(lifecycle.history(self.path,self.source.base.head,'payment')),1)
        altered = [{**pending[0], 'payment_online':'another-order'}]
        handoff.acknowledge(self.path, handoff.request_key(altered))
        self.assertEqual(handoff.pending(self.path), [pending])
        handoff.acknowledge(self.path, handoff.request_key(pending))
        self.assertEqual(handoff.pending(self.path), [])

    def test_without_opt_in_payment_does_not_send_a_request(self):
        lifecycle.commit(self.path, self.plan)
        self.assertFalse(handoff.pending(self.path))

    def test_no_payment_without_its_intent_on_database_failure(self):
        with patch.object(handoff,'register',side_effect=ValueError('write refused')):
            with self.assertRaisesRegex(ValueError,'write refused'):
                self.confirm()
        self.assertFalse(handoff.pending(self.path))
        self.assertFalse(lifecycle.history(self.path,self.source.base.head,'payment'))

    def test_recheck_skips_replacement_and_stale_payment(self):
        from order_keys import warehouse_revision
        heads = scope.payment_heads(self.confirm())
        h, = heads
        row = {'observed':True,'online':'other'}
        with patch('jst_shipping.read',return_value={warehouse_revision(h):row}), \
                patch.object(service,'run_order_payment',return_value=['checked']) as run:
            args = (self.path,heads,None,lambda *_:None,None)
            self.assertEqual(recheck_shipped_payments(*args), [])
            row['online'] = self.source.online
            h['preview_payment']['version'] += 1
            self.assertEqual(recheck_shipped_payments(*args), [])
            run.assert_not_called()
            h['preview_payment']['version'] -= 1
            self.assertEqual(recheck_shipped_payments(*args), ['checked'])
            self.assertEqual(run.call_args.args[1], [self.source.online])

    def test_second_reader_cannot_block_commit_of_another_writer(self):
        repo = lifecycle_home.repository(self.path)
        get = repo.headers
        seen = []
        def check(*args, **kw):
            if seen:
                with closing(sqlite3.connect(self.path, timeout=.25)) as writer:
                    writer.execute('BEGIN EXCLUSIVE')
                    writer.commit()
            seen.append(True)
            return get(*args,**kw)
        with TemporaryDirectory() as tmp, patch.object(lifecycle_home,'repository',return_value=repo), \
                patch.object(repo,'headers',side_effect=check):
            result = lifecycle_home.read(self.path,Path(tmp)/'home.db',{'all_records':True})
            self.assertTrue(result['records'])
        self.assertEqual(len(seen),2)


class BatchIsolation(unittest.TestCase):
    def test_recovery_poll_does_not_take_a_live_foreground_batch(self):
        case = orders.Service()
        case.setUp()
        self.addCleanup(case.tearDown)
        orders_ = [case.second_store(),case.h]
        plan = batches.preview_new(case.path,orders_,{'河北仓':orders.catalog(stock=100)})
        commit = jst_orders.commit
        called = []
        def in_flight(*args,**kwargs):
            with closing(sqlite3.connect(case.path)) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM jst_batches WHERE status='active'").fetchone()[0],1)
            self.assertEqual(batches.drain(case.path,before_work=lambda:called.append('stolen')), [])
            called.append('foreground')
            return commit(*args,**kwargs)
        with patch.object(jst_orders,'commit',in_flight):
            receipt = batches.execute(case.path,plan)
        self.assertEqual(called,['foreground'])
        self.assertEqual(len(receipt['generated']),2)
        self.assertEqual(batches.execute(case.path,plan)['generated'], receipt['generated'])

    def test_never_mix_other_batch_with_same_stage(self):
        rows = [{'batch':'a','position':3},{'batch':'b','position':1},{'batch':'a','position':2}]
        self.assertEqual(list(allocation_groups(rows)),[[rows[2],rows[0]],[rows[1]]])


class RecoveryGuards(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.s = Workflows(Path(tmp.name))

    def daily(self):
        identity = self.s.prepare([queue.head(1)])['id']
        self.s.update(identity, daily_preview=True)
        return identity

    def test_local_busy_retry_bounded_and_fenced(self):
        i = self.daily()
        token = self.s.claim(i)['execution_token']
        self.assertIsNone(self.s.defer_local_preview(i,'stale'))
        for attempt in (1,2):
            if attempt==2:
                token = self.s.claim(i)['execution_token']
            saved = self.s.defer_local_preview(i,token)
            self.assertEqual((saved['id'],saved['state'],saved['local_waits']),(i,'QUEUED',attempt))
        self.assertIsNone(self.s.defer_local_preview(i,self.s.claim(i)['execution_token']))

    def test_never_retry_a_reserved_or_started_external_task_as_local(self):
        i = self.daily()
        token = self.s.claim(i)['execution_token']
        for changes in [{'package':{'id':'p1'}},{'submission_started':True},{'purchase_id':'p1'}]:
            self.s.update(i,position=0,changes={'package':None,'purchase_id':None,
                           'submission_started':False,**changes})
            self.assertIsNone(self.s.defer_local_preview(i,token))

    def test_follow_bound_only_preserves_existing_manual_pause_and_po(self):
        record = dict(receipt_basis=queue.head(2),package={'id':'p1'},head=queue.head(2),
                      result={'binding':{'orderId':'PO0','status':'已作废'}})
        with self.s.db(True) as db:
            self.s._watch_bound(db,record)
        self.assertIsNone(self.s.schedule('p1'))
        record['result']['binding'].update(orderId='PO2',status='待提交')
        with self.s.db(True) as db:
            self.s._watch_bound(db,record)
        held = self.s.schedule('p1')
        self.assertEqual(held['order_id'],'PO2')
        self.assertTrue(held['enabled'])
        held.update(enabled=False,automation_paused=True)
        with self.s.db(True) as db:
            db.execute("UPDATE ax_schedules SET payload=? WHERE id='p1'",(json.dumps(held),))
            record['result']['binding']['orderId']='PO-other'
            self.s._watch_bound(db,record)
        self.assertEqual(self.s.schedule('p1'),held)
