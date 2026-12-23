"""New work uses a frozen subtraction. Legacy work never looks up today's rules."""
import copy
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

import admission
import batch_service
import engine
import policy_progress
import resume_rules
import supply_exceptions as se
from strategy_sources import prepare, Sources
from test_warehouse_fallback import fixture
import work_repository as wr

H,S = se.WAREHOUSES
A='both_empty'
DAY='2026-12-23'


def settings(primary=H, secondary=S):
    return dict(warehouses={H:[9,4], S:[13,7]}, exception=True, budget=None,
                supply_route=dict(primary=primary, secondary=secondary))


class Supply(unittest.TestCase):
    def setUp(self):
        folder=TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.repo=wr.Repository(folder.name)
        self.path=self.repo.path
        self.data,_=fixture()
        self.data['import_audit']={'files':[{'verified_stores':{'QA':{'days':[DAY]}}}]}
        for w in H,S:
            d,m=self.raw(w)
            d['G']='件'
            d['O']=12 if w==H else 6
            m['warehouse_available']=99
            m['product_tags_known']=True

    def raw(self,w):
        return next(pair for pair in self.data['warehouse_rows'][w] if pair[0]['E']==A)

    def run_store(self, blocked, sku=A, **kw):
        options=settings()
        options.update(kw)
        if blocked:
            options['supply_exceptions']=se.seal('QA',1,{sku:blocked})
        result=batch_service.calculate_store(self.data,'QA',options,None)
        return next(row for row in result['rows'] if row['E']==sku)

    def save(self, pairs=(('QA',A),), sites=(H,), release=False):
        return se.commit(self.path,*se.edit(self.path,pairs,sites,release),'QA','测试')

    def test_02_09_actual_fields_and_reference(self):
        for a,b,price,step,lead in [(H,S,3,6,7),(S,H,2,12,4)]:
            row=self.run_store([a],supply_route=settings(a,b)['supply_route'])
            single=self.run_store([],supply_route=settings(b,None)['supply_route'])
            self.assertEqual((row['AU'],row['V'],row['BD'],row['AH']),(b,price,step,lead))
            self.assertEqual(engine.order_quantity(row),engine.order_quantity(single))
            self.assertEqual(row['_meta']['product_revision'],self.data['catalogs'][b]['revision'])

    def test_03_04_no_stock(self):
        self.raw(H)[1]['warehouse_available']=0
        self.assertEqual(self.run_store([])['AU'],S)
        row=self.run_store([S])
        self.assertEqual(row['AU'],H)
        self.assertGreater(engine.order_quantity(row),0)

    def test_05_06_07_local(self):
        for sku,route,blocked,text in [(A,settings(H,None),[H],'本店可供货仓均已禁供'),
                (A,settings(),[H,S],'本店可供货仓均已禁供'),
                ('main_available',settings(),[H],'河北仓禁供，山东仓无此商品档案')]:
            row=self.run_store(blocked,sku,**route)
            self.assertEqual((row['AU'],row['V'],row['_source'],row['J']),('地采',None,'地采商品',60))
            self.assertEqual(row['_meta']['routing']['reason'],text)
            self.assertEqual((engine.order_quantity(row),engine.order_amount(row)),('未计算','未计价'))
        self.assertEqual(self.run_store([S],**settings(H,None))['AU'],H)
        self.raw(S)[1]['warehouse_pending']=True
        with self.assertRaisesRegex(ValueError,'待核'):
            self.run_store([H])
        self.raw(S)[1].update(warehouse_pending=False, match='资料重复')
        with self.assertRaisesRegex(ValueError,'待核'):
            self.run_store([H])

    def test_08_execution_blocks(self):
        self.assertEqual(engine.order_quantity(self.run_store([H],'child_disabled')),0)
        m=self.raw(S)[1]
        for key,value in [('export_status','禁采'),('export_status','停采'),('store_consumable',True)]:
            m[key]=value
            self.assertEqual(engine.order_quantity(self.run_store([H])),0)
            m.pop(key)
        context=admission.snapshot(self.path,'QA',day=DAY)
        context['record']={'refusals':{A:{'reason':'拒收'}}}
        self.assertEqual(engine.order_quantity(self.run_store([H],admission=context)),0)
        context['record']={}
        m['medical_sources']=[S]
        self.assertEqual(engine.order_quantity(self.run_store([H],admission=context)),0)

    def test_09_follows_box_not_fixed(self):
        import strategy_plan as plan
        from test_strategy_plan import specimen
        for unit,expected in [(plan.BOX,6),(plan.FIXED,1)]:
            managed=dict(label='QA',gid='test',version=1,base=plan.preset('自定义',1,12,unit,plan.FIXED),own={},events=[])
            row=self.run_store([H])
            _,frozen=specimen([dict(managed=managed,name='测试',id='X',revision=1,unit='瓶')],step=row['BD'])
            self.assertEqual(frozen['items']['01'][0]['minimum'],expected)

    def test_10_frozen_pairs(self):
        pairs=[(s,k) for s in ('QA','QB') for k in (A,'0000000000000000001')]
        self.assertEqual(self.save(pairs,(H,S)),4)
        self.assertEqual(self.save(pairs,(H,S)),0)
        self.assertEqual(len(se.history(self.path)),4)
        self.save(release=True)
        heads=se.records(self.path)
        self.assertEqual(heads['QA']['items'][A],[S])
        self.assertEqual(heads['QB']['items'][A],[H,S])
        self.save(pairs,(H,S),True)
        self.assertTrue(all(not v['items'] for v in se.records(self.path).values()))

    def test_11_strategy_reproject(self):
        old=batch_service.calculate_store(self.data,'QA',settings(),None)
        def fresh():
            source=Sources(self.repo,SimpleNamespace(uid='probe',day=DAY),['QA'],{'QA':old},self.data,None)
            prepare(source,None)
            return source
        self.save()
        view=fresh()
        projected=view['QA']
        self.assertEqual(next(r['AU'] for r in projected['rows'] if r['E']==A),S)
        self.assertEqual(next(r['AU'] for r in old['rows'] if r['E']==A),H)
        self.save(release=True)
        with self.assertRaisesRegex(ValueError,'分仓禁供已更新'):
            prepare(view,None)
        old=projected
        self.assertEqual(next(r['AU'] for r in fresh()['QA']['rows'] if r['E']==A),H)

    def test_12_frozen_parallel(self):
        old={'QA':settings()}
        policy_progress.attach(self.path,old,DAY)
        self.save()
        jobs={'QA':settings()}
        policy_progress.attach(self.path,jobs,DAY)
        self.save(release=True)
        self.assertNotIn('supply_exceptions',old['QA'])
        basis=copy.deepcopy(self.data)
        def run(job):
            r=batch_service.calculate_store(self.data,'QA',job['QA'],None)
            return next(d['AU'] for d in r['rows'] if d['E']==A)
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(list(pool.map(run,[old,jobs]*5)),[H,S]*5)
        self.assertEqual(self.data,basis)
        self.save()
        resume_rules.prepare(self.path,old,('QA',),{'QA'},DAY)
        self.assertNotIn('supply_exceptions',old['QA'])

    def test_13_stale_and_corrupt(self):
        pending=se.edit(self.path,[('QA',A)],[H],False)
        self.save()
        with self.assertRaises(wr.Conflict):
            se.commit(self.path,*pending,'QA','过期')
        with closing(self.repo.connect()) as db, db:
            db.execute("UPDATE supply_heads SET payload='{}'")
        with self.assertRaisesRegex(ValueError,'分仓禁供'):
            policy_progress.attach(self.path,{'QA':settings()},DAY)
