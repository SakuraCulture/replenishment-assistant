"""Original-task authorization and failure isolation for first/changed delivery."""
from contextlib import closing
from copy import deepcopy
import unittest
from unittest.mock import patch

import jst_auto_order as auto
import jst_auto_order_store as store
import jst_one_click as flow
import jst_order_store as generations
import order_lifecycle
import test_jst_one_click as base
import work_repository as wr


class Review(unittest.TestCase):
    def setUp(self):
        self.case = case = base.OneClick()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.path = case.path
        self.port = case.component
        self.hb, self.sd = case.heads
        self.change(self.sd, '一次改址')

    def change(self, h, address):
        with closing(wr.read_connection(self.path)) as db:
            old = store.profile(db,h['store'],h['warehouse'])
        auto.save_profile(self.path,h['store'],h['warehouse'],
                          dict(old['values'], address=address),old['version'])

    def act(self,*heads):
        plan = flow.preflight(self.path,list(heads))
        self.assertFalse(plan['skipped'])
        return flow.execute(self.path,plan['ready'],self.port)

    def confirm(self,*rows):
        return flow.submit_reviews(self.path,list(rows),self.port)

    def current(self,head):
        with closing(wr.read_connection(self.path)) as db:
            return store.read_warehouse_order(db,head)

    def actions(self):
        return [call[0] for call in self.port.calls]

    def test_other_order_window_must_open_the_same_human_review(self):
        row, = self.act(self.sd)
        online = row['online']
        item, = [r for r in store.list_orders(self.path) if r['online']==online]
        self.assertTrue(item['one_click_review'])
        self.port.calls.clear()
        pending, = flow.saved_reviews(self.path,[item])
        self.assertEqual(pending['review']['file_sha'],row['review']['file_sha'])
        with auto.browser_session(self.port,lambda _:None,None) as browser:
            for approval in (None,{online:item['sequence']},{online:(item['sequence'],'old')}):
                result,=auto.process(self.path,[online],browser,'submit',approved=approval)
                self.assertFalse(result['ok'])
            self.assertFalse(self.port.calls)
            result,=auto.process(self.path,[online],browser,'submit',approved=flow.reviewed_scope([pending]))
        self.assertTrue(result['ok'])
        self.assertEqual(self.actions().count('order.import'),1)
        self.assertEqual(self.current(self.sd)['stage'],'IMPORTED')
        with self.assertRaises(auto.Check):
            flow.saved_reviews(self.path,[item])

    def test_existing_stock_preview_is_preserved_before_manual_delivery_confirmation(self):
        from jst_ui import preview_fresh
        plan, failures, _ = preview_fresh(self.path,[self.sd],self.port,False)
        self.assertFalse(failures)
        prepared = flow.preflight(self.path,[self.sd])
        shared = flow.use_plan(prepared,plan,{})
        self.assertEqual(shared['payload']['plans'][0]['bid'],plan['payload']['plans'][0]['bid'])
        row, = flow.execute(self.path,prepared['ready'],self.port,shared=shared)
        self.assertEqual(row['status'],'待人工核对下单')
        self.assertFalse(self.port.orders)
        self.confirm(row)
        self.assertEqual(self.actions().count('sync.start'),1)
        self.assertEqual(self.actions().count('order.import'),1)
        self.assertEqual(self.current(self.sd)['gid'],row['review']['gid'])

    def test_changed_delivery_stops_after_preview_and_reopens_without_browser(self):
        sd,hb = self.act(self.sd,self.hb)
        self.assertEqual(sd['status'],'待人工核对下单')
        self.assertEqual(sd['review']['contact']['address'],'一次改址')
        self.assertEqual(flow.review_lines(self.path,sd),[('0002','12','2','24')])
        self.assertEqual(hb['status'],'待人工确认付款')
        self.assertEqual(list(self.port.orders),[hb['online']])
        original = self.current(self.sd)
        self.assertEqual(original['stage'],'PREVIEWED')
        self.port.calls.clear()
        with patch.object(self.port,'acquire',side_effect=AssertionError('no lease while waiting')):
            again, = self.act(self.sd)
        self.assertEqual(again['online'],sd['online'])
        self.assertEqual(self.current(self.sd),original)
        self.assertEqual(self.actions(),[])
        sent, = self.confirm(again)
        self.assertEqual(sent['status'],'待人工确认付款')
        self.assertEqual(self.actions(),['order.stage_import','order.import','order.lookup','order.payment_detail'])
        self.port.calls.clear()
        stale, = self.confirm(sd)
        self.assertIn('已变化',stale['message'])
        self.assertFalse(self.actions())
        with closing(wr.read_connection(self.path)) as db:
            self.assertEqual(generations.active(db,self.sd),original['gid'])
            self.assertIsNone(order_lifecycle.current(db,self.sd,'payment'))
            self.assertTrue(flow._verified_binding(db,self.sd,auto._shop(db,self.sd),
                            store.profile(db,'T','山东仓'),None)[0])

    def test_unchosen_kept_in_original_scope_and_duplicate_rows_blocked(self):
        self.change(self.hb,'另一门店仓')
        a,b = self.act(self.sd,self.hb)
        with self.assertRaises(auto.Check):
            self.confirm(a,a)
        self.assertFalse(self.port.orders)
        self.confirm(b)
        self.assertEqual(list(self.port.orders),[b['online']])
        self.assertEqual(self.current(self.sd)['stage'],'PREVIEWED')
        self.assertEqual(self.act(self.sd)[0]['online'],a['online'])
        self.assertEqual(self.actions().count('sync.start'),2)
        self.assertEqual(self.actions().count('order.preview'),2)

    def test_pending_native_preview_is_not_a_license_for_another_document(self):
        row, = self.act(self.sd)
        another = dict(self.sd,oid='another',number='BH-another-SD')
        def credential():
            with closing(wr.read_connection(self.path)) as db:
                return flow._verified_binding(db,another,auto._shop(db,another),
                                              store.profile(db,'T','山东仓'),None)[0]
        self.assertIsNone(credential())
        with auto.browser_session(self.port,lambda _:None,None) as browser:
            action,=auto.process(self.path,[row['online']],browser,'preview')
        self.assertTrue(action['ok'])
        self.assertIsNone(credential())
        self.assertEqual(self.confirm(row)[0]['status'],'原任务待核')
        self.assertFalse(self.port.orders)
        self.confirm(*self.act(self.sd))
        self.assertTrue(credential())

    def test_double_change_after_preview_requires_a_new_review_same_file_owner(self):
        row, = self.act(self.sd)
        self.change(self.sd,'核对时再次改址')
        self.port.calls.clear()
        result, = self.confirm(row)
        self.assertIn('已更新',result['message'])
        self.assertFalse(self.port.calls)
        new,=self.act(self.sd)
        self.assertEqual(new['online'],row['online'])
        self.assertEqual(new['review']['gid'],row['review']['gid'])
        self.assertNotEqual(new['review']['file_sha'],row['review']['file_sha'])
        self.assertEqual(self.actions(),['order.preview'])
        self.confirm(row)
        self.assertFalse(self.port.orders)
        self.confirm(new)
        self.assertEqual(self.actions().count('order.import'),1)

    def test_reverting_pending_address_to_historical_value_still_needs_review(self):
        original, = self.act(self.sd)
        with closing(wr.read_connection(self.path)) as db:
            old = next(r for r in store.list_orders(self.path)
                       if r['warehouse']=='山东仓' and r['online']!=original['online'])
            address = store.read(db,old['online'])['payload']['profile']['values']['address']
        self.change(self.sd,address)
        row,=self.act(self.sd)
        self.assertEqual(row['status'],'待人工核对下单')
        self.assertEqual(row['online'],original['online'])
        self.assertEqual(row['review']['gid'],original['review']['gid'])
        self.assertEqual(row['review']['contact']['address'],address)
        self.assertFalse(self.port.orders)

    def test_preparation_missing_delivery_exits_before_stock(self):
        self.change(self.sd,'')
        plan = flow.preflight(self.path,[self.sd])
        self.assertFalse(plan['ready'])
        self.assertTrue(plan['skipped'][0]['edit_setup'])
        self.assertIn('地址',plan['skipped'][0]['message'])
        self.assertFalse(self.port.calls)
        with closing(wr.read_connection(self.path)) as db:
            self.assertIsNone(generations.active(db,self.sd))

    def test_stock_and_warehouse_proof_must_match_even_on_first_preview(self):
        self.port.accounts[1]['mappingVerified']=False
        row, = self.act(self.sd)
        self.assertEqual(row['status'],'待核')
        self.assertFalse(self.port.calls)
        self.port.accounts[1]['mappingVerified']=True
        self.port.after_sync = lambda:self.port.accounts[1].update(bindingVersion=90)
        row, = self.act(self.sd)
        self.assertEqual(row['status'],'待核')
        self.assertEqual(self.actions(),['sync.start'])

    def test_wrong_identity_does_not_get_saved_as_a_verified_preview(self):
        request = self.port.order
        def mismatch(action, spec, args):
            response=request(action,spec,args)
            if action=='order.preview':
                response['binding']['uid']='foreign'
            return response
        with patch.object(self.port,'order',side_effect=mismatch):
            result, = self.act(self.sd)
        self.assertEqual(result['status'],'预览待核')
        self.assertIsNone(self.current(self.sd)['proof'])
        row, = self.act(self.sd)
        self.port.accounts[1]['expectedCoid']='wrong'
        self.assertIn('仓账号',self.confirm(row)[0]['message'])
        self.assertEqual(self.actions(),['sync.start','order.preview','order.preview'])

    def test_different_reviewed_amount_or_online_id_never_submitted(self):
        pending,=self.act(self.sd)
        forged=deepcopy(pending)
        forged['review']['amount']='24.50'
        self.assertIn('核对内容已变化',self.confirm(forged)[0]['message'])
        forged['online']='BH000'
        self.assertIn('已变化',self.confirm(forged)[0]['message'])
        request = self.port.order
        def changed(action,spec,args):
            response=request(action,spec,args)
            if action=='order.stage_import':
                response['amount']='30'
            return response
        with patch.object(self.port,'order',side_effect=changed):
            self.assertIn('金额已变化',self.confirm(pending)[0]['message'])
        self.assertFalse(self.port.orders)
        current,=self.act(self.sd)
        self.assertEqual(self.actions().count('order.preview'),2)
        self.assertEqual(current['online'],pending['online'])
        self.assertEqual(current['status'],'待人工核对下单')

    def test_unconfirmed_failure_isolated_and_original_allocation_retained(self):
        self.port.missing_preview.add('山东仓')
        bad,good=self.act(self.sd,self.hb)
        self.assertEqual([bad['status'],good['status']],['预览待核','待人工确认付款'])
        self.port.missing_preview.clear()
        self.port.calls.clear()
        pending,=self.act(self.sd)
        self.assertEqual(self.actions(),['order.preview'])
        self.assertEqual(pending['review']['gid'],bad['allocated_gid'])
        self.assertEqual(pending['online'],bad['online'])

    def test_lost_receipt_after_manual_confirmation_is_query_only(self):
        row,=self.act(self.sd)
        self.port.drop_import_response=True
        self.assertEqual(self.confirm(row)[0]['status'],'导入结果待核')
        self.assertEqual(self.actions().count('order.import'),1)
        self.port.calls.clear()
        self.confirm(row)
        original,=self.act(self.sd)
        self.assertEqual(original['online'],row['online'])
        self.assertEqual(original['status'],'待人工确认付款')
        self.assertEqual(self.actions(),['order.lookup','order.payment_detail'])
        self.assertEqual(len(self.port.orders),1)
