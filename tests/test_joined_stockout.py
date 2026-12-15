from pathlib import Path
from unittest import TestCase
import openpyxl
from joined_filter import Group,Rule,pack,FilterError
import stockout_metrics as stores
import warehouse_stockout as warehouses
import joined_stockout as combined
import test_stockout_ai as store_setup
import test_warehouse_stockout as warehouse_setup


class Stores(TestCase):
    def setUp(self):
        obj=store_setup.StockoutAI()
        obj.setUp()
        self.addCleanup(obj.doCleanups)
        self.obj=obj
        self.repo=obj.repo
        catalog=obj.catalog([['001','启用',3,'饮品','甲',''],['002','启用',2,'食品','乙','夏季；低温'],
                              ['003','启用',4,'饮品','乙','淘便考核']])
        obj.publish([('001',2,0),('002',2,6),('003',1,0)],{'山东仓':catalog})
        self.query={**obj.query(),'view':'both'}

    def test_fact_and_card_and_export(self):
        expr=Group((Rule('sku','in',('001','003')),Rule('stock','eq',('0',))))
        query=dict(self.query,joined_filter=pack(expr))
        card=stores.query(self.repo,query)['total']
        self.assertEqual((card['zero'],card['base'],card['removed_base']),(1,1,1))
        self.assertEqual(combined.counts(self.repo,query),dict(hits=2,pending=0,total=3))
        self.assertEqual([r['sku'] for r in stores.detail(self.repo,query)['items']],['001'])
        self.assertEqual(stores.cuts(self.repo,query,('category',))['total'],1)
        self.assertEqual(stores.filter_values(self.repo,query,'sku')['total'],2)
        import stockout_exports
        path=self.obj.root/'combined.xlsx'
        stockout_exports.export(self.repo,query,path,include_detail=True)
        book=openpyxl.load_workbook(path,read_only=True)
        self.addCleanup(book.close)
        self.assertIn('组合筛选',dict(list(book['口径与覆盖'].values)[1:]))
        self.assertTrue(any('001' in row for sh in book if '明细' in sh.title for row in sh.values))

    def test_order_and_legacy_perimeter(self):
        tags=Rule('tags','all',('夏季','低温'))
        query=dict(self.query,filters={'store':['S']},joined_filter=pack(Group((tags,Rule('source','in',('中心仓',))),mode='and')))
        self.assertEqual(stores.fact_source(query),'aggregate_facts')
        self.assertEqual([r['sku'] for r in stores.detail(self.repo,query)['items']],['002'])
        self.assertEqual(stores.query(self.repo,query)['total']['base'],1)
        self.assertEqual(combined.counts(self.repo,query)['hits'],1)
        query['filters']={'store':['other']}
        self.assertFalse(stores.query(self.repo,query)['total']['base'])
        self.assertFalse(stores.detail(self.repo,query)['items'])

    def test_no_truncation(self):
        query=dict(self.query,joined_filter=pack(Group((Rule('sku','in',tuple(map(str,range(1001)))),))))
        with self.assertRaisesRegex(FilterError,'1000'):stores.query(self.repo,query)


class Warehouses(TestCase):
    def setUp(self):
        obj=warehouse_setup.WarehouseTests()
        obj.setUp();self.addCleanup(obj.doCleanups)
        self.obj=obj;self.repo=obj.repo
        obj.ingest()
        obj.ingest([['001','同码河北',10,'启用','','','饮料','S3','供货三']],wh='河北仓')

    def test_same_warehouse_and_fixed_exclusions(self):
        exact=Group((Rule('supplier_code','in',('S1',)),Rule('stock','le',('0',))))
        other=Group((Rule('warehouse','in',('河北仓',)),Rule('stock','lt',('0',))))
        query=dict(self.obj.options,joined_filter=pack(Group((exact,other),mode='or')))
        self.assertEqual(combined.counts(self.repo,query,warehouse=True),dict(total=9,hits=2,pending=0))
        result=warehouses.query(self.repo,query)
        self.assertEqual((result['zero'],result['base']),(2,2))
        self.assertEqual([r['sku'] for r in warehouses.detail(self.repo,query)['rows']],['001','002'])
        self.assertEqual(warehouses.cuts(self.repo,query,['warehouse'])['rows'][0]['warehouse'],'山东仓')
        query['joined_filter']=pack(Group((Rule('product_tags','all',('冷链','日配')),)))
        self.assertEqual(warehouses.query(self.repo,query)['excluded'],1)
        self.assertEqual(warehouses.query(self.repo,query)['base'],0)
        self.assertEqual(warehouses.detail(self.repo,query)['rows'][0]['sku'],'006')
        self.assertFalse(self.obj.calls)
