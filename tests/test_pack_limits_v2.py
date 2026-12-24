"""V2 business boundaries run through the same candidate, residual and preissue paths."""
import copy
import unittest
from decimal import Decimal
from test_product_stock_limits import candidate, scope, request, SKU, STORE
import test_product_strategies as base
import test_strategy_plan as fixture
import strategy_attainment as stock
import strategy_plan as plans
import product_stock_limits as limits
import product_holding as holding
import result_semantics as sem
import pack_limits as pack


def run_rows(lo,hi,k,t,items,mode=pack.FLEX):
    rows=[candidate(q=q,K=k,L=t,BD=step,AW='可计算',BI=1,AU=wh,
                    _meta={'blocking':[],'warehouse_available':500})
          for (step,q),wh in zip(items,['河北仓','山东仓'])]
    rule={'id':'Q','revision':1,**request(hi,lo,upper_mode=mode)}
    result=dict(store=STORE,rows=rows,budget=dict(enabled=False),
                effective_settings={'product_holding':dict(scope(rule),pack_rule=2)},
                supply_route=dict(primary='河北仓',secondary='山东仓'))
    limits.limit_candidates(result)
    holding.apply(result)
    limits.validate(result)
    return result


class Boundaries(unittest.TestCase):
    def test_pack(self):
        for n,lo,hi,k,t,p,m,want in [
            ('01',2,3,1,0,12,0,12),('01',2,3,1,0,6,0,6),('01',2,3,1,0,1,0,1),
            ('02',1,5,3,0,12,0,0),('03',1,5,4,0,12,24,12),
            ('04',1,5,1,4,12,24,0),('04',1,5,6,0,12,24,0),
            ('05',None,1,0,0,12,0,0),('05',None,1,0,0,12,12,12),
            ('06',2,None,0,0,12,0,12),('06',2,None,0,0,12,36,36),
            ('07',1,1,1,0,12,0,0),('07',1,1,0,0,12,0,12),
            ('08',None,13,0,0,12,36,12),('08',None,12,0,0,12,36,12),
            ('09',None,0,-12,0,12,36,0),('21',12,13,0,0,12,36,12),
            ('21',13,13,0,0,12,36,24),('22',1,1,-12,0,12,0,12),
            ('23',1,1,-12,0,12,24,12),('23',1,None,-12,0,12,24,24),
            ('24',2,None,-3,4,1,0,1),('24',2,None,-3,2,1,0,2),
            ('25',None,5,4,0,48,48,48),('25',None,25,0,0,12,36,24)]:
            with self.subTest(case=n,step=p,lo=lo,hi=hi):
                r=run_rows(lo,hi,k,t,[(p,m)])
                qty=sem.order_quantity(r['rows'][0])
                self.assertEqual(qty,want)
                if n in ('03','25'):self.assertEqual(pack.excess(k+t,hi,qty),max(0,want+k+t-hi))
        for lo,hi,m,q in [(None,1,12,0),(13,13,36,12),(None,13,36,12)]:
            self.assertEqual(sem.order_quantity(run_rows(lo,hi,0,0,[(12,m)],pack.STRICT)['rows'][0]),q)
        with self.assertRaises(ValueError):pack.bounds(2,1,0,12)
        self.assertEqual(pack.source([dict(maximum=3,upper_mode=pack.FLEX),dict(maximum=3)]),(pack.STRICT,True))

    def test_shared_and_preissue(self):
        for low,high,i,items in [(None,4,0,[(6,6),(12,12)]),(None,13,0,[(12,12),(6,6)]),
                                 (1,1,-12,[(12,0),(6,0)])]:
            r=run_rows(low,high,i,0,items)
            self.assertEqual([sem.order_quantity(v) for v in r['rows']],[items[0][0],0])
            r['rows'][1]['_execution_qty']=items[1][0]
            with self.assertRaises(ValueError):limits.validate(r)
        r=run_rows(1,1,0,0,[(12,12)])
        a=r['rows'][0]
        self.assertFalse(limits.manual_excess(a,12))
        self.assertTrue(limits.manual_excess(a,24))
        a['_execution_qty']=24
        with self.assertRaises(ValueError):limits.validate(r,confirmed=True)


class Store(unittest.TestCase):
    setUp=base.StoreProductTests.setUp
    calc=base.StoreProductTests.calc
    job=base.StoreProductTests.job
    saved=base.StoreProductTests.saved

    def test_engine_zero_sales(self):
        self.saved(request(1,1,upper_mode=pack.FLEX))
        for step,qty,budget in [(12,12,None),(6,6,None),(12,0,1)]:
            r=self.calc(dict(H=0,I=0,J=0,K=0,L=0,O=step,V=2),budget=budget)
            a=r['rows'][0]
            self.assertEqual(sem.order_quantity(a),qty)
            limits.validate(r)
            if budget:self.assertIn('预算',a['_product_holding']['reason'])


class Migration(unittest.TestCase):
    setUp=fixture.Plans.setUp
    preview=fixture.Plans.preview
    publish=fixture.Plans.publish
    active=fixture.Plans.active
    use=fixture.Plans.use

    def test_versioned_conversion(self):
        self.use(plans.NEW,label='需确认',terms=plans.preset('严格件数',1,1),upper_mode=pack.STRICT)
        prior=self.active()[0]
        self.assertEqual(prior['upper_mode'],pack.STRICT)
        self.assertFalse(plans.pending(self.preview(plans.EDIT,migrate=True)))
        r=self.preview(plans.EDIT,migrate=True,adopt=True)
        self.assertEqual(r['rows'][fixture.X]['trial']['guarantee'],12)
        self.assertEqual(len(self.publish(r)['changed']),1)
        self.assertEqual(self.active()[0]['upper_mode'],pack.FLEX)
        self.assertEqual(fixture.specimen([prior])[0]['rows'][0]['_candidate_qty'],0)
        self.assertEqual(fixture.specimen(self.active())[0]['rows'][0]['_candidate_qty'],12)
        self.assertEqual(fixture.specimen(self.active(),6)[0]['rows'][0]['_candidate_qty'],6)

    def test_temporary_mode(self):
        self.use(plans.NEW,label='按件',terms=plans.preset('自定义',1,1))
        self.use(plans.SEASON,label='临时',start=fixture.DAY,end=fixture.DAY,
                 terms=plans.preset('自定义',1,1),upper_mode=pack.STRICT)
        record=self.active()[0]
        self.assertEqual(plans.project(record,fixture.DAY,12)['upper_mode'],pack.STRICT)
        self.assertEqual(plans.project(record,'2026-12-23',12)['upper_mode'],pack.FLEX)


class Trace(unittest.TestCase):
    def sample(self,k):
        target=dict(store='A',sku=str(k),product='测试',unit='瓶',rules='Q V1',merchant='QA',
                    high=3,low=1,upper_mode=pack.FLEX,rule_issue='',pack_price=Decimal(2))
        event=dict(kind='执行',event='a',line='1',sequence=1,po='1',delta=12,before=0,high=3,low=1,
                   mode=pack.FLEX,version=2,verified=True,override=False,signed=12,stage='在途',rules='Q V1')
        chain=dict(target,snapshot='t',complete=True,opening=0,events=[dict(event,step=12)])
        return target,dict(available=12,transit=0,observation_id='t',_reconciled_pack_movements=chain)

    def test_trace(self):
        t,f=self.sample(1)
        prior=f['_reconciled_pack_movements']['events']
        self.assertEqual(stock.check(t,f)['state'],stock.ADAPTED)
        self.assertEqual(stock.check(dict(t,high=2),f)['state'],stock.HIGH)
        self.assertEqual(stock.check(t,dict(f,observation_id='stale'))['state'],stock.HIGH)
        prior.append(dict(kind='在途转实收',event='b',line='1',sequence=2,delta=0))
        self.assertEqual(stock.check(t,f)['explained'],9)
        for action in ['取消','退回','动销','调减']:
            prior[2:]=[dict(kind=action,event='c',line='1',sequence=3,delta=-4)]
            self.assertEqual(stock.check(t,dict(f,available=8))['explained'],5)
            prior.append(dict(kind='其他入库',event='d',line='2',sequence=4,delta=4))
            row=stock.check(t,f)
            self.assertEqual((row['state'],row['unexplained']),(stock.HIGH,4))

    def test_report(self):
        import tempfile
        from pathlib import Path
        import openpyxl
        from strategy_attainment_ui import output
        rows=[]
        for i,n in enumerate([1]*5+[12,12,0,12,None]):
            t,f=self.sample(i)
            if i not in (5,6):del f['_reconciled_pack_movements']
            rows.append(dict(stock.check(t,dict(f,available=n)),at='',prior=None,proof='',command='',task='',source='qa'))
        m=stock.metrics(stock.decode(stock.encode(rows)))
        self.assertEqual([m[a] for a in ('met','known','rate','coverage')],[7,9,'77.78%','90.00%'])
        with tempfile.TemporaryDirectory() as folder:
            dest=Path(folder)/'coverage.xlsx'
            info=dict(merchant='QA',day=fixture.DAY,snapshot='qa',stamp='qa',updates={})
            output(dest,info,rows,[stock.row_key(v) for v in rows],{'A':{'name':'测试'}},'全部',lambda _:None,None)
            book=openpyxl.load_workbook(dest,read_only=True)
            try:
                values=list(book['店品达成'].values)
                self.assertEqual([v[10] for v in values[1:]],[v['state'] for v in rows])
                self.assertEqual(dict(list(book['范围与汇总'].values))['合计达成'],7)
            finally:book.close()
