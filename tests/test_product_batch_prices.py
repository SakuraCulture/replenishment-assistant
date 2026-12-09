"""Regression of precise draft targeting and verified purchase-price scope."""
from dataclasses import replace
from decimal import Decimal
from tempfile import TemporaryDirectory
from pathlib import Path
import unittest

from app_defaults import WAREHOUSES
from product_catalog import Catalog, Query, price_sites
from product_purchase_price import ACTUAL, BOTH, matches, resolve, valuation
from product_strategy_batch import Scope, assign, draft_values, make_requests, read_scope
from product_strategies import Repository
from work_repository import Repository as WorkRepository


DAY = '2026-12-10'
HB, SD = WAREHOUSES
NOP = lambda _: None


def item(sku, price, **extra):
    return {'商品编码':sku,'商品名称':'商品 '+sku,'商品单位':'瓶','分类':'饮料','采购单价':price,
            '商品状态':'启用','商品标签':'重点','商品属性':'单品',**extra}


def catalog(hb,sd):
    return Catalog({wh:{'items':rows,'revision':wh+'-1','imported_at':DAY} for wh,rows in ((HB,hb),(SD,sd)) if rows},
                   {},DAY,None)


def routed(store,sku,wh,**override):
    return {'B':store,'E':sku,'AU':wh,'_source':'资料匹配',
            '_meta':{'product_identity':{'unit':'瓶'},'product_revision':wh+'-1',
                      'routing':{'assigned':wh},'warehouse_available':10,**override}}


class PurchasePrice(unittest.TestCase):
    def test_boundaries_and_legitimate_zero(self):
        value = resolve(item('A',0),'瓶','瓶')
        self.assertTrue(matches(value,(0,1),high_open=True))
        self.assertFalse(matches(value,(1,3),high_open=True))
        actual = resolve(item('A',3),'瓶','瓶')
        self.assertFalse(matches(actual,(1,3),high_open=True))
        self.assertTrue(matches(actual,(3,5),high_open=True))
        self.assertTrue(matches(actual,(3,3)))
        self.assertNotEqual(resolve(item('A',None),'瓶','瓶').status,value.status)
        self.assertEqual(valuation((0,None),value),('¥0.00','未限制'))

    def test_box_conversion_and_pending(self):
        verified = resolve(item('A',120,采购价单位='箱',标准装箱数量=12,商品属性='整箱商品'),'瓶','瓶')
        self.assertEqual((verified.amount,verified.factor),(10,12))
        self.assertEqual(valuation((None,3),verified),('未设置','¥30.00'))
        pending = resolve(item('A',120,商品属性='组合商品',标准装箱数量=12),'瓶','瓶')
        self.assertEqual(pending.status,'pending')
        self.assertFalse(matches(pending,(0,121)))
        self.assertEqual(valuation((None,1),pending),('未设置','暂不可计算'))
        conflict = resolve(item('A',120,采购价单位='箱',标准装箱数量=12,每采购单位库存数=6),'瓶','瓶')
        self.assertEqual(conflict.status,'pending')

    def test_exact_warehouse_and_joint_tag_predicates(self):
        data = catalog({'A':item('A',18),'B':item('B',22),'D':item('D',26)},
                       {'A':item('A',22,商品标签='别类'),'B':item('B',21),'C':item('C',0)})
        spec = Query(price=(20,None),category=('饮料',))
        self.assertEqual(data.query(replace(spec,price_scope=HB)),['B','D'])
        self.assertEqual(data.query(replace(spec,price_scope=BOTH)),['B'])
        self.assertEqual(data.query(replace(spec,tags=frozenset(('重点',)))),['B','D'])
        self.assertEqual(price_sites(data.products['A'],spec)[0][0],SD)
        self.assertEqual(data.query(replace(spec,price_order='desc')),['D','A','B'])


class SharedDraft(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = WorkRepository(Path(folder.name)).path
        self.repo = Repository(self.db)
        self.catalog = catalog({'A':item('A',18),'B':item('B',30)}, {'A':item('A',22),'B':item('B',25)})
        self.stores = {'X':{},'Y':{},'Z':{}}

    def test_multi_axis_changes_do_not_modify_other_fields_or_pairs(self):
        scope = Scope(('X','Y'),('A','B'))
        self.assertEqual(len(scope.section('sku','A')),2)
        self.assertEqual(len(scope.section('store','X')),2)
        original = {('X','A'):(12,24),('Y','A'):(8,12)}
        opts = ({},self.catalog,{},DAY,NOP,None)
        draft = assign({},scope.rows,{'maximum':'36'},*opts)
        draft = assign(draft,scope.section('sku','A'),{'minimum':'6'},*opts)
        draft = assign(draft,scope.section('store','Y'),{'maximum':'18'},*opts)
        draft = assign(draft,scope.section('pair',('X','B')),{'maximum':None},*opts)
        self.assertEqual(draft_values(scope.section('sku','A'),original,draft)[:4],
                         ('混合值','混合值','6','混合值'))
        self.assertEqual(draft['X','A'].fields,{'minimum':'6','maximum':'36'})
        self.assertEqual(draft['Y','A'].fields,{'minimum':'6','maximum':'18'})
        self.assertEqual(draft['Y','B'].fields,{'maximum':'18'})
        self.assertIsNone(draft['X','B'].fields['maximum'])
        self.assertEqual(len(make_requests(draft,{},'验收',False,NOP,None)),3)
        self.assertEqual(len(Scope(tuple(range(179)),tuple(range(500))).rows),89500)

    def test_precise_actual_scope_preserved_before_save(self):
        selected = {'A':Query(price_scope=ACTUAL,price=(20,None))}
        evidence = {'X':{'rows':[routed('X','A',HB),routed('X','B',HB)]},
                    'Y':{'rows':[routed('Y','A',SD)]},
                    'Z':{'rows':[routed('Z','A',SD,product_revision='obsolete')]}}
        scope,old,floors = read_scope(self.repo,tuple(self.stores),('A','B'),selected,self.catalog,evidence,DAY,None)
        self.assertEqual((scope.theoretical,len(scope.rows),scope.excluded,scope.unresolved),(6,4,1,1))
        self.assertEqual(scope.warehouses,{('Y','A'):SD})
        draft = assign({},scope.rows,{'maximum':'0'},old,self.catalog,scope.warehouses,DAY,NOP,None)
        requests = make_requests(draft,{},'验收',False,NOP,None)
        self.assertEqual({(r['store'],r['sku']) for r in requests},set(scope.rows))
        products = self.catalog.validation(('A','B'))
        proposal = self.repo.preview(requests,self.stores,products,DAY)
        self.assertEqual(proposal['notices'],[])
        saved = self.repo.save(proposal,self.stores,products,'业务验收')
        self.assertEqual({(r['store'],r['sku']) for r in saved},{('X','B'),('Y','A'),('Y','B'),('Z','B')})

    def test_existing_temporary_period_and_conflict_keep_original(self):
        request = {'store':'X','sku':'A','minimum':10,'maximum':24,'reason':'原策略','end':'2026-12-20'}
        products = self.catalog.validation(('A',))
        baseline = self.repo.preview([request],self.stores,products,DAY)
        original, = self.repo.save(baseline,self.stores,products,'业务验收')
        scope,old,floors = read_scope(self.repo,('X',),('A',),{},self.catalog,{},DAY,None)
        draft = assign({},scope.rows,{'maximum':0},old,self.catalog,{},DAY,NOP,None)
        requests = make_requests(draft,{},'',False,NOP,None)
        proposal = self.repo.preview(requests,self.stores,products,DAY)
        self.assertTrue(proposal['notices'])
        draft = assign(draft,scope.rows,{'maximum':None},old,self.catalog,{},DAY,NOP,None)
        requests = make_requests(draft,{},'',False,NOP,None)
        proposal = self.repo.preview(requests,self.stores,products,DAY)
        revised, = self.repo.save(proposal,self.stores,products,'业务验收')
        self.assertEqual((revised['id'],revised['end'],revised['minimum'],revised['maximum']),
                         (original['id'],'2026-12-20',10,None))
