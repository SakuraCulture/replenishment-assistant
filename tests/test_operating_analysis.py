from dataclasses import replace
from pathlib import Path
import threading
from unittest.mock import Mock

from operating_data.audit import ReviewRequired
from operating_data.analysis import lookup
from operating_data.receipts import jst_event
from operating_data.identity import Access
import stockout_facts as facts
import stockout_lifecycle
import stockout_repository
import stockout_metrics
import warehouse_stockout as warehouse
import warehouse_stockout_worker
from test_operating_store import Fixture,event
from test_operating_warehouses import make_catalog
from test_stockout_analysis import workbook


class Analysis(Fixture):
    day='2026-02-28'
    wh='山东仓'

    def setUp(self):
        super().setUp()
        self.r=stockout_repository.Repository(self.root)
        self.r.initialize()
        self.r.save_settings(dict(stores=[{'code':'0001','name':'门店'}],
                                  routes={'0001':{'primary':self.wh,'secondary':None}},profile=None))
        b,i,self.j=make_catalog(self.root,purpose='stockout_analysis')
        self.jv=jst_event(b,i)
        self.jc=self.approve(self.jv,self.j)
        fields=['仓库/门店编码','商品编码','日销','周销','月销','可用库存','在途库存','缺货天数（天）','补货状态']
        workbook(self.p,fields,[['0001','00123',3,20,5,-4,0,1,'正常'],['0001','A',0,0,None,None,None,2,'正常']])
        a=replace(self.a,purpose='stockout_analysis')
        v=event(self.p,day=self.day,n=2,access=a)
        p=self.root/'aoxiang/component-state/command-files'/v.operation/('0-'+v.source_sha+'.xlsx')
        p.parent.mkdir(parents=True)
        self.p.rename(p)
        self.ax=p
        self.v=v
        self.axc=self.approve(v,p)

    def approve(self,v,p):
        self.c.configure(v.access,{'stockout':True},actor='QA',reason='test')
        ref=self.c.capture(v,p)
        p.rename(p.with_suffix('.held'))
        return dict(ref=ref,mode='active',use='stockout')

    def publish(self):
        rid=self.r.new_run(day=self.day)['id']
        sha=facts.load_catalog(self.r,self.j,self.wh,expected=self.jv.source_sha,observed=self.jv.observed,
                               expected_rows=1,source_run=rid,operating=self.jc)
        self.r.change(rid,catalogs={self.wh:sha})
        facts.load_store(self.r,rid,'0001',self.ax,observed=self.v.collected,expected=self.v.source_sha,
                         expected_rows=2,operating=self.axc)
        self.r.publish(rid)
        return rid

    def test_old_observation_recalculated_without_original_or_newest(self):
        rid=self.publish()
        before=stockout_metrics.detail(self.r,{'start':self.day})
        self.assertEqual(2,len(before['items']))
        plan=stockout_lifecycle.preview(self.r,rid,'recalculate','original')
        self.assertEqual(self.jc,plan['catalog_files'][0]['version_evidence']['operating'])
        self.assertEqual(self.axc,plan['snapshots'][0]['version_evidence']['operating'])
        self.assertFalse(any(self.root.rglob('*.xlsx')))
        other=replace(self.v,operation='new',observed=self.day+'T20:00:00+08:00',
                      collected=self.day+'T20:01:00+08:00')
        self.c.capture(other,self.ax.with_suffix('.held'))
        out=stockout_lifecycle.recalculate(self.r,plan)
        after=stockout_metrics.detail(self.r,{'start':self.day})
        keys=('sku','stock','source_sha','warehouse','observed','day','source')
        self.assertEqual([[v[k] for k in keys] for v in before['items']],
                         [[v[k] for k in keys] for v in after['items']])
        new=lookup(self.r,out['id'],'ax','0001',self.v.source_sha)
        self.assertEqual(self.axc,new['operating'])
        self.assertFalse(any(self.root.rglob('*.xlsx')))

    def test_corrupt_ref_cannot_publish_and_original_summary_remains(self):
        rid=self.publish()
        result=stockout_metrics.query(self.r,{'start':self.day})
        with self.r.connect(write=True) as db:
            db.execute("UPDATE odc_analysis_inputs SET seal='changed' WHERE platform='ax'")
        with self.assertRaises(ReviewRequired):
            stockout_lifecycle.preview(self.r,rid,'recalculate','original')
        self.assertEqual(result,stockout_metrics.query(self.r,{'start':self.day}))

    def test_warehouse_worker_offline_recalculate(self):
        repo=warehouse.Repository(self.root)
        repo.initialize()
        rid=repo.new_run([self.wh],day=self.day)
        warehouse.load_master(repo,self.j,self.wh,run=rid,expected=self.jv.source_sha,
                              observed=self.jv.observed,expected_rows=1,operating=self.jc)
        repo.publish(rid,self.wh)
        repo.change(rid,state='COMPLETE')
        call=Mock(side_effect=AssertionError('network'))
        opt={'start':self.day,'end':self.day}
        before=warehouse.query(repo,opt)
        result=warehouse_stockout_worker.execute(repo,'recalculate',{'run':rid},threading.Event(),lambda _:None,call)
        self.assertNotEqual(rid,result['run'])
        self.assertEqual(self.jc,lookup(repo,result['run'],'jst',self.wh,self.jv.source_sha)['operating'])
        self.assertEqual(before,warehouse.query(repo,opt))
        call.assert_not_called()
