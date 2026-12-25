"""Isolated bidirectional route checks against daily calculation and analytical facts."""
from pathlib import Path
import tempfile
import unittest

import batch_service
import engine
import stockout_facts as facts
import stockout_hub_service as hub
import supply_exceptions as se
import work_repository
from stockout_repository import Repository
from test_stockout_analysis import workbook
from test_supply_exceptions import settings
from test_warehouse_fallback import fixture
from warehouse_routing import MATCHED, select_demand_warehouse, demand_routing_note


class DisabledRouteTests(unittest.TestCase):
    def test_daily_uses_whole_secondary_even_with_no_stock(self):
        for main,peer in (se.WAREHOUSES, se.WAREHOUSES[::-1]):
            for available in (0,22):
                data,_=fixture(main,peer)
                for wh,stock in [(main,45),(peer,available)]:
                    for d,m in data['warehouse_rows'][wh]:
                        if d['E']=='both_main_disabled':
                            m['warehouse_available']=stock
                config=settings(main,peer)
                result=batch_service.calculate_store(data,'QA',config,None)
                item=next(r for r in result['rows'] if r['E']=='both_main_disabled')
                self.assertEqual((item['AU'],item['S'],item['V'],item['BD']),(peer,'启用',3,3))
                self.assertEqual([item['AG'],item['AH']],config['warehouses'][peer])
                self.assertGreater(engine.order_quantity(item),0)
                self.assertEqual(item['_meta']['warehouse_available'],available)
                config['supply_exceptions']=se.seal('QA',1,{'both_main_disabled':[peer]})
                blocked=batch_service.calculate_store(data,'QA',config,None)
                item=next(r for r in blocked['rows'] if r['E']=='both_main_disabled')
                self.assertEqual((item['AU'],engine.order_quantity(item)),(main,0))

    def test_invalid_secondary_never_replaces_disabled_primary(self):
        main=({'E':'1','S':'禁用'},{'match':MATCHED})
        for fields,meta in [({'E':'2'},{}),({'S':'禁用'},{}),({'S':''},{}),({'V':0},{}),
                            ({'O':-1},{}),({},dict(warehouse_pending=True)),({},dict(blocking=['异常'])),
                            ({},dict(warehouse_available=None)),({},dict(warehouse_available=-1))]:
            other=(dict(E='1',S='启用',V=12,O=3)|fields,dict(match=MATCHED,warehouse_available=9)|meta)
            self.assertEqual(select_demand_warehouse('A','B',main,other),'A')
        self.assertNotIn('禁用',demand_routing_note('0.6.1'))

    def test_analysis_frozen_supply_and_original_replay(self):
        for main,peer in (se.WAREHOUSES,se.WAREHOUSES[::-1]):
            with tempfile.TemporaryDirectory() as tmp:
                root=Path(tmp)
                work=work_repository.Repository(root)
                pairs=[('QA','restricted'),('QA','local')]
                se.commit(work.path,*se.edit(work.path,pairs,[peer],False),'qa','先禁从仓')
                se.commit(work.path,*se.edit(work.path,[('QA','local')],[main],False),'qa','再禁主仓')
                repo=Repository(root)
                repo.initialize()
                repo.save_settings(dict(stores=[dict(code='QA',name='样本')],profile=None,
                                        routes={'QA':dict(primary=main,secondary=peer)}))
                plan=hub.preview(root,'store')
                run=repo.new_run()
                self.assertEqual(plan['supply_limits'],run['external']['supply_limits'])
                se.commit(work.path,*se.edit(work.path,pairs,[peer],True),'qa','原作业不变')
                self.assertNotEqual(plan['token'],hub.preview(root,'store')['token'])
                catalogs={}
                codes=['transfer','zero','bothOff','restricted','local','missing','unknown','badStep','unavailable']
                for wh in main,peer:
                    primary=wh==main
                    rows=[[s,'商品','分类','禁用' if primary or s=='bothOff' else '启用','日期',2,
                           0 if s=='badStep' else 3,10 if primary else None if s=='unknown' else 0 if s=='zero' else 9]
                          for s in codes if primary or s!='missing']
                    path=workbook(root/(wh+'.xlsx'),['商品编码','商品名','产品分类','启用','商品创建日期','基本售价','出库箱规','可用数'],rows)
                    catalogs[wh]=facts.load_catalog(repo,path,wh)
                    self.assertEqual(catalogs[wh],facts.load_catalog(repo,path,wh))
                # Backfill the additive projection from the same original workbook.
                with repo.connect(write=True) as db:
                    db.execute('DELETE FROM catalog_route WHERE sha=?',(catalogs[peer],))
                self.assertEqual(catalogs[peer],facts.load_catalog(repo,root/(peer+'.xlsx'),peer))
                repo.change(run['id'],catalogs=catalogs)
                path=workbook(root/'store.xlsx',['仓库/门店编码','商品编码','月销','可用库存'],[['QA',s,1,0] for s in codes])
                sid=facts.load_store(repo,run['id'],'QA',path,observed='2026-12-25T08:00:00+08:00')
                with repo.connect() as db:
                    assigned=dict(db.execute('SELECT sku,warehouse FROM facts WHERE snapshot=?',(sid,)))
                    self.assertEqual(assigned,dict(transfer=peer,zero=peer,bothOff=main,restricted=main,local='地采',
                                                   missing=main,unknown='归属待核',badStep='归属待核',unavailable=peer))
                    self.assertEqual(facts.classify(db,'bothOff',plan['basis']['routes']['QA'],catalogs)[1],peer)
