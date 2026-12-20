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

    def test_payment_filters_preserve_all_rows_columns_and_confirmation_scope(self):
        plan, overview = service.prepare_review(self.path,self.source.keys)
        overview[0]['allocated_lines'].extend([['X%03d' % i,'1','1.20'] for i in range(201)])
        d = self.payment_view(plan,overview)
        self.assertEqual(len(d.model.headers),16)
        self.assertEqual(d.model.pages,2)
        self.assertEqual(len(d.model.indices),202)
        self.assertTrue(all(len(row)==16 for row in d.model.rows))
        d.model.show_page(2)
        self.assertEqual(d.model.rowCount(),2)
        self.assertEqual(d.model.data(d.model.index(1,8)),'X200')
        d.complete.setChecked(True)
        d.category.setCurrentText('与上游需求有变化')
        self.assertFalse(d.complete.isChecked())
        self.assertFalse(d.save.isEnabled())
        self.assertEqual([r[8] for r in d.model.rows],['0001'])
        d.category.setCurrentText('实配与付款差异')
        self.assertEqual(len(d.model.indices),202)
        d.search.setText('X200')
        self.assertEqual(d.model.rowCount(),1)
        self.assertEqual(d.model.data(d.model.index(0,8)),'X200')
        d.search.clear()
        d.category.setCurrentText('全部')
        self.assertEqual(len(d.model.indices),202)
        self.assertEqual(d.model.rows[0][3:10],['40','12','-28','33.00','-47.00','0001','80.00'])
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


class SignedBatchProgress(unittest.TestCase):
    def setUp(self):
        from types import SimpleNamespace
        from fulfillment_layout import OrderLayout
        self.bridge = b = OrderLayout.__new__(OrderLayout)
        self.hb, self.sd = heads = [dict(oid='shop', warehouse=w, revision=1, digest='frozen')
                                   for w in ['河北仓','山东仓']]
        self.keys = {(h['oid'],h['warehouse']) for h in heads}
        b.signed_batch = True
        b.saved_handoff = ('operations', heads)
        b.page = SimpleNamespace(fixed_scope=heads,checked={},matched_keys=set(self.keys),
                                 table=SimpleNamespace(isEnabled=lambda:True))
        b.continuation_refs = set()
        b.decision_refs = set()

    def test_filtered_out_or_unchecked_sibling_cannot_run_in_batch(self):
        b = self.bridge
        self.assertTrue(b.batch_action_matches())
        b.page.matched_keys.remove(('shop','山东仓'))
        self.assertFalse(b.batch_action_matches())
        b.page.matched_keys = self.keys
        b.page.checked = {('shop',1,'河北仓'):self.hb}
        b.page.action_heads = lambda:[self.hb]
        self.assertFalse(b.batch_action_matches())
        b.continuation_refs = self.keys
        b.decision_refs = {('shop','河北仓')}
        self.assertTrue(b.batch_action_matches())
        b.decision_refs = {('shop','山东仓')}
        self.assertFalse(b.batch_action_matches())

    def test_late_handoff_cannot_replace_current_batch(self):
        b = self.bridge
        recorded = b.saved_handoff
        for head in (dict(self.sd,oid='another'),dict(self.hb,revision=2),dict(self.sd,digest='changed')):
            b.set_handoff([dict(stage='operations',head=head,version=1)])
            self.assertIs(b.saved_handoff,recorded)

    def test_remaining_returns_preserve_original_selection_and_identity(self):
        b = self.bridge
        b.report = {'awaiting_returns':[['shop','山东仓'],['other','河北仓']]}
        self.assertEqual(b.remaining_returns(), [self.sd])
        b.page.checked = {('shop',1,'河北仓'):self.hb}
        b.page.action_heads = lambda:[self.hb]
        self.assertEqual(b.remaining_returns(), [])


class TrackingContinuity(unittest.TestCase):
    def test_only_matching_daily_local_preview_clears_exception(self):
        from business_flow import needs_attention
        import daily_batch
        head = dict(oid='a',warehouse='河北仓',number='A-HB',store='a',revision=1,current_revision=1,
                    visibility_token=0,digest='signed',execution_epoch=0)
        item = dict(key='A-HB',state='PREPARED',head=head,
                    package=dict(id='preview',package_sha256='sha'),
                    expected_payment=dict(version=1,digest='paid'))
        job = dict(kind='prepare',state='READY',daily_preview=True,items=[item])
        with TemporaryDirectory() as name:
            path = Path(name)/'workbench.sqlite3'
            folder = path.parent/'aoxiang'
            folder.mkdir()
            state = folder/'component-state'
            state.mkdir()
            with closing(sqlite3.connect(state/'state.sqlite')) as component, component:
                basis = dict(head, signedDigest='signed',paymentVersion=1,paymentDigest='paid')
                component.execute('CREATE TABLE purchase_creates(id,state,platform_order,payload)')
                component.execute("INSERT INTO purchase_creates VALUES ('preview','RESERVED',NULL,?)",
                                  (json.dumps(dict(intent=dict(basis=basis),uploadAttempted=False)),))
            with closing(sqlite3.connect(folder/'workflows.sqlite3')) as db:
                db.execute('CREATE TABLE ax_workflows(id,payload)')
                def project(batch=job, version=1, epoch=0, **tracking):
                    db.execute('DELETE FROM ax_workflows')
                    db.execute('INSERT INTO ax_workflows VALUES (?,?)',('p',json.dumps(batch)))
                    db.commit()
                    row = dict(head, next='receipt',execution_epoch=epoch,
                               present={'payment':True},health={'payment':True},
                               platform_tracking=dict(payment_positive=True,payment_basis=(version,'paid'),**tracking))
                    daily_batch.project_purchase_progress(path,[row],None)
                    return row
                valid = project()
                self.assertTrue(valid['purchase_preview_ready'])
                self.assertFalse(needs_attention(valid))
                self.assertEqual(valid['status'],daily_batch.PURCHASE_REVIEW)
                self.assertTrue(needs_attention(dict(valid, execution_conflict=True)))
                for other in (project(version=2), project(epoch=1), project(await_binding=True),
                              project(purchase_issue='待核原单'), project(dict(job,kind='upload')),
                              project(dict(job,items=[item,item])),project(dict(job, state='PAUSED')),
                              project(dict(job,items=[dict(item,submission_started=True)]))):
                    self.assertFalse(other.get('purchase_preview_ready'))
                    self.assertTrue(needs_attention(other))
                with closing(sqlite3.connect(state/'state.sqlite')) as component, component:
                    component.execute("UPDATE purchase_creates SET state='SUBMITTING'")
                self.assertTrue(needs_attention(project()))

    def test_commit_mid_query_discards_mixed_page_and_keeps_scope(self):
        import daily_batch
        import normal_orders
        import work_repository as wr
        from tracking_query import Query
        from test_signing_row_blocks import signing_fixture
        with TemporaryDirectory() as root:
            repo = normal_orders.Repository(wr.Repository(root))
            fixture = signing_fixture([('A', ('河北仓', '山东仓'), 12)], count=3)
            head, = repo.confirm(fixture, ['A'], None, {}, headers_only=True)
            request = {'kind':'daily_batch', 'from':wr.today(), 'to':wr.today(),
                       'scope':[[head['oid'],wh] for wh in ('河北仓','山东仓')], 'page':0}
            page = daily_batch.page
            attempts = []
            def during_read(path, req, result):
                snapshot = page(path, req, result)
                attempts.append([row['warehouse'] for row in snapshot['records']])
                if len(attempts)==1:
                    with closing(repo.work.writer()) as db, db:
                        db.execute("UPDATE warehouse_execution_heads SET state='not_participating' "
                                   "WHERE oid=? AND warehouse='山东仓'",(head['oid'],))
                return snapshot
            with closing(Query(repo.work.path, Path(root)/'cache.sqlite3')) as reader, \
                 patch.object(daily_batch,'page',during_read):
                final = reader.read(request, None, lambda _:None)
                self.assertCountEqual(attempts[0], ['河北仓','山东仓'])
                self.assertEqual(attempts[1:], [['河北仓']])
                self.assertEqual(final['tracking_metrics']['snapshot_retries'],1)
                self.assertEqual([row['warehouse'] for row in final['records']],['河北仓'])
                self.assertEqual(len(request['scope']),2)

    def test_repeat_drift_bounded_and_does_not_retry_other_conflicts(self):
        from tracking_query import Query, _SnapshotChanged
        with closing(Query('unused',None)) as reader, patch('tracking_query.time.sleep'), \
             patch.object(reader, '_read_once',side_effect=_SnapshotChanged('变更')) as read:
            with self.assertRaisesRegex(Conflict,'变更'):
                reader.read({},None,lambda _:None)
            self.assertEqual(read.call_count,4)
            self.assertIsNone(reader.result)
            self.assertIsNone(reader.projection)
            read.side_effect = Conflict('依据已变')
            with self.assertRaisesRegex(Conflict,'依据已变'):
                reader.read({},None,lambda _:None)
            self.assertEqual(read.call_count,5)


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
