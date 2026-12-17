"""Use the actual daily model to prove store-level what-if boundaries."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import batch_service
import product_strategies as rules
import strategy_job as job
import work_repository as wr
from app_defaults import WAREHOUSES
from priority_list import catalog_profile
from product_catalog import Catalog
from strategy_analysis import run_review
from strategy_cycle_smoke import catalog_sample, prepare_inputs
from strategy_measure import verify_model
from strategy_trial_queue import TrialProgress
from strategy_trial_store import folder, location, read, record, save, signature, prune
from work_admission import Admission, GIB, MIB


class MeasureTests(TestCase):
    def setUp(self):
        root=TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.repo=rules.Repository(wr.Repository(Path(root.name)).path)
        self.home=folder(self.repo)
        self.names={s:'门店'+s for s in 'ABC'}
        self.stores={s:dict(name=n) for s,n in self.names.items()}
        self.j=job.Job(job.ADD,reason='陈列',operator='经办人')
        self.day=self.j.day
        goods=[dict(wh=WAREHOUSES[0],unit='个',price='2',sale='3',step=6,box=6,
                    sales=[[0,0,1,1,0]]*3) for _ in range(2)]
        self.data={w:catalog_sample(w,self.day,goods) for w in WAREHOUSES}
        self.catalog=Catalog(self.data,{},self.day,None)
        self.loaded,self.options=prepare_inputs(goods,self.names,self.data,self.day)
        self.profile=catalog_profile(self.data)
        self.options['budget']=36
        self.daily={s:batch_service.calculate_store(self.loaded,s,self.options,self.profile) for s in self.names}
        self.j.seed([((s,k),None) for s in self.names for k in ('000001','000002')],{})
        self.j.edit(dict.fromkeys(self.j.active,{'minimum':12}))

    def review(self,keys=None,exact=True,cache=None,status=None):
        r=run_review(self.j,tuple(sorted(keys or self.j.active)),self.repo,self.stores,self.catalog,self.daily,
                     self.loaded,self.profile,(),cache or {},None,exact=exact,status=status)
        self.assertFalse(r['issues'],r['issues'])
        return r

    def calls(self,r):
        return {s:[c['side'] for c in v['calls']] for s,v in r.get('audit',{}).items() if v['calls']}

    def test_trial_measures_all_rows_without_altering_inputs_or_daily_diagnostics(self):
        from random import Random
        rng=Random(101)
        goods=[]
        for i in range(512):
            week=rng.randrange(0,29)
            monthly=week+rng.randrange(1,88)
            h=round((week+rng.randrange(0,15))/14,4)
            goods.append(dict(wh=WAREHOUSES[i%2],unit='个',price='2',sale='3',step=(1,3,6,12)[i%4],box=12,
                              sales=[[h,week,monthly,rng.randrange(-5,13),rng.randrange(0,9)]]))
        data={w:catalog_sample(w,self.day,goods) for w in WAREHOUSES}
        loaded,opts=prepare_inputs(goods,{'A':'甲'},data,self.day)
        opts.update(warehouse_new_day=self.day,
                    admission=dict(store='A',day=self.day,revision=2,record=dict(
                        qualification={'state':'已核验'},refusals={'000002':dict(active=True,reason='门店停采')})))
        profile=catalog_profile(data)
        common=['保留证据']
        loaded['normalized'][0][1].update(notes=common,duplicate=common)
        loaded['normalized'][13][0]['O']=None
        frozen=deepcopy(loaded)
        for amount in (None,0,200,9800):
            opts['budget']=amount
            baseline=batch_service.calculate_store(loaded,'A',opts,profile)
            actual=batch_service.calculate_store(loaded,'A',opts,profile,_trial_rows_only=True)
            self.assertEqual(actual['rows'],baseline['rows'])
            self.assertEqual(set(actual),{'rows'})
            self.assertTrue(baseline['summary'])
            actual['rows'][0]['_meta']['notes'].append('仅试算')
            self.assertEqual(loaded,frozen)
            self.assertNotIn('仅试算',baseline['rows'][0]['_meta']['notes'])

    def test_damaged_or_absent_selected_source_never_claims_full(self):
        self.daily['C']['rows']=self.daily['C']['rows'][:1]
        r=self.review()
        self.assertEqual(r['complete'],{'A','B'})
        self.assertNotIn('C',self.calls(r))
        self.assertEqual(r['coverage']['C']['missing'],1)
        self.assertIn('C',r['model_errors'])

    def test_multiple_editions_and_prior_choice(self):
        from strategy_sources import pick,choose,preferences
        a=dict(kind='current',full=False,sha='a')
        b=dict(kind='schedule',full=True,sha='b')
        c=dict(kind='schedule',full=True,sha='c')
        self.assertIs(pick([a,b]),b)
        self.assertIsNone(pick([a,b,c]))
        self.assertIs(pick([a,b,b.copy()]),b)
        choice=dict(id='schedule:B',sha='b')
        choose(self.home,self.j.uid,self.day,{'A':choice})
        self.assertEqual(preferences(self.home,self.j.uid,self.day),{'A':choice})
        self.assertEqual(preferences(self.home,self.j.uid,'1999-01-01'),{})

    def test_quick_never_calculates_then_reuse_by_content(self):
        snapshot=deepcopy(self.daily)
        with patch('strategy_trial_worker.calculate_store',side_effect=AssertionError('模型触发')) as calc:
            quick=self.review(exact=False)
            self.assertFalse(quick.get('audit'))
            calc.assert_not_called()
        r=self.review(cache=quick['cache'])
        self.assertEqual(r['complete'],set(self.stores),r['model_errors'])
        self.assertEqual(self.calls(r),dict.fromkeys(self.stores,['base','future']))
        self.assertEqual([r['details']['A',k]['proposed'] for k in ('000001','000002')],[12,0])
        self.daily=deepcopy(self.daily)
        self.loaded=deepcopy(self.loaded)
        self.j.reason='改经营说明'
        self.j.name='另一个名称'
        self.j.operator='另一人'
        again=self.review(exact=False)
        self.assertEqual(again['complete'],set(self.stores))
        self.assertFalse(self.calls(again))
        self.assertEqual(snapshot,self.daily)
        self.assertFalse(self.repo.list())

    def test_incremental_budget_and_subsets(self):
        prior=self.review()
        self.j.edit({1:{'minimum':2}})
        x=self.review()
        self.assertEqual(self.calls(x),{'A':['future']})
        self.assertEqual([x['details']['A',k]['proposed'] for k in ('000001','000002')],[6,6])
        self.assertEqual(self.calls(self.review([3,4,5,6])),{})
        scope=self.review([1])
        self.assertNotEqual(scope['audit']['A']['scope'],x['audit']['A']['scope'])
        self.assertNotEqual(scope['summary'],x['summary'])
        self.daily['B']['effective_settings']=dict(self.daily['B']['effective_settings'],budget=72)
        with self.assertRaisesRegex(ValueError,'B'):
            verify_model(self.j,x,self.daily,self.loaded,self.profile,None)
        changed=self.review(cache=prior['cache'])
        self.assertEqual(self.calls(changed),{'B':['base','future']})
        self.assertEqual(changed['details']['B','000002']['proposed'],12)
        self.assertEqual(self.calls(self.review()),{})

    def test_only_price_or_display_box_can_change_without_the_model(self):
        from warehouse_catalog import revision
        r=self.review()
        w=WAREHOUSES[0]
        old=self.data[w]['revision']
        item=self.data[w]['items']['000001']
        item['采购单价']=4
        item['标准装箱数量']=24
        self.data[w]['revision']=revision(self.data[w]['items'])
        self.catalog=Catalog(self.data,{},self.day,None)
        after=self.review(cache=r['cache'])
        self.assertEqual(after['complete'],set(self.names),after['model_errors'])
        self.assertEqual(after['details']['A','000001']['price'],4)
        self.assertEqual(after['details']['A','000001']['box'],24)
        self.assertEqual(after['details']['A','000001']['step'],6)
        self.assertEqual(self.calls(after),{})
        self.assertEqual(after['audit']['A']['mode'],'revalue')
        self.assertEqual(self.daily['A']['rows'][0]['_meta']['product_revision'],old)
        item['出库箱规']=12
        self.data[w]['revision']=revision(self.data[w]['items'])
        self.catalog=Catalog(self.data,{},self.day,None)
        stale=self.review()
        self.assertFalse(stale['complete'])
        self.assertIsNone(stale['details']['A','000001'].get('net'))
        self.assertTrue(stale['model_errors'])

    def test_manual_draft_is_never_a_baseline(self):
        r=self.review()
        self.daily['A']['preissue']={'fake':'manual'}
        self.daily['A']['rows'][0].update(AW=999)
        again=self.review()
        self.assertEqual(r['details'],again['details'])
        self.assertTrue(again['audit']['A']['manual_input'])
        self.assertEqual(self.calls(again),{})

    def test_missing_and_invalid_store_do_not_stop_other_stores(self):
        self.daily.pop('B')
        self.daily['C']['version']=dict(model_version='0')
        r=self.review()
        self.assertEqual(r['complete'],{'A'})
        self.assertEqual(set(r['model_errors']),{'B','C'})
        self.assertEqual(set(r['audit']),{'A'})
        self.assertNotIn('net',r['details']['B','000001'])
        self.assertIsNotNone(r['details']['C','000001']['cover'])

    def test_corruption_or_failed_worker_isolated_by_store(self):
        import strategy_trial_worker as worker
        origin=worker.calculate_store
        def crash(part,s,*args):
            if s=='B':
                raise RuntimeError('仅乙失败')
            return origin(part,s,*args)
        with patch.object(worker,'calculate_store',side_effect=crash):
            r=self.review()
        self.assertEqual(r['complete'],{'A','C'})
        self.assertEqual(set(r['model_errors']),{'B'})
        resumed=self.review()
        self.assertEqual(self.calls(resumed),{'B':['base','future']})
        key=resumed['audit']['A']
        location(self.home,'scenario',key['scope']).write_bytes(b'bad')
        location(self.home,'auto',key['proposed']).write_bytes(b'bad')
        self.assertEqual(self.review(exact=False)['complete'],{'B','C'})
        self.assertEqual(self.calls(self.review()),{'A':['future']})

    def test_pause_keeps_done_and_requires_resume(self):
        stop=Event()
        def update(state):
            if state['done']>=1:
                stop.set()
        status=SimpleNamespace(generation='g',pause=stop,update=update)
        paused=self.review(status=status)
        self.assertEqual(len(paused['complete']),1)
        saved=record(self.home,self.j.uid)
        self.assertEqual((saved['state'],saved['counts']),('paused',{'computed':1,'queued':2}))
        opened=self.review(exact=False)
        self.assertEqual(opened['complete'],paused['complete'])
        self.assertEqual(record(self.home,self.j.uid)['state'],'paused')
        self.assertEqual(set(self.calls(self.review())),set(self.names)-paused['complete'])

    def test_protect_in_use_reclaim_only_known_entries(self):
        self.review()
        key=signature('discard this old unpinned result')
        save(self.home,'auto',key,{'v':1})
        from time import time
        res=prune(self.home,[self.j.uid],now=time()+35*86400,limit=0)
        self.assertEqual(res['removed'],1)
        self.assertIsNone(read(self.home,'auto',key))
        self.assertEqual(self.review(exact=False)['complete'],set(self.names))


class AdmissionTests(TestCase):
    def setUp(self):
        self.counters=dict(physical_available_bytes=7*GIB,commit_limit_bytes=20*GIB,commit_total_bytes=5*GIB)
        self.now=10
        self.a=Admission(lambda:dict(self.counters),lambda:self.now)

    def test_distinct_memory_and_commit_reservations(self):
        with patch('work_admission.lanes',return_value=4):
            self.assertFalse(self.a.acquire('A',3*GIB))
            self.now+=.12
            self.assertIn('物理',self.a.acquire('B',3*GIB))
            self.counters.update(physical_available_bytes=12*GIB,commit_total_bytes=14*GIB)
            self.assertIn('提交',self.a.acquire('B',3*GIB))
            self.a.release('A')
            self.assertIn('观察',self.a.acquire('B',3*GIB))
            self.now+=.7
            self.assertFalse(self.a.acquire('B',3*GIB))
            with self.assertRaises(ValueError):
                self.a.acquire('B',3*GIB)
            self.assertEqual(self.a.reserved(),3*GIB)

    def test_pending_quantity_and_age(self):
        with self.a.payload(178*MIB):
            with self.a.payload(MIB):
                self.assertIn('待写资料',self.a.acquire(1,MIB))
            self.assertFalse(self.a.acquire(1,MIB))
            self.a.release(1)
            self.now+=2
            self.assertIn('前序',self.a.acquire(1,MIB))
        self.assertFalse(self.a.acquire(1,MIB))

    def test_slow_small_writes_and_priority(self):
        with self.a.priority():
            self.assertIn('正式',self.a.acquire(1,MIB))
        for _ in range(3):
            self.a.observe(.03,.01,.4)
        self.assertIn('提交',self.a.acquire(1,MIB))
        for _ in range(3):
            self.a.observe(.01,.01,.01)
        self.assertFalse(self.a.acquire(1,MIB))
        self.a.release(1)
        self.a.observe(2,.01,.01)
        self.assertIn('提交',self.a.acquire(1,MIB))
        self.now+=7
        self.assertFalse(self.a.acquire(1,MIB))
