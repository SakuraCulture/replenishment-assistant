"""Acceptance cases for store/SKU inventory-position policies."""
from contextlib import closing
import copy
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from openpyxl import Workbook, load_workbook

import admission
import batch_service
import business_presenter
import normal_orders
import policy_progress
import preissue
import priority_list
import product_holding
import product_strategies as policies
import product_strategies_io as excel
import result_semantics as sem
import scheduled_execution
import scheduled_replenishment
import source_archive
import warehouse_catalog
import warehouse_execution
import work_repository as wr
from version_info import MODEL_VERSION
from test_mandatory_holding import loaded as base_input
from test_scheduled_replenishment import LocalBackend, fixture as schedule_fixture

STORE, SKU = 'T', '0001'
DAY = '2026-12-09'
KNOWN = {SKU: {'name': '验收饮品', 'unit': '件'}, '0002': {'name': '普通商品', 'unit': '件'}}


def wanted(minimum=24, **fields):
    return {'name':'长期保障', 'sku':SKU, 'store':STORE, 'unit':'件', 'minimum':minimum,
            'start':'2026-12-01', 'end':None, 'reason':'重点商品库存保障', **fields}


def evaluated(model_target, minimum, on_hand, inbound):
    original_demand = max(0, model_target-on_hand-inbound)
    row = {'_source':'资料匹配', '_candidate_qty':original_demand, '_meta':{'blocking':[],'warehouse_available':100},
           'K':on_hand, 'L':inbound, 'AP':model_target, 'AL':0, 'AQ':original_demand, 'V':2, 'BD':1,
           'G':'件', 'BI':1, 'AW':'可计算', 'AU':'河北仓'}
    return product_holding.evaluate(row,[wanted(minimum)],DAY)[0]


def mock_input(fields=(), *, second=False):
    data = base_input(
        {'D':'验收饮品','E':SKU,'G':'件','meta_warehouse_available':100, **dict(fields)},
        *([{'D':'普通商品','E':'0002','G':'件','H':1,'I':7,'J':30,'V':2,'meta_warehouse_available':100}] if second else []))
    return data


class StoreProductTests(TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.work = wr.Repository(self.root)
        self.repo = policies.Repository(self.work.path)
        self.stores = {STORE:'验收店','A':'测试A','B':'测试B'}

    def saved(self, *entries, source=None):
        proposal = self.repo.preview(list(entries), self.stores, KNOWN, DAY)
        self.assertEqual(proposal['notices'], [], proposal['notices'])
        return self.repo.save(proposal, self.stores, KNOWN, '测试人员', source)

    def job(self, store=STORE, *, day=DAY, budget=None, attach=True):
        settings = {'warehouses':{'河北仓':(8,5),'山东仓':(8,5)},'budget':budget,'exception':False,
                    'admission':admission.snapshot(self.work.path, store, day=day)}
        if attach:
            policy_progress.attach(self.work.path,{store:settings},day)
        return settings

    def calc(self, fields=(), *, day=DAY, budget=None, second=False, settings=None, profile=None):
        if budget is not None and profile is None:
            profile = priority_list.make_profile([{'sku':'out-of-scope','name':'验收范围外'}], '验收测试清单')
        return batch_service.calculate_store(mock_input(fields,second=second),STORE,
                                             settings or self.job(day=day,budget=budget),profile)

    def test_T01_unmatched_model_candidate_execution_and_money_are_identical(self):
        fields={'H':1,'I':7,'J':30,'K':2,'L':1,'O':2}
        self.saved(wanted(200, store='A'))
        before = self.calc(fields,budget=32,second=True,settings=self.job(budget=32,attach=False))
        after = self.calc(fields,budget=32,second=True)
        self.assertEqual((after['rows'], after['baseline'], after['summary'], after['budget']),
                         (before['rows'], before['baseline'], before['summary'], before['budget']))
        self.saved(wanted(200))
        with_hit = self.calc(fields,budget=32,second=True)
        self.assertEqual(with_hit['rows'][1], before['rows'][1])

    def test_T02_target_raises_by_floor(self):
        a = evaluated(12,24,8,4)
        self.assertEqual((a['model_target'], a['effective_target'], a['demand'], a['extra_theory']), (12,24,12,12))
        self.assertEqual(evaluated(12,14,8,4)['extra_theory'],2)

    def test_T03_lower_floor_retains_model_and_existing_must_sell(self):
        self.assertEqual((evaluated(36,24,8,4)['effective_target'],evaluated(36,24,8,4)['demand']),(36,24))
        self.saved(wanted(3))
        profile = priority_list.make_profile([{'sku':SKU,'name':'验收饮品'}],'必卖')
        data = mock_input()
        data['config']['parameters']['minimum_reference_units'] = 6
        d = batch_service.calculate_store(data, STORE, self.job(), profile)['rows'][0]
        self.assertEqual(sem.order_quantity(d),6)
        self.assertEqual(d['_product_holding']['arranged_extra'],0)

    def test_T04_covered_by_on_hand_and_inbound(self):
        self.saved(wanted())
        for fields in ({'K':20,'L':4},{'K':0,'L':24}):
            d = self.calc(fields)['rows'][0]
            self.assertEqual(sem.order_quantity(d),0)
            self.assertEqual(d['_product_holding']['floor_gap'],0)
            self.assertEqual(d['_product_holding']['extra_theory'],0)
            self.assertTrue(product_holding.applies(d,'product_holding_covered'))

    def test_T05_empty_stock_has_explicit_floor_and_budget_evidence(self):
        self.saved(wanted())
        result = self.calc()
        d = result['rows'][0]
        self.assertEqual((d['AS'],sem.order_quantity(d),d['_product_holding']['floor_gap']), (0,24,24))
        self.assertEqual(product_holding.impact(result)['arranged_value'],48)

    def test_T06_overlapping_strategies_only_use_maximum(self):
        self.saved(wanted(12), wanted(24, name='节日策略', start=DAY, end=DAY, temporary=True))
        d = self.calc()['rows'][0]
        self.assertEqual(sem.order_quantity(d),24)
        self.assertEqual(sorted(item['minimum'] for item in d['_product_holding']['policies']),[12,24])

    def test_T07_expiry_disabling_restoration_and_zero(self):
        first, temporary = self.saved(wanted(12),wanted(24,name='临时',start=DAY,end=DAY,temporary=True))
        self.assertEqual(sem.order_quantity(self.calc(day='2026-12-10')['rows'][0]),12)
        stopped, = self.saved({'id':temporary['id'],'expected':1,'enabled':False})
        self.assertEqual(sem.order_quantity(self.calc()['rows'][0]),12)
        self.saved({'id':stopped['id'],'expected':2,'enabled':True})
        self.assertEqual(sem.order_quantity(self.calc()['rows'][0]),24)
        self.assertEqual([p['action'] for p in self.repo.history(temporary['id'])],['恢复','停用','新建'])
        self.saved({'id':first['id'],'expected':1,'minimum':0})
        after = self.calc({'K':-2,'L':0},day='2026-12-10')['rows'][0]
        self.assertEqual(after['_product_holding']['arranged_extra'],0)

    def test_T08_soft_qualification_only_recovers_specified_gap(self):
        # High threshold rejection with a much larger raw forecast.
        r = {'_source':'资料匹配', '_candidate_qty':0, '_meta':{'blocking':[],'warehouse_available':100},
             'K':16,'L':2,'AP':90,'AL':0,'AQ':72,'V':2,'BD':1,'G':'件',
             'BI':0,'AW':'可计算','_qualification_reason':'周转超阈值','AU':'河北仓'}
        a, added = product_holding.evaluate(r,[wanted()],DAY)
        self.assertEqual((a['model_demand'], a['demand'], a['extra_theory'], added),(72,6,6,6))
        self.saved(wanted())
        d = self.calc({'K':16,'L':2,'V':8})['rows'][0]
        self.assertEqual((d['BI'], d['AS'], sem.order_quantity(d)), (0,0,6))

    def test_T09_store_refusal_stops_floor(self):
        self.saved(wanted())
        admission.save(self.work.path,{STORE:{'refusals':{SKU:{'active':True,'reason':'门店拒收测试'}}}},{})
        d = self.calc()['rows'][0]
        self.assertEqual(sem.order_quantity(d),0)
        self.assertIn('门店拒收', product_holding.gap_info(d)[1])

    def test_T10_medical_and_hard_gates_stop_floor(self):
        self.saved(wanted())
        for fields, reason in (
            ({'meta_product_tags':'二类医疗'},'医疗资质'),
            ({'S':'禁用'},'禁用'), ({'meta_export_status':'停采'},'停采'),
            ({'_source':'地采商品'},'有效供货来源'),
            ({'meta_product_tags_known':False},'商品标签资料'),
            ({'O':0},'箱规'), ({'G':'箱'},'库存单位'),
        ):
            with self.subTest(reason):
                d = self.calc(fields,second=True)['rows'][0]
                self.assertFalse(sem.orderable(d))
                self.assertIn(reason,product_holding.gap_info(d)[1])

    def test_T11_rounds_to_selected_outbound_step_and_records_gap(self):
        self.saved(wanted())
        d = self.calc({'K':18,'O':12})['rows'][0]
        self.assertEqual(sem.order_quantity(d),12)
        a = d['_product_holding']
        self.assertEqual((a['floor_gap'],a['rounded_floor'],a['rounded_extra']),(6,12,6))
        for qty in (a['rounded_floor'],sem.order_quantity(d)):
            self.assertEqual(qty % d['BD'],0)

    def test_T12_budget_is_exact_and_legacy_overrun_does_not_fund_policy(self):
        self.saved(wanted())
        d = self.calc({'K':18,'O':12},budget=23.0)['rows'][0]
        self.assertEqual(sem.order_quantity(d),0)
        self.assertEqual(d['_product_holding']['budget_limited_value'],24)
        self.assertIn('预算',product_holding.gap_info(d)[1])
        result = self.calc({'O':6},budget=12)
        self.assertEqual(sem.order_quantity(result['rows'][0]),6)
        self.assertEqual(Decimal(result['budget']['spent_exact']),Decimal('12'))

    def test_T13_floor_has_no_available_warehouse_stock_gate(self):
        self.saved(wanted())
        for available in (0, 11, 13, None):
            with self.subTest(available=available):
                d = self.calc({'O':12,'meta_warehouse_available':available})['rows'][0]
                self.assertEqual(sem.order_quantity(d),24)
                self.assertEqual(product_holding.gap_info(d),(0,''))

    def test_T14_exact_primary_sku_wins_despite_shared_barcode(self):
        self.saved(wanted(10, maximum=11))
        data = mock_input({'K':1, 'O':None}, second=True)
        data.update(catalogs={'河北仓':{},'山东仓':{}},warehouse_rows={w:copy.deepcopy(data['normalized']) for w in ('河北仓','山东仓')})
        for warehouse, pairs in data['warehouse_rows'].items():
            primary = warehouse == '河北仓'
            pairs[0][0].update(AU=warehouse, O=None if primary else 12, F='6953213102631')
            pairs[0][1].update(warehouse_available=0,
                               product_identity={'barcodes':['100' if primary else '200'], 'unit':'件'})
            pairs[1][0].update(E='@718678309', F='6953213102631', _source='地采商品', AU='地采')
            pairs[1][1].update(match='资料未匹配', blocking=['待补商品资料'])
        route = {'primary':'河北仓','secondary':'山东仓'}
        settings = {**self.job(), 'supply_route':route}
        confirmed, local = batch_service.calculate_store(data,STORE,settings,None)['rows']
        self.assertEqual((confirmed['AU'],confirmed['BD'],sem.order_quantity(confirmed)),('河北仓',1,9))
        self.assertFalse(confirmed['_product_limit']['problem'])
        self.assertEqual((local['E'],local['AU']), ('@718678309','地采'))
        self.assertFalse(sem.orderable(local))

    def test_T15_preissue_reduction_keeps_reason_and_confirmation(self):
        self.saved(wanted())
        result = self.calc({'K':18})
        edit = {SKU:{'quantity':2,'reason':'门店实盘复核','kind':'manual'}}
        preview = preissue.preview(result,edit,DAY)
        risk, = [r for r in preview['risks'] if r['kind']=='product_holding']
        self.assertIn('预计库存位置 20件',risk['text'])
        final = preissue.finalize(preview,[r['id'] for r in preview['risks']])
        preissue.validate_result(final,DAY)
        self.assertEqual(product_holding.gap_info(final['rows'][0]),(4,'人工减量 · 门店实盘复核'))
        self.assertEqual(product_holding.impact(final)['arranged_extra'],6)
        self.assertEqual(product_holding.impact(final)['final_qty'],2)
        self.assertEqual(preissue.original(final),result)

    def test_T16_signed_snapshot_preserves_version_and_historical_reason(self):
        existed, = self.saved(wanted())
        day = wr.today()
        result = self.calc({'H':1,'I':7,'J':30,'K':8,'L':4},day=day)
        repo = normal_orders.Repository(self.work)
        payload = {'schema':1,'model_version':MODEL_VERSION,'day':day,'results':{STORE:result},
                   'states':{STORE:{'state':'已完成','name':'验收店'}}, 'input_dirty':False, 'profile':None}
        repo.confirm(payload,[STORE],None,{STORE:None})
        self.saved({'id':existed['id'],'expected':1,'minimum':48,'reason':'修订后的执行目标'})
        historical = repo.get(day,STORE)
        d = historical['payload']['result']['rows'][0]
        self.assertEqual(d['_product_holding']['policies'][0]['revision'],1)
        rows = business_presenter.historical(repo,historical,'数量形成过程',SKU)
        stages = [title for title, _, _ in business_presenter.quantity_stages(d)]
        self.assertLess(stages.index('策略介入前自动安排'),stages.index('指定策略按箱规调整'))
        quantities = {title:float(value) for title,value,_,_ in rows}
        self.assertEqual(quantities['指定策略按箱规调整'],
                         quantities['策略介入前自动安排'] + d['_product_holding']['arranged_extra'])
        self.assertIn('重点商品库存保障',str(business_presenter.historical(repo,historical,'商品完整计算依据',SKU)))
        scoped = warehouse_execution.project(historical['payload'],'河北仓')
        self.assertEqual(scoped['result']['effective_settings']['product_holding']['items'][SKU][0]['minimum'],24)

    def test_T17_one_batch_freezes_before_concurrent_edits(self):
        first, _ = self.saved(wanted(), wanted(12,store='A'))
        jobs = {store:self.job(store,attach=False) for store in (STORE,'A')}
        policy_progress.attach(self.work.path,jobs,DAY)
        self.saved({'id':first['id'],'expected':1,'minimum':42})
        d = self.calc(settings=jobs[STORE])['rows'][0]
        self.assertEqual((sem.order_quantity(d),jobs['A']['product_holding']['items'][SKU][0]['minimum']),(24,12))
        self.assertEqual(sem.order_quantity(self.calc()['rows'][0]),42)

    def test_T18_excel_errors_overlap_original_and_atomic_save(self):
        first, = self.saved(wanted())
        path = self.root/'维护.xlsx'
        excel.export(path,'template',(),DAY)
        with closing(load_workbook(path)) as book:
            ws = book[excel.SHEET]
            row = (STORE,SKU,'验收饮品',12,DAY,DAY,'节日','件','临时策略')
            ws.append(row)
            ws.append(row)
            ws.append(('不存在',SKU,'验收饮品',12,DAY,DAY,'门店待核','件','门店'))
            ws.append((STORE,'missing','商品待核',12,DAY,DAY,'商品待核','件','测试'))
            book.save(path)
        requests, notices, source = excel.scan(path)
        proposal = self.repo.preview(requests,self.stores,KNOWN,DAY)
        self.assertEqual((len(notices),len(proposal['notices'])),(0,4))
        with self.assertRaises(ValueError):
            self.repo.save(proposal,self.stores,KNOWN,'测试人员',source)
        proposal = self.repo.preview(requests[:1],self.stores,KNOWN,DAY)
        self.assertEqual(len(proposal['pairs'][0]['overlap']),1)
        self.assertEqual(proposal['pairs'][0]['effective_changes'],[])
        with self.assertRaises(ValueError):  # name and dates alone cannot authorize layering
            self.repo.save(proposal,self.stores,KNOWN,'测试人员',source)
        proposal = self.repo.preview([dict(requests[0],temporary=True)],self.stores,KNOWN,DAY)
        saved, = self.repo.save(proposal,self.stores,KNOWN,'测试人员',source)
        self.assertEqual(saved['source']['sha'],source['file']['sha'])
        with closing(self.work.connect()) as db:
            self.assertEqual(source_archive.read(db,saved['source']['sha'])[1],path.read_bytes())
        old = self.repo.preview([{'id':first['id'],'expected':1,'minimum':36}],self.stores,KNOWN,DAY)
        self.saved({'id':first['id'],'expected':1,'minimum':42})
        with self.assertRaises(wr.Conflict):
            self.repo.save(old,self.stores,KNOWN,'测试人员')

    def test_T19_scheduler_uses_business_day_and_keeps_frozen_basis(self):
        work, schedule, _, catalogs, manifest = schedule_fixture(self.root)
        for catalog in catalogs.values():
            catalog['items'][SKU]['商品单位'] = '件'
            catalog['revision'] = warehouse_catalog.revision(catalog['items'])
            warehouse_catalog.Repository(self.root).save(catalog)
        self.saved(wanted(80,store='A',start=DAY,end=DAY))
        clock = lambda: datetime(2026,12,9,6,30,tzinfo=scheduled_replenishment.TZ)
        repo = scheduled_replenishment.Repository(work.path,clock)
        run = repo.manual(schedule)
        scheduled_execution.Runner(repo,LocalBackend(catalogs,manifest),self.root).execute(run['id'])
        self.assertEqual(repo.get(run['id'])['state'],'COMPLETE')
        result = repo.value(run['id'],'result:A')
        self.assertEqual(result['effective_settings']['product_holding']['day'],DAY)
        self.assertEqual(sem.order_quantity(next(d for d in result['rows'] if d['E']==SKU)),84)
        next_day = scheduled_execution.freeze(self.root,schedule,'2026-12-10')
        self.assertNotIn('product_holding',next_day['jobs']['A'])

    def test_T20_material_policy_and_opening_keep_their_own_quantities(self):
        import material_orders
        import material_requests
        import special_plans
        import special_waves

        material_sku = 'qa-material'
        source = self.root/'warehouse.xlsx'
        with closing(Workbook()) as book:
            page = book.active
            page.append([*warehouse_catalog.REQUIRED,'商品标签','商品名称','商品单位'])
            page.append([SKU,'饮品',2,1,'启用',100,'','验收商品','件'])
            page.append([material_sku,'门店耗材',2,1,'启用',100,'','验收耗材','件'])
            book.save(source)
        warehouse_catalog.Repository(self.root).save(warehouse_catalog.import_catalog(source,'河北仓'))
        from store_parameter_import import base
        self.work.save_stores({STORE:{**base(),'name':'验收店'}})
        normal_orders.Repository(self.work)
        part = {'warehouse':'河北仓','account':'test','shop':'test','merchant':'test','supplier':'test'}
        def create(kind):
            return special_plans.publish(self.work.path,{'kind':kind,'title':kind,'mode':'固定新增',
                'start':'2026-01-01T00:00:00+08:00','end':'2027-12-31T00:00:00+08:00',
                'stores':[STORE],'scope':part,'lines':[{'sku':SKU,'unit':'件','target':3}]},'测试人员')
        ids = [create(kind) for kind in ('policy','opening')]
        with closing(self.work.connect()) as db, db:
            ident, version = material_requests.save(db,STORE,'河北仓',[{'sku':material_sku,'quantity':5}])
        choices = [{'request':ident,'version':version,'sku':material_sku}]
        def results():
            special = [special_waves.preview(self.work.path,plan)['view']['rows'] for plan in ids]
            return special, material_orders.preview(self.work.path,choices)['payload']['rows']
        before, materials = results()
        self.saved(wanted(96))
        self.assertEqual(results(), (before,materials))
        self.assertEqual([r[0]['quantity'] for r in before],['3','3'])
        self.assertEqual(materials[0]['quantity'],'5')

    def test_existing_first_fill_switch_guards_empty_new_stock(self):
        self.saved(wanted())
        data = mock_input()
        data['config']['restock_switches'] = {'new_stocking':False}
        result = batch_service.calculate_store(data,STORE,self.job(),None)
        d = result['rows'][0]
        self.assertEqual(sem.order_quantity(d),0)
        self.assertIn('新品铺设已关闭',product_holding.gap_info(d)[1])

    def test_rebuild_after_first_fill_retains_strategy_without_double_counting(self):
        import new_products
        self.saved(wanted())
        initial = self.calc({'O':6},budget=24)
        base = new_products.original(initial)
        rebuilt = new_products.apply(base,{SKU:6})
        self.assertEqual(sem.order_quantity(rebuilt['rows'][0]),12)
        self.assertEqual(rebuilt['rows'][0]['_product_holding']['arranged_extra'],6)
        self.assertEqual(rebuilt['budget']['spent'],24)
