"""Store/warehouse plan boundaries on isolated sqlite databases."""
from contextlib import closing
from tempfile import TemporaryDirectory
from pathlib import Path
from unittest import TestCase
from copy import deepcopy
from decimal import Decimal
import product_strategies as r
import strategy_plan as p
import work_repository as wr
from strategy_box import evaluate
from product_stock_limits import limit_candidates

DAY='2026-12-22'
X=('A','01')
Y=('B','01')
items={'01':{'name':'水','unit':'瓶'}}
def fact(step=12,pos=0):
    return dict(wh='山东仓',step=Decimal(step),version='same',unit='瓶',position=Decimal(pos),price=Decimal('2.80'))


def specimen(entries,step=12,qty=72,pos=0,day=DAY):
    line=dict(B='A',E='01',AU='山东仓',K=pos,L=0,BD=step,G='瓶',V=2.80,_source='资料匹配',
        _meta={'routing':{'assigned':'山东仓'},'product_revision':'rev2'},_candidate_qty=qty)
    res={'rows':[line]}
    frozen=dict(day=day,items={'01':entries})
    p.resolve_batch(res,frozen)
    limit_candidates(res,frozen)
    return res,frozen


class Plans(TestCase):
    def setUp(self):
        folder=TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.repo=r.Repository(wr.Repository(Path(folder.name)).path)
        self.f={X:fact(),Y:fact(6)}
    def preview(self,op,pairs=(X,),day=DAY,**kw):
        return p.preview(r.grouped(self.repo.list()),pairs,dict(op=op,reason='测试',**kw),self.f,day,items)
    def use(self,op,pairs=(X,),day=DAY,**kw):
        review=self.preview(op,pairs,day,**kw)
        self.assertFalse([v['problem'] for v in review['rows'].values() if v['problem']])
        return self.publish(review)
    def publish(self,review):
        return p.save(self.repo,review,self.f,'测试')
    def active(self,day=DAY,s='A'):
        return self.repo.list([s],day)
    def setup_group(self):
        return self.use(p.NEW,(X,Y),label='跟随',terms=p.preset('售罄再补'))['action']['gid']

    def test_box_fixed_and_trigger(self):
        self.setup_group()
        entries=self.active()
        for step in (1,12,24):
            result,fr=specimen(entries,step)
            self.assertEqual(result['rows'][0]['_candidate_qty'],step)
            self.assertEqual(fr['items']['01'][0]['maximum'],step)
        self.assertEqual(entries[0]['maximum'],12)
        self.assertEqual(specimen(entries,qty=0)[0]['rows'][0]['_candidate_qty'],0)
        for pos,guard in [(0,12),(1,0),(12,0)]:
            self.assertEqual(evaluate(1,12,12,pos)['guarantee'],guard)
        self.use(p.EDIT,terms=p.preset('提前补一箱',2))
        self.assertEqual(r.active_range(self.active(),DAY),(3,14))
        for pos,guard in [(2,12),(3,0)]:
            self.assertEqual(evaluate(3,14,12,pos)['guarantee'],guard)
        self.use(p.EDIT,terms=p.preset('严格件数',0,1))
        self.assertEqual(specimen(self.active())[0]['rows'][0]['_candidate_qty'],0)
        self.assertEqual(self.active(s='B')[0]['maximum'],6)

    def test_follow_and_transfer(self):
        gid=self.setup_group()
        self.use(p.EDIT,terms={p.HIGH:p.quantity(15)})
        self.use(p.REVISE,(X,Y),gid=gid,label='修订',terms=p.preset('严格件数',3,10))
        self.assertEqual(r.active_range(self.active(),DAY),(3,15))
        self.assertEqual(r.active_range(self.active(s='B'),DAY),(3,10))
        self.use(p.FOLLOW,reset=[p.HIGH])
        self.assertEqual(r.active_range(self.active(),DAY),(3,10))
        t='2026-12-23'
        self.use(p.NEW,day=t,label='调整',terms=p.preset('严格件数',2,5),adopt=True,keep=True)
        self.assertEqual([x['name'] for x in self.active()],['修订'])
        self.assertEqual([x['name'] for x in self.active(t)],['调整'])
        self.assertEqual([x['name'] for x in self.active(t,'B')],['修订'])
        self.use(p.REMOVE,day=t)
        self.assertFalse(self.active(t))

    def test_stop_and_replay(self):
        v=self.preview(p.NEW,label='停补',terms=p.preset('停止新增'))
        self.assertEqual(self.publish(v),self.publish(v))
        self.assertEqual(len(self.repo.list()),1)
        self.assertIn('解除停补',self.preview(p.EDIT,terms=p.preset('售罄再补'))['rows'][X]['problem'])
        self.assertTrue(self.preview(p.REMOVE)['rows'][X]['problem'])
        self.assertEqual(specimen(self.active(),pos=-5)[0]['rows'][0]['_candidate_qty'],0)
        request=dict(store='A',sku='01',minimum=5,reason='旧表',start=DAY)
        self.assertTrue(self.repo.preview([request],{'A':{}},items,DAY)['notices'])
        self.use(p.EDIT,release=True,terms=p.preset('售罄再补'))
        self.assertEqual(self.active()[0]['maximum'],12)

    def test_recheck_and_rollback(self):
        gid=self.setup_group()
        review=self.preview(p.REVISE,(X,Y),gid=gid,terms=p.preset('严格件数',1,20))
        orig=self.repo.list()
        self.f[Y]['version']='new'
        with self.assertRaises(wr.Conflict):self.publish(review)
        self.assertEqual(orig,self.repo.list())
        self.f[Y]['version']='same'
        self.use(p.EDIT,(Y,),terms=p.preset('严格件数',1,4))
        with self.assertRaises(wr.Conflict):self.publish(review)
        self.assertEqual(self.active()[0]['maximum'],12)

    def test_two_warehouses(self):
        self.setup_group()
        _,fr=specimen(self.active())
        def pair(step):
            return dict(E='01',K=0,L=0,AU='山东仓' if step==12 else '河北仓',V=1,G='瓶',BD=step,
                _candidate_qty=12,_source='资料匹配',_meta=dict(product_revision='r',routing=dict(assigned='山东仓' if step==12 else '河北仓')))
        result={'rows':[pair(12),pair(6)]}
        p.resolve_batch(result,fr)
        limit_candidates(result,fr)
        self.assertTrue(result['product_holding_identity'])
        self.assertEqual([x['_candidate_qty'] for x in result['rows']],[0,0])
        self.use(p.EDIT,terms=p.preset('严格件数',0,18))
        result={'rows':[pair(12),pair(6)],'supply_route':{'primary':'山东仓'}}
        fr=dict(day=DAY,items={'01':self.active()})
        p.resolve_batch(result,fr)
        limit_candidates(result,fr)
        self.assertEqual([x['_candidate_qty'] for x in result['rows']],[12,6])



    def test_adjustment_workbook_preserves_identifiers_and_rejects_replay(self):
        import strategy_plan_sheet as sh
        from openpyxl import load_workbook
        self.setup_group()
        ledger=r.grouped(self.repo.list())
        with TemporaryDirectory() as tmp:
            path=Path(tmp)/'test.xlsx'
            sh.export(path,sh.HEADER,sh.template([X,Y],{i:v[0] for i,v in ledger.items()},ledger,{}),lambda s:None,None)
            wb=load_workbook(path)
            self.assertEqual(wb.active['B2'].value,'01')
            wb.active['H2']=2
            wb.active['I2']='箱'
            wb.active['H3']='恢复跟随'
            wb.save(path)
            wb.close()
            changes,info,data=sh.read(path,lambda s:None,None)
            def read():
                review=p.preview(r.grouped(self.repo.list()),[X,Y],dict(op=p.EDIT,reason='回填',source=info),
                        self.f,DAY,items,changes=changes)
                review['original']=data
                return review
            review=read()
            self.assertEqual(set(p.pending(review)),{X},review['rows'][X]['problem'])
            p.retain(self.repo,review,'',changes,'QA',{},lambda s:None,None)
            self.publish(review)
            self.assertEqual(self.active()[0]['maximum'],24)
            self.assertIn('版本',read()['rows'][X]['problem'])
            self.assertEqual(p.history(self.repo,'',review['uid'])[1],data)
            self.assertEqual(self.active()[0]['source']['line'],2)

