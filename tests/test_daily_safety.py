"""Focused regressions for read-only history and task handoffs (no platform I/O)."""
import copy
import sqlite3
import unittest
from contextlib import closing
from unittest.mock import patch

from PySide6.QtWidgets import QApplication, QWidget, QLabel

import export_receipts
import jst_ui
import normal_delivery
import order_lifecycle as lifecycle
import operations_flow
import work_repository as wr
import test_jst_allocation_preview_ui as allocation_fixture
import test_signing_failures as signing_fixture
import test_operations_lifecycle as operations_fixture


def fixture(test, obj):
    obj.setUp()
    test.addCleanup(obj.doCleanups)
    test.addCleanup(obj.tearDown)
    return obj


class SearchOnly(unittest.TestCase):
    def test_online_and_observation_find_only_their_warehouse_and_never_bind(self):
        import order_tracking_refs as refs
        with closing(sqlite3.connect(':memory:')) as db:
            fields = '(oid,warehouse,online,internal,stage,proof)'
            db.execute('CREATE TABLE jst_auto_orders'+fields)
            db.execute('CREATE TABLE jst_auto_order_history'+fields)
            db.executemany('INSERT INTO jst_auto_orders VALUES (?,?,?,?,?,?)', [
                ('A','山东仓','BH01234',None,'IMPORT_UNKNOWN','{"original_exception":{"internal":"12345"}}'),
                ('A','河北仓','BH05678','67890','IMPORTED',None),
                ('B','山东仓','BH66666','11111','IMPORTED',None)])
            db.execute("INSERT INTO jst_auto_order_history VALUES('A','山东仓','BH00001','99999','CANCELLED',NULL)")
            db.execute('PRAGMA query_only=ON')
            scope = [dict(oid='A', warehouse=w) for w in ('山东仓','河北仓')]
            found = refs.lookup_numbers(db, scope)
        self.assertEqual(set(found),{('A','山东仓'),('A','河北仓')})
        tracking = dict(jst_numbers=[], jst_lookup=found['A','山东仓'])
        record = dict(warehouse='山东仓', platform_tracking=tracking)
        for term in ('bh01234','12345','bh00001','99999'):
            self.assertTrue(refs.matches(record,['山东仓',term],fields=['warehouse']))
        for term in ('bh012','1234','bh05678','67890','bh66666','11111'):
            self.assertFalse(refs.matches(record,[term],fields=['warehouse']))
        self.assertIn('历史线上单号',refs.lookup_note(tracking,'BH00001'))
        self.assertIn('待核，未关联',refs.lookup_note(tracking,'12345'))
        self.assertFalse(tracking['jst_numbers'])


class SigningScope(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        from business_scenes import SigningFooter
        self.f = fixture(self, signing_fixture.SigningFailures())
        self.batch = self.f.prepare()
        normal_delivery.execute_batch(self.f.repo, self.batch, self.f.output)
        self.receipt = self.f.task()
        self.record = self.f.work.get_job(wr.today(), bounded=True)
        self.h = QWidget()
        self.addCleanup(self.h.close)
        self.h.overview_page = self.h
        self.h.status = QLabel(self.h)
        self.h.work_repository = self.f.work
        self.h.production = object()
        self.h.loaded = object()
        self.h.results = self.record['payload']['results']
        self.h.job_day = wr.today()
        self.h.scheduled_source_run = 'first-run'
        self.h.worker = self.h.readonly = self.h.input_dirty = False
        self.footer = SigningFooter(self.h)
        self.footer.update_receipt(self.receipt)

    def test_changed_target_blocks_even_direct_slots(self):
        self.assertEqual(len(self.footer.current_heads()), 2)
        with patch('PySide6.QtWidgets.QFileDialog.getOpenFileNames') as chooser:
            self.h.readonly = True
            self.footer.import_signed_returns()
            self.footer.open_followup()
            self.footer.sync()
            self.assertFalse(self.footer.import_returns.isEnabled())
            self.h.job_day = '2001-01-01'
            self.footer.sync()
            self.assertFalse(self.footer.results.isEnabled())
            self.assertFalse(self.footer.folder.isEnabled())
            self.assertIsNone(self.footer.receipt)
            chooser.assert_not_called()

    def test_same_day_same_store_changed_run_or_result_drops_receipt(self):
        for change in ('run', 'result', 'work'):
            with self.subTest(change):
                self.footer.update_receipt(self.receipt)
                self.assertEqual(len(self.footer.current_heads()), 2)
                if change == 'run':
                    self.h.scheduled_source_run = 'other'
                elif change == 'result':
                    self.h.results = copy.deepcopy(self.h.results)
                else:
                    self.h.loaded = object()
                self.assertFalse(self.footer.current_heads())
                self.assertIsNone(self.footer.receipt)

    def test_scope_changed_in_file_chooser_never_imports(self):
        def changed(*args):
            self.h.scheduled_source_run = 'changed'
            return (['must-not-be-read.xlsx'], '')
        with patch('PySide6.QtWidgets.QFileDialog.getOpenFileNames', side_effect=changed), \
             patch('lifecycle_batch_ui.import_batch') as call:
            self.footer.import_signed_returns()
            call.assert_not_called()
            self.assertIn('未导入', self.h.status.text())

    def test_other_window_and_missing_receipt_fail_closed(self):
        with closing(self.f.work.connect()) as db, db:
            db.execute('UPDATE warehouse_execution_heads SET epoch=epoch+1')
        self.assertFalse(self.footer.current_heads())
        self.assertIn('停止本轮回传', self.h.status.text())
        (export_receipts.directory(self.f.work.path)/(self.receipt['id']+'.json')).unlink()
        self.assertIsNone(self.footer.refresh_receipt())
        self.assertFalse(self.footer.results.isEnabled())

    def test_original_restore_and_pre_r88_proof(self):
        import daily_signing_state as signing
        for legacy in (False, True):
            with self.subTest(legacy):
                rec = copy.deepcopy(self.record)
                if legacy:
                    receipt = self.f.task()
                    del receipt['work_revision']
                    export_receipts.update(self.f.work.path, receipt)
                signing.resume(self.f.work.path, rec)
                self.assertEqual(rec['verified_export']['id'], self.receipt['id'])
                self.assertEqual(len(rec['verified_signatures'][0]['warehouse_heads']), 2)
                rec = dict(self.record, revision='unrelated-work-revision')
                signing.resume(self.f.work.path, rec)
                self.assertNotIn('verified_export', rec)
        self.record['payload']['results']['S1']['rows'][0]['AS'] = 99000
        signing.resume(self.f.work.path, self.record)
        self.assertNotIn('verified_signatures', self.record)

    def test_mixed_export_and_pending_signature_are_not_handed_off(self):
        self.receipt['pending_signature'] = True
        self.footer.update_receipt(self.receipt)
        self.assertFalse(self.footer.successful_heads())
        self.receipt['files'][-1]['day'] = '1999-12-31'
        self.footer.update_receipt(self.receipt)
        self.assertFalse(self.footer.results.isEnabled())


class AllocationScope(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        allocation_fixture.AllocationPreviewUI.setUpClass()

    def setUp(self):
        self.f = fixture(self, allocation_fixture.AllocationPreviewUI())
        self.f.unavailable.clear()
        self.h = self.f.host
        self.case = self.f.case
        self.wh = '河北仓'
        self.head = self.case.heads[self.wh]

    def open(self, heads=None, **options):
        f = self.f
        count = len(f.center.items)
        d = jst_ui.generate(self.h, self.h, heads or [self.head], fresh=True, guided=True,
                            on_receipt=f.saved.append, **options)
        f.wait(lambda: len(f.center.items) > count and not d.previewing)
        return d, f.preview_task()

    def test_reopen_after_save_is_read_only_even_with_live_platform_order(self):
        d, task = self.open()
        self.assertTrue(d.generate_btn.isEnabled(), d.status.text())
        self.assertEqual(task.state, 'REVIEW')
        d.generate_btn.click()
        self.f.wait(lambda: self.f.saved and d.worker is None)
        gid, = self.f.saved[0]['generated']
        self.case.order(self.wh, gid)
        self.assertEqual(task.state, 'COMPLETE')
        with patch('jst_ui.detail') as detail:
            task.route()
            detail.assert_called_once_with(self.h, self.h, (), frozen_gids=(gid,))
        self.assertEqual(self.f.requests, [self.wh])
        self.assertEqual(len(self.f.saved), 1)
        self.assertEqual(len(self.case.jst.orders), 1)

    def test_old_closed_preview_cannot_reopen_a_new_dialog_with_same_key(self):
        d, task = self.open()
        token=d.plan['payload']['runid']
        digest=d.plan['digest']
        d.reject()
        self.f.app.processEvents()
        self.assertEqual(task.state, 'CANCELLED')
        other, other_task = self.open()
        with patch('PySide6.QtWidgets.QMessageBox.information') as info:
            task.route()
            info.assert_called_once()
        self.assertIs(other_task.route(), other)
        # The same unconfirmed scope restores its stock and ordering, not an old dialog.
        self.assertIsNot(task,other_task)
        self.assertTrue(other.plan['resumed'])
        self.assertEqual((other.plan['payload']['runid'],other.plan['digest']),(token,digest))
        self.assertIn('尚未确认',other.status.text())
        self.assertEqual(self.f.saved,[])
        self.assertEqual(self.f.requests,[self.wh])
        other.preview_btn.click()
        self.f.wait(lambda: not other.previewing)
        self.assertEqual(self.f.requests, [self.wh]*2)
        self.assertNotEqual(other.plan['payload']['runid'],token)
        self.assertEqual(self.f.saved,[])

    def test_new_allocation_in_another_window_rejects_stale_confirmation(self):
        d, task = self.open()
        gid = self.case.allocate([self.wh])[self.wh]
        d.generate_btn.click()
        self.assertFalse(d.generate_btn.isEnabled())
        self.assertFalse(self.f.saved)
        self.assertEqual(self.f.requests, [self.wh])
        with closing(sqlite3.connect(self.case.path)) as db:
            self.assertEqual(jst_ui.service.active(db,self.head), gid)

    def test_already_allocated_warehouse_skipped_before_export_only(self):
        self.case.allocate([self.wh])
        d, task = self.open(list(self.case.heads.values()))
        self.assertEqual(self.f.requests, ['山东仓'])
        self.assertTrue(d.generate_btn.isEnabled(), d.status.text())
        self.assertEqual([p['head']['warehouse'] for p in d.plan['payload']['plans']], ['山东仓'])
        self.assertEqual([p['head']['warehouse'] for p in d.plan['payload']['skipped']], [self.wh])
        self.assertEqual(task.state, 'PARTIAL')

    def test_explicit_redo_allowed_but_late_platform_status_change_is_guarded(self):
        from allocation_visit import stamp
        gid = self.case.allocate([self.wh])[self.wh]
        with closing(sqlite3.connect(self.case.path)) as db:
            basis = stamp(db, self.head)
        d, task = self.open(replacements={(self.head['oid'],self.wh):basis})
        self.assertTrue(d.generate_btn.isEnabled(), d.status.text())
        self.case.order(self.wh, gid)
        import jst_batches
        with self.assertRaisesRegex(wr.Conflict, '原单状态已变化'):
            jst_batches.execute(self.case.path, d.plan)
        task.route()
        self.assertEqual(task.state, 'CANCELLED')
        self.assertEqual(self.f.requests, [self.wh])
        self.assertFalse(self.f.saved)

    def test_review_advances_by_exact_orders_not_entire_batch(self):
        from production_tasks import Item, resolve_review
        item = Item('key','preview','',None,None,None,frozenset(),0,state='REVIEW',
                    key=('jst-order-preview',('a','b')), jst_online=frozenset(('a','b')))
        self.f.center.items.append(item)
        resolve_review(self.f.center, 'jst-order-preview', ['a','other'], 'finished')
        self.assertEqual(item.state, 'REVIEW')
        self.assertEqual(item.advanced, {'a'})
        resolve_review(self.f.center, 'jst-order-preview', ['b'], 'finished')
        self.assertEqual(item.state, 'COMPLETE')


class ZeroRows(unittest.TestCase):
    def setUp(self):
        self.f = fixture(self, operations_fixture.Operations())
        self.f.route()

    def test_adopted_blanks_and_zeros_preserve_origin_only_genuine_extras_warn(self):
        f = self.f
        f.f.save('return', [{'门店确认数量':None},{'商品编码':'other','门店确认数量':0}])
        p = operations_flow.adopt_plan(f.path,[f.h])
        doc = p['plans'][0]['payload']
        self.assertFalse(doc['extra'])
        self.assertFalse(doc['basis']['products'])
        self.assertEqual({r['sku']:r['quantity_origin'] for r in doc['rows']}, {'0001':'blank','other':'zero'})
        for row in doc['rows']:
            self.assertEqual(row['base_quantity'],'0')
            self.assertEqual(row['upstream_quantity'],'0')
        lifecycle.commit(f.path,p)
        self.assertFalse(operations_flow.adopt_plan(f.path,[f.h])['plans'][0]['changed'])
        changed=f.f.plan(f.f.scan('operations', [
            {'门店确认数量':2}, {'商品编码':'NEW0','门店确认数量':0},
            {'商品编码':'NEW1','门店确认数量':9}]))['plans'][0]
        self.assertEqual(set(changed['payload']['extra']), {'NEW0','NEW1'})
        self.assertEqual(changed['payload']['rows'][0]['difference'], '2')

    def test_omitted_signed_zero_not_misreported_as_extra(self):
        f = self.f
        f.f.save('return',[{'商品编码':'other','门店确认数量':2}])
        p = operations_flow.adopt_plan(f.path,[f.h])['plans'][0]['payload']
        self.assertFalse(p['extra'])
        self.assertEqual(next(r for r in p['rows'] if r['sku']=='0001')['quantity_origin'],'missing')

    def test_old_adoption_preserves_version_and_document_digest(self):
        f = self.f
        f.f.save('return',[{'门店确认数量':None}])
        original = lifecycle.rules.reconcile
        with patch.object(lifecycle.rules,'reconcile', wraps=original) as mock:
            mock.side_effect = lambda r,p,**kw:original(r,p,pending=kw['pending'])
            old = operations_flow.adopt_plan(f.path,[f.h])
        self.assertEqual(old['plans'][0]['payload']['extra'],['0001'])
        current = lifecycle.commit(f.path, old)[0]
        replay = operations_flow.adopt_plan(f.path,[f.h])
        plan = replay['plans'][0]
        self.assertFalse(plan['changed'])
        self.assertEqual(plan['review_extra'], [])
        self.assertEqual(plan['review_origins'],['blank'])
        self.assertEqual(plan['digest'],old['plans'][0]['digest'])
        self.assertEqual(lifecycle.commit(f.path,replay)[0]['version'],current['version'])


class ExceptionRecovery(unittest.TestCase):
    def setUp(self):
        import test_jst_order_payment as payment_fixture
        self.f = payment_fixture.OrderPayment()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.portal = self.f.portal
        self.portal.combined_lookup = True
        self.portal.qty, self.portal.price = '40', '2'
        self.portal.freight, self.portal.total = '0', '80'
        self.online = self.f.online
        self.path = self.f.path

    def action(self, action='recover'):
        from jst_auto_order import process
        from jst_fulfillment import pull_order_payment
        return process(self.path,[self.online],self.portal,action,prepare_payment=pull_order_payment)[0]

    def hold(self, *, accepted=True, waiting=True):
        request = self.portal.request
        binding = self.f.base.read(self.online)['proof']['binding']
        def submit(name, *, online, **kwargs):
            result = request(name,online=online,**kwargs)
            if name != 'import':
                return result
            current = self.portal.orders[online]
            current.update(status='exception',native_status='异常',buyer_check='unavailable',contact_ok=False)
            if waiting:
                current.update(exception_kind='waiting_merge')
            if not accepted:
                return result
            return {'dispatched':True, 'receipt':dict(online=online,binding=binding,success_count=1,
                    fail_count=0,text='成功条数：1，失败条数：0',observed_at='2026-12-14T01:15:17.000Z')}
        self.portal.request = submit
        return self.action('submit')

    def test_waiting_merge_is_not_absence_and_never_sends_again(self):
        from jst_auto_order_store import list_orders
        from jst_manual_order import _ready_for_handoff
        from jst_fulfillment_jobs import waiting_review
        response = self.hold()
        self.assertFalse(response['ok'])
        self.assertIn('已受理', response['reason'])
        row, = list_orders(self.path)
        for word in ('等待订单合并','6001',self.online,'订单 → 订单','核对原平台订单','测试企业'):
            self.assertIn(word,row['reason'])
        self.assertEqual(row['stage_label'],'等待订单合并 · 原单待核')
        self.assertIsNone(row['internal'])
        self.assertFalse(_ready_for_handoff(self.f.base.read(self.online)))
        self.assertFalse(waiting_review(self.path))
        for action in ('recover','recover','preview','submit'):
            current = self.action(action)
            self.assertFalse(current['ok'])
            self.assertNotIn('payment',current)
            self.assertEqual(response['sequence'],current['sequence'])
        self.assertEqual(self.portal.calls.count(('import',self.online)),1)
        self.assertEqual(self.portal.calls.count(('stage_import',self.online)),1)
        self.assertEqual(self.portal.calls.count(('preview',self.online)),1)
        self.assertEqual(self.portal.calls.count(('audit',self.online)),0)

    def test_unknown_abnormal_cannot_be_labeled_as_waiting_or_unsubmitted(self):
        from jst_auto_order_store import list_orders
        self.hold(accepted=False,waiting=False)
        row, = list_orders(self.path)
        self.assertEqual(row['stage_label'],'异常 · 原单待核')
        self.assertNotIn('已受理',row['reason'])
        self.assertNotIn('可预览原文件',row['reason'])
        for status in ('被合并','被拆分'):
            self.portal.orders[self.online]['native_status']=status
            result = self.action()
            self.assertFalse(result['ok'])
            self.assertEqual(result['original_exception']['status'],status)
            self.assertNotIn('waiting_merge',result['original_exception'])
            self.assertIsNone(result['internal'])

    def test_changed_id_missing_or_different_items_wait_same_id_recovers(self):
        from jst_fulfillment_jobs import waiting_review
        self.hold()
        self.portal.orders.pop(self.online)
        self.assertIn('保留上次异常',self.action()['reason'])
        self.portal.orders[self.online] = dict(internal='8002', status='awaiting',native_status='已付款待审核')
        self.assertIn('不自动换号',self.action()['reason'])
        self.portal.orders[self.online]['internal']='6001'
        self.portal.qty, self.portal.total = '39','78'
        # V2.2 F19. Confirm the unchanged order identity and log the actual
        # product change, without inferring real payment or repeating import.
        changed=self.action()
        self.assertTrue(changed['ok'] and changed['original_bound'])
        self.assertEqual((changed['internal'],changed['payment']['state']),('6001','READY'))
        with closing(wr.read_connection(self.path)) as db:
            actual=lifecycle.current(db,self.f.base.head,lifecycle.JST_ORDER)['payload']
            self.assertEqual(actual['differences'],[dict(sku='0001',actual=['39','2'],
                                                       allocated=['40','2'],reasons=['减量'])])
            self.assertIsNone(lifecycle.current(db,self.f.base.head,'payment'))
        self.assertEqual(self.portal.calls.count(('import',self.online)),1)
        self.portal.qty, self.portal.total = '40','80'
        result = self.action()
        self.assertEqual((result['stage'],result['internal'],result['payment']['state']),('IMPORTED','6001','READY'))
        self.assertNotIn('original_exception',self.f.base.read(self.online)['proof'])
        self.assertFalse(lifecycle.snapshot(self.path,self.f.base.head)['present']['payment'])
        self.assertEqual(self.portal.calls.count(('import',self.online)),1)

    def test_bound_exception_invalidates_unsaved_payment_instead_of_releasing_new_order(self):
        import jst_fulfillment as fulfillment
        self.assertEqual(self.action('submit')['payment']['state'],'READY')
        plan,_=fulfillment.prepare_review(self.path,[self.online])
        self.portal.orders[self.online].update(status='exception',native_status='异常',exception_kind='waiting_merge')
        result = self.action()
        self.assertFalse(result['ok'])
        self.assertEqual((result['stage'],result['internal']), ('REVIEW','6001'))
        with self.assertRaises(ValueError):
            fulfillment.prepare_review(self.path,[self.online])
        with self.assertRaises(ValueError):
            lifecycle.commit(self.path,plan)
        self.assertFalse(lifecycle.snapshot(self.path,self.f.base.head)['present']['payment'])

    def test_manual_cancellation_cannot_claim_another_number_or_mark_absent(self):
        import jst_manual_outcome as manual
        response = self.hold()
        with patch.object(manual,'allowed',return_value={manual.ABSENT,manual.CANCEL}):
            for action,number,phrase in ((manual.ABSENT,'','原单|平台'),(manual.CANCEL,'9876','内部单号')):
                with self.subTest(action),self.assertRaisesRegex(ValueError,phrase):
                    manual.resolve(self.path,self.online,response['sequence'],action,'隔离操作员','测试原平台异常',
                                   next(iter(manual.PROOFS[action])),'仅供隔离用例核实',number)
        self.assertEqual(self.f.base.read(self.online)['sequence'],response['sequence'])
