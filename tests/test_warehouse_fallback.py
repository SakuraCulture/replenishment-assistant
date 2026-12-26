"""Product existence differs from warehouse availability; no user files needed."""
import copy,sys,unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
import warehouse_catalog as wc,batch_service as bs,engine
from warehouse_routing import DEMAND_ROUTING_VERSION
from table_records import bridge_table


def fixture(primary='河北仓',secondary='山东仓'):
    cases=['main_only_empty','main_only_disabled','main_only_stopped','both_empty',
           'child_disabled','main_available','main_unknown','child_only','local','both_main_disabled']
    sales=[{'仓库/门店编码':'QA','仓库/门店名称':'归属测试','商品编码':s,'商品名称':s,
            '日销':2,'周销':14,'月销':60,'可用库存':0,'在途库存':0,
            '缺货天数（天）':0,'补货状态':'停采' if s=='main_only_stopped' else '正常'} for s in cases]
    catalogs={}
    for wh in (primary,secondary):
        items={}
        for i,s in enumerate(cases):
            if s=='local' or (wh==primary and s=='child_only') or (wh==secondary and s.startswith('main_')):continue
            items[s]=dict.fromkeys(wc.FIELDS)
            items[s].update({'商品编码':s,'商品名称':s,'分类':'饮品' if wh==primary else '家居日用',
              '基本售价':2 if wh==primary else 3,'出库箱规':6 if wh==primary else 3,
              '商品状态':'禁用' if (s in ('main_only_disabled','both_main_disabled') and wh==primary or
                                    s=='child_disabled' and wh==secondary) else '启用',
              '可用数':None if s=='main_unknown' else 99 if s=='main_available' else 0,'_row':i+12})
        catalogs[wh]={'schema':1,'warehouse':wh,'items':items,'revision':wc.revision(items),
                      'source_path':'fixture/'+wh+'.xlsx','sheet':'原始商品资料','source_sha256':'qa','imported_at':'fixed'}
    loaded=wc.prepare_records(bridge_table(list(sales[0]),sales,'原始销量'),catalogs)
    return loaded,{'primary':primary,'secondary':secondary}


class WarehouseFallbackTests(unittest.TestCase):
    def test_missing_secondary_preserves_entire_primary_pair_and_order(self):
        for primary,secondary in [('河北仓','山东仓'),('山东仓','河北仓')]:
            loaded,route=fixture(primary,secondary);before=copy.deepcopy(loaded)
            out=wc.route_store(loaded,'QA',route)['normalized']
            self.assertEqual([d['E'] for d,m in out],[d['E'] for d,m in loaded['normalized']])
            for i,(d,m) in enumerate(out):
                if not d['E'].startswith('main_only'):continue
                self.assertEqual(d,loaded['warehouse_rows'][primary][i][0])
                self.assertEqual({k:v for k,v in m.items() if k!='routing'},loaded['warehouse_rows'][primary][i][1])
                self.assertEqual(d['AU'],primary)
                self.assertIn('主仓有商品档案',m['routing']['reason'])
                self.assertEqual(m['routing']['version'],DEMAND_ROUTING_VERSION)
            self.assertEqual(loaded,before)

    def test_fallback_requires_confirmed_zero_and_a_usable_secondary(self):
        loaded,route=fixture()
        for sku, main_stock, other_stock, price, step, expected in (
                ('both_empty', 0, 2, 3, 3, '山东仓'),
                ('both_empty', 0, 0, 3, 3, '河北仓'),
                ('both_empty', 0, None, 3, 3, '河北仓'),
                ('both_empty', 1, 99, 3, 3, '河北仓'),
                ('both_empty', None, 99, 3, 3, '河北仓'),
                ('both_empty', 0, 99, 3, 0, '河北仓'),
                ('both_empty', 0, 99, None, 3, '河北仓'),
                ('child_disabled', 0, 99, 3, 3, '河北仓'),
                ('both_main_disabled', 0, 99, 3, 3, '山东仓')):
            with self.subTest(sku=sku, main=main_stock, other=other_stock, price=price, step=step):
                data=copy.deepcopy(loaded)
                _, main_meta=next((d,m) for d,m in data['warehouse_rows']['河北仓'] if d['E']==sku)
                other, other_meta=next((d,m) for d,m in data['warehouse_rows']['山东仓'] if d['E']==sku)
                main_meta['warehouse_available']=main_stock
                other_meta['warehouse_available']=other_stock
                other.update(V=price,O=step)
                d,m=next((d,m) for d,m in wc.route_store(data,'QA',route)['normalized'] if d['E']==sku)
                expected_fields=(expected,3,3) if expected=='山东仓' else (expected,2,6)
                self.assertEqual((d['AU'],d['V'],d['O']),expected_fields)
                self.assertEqual(m['routing']['version'],DEMAND_ROUTING_VERSION)
                if expected=='山东仓':
                    self.assertIn('主仓商品禁用' if sku=='both_main_disabled' else '主仓无可用库存',m['routing']['reason'])
        rows={d['E']:(d,m) for d,m in wc.route_store(loaded,'QA',route)['normalized']}
        d,m=rows['child_only']
        self.assertEqual((d['AU'],d['V'],d['O']),('山东仓',3,3))
        self.assertIn('主仓无商品档案',m['routing']['reason'])
        self.assertEqual(rows['local'][0]['_source'],'地采商品')
        self.assertEqual(rows['local'][0]['AU'],'地采')

    def test_selected_secondary_has_full_demand_on_its_signed_warehouse_order(self):
        from archive_orders import history_groups

        loaded,route=fixture()
        alternate_meta=next(m for d,m in loaded['warehouse_rows']['山东仓'] if d['E']=='both_empty')
        alternate_meta['warehouse_available']=2
        settings={'supply_route':route,'warehouses':{'河北仓':[9,4],'山东仓':[13,7]},'exception':True,'budget':None}
        result=bs.calculate_store(loaded,'QA',settings,None)
        chosen=next(d for d in result['rows'] if d['E']=='both_empty')
        self.assertEqual((chosen['AU'],chosen['V'],chosen['BD'],chosen['AH']),('山东仓',3,3,7))
        self.assertGreater(engine.order_quantity(chosen),2)
        signed=history_groups(result,None)
        self.assertIn(chosen,signed['山东仓']['中心仓动销补货清单'])
        self.assertNotIn(chosen,signed['河北仓']['中心仓动销补货清单'])

    def test_primary_fields_cycles_calculation_and_exclusion(self):
        loaded,route=fixture();settings={'supply_route':route,'warehouses':{'河北仓':[9,4],'山东仓':[13,7]},'exception':True,'budget':None}
        out=bs.calculate_store(loaded,'QA',settings,None)
        single=bs.calculate_store(loaded,'QA',{**settings,'supply_route':{'primary':'河北仓','secondary':None}},None)
        orig={d['E']:d for d in single['rows']};rows={d['E']:d for d in out['rows']}
        for sku in ('main_only_empty','main_only_disabled','main_only_stopped'):
            a=copy.deepcopy(rows[sku]);b=copy.deepcopy(orig[sku]);a['_meta'].pop('routing');b['_meta'].pop('routing')
            self.assertEqual(a,b);self.assertEqual((a['AG'],a['AH'],a['V'],a['BD']),(9,4,2,6))
            self.assertEqual(a['_meta']['product_row'],next(m['product_row'] for d,m in loaded['warehouse_rows']['河北仓'] if d['E']==sku))
        self.assertGreater(engine.order_quantity(rows['main_only_empty']),0)
        self.assertEqual(rows['both_main_disabled']['AU'],'山东仓')
        self.assertGreater(engine.order_quantity(rows['both_main_disabled']),0)
        for sku in ('main_only_disabled','main_only_stopped'):
            self.assertEqual(engine.order_quantity(rows[sku]),0)
        self.assertGreater(engine.order_quantity(rows['child_disabled']),0)
        for d in out['rows']:
            if engine.orderable(d):self.assertEqual(engine.order_quantity(d)%d['BD'],0)

    def test_invalid_code_is_not_manufactured_into_a_match(self):
        loaded,route=fixture()
        for pairs in loaded['warehouse_rows'].values():
            d,m=pairs[0];d['_source']='匹配待核';m['match']='编码待核';m['blocking']=['商品编码待核']
        d,m=wc.route_store(loaded,'QA',route)['normalized'][0]
        self.assertEqual(d['_source'],'匹配待核');self.assertIn('商品编码待核',m['blocking'])


if __name__=='__main__':unittest.main()
