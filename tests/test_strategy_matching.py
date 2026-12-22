from unittest import TestCase
from decimal import Decimal
from strategy_job import Job, ADD, ADJUST, LAYER, UPSERT, CREATE_ONLY
from strategy_inventory_proof import verify_day, sheet_date, evaluate
from strategy_adjustment import verify
from work_repository import Conflict


DAY='2026-12-22'
PAIR=('A','001')


def example(kind,*identifiers):
    rows=[dict(store='A',sku='001',start='2026-12-01',end=None,enabled=True,
               revision=3,id=k,minimum=5,maximum=None) for k in identifiers]
    job=Job(kind,day=DAY)
    job.seed([(PAIR,None)],{PAIR:rows})
    job.edit({1:dict(minimum=0)})
    return job


class StrategyMatching(TestCase):
    def test_upsert_preserves_historic_identity(self):
        j=example(ADD,'x')
        self.assertEqual(j.intent,UPSERT)
        r=j.request(1,j.basis)
        self.assertEqual((r['id'],r['expected'],r['minimum']),('x',3,0))
        self.assertNotIn('start',r)
        j.set_intent(CREATE_ONLY)
        self.assertIsNone(j.request(1,j.basis))
        j.set_intent(LAYER)
        self.assertNotIn('id',j.request(1,j.basis))

    def test_ambiguous_or_changed(self):
        for kind in (ADD,ADJUST):
            j=example(kind,'x','y')
            with self.assertRaises(ValueError):j.request(1,j.basis)
            j.rebind(1,j.basis[PAIR],j.basis[PAIR][1])
            self.assertEqual(j.request(1,j.basis)['id'],'y')
            with self.assertRaises(ValueError):j.request(1,{})

    def test_skipped_and_new_have_different_effects(self):
        j=example(ADJUST)
        self.assertEqual(j.request(1,j.basis)['minimum'],0)
        with self.assertRaises(Conflict):
            verify(j,dict(keys=(1,),proposal=dict(requests=[j.request(1,j.basis)])))
        j.edit({1:dict(minimum=None,maximum=' ')})
        self.assertIsNone(j.request(1,j.basis))
        j.edit({1:dict(maximum=0)})
        self.assertEqual(j.request(1,j.basis)['maximum'],0)


class StockEvidence(TestCase):
    def test_dates_need_proof(self):
        item=dict(task_id='ax',run_id='run',acquisition_date=DAY,collected_at='2026-12-21T16:04:00+00:00')
        self.assertEqual(verify_day(DAY,item,set(),False),'原任务回执日期')
        for bad in [dict(task_id=''),dict(run_id=None),dict(acquisition_date='2026-12-21'),
                    dict(collected_at=DAY),dict(collected_at='2026-12-21T15:59:00+00:00')]:
            with self.assertRaises(ValueError):verify_day(DAY,{**item,**bad},set(),False)
        for dates in (set(),sheet_date({'业务日期':DAY,'资料日期':'2026-12-21'})):
            with self.assertRaises(ValueError):verify_day(DAY,item,dates,True)
        self.assertEqual(verify_day(DAY,item,{DAY},True),'原表日期')

    def test_zero_missing_and_conflicting_inventory(self):
        class Catalog:
            def validation(self,keys):return {k:dict(unit='瓶') for k in keys}
        f=evaluate({'1':[('瓶',0,1)]*2,'2':[('瓶',None,0)],'3':[('瓶',0,0),('瓶',1,0)],'4':[('箱',1,0)]},Catalog())
        self.assertEqual(f['1']['available'],Decimal(0))
        self.assertEqual(f['1']['transit'],Decimal(1))
        self.assertIsNone(f['2']['available'])
        for k in ('3','4'):
            self.assertNotIn('available',f[k])
            self.assertTrue(f[k]['stock_issue'])
