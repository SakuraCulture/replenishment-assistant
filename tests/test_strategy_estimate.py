"""Regression boundaries for rule approval and quick, non-authorizing estimates."""
from contextlib import closing
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import product_strategies as rules
import strategy_job as job
import work_repository as wr
from strategy_stock import take
from strategy_analysis import analyze, run_review, stamp, total, verify_stock
from scheduled_snapshots import Results, Reference, OrderedResults
from product_strategy_batch import Scope
from scheduled_replenishment import Repository as Schedule
import storage_chunks


def line(k=3,l=2,step=6,sale=5,price=3,old=6,low=18,high=24,**kw):
    f=dict(available=D(k) if k is not None else None,transit=D(l) if l is not None else None,
           position=D(k+l) if None not in (k,l) else None,step=D(step) if step else None,
           sale=D(sale) if sale is not None else None,price=D(price) if price is not None else None,wh='山东仓')
    return analyze(((old,24),(low,high)),dict(f,**kw))


class StockTests(TestCase):
    def test_two_prices_and_two_targets(self):
        a=line()
        self.assertEqual(tuple(a[k] for k in ('old_gap','gap','old_cover','cover','cover_delta','cover_value','gap_cost')),
                         (1,13,6,18,12,60,39))
        self.assertNotIn('net',a)
        self.assertEqual(line(k=5,l=3,low=24,high=36,step=12)['cover'],24)
        self.assertEqual(line(k=3,l=0,low=24,step=3,box=15)['cover'],21)

    def test_floor_and_cap_are_independent(self):
        a=line(high=20)
        self.assertEqual((a['required'],a['capacity'],a['cover'],a['projected'],a['missed']),(18,12,12,17,1))
        self.assertTrue(a['pack_risk'])
        self.assertEqual(line(low=0,high=0)['capacity'],0)
        self.assertIsNone(line(high=12)['cover'])
        self.assertEqual(line(k=-3,l=2,low=6,high=None)['cover'],6)
        self.assertEqual(line(k=-2,l=1,low=0)['gap'],0)
        self.assertEqual(line(k=-2,l=1,low=0)['cover'],0)
        self.assertEqual(line(low=None)['cover'],0)
        self.assertIsNone(line(low=None)['gap'])
        self.assertEqual(line(denied='停采')['cover'],0)
        self.assertIsNone(line(wh=None)['cover'])

    def test_missing_values_and_real_zero(self):
        self.assertIsNone(line(l=None)['gap'])
        self.assertIsNone(line(k=None)['cover'])
        self.assertIsNone(line(step=None)['cover'])
        self.assertEqual(line(k=-2,l=2)['gap'],18)
        self.assertEqual(line(k=9,l=9)['inbound'],'在途覆盖')
        self.assertEqual(line(k=9,l=0)['gap'],9)
        self.assertEqual(line(k=18,l=0)['gap'],0)
        a=total([line(sale=None),line(l=None),line(price=None)])
        self.assertEqual((a['cover_value'],a['cover_value_known'],a['gap_cost'],a['gap_cost_known']),(60,1,39,1))
        self.assertEqual((a['stock_unknown'],a['sale_unknown'],a['cost_unknown']),(1,1,1))
        self.assertIsNone(total([line(sale=None)])['cover_value'])
        self.assertIsNone(total([dict(line(),historical=True)])['gap_cost'])


    def test_arithmetic_reuse_is_local_and_keeps_store_evidence(self):
        from strategy_analysis import quick_formula
        f=quick_formula()
        terms=((6,24),(18,20))
        fact=dict(available=D(3),transit=D(2),position=D(5),step=D(6),sale=D(5),price=D(3),
                  wh='山东仓',unit='件',revision='S')
        first=f(terms,fact)
        self.assertEqual(first,analyze(terms,fact))
        first['cover']=999
        for update in ({},dict(available=D(5),transit=D(0),wh='河北仓',unit='包',revision='H'),
                       dict(available=D(-3),position=D(-1)),dict(denied='门店停采'),
                       dict(wh=''),dict(sale=None),dict(price=None),dict(step=None),
                       dict(price=D('2.015')),dict(step=D(1)),dict(stock_issue='多条来源'),
                       dict(available=None,position=None),dict(month=30,sale=D(0))):
            row={**fact,**update}
            for bounds in [terms,((6,24),(18,18)),((None,None),(0,0)),((0,0),(None,24)),
                           ((6,20),(18,12)),((4,5),(D('9.75'),None))]:
                with self.subTest(bounds=bounds,changes=update):
                    self.assertEqual(f(bounds,row),analyze(bounds,row))
        self.assertEqual(f(terms,fact)['cover'],12)

    def test_new_ranges_match_independent_calendars_and_never_share_lists(self):
        day='2026-12-17'
        stores={'A':{},'B':{}}
        products={'001':dict(name='例',unit='件')}
        def change(s,a,b,n):
            return dict(line=n,store=s,sku='001',reason='验收',start='2026-12-19',
                        end='2026-12-22',minimum=a,maximum=b)
        for a,b in ((18,24),(18,18),(None,12),(0,0),(18,12)):
            requests=[change(s,a,b,n) for n,s in enumerate(stores,1)]
            result=rules.prepare([],requests,stores,products,day)
            one=[rules.prepare([],[r],stores,products,day) for r in requests]
            for key in ('pairs','changes','notices'):
                self.assertEqual(result[key],one[0][key]+one[1][key])
            x,y=result['pairs']
            for name in ['conflicts','existing','overlap','range_changes','effective_changes']:
                self.assertIsNot(x[name],y[name])
        req=[change('A',18,None,1),change('B',18,None,2),dict(change('B',None,12,3),temporary=True)]
        d=rules.prepare([],req,stores,products,day)
        self.assertEqual([v['store'] for v in d['notices']],['B'])
        self.assertIn('2026-12-19',d['notices'][0]['reason'])
        self.assertFalse(d['pairs'][0]['conflicts'])


class ApprovalTests(TestCase):
    def setUp(self):
        root=TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.repo=rules.Repository(wr.Repository(Path(root.name)).path)
        self.stores={'A':{'name':'甲'},'B':{'name':'乙'}}
        self.catalog=SimpleNamespace(validation=lambda keys:{k:{'name':'商品','unit':'件'} for k in keys},
                                     signatures=None,products={})
        self.j=job.Job(job.ADD,reason='保障',operator='经办人')
        self.j.resize(Scope(tuple(self.stores),('001','002')), {})
        self.j.edit(dict.fromkeys(self.j.active,{'minimum':6}))

    def check(self,inv,keys=None):
        return run_review(self.j,tuple(sorted(keys or self.j.active)),self.repo,self.stores,
                          self.catalog,inv,None,None,(),{},None)

    def test_pinned_cursor_is_private_and_summary_does_not_load_other_stores(self):
        scheduled=Schedule(self.repo.path)
        scheduled.ensure()
        refs={}
        for s in self.stores:
            obj=storage_chunks.prepare({'rows':[]})
            with scheduled.db(True) as db:
                db.execute('INSERT INTO scheduled_values VALUES(?,?,?,?)',
                           ('run',s,obj.digest,storage_chunks.put(db,obj)))
            refs[s]=Reference(scheduled.path,'run',s,obj.digest)
        inv=Results(refs,{})
        obj=OrderedResults(['A','B'],inv,{})
        host=SimpleNamespace(results=obj,loaded={},profile=None,input_dirty=False,job_day=self.j.day)
        seen=[]
        read=Reference.read
        with patch.object(Reference,'read',lambda ref:seen.append(ref.name) or read(ref)):
            one=take(obj,['B'])
            stamp(host,self.catalog,self.j.day)
            self.assertEqual(seen,[])
            r=self.check(one,[3,4])
            self.assertEqual(seen,['B'])
            self.assertIsNone(inv.cached_key)
            verify_stock(r,one,self.catalog,self.j.day,None)
            self.assertEqual(seen,['B'])
            with scheduled.db(True) as db:
                db.execute("UPDATE scheduled_values SET digest='stale' WHERE name='B'")
            with self.assertRaisesRegex(ValueError,'定时结果依据已变化'):
                verify_stock(r,one,self.catalog,self.j.day,None)

    def test_no_data_rule_save(self):
        with patch('batch_service.calculate_store',side_effect=AssertionError('禁止隐式模拟')) as calc:
            r=self.check({})
            self.assertIsNone(r['summary']['cover_value'])
            self.assertFalse(r['issues'])
            calc.assert_not_called()
        with patch('product_strategy_ui.roster',return_value=self.stores):
            args=(self.j,r,self.repo,None,self.stores,self.j.operator,lambda _:None,None)
            saved,kept=job.commit(*args)
            self.assertEqual(len(saved),4)
            self.assertFalse(kept)
            self.assertEqual(job.recovered_submission(self.repo,self.j,r,self.j.operator),(saved,kept))
            self.assertEqual(job.commit(*args),(saved,kept))
            self.assertEqual(len(self.repo.list()),4)
            with closing(wr.read_connection(self.repo.path)) as db:
                self.assertEqual(db.execute(f'SELECT count(*) FROM {job.ARCHIVE}').fetchone()[0],1)

    def test_wrong_roster_and_price_selected_without_evidence(self):
        r=self.check({})
        with patch('product_strategy_ui.roster',return_value={'A':{'name':'新身份'},'B':self.stores['B']}):
            with self.assertRaisesRegex(wr.Conflict,'门店清单'):
                job.commit(self.j,r,self.repo,None,self.stores,self.j.operator,lambda _:None,None)
        self.assertFalse(self.repo.list())
        self.j.specs={'001':object()}
        self.assertEqual(set(self.check({})['issues']),{1,3})
