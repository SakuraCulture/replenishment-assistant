"""Final edits cross storage/sign/export boundaries, isolated generated database."""
import copy
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from test_preissue import row,result,edit,listing
import preissue as p
import work_repository as wr
import normal_orders as no
import normal_delivery as delivery
import normal_exports as ne
import history_forms
import result_semantics as sem
from version_info import MODEL_VERSION
from runtime_support import Cancelled


class ArchiveAdjustmentTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name);self.work=wr.Repository(self.root/'settings');self.repo=no.Repository(self.work)
    def tearDown(self):self.tmp.cleanup()
    def payload(self,r):
        return {'schema':1,'day':wr.today(),'model_version':MODEL_VERSION,'input_dirty':False,'results':{'S1':r},'states':{'S1':{'state':'已完成','name':'合成店'}}}
    def adjusted(self,r,edits,lists=None):
        v=p.preview(r,edits,wr.today(),lists=lists);return p.finalize(v,[x['id'] for x in v['risks']])
    def test_roundtrip_signature_history_and_original_immutable(self):
        r=result();before=copy.deepcopy(r);a=self.adjusted(r,{'a':edit(0)});payload=self.payload(a)
        saved=self.work.save_job(wr.today(),payload);restored=self.work.get_job(wr.today())['payload'];self.assertEqual(restored,payload)
        p.validate_payload(restored,['S1']);orders=self.repo.confirm(restored,['S1'],saved['revision'],{'S1':None});order=orders[0]
        self.assertEqual(order['payload']['result'],a);self.assertEqual(p.original(a),before)
        form=history_forms.form(self.repo,order,'签发前调整','a');self.assertIn(['最终签发量','0','数字'],form)
        self.assertIn(['原自动安排量','24','数字'],form)
        self.assertEqual(ne.decision(a['rows'][0]),'人工不补');self.assertEqual(r,before)
    def test_pending_blocks_both_entry_points_no_archive(self):
        payload=self.payload(result());payload['preissue_drafts']={'S1':{'edits':{'a':edit(0)}}}
        self.work.save_job(wr.today(),payload)
        for fn in [lambda:delivery.prepare_batch(self.repo,payload,['S1']),lambda:self.repo.confirm(payload,['S1'],None,{'S1':None})]:
            with self.assertRaisesRegex(ValueError,'待核对'):fn()
        self.assertEqual(self.repo.headers(),[])
    def test_saved_draft_with_only_blocked_goods_can_sign_other_goods(self):
        r = result([row(), dict(row('bad',1,1,0), BV=None)])
        payload = self.payload(r)
        payload['preissue_drafts'] = {'S1':{'edits':{'bad':edit(24)}}}
        batch = delivery.prepare_batch(self.repo,payload,['S1'])
        self.assertEqual(batch['plans'][0]['blocked_products'],1)
        saved = delivery.execute_batch(self.repo,batch,self.root/'signed.xlsx')
        frozen = self.repo.get(wr.today(),'S1',saved['orders'][0]['revision'])['payload']['result']
        self.assertEqual([sem.order_quantity(d) for d in frozen['rows']],[24,0])

    def test_empty_draft_can_mean_restore_previously_applied_changes(self):
        r = self.adjusted(result(),{'a':edit(48)})
        payload = self.payload(r)
        payload['preissue_drafts'] = {'S1':{'edits':{}}}
        with self.assertRaisesRegex(ValueError,'待核对'):
            delivery.prepare_batch(self.repo,payload,['S1'])
        payload['preissue_drafts']['S1']['edits'] = p.requests(r)
        self.assertFalse(p.draft_needs_review(r,payload['preissue_drafts']['S1']))
    def test_product_blocks_freeze_zero_without_holding_up_the_order(self):
        from openpyxl import load_workbook

        r = result([row(), dict(row('missing-price',1,1,0), BV='待核'),
                    dict(row('missing-pack',1,1,2), BD=None)])
        before = copy.deepcopy(r)
        payload = self.payload(r)
        batch = delivery.prepare_batch(self.repo,payload,['S1'])
        self.assertEqual(batch['plans'][0]['blocked_products'],2)
        saved = delivery.execute_batch(self.repo,batch,self.root/'signed.xlsx')
        with (self.root/'signed.xlsx').open('rb') as file:
            book = load_workbook(file,read_only=True)
            try:
                self.assertEqual([cells[4] for cells in book[ne.SHEETS[-1]].iter_rows(min_row=2, values_only=True)],['a'])
            finally:
                book.close()
        revision = saved['orders'][0]['revision']
        frozen = self.repo.get(wr.today(),'S1',revision)['payload']['result']
        self.assertEqual([sem.order_quantity(d) for d in frozen['rows']],[24,0,0])
        self.assertEqual(frozen['rows'][1]['AS'],1)
        self.assertEqual(p.original(frozen),before)
        p.validate_result(frozen,wr.today())
        self.assertEqual(r,before)
    def test_reexport_reuses_a_signed_revision_with_legacy_product_data(self):
        r = result([row(), dict(row('legacy-stock',12,1,2), K=None)])
        payload = self.payload(r)
        with patch.object(p,'signing_result',side_effect=lambda result,*args,**kwargs:result):
            previous, = self.repo.confirm(payload,['S1'],None,{'S1':None})
        batch = delivery.prepare_batch(self.repo,payload,['S1'])
        self.assertTrue(batch['plans'][0]['same'])
        self.assertEqual(batch['plans'][0]['old']['revision'],previous['revision'])
        self.assertEqual(self.repo.get(wr.today(),'S1')['payload']['result'],r)
    def test_all_store_atomic_validation(self):
        a=self.adjusted(result(),{'a':edit(0)});b=copy.deepcopy(a);b['store']='S2'
        for d in b['rows']:d['B']='S2'
        payload=self.payload(a);payload['results']['S2']=b;payload['states']['S2']={'state':'已完成','name':'B'}
        with self.assertRaises(ValueError):self.repo.confirm(payload,['S1','S2'],None,{'S1':None,'S2':None})
        self.assertEqual(self.repo.headers(),[]);self.assertIsNone(self.work.get_job(wr.today()))
    def test_cancel_and_retry_unchanged(self):
        payload=self.payload(self.adjusted(result(),{'a':edit(0)}));stop=threading.Event();stop.set()
        with self.assertRaises(Cancelled):self.repo.confirm(payload,['S1'],None,{'S1':None},cancel=stop)
        self.assertEqual(self.repo.headers(),[]);stop.clear();self.repo.confirm(payload,['S1'],None,{'S1':None},cancel=stop)
        self.assertEqual(len(self.repo.headers()),1)
    def test_new_list_group_exactly_once_and_wholesale_qty(self):
        d=row('new',0,24);d.update(H=0,I=0,J=0,K=0,L=0,N=40);r=result([row(),d]);li=listing(['new'])
        filled=p.list_edits(r,li,'minimum');a=self.adjusted(r,filled['edits'],filled['lists']);order=self.repo.confirm(self.payload(a),['S1'],None,{'S1':None})[0]
        grouped=ne.groups(a,None);self.assertEqual([d['E'] for d in grouped['本月新品']],['new']);self.assertEqual([d['E'] for d in grouped['中心仓动销补货清单']],['a'])
        self.assertEqual(ne.decision(a['rows'][1]),'新品补足');path=self.root/'signed.xlsx';ne.export(order,path,warehouse='河北仓')
        import openpyxl
        with path.open('rb') as f:
            book=openpyxl.load_workbook(f);self.assertEqual(book.sheetnames,[*ne.SHEETS,'系统关联信息']);self.assertEqual(book['本月新品']['Q2'].value,24);self.assertEqual(book['本月新品']['U2'].value,'新品补足');book.close()
        import order_lifecycle
        h={**order,'warehouse':'河北仓'};h.pop('payload')
        snapshot=order_lifecycle.snapshot(self.work.path,h)
        values={d[0]:d[2] for d in snapshot['rows']};self.assertEqual(values['new'],24)
    def test_unmodified_archived_old_revision_still_identical(self):
        r=result();first=self.repo.confirm(self.payload(r),['S1'],None,{'S1':None})[0]
        saved=self.work.get_job(wr.today());second=self.repo.confirm(self.payload(self.adjusted(r,{'a':edit(0)})),['S1'],saved['revision'],{'S1':1})[0]
        self.assertEqual(second['revision'],2);self.assertEqual(self.repo.get(wr.today(),'S1',1),{**first,'current_revision':2})


if __name__=='__main__':unittest.main()
