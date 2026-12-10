"""Acceptance for upper inventory limits through the normal calculation and signing paths."""
import copy
from datetime import datetime
import json
from unittest import TestCase

from openpyxl import Workbook, load_workbook

import batch_service
import business_presenter
import daily_policy
import engine
import new_products
import normal_orders
import preissue
import priority_list
import product_holding
import product_stock_limits as limits
import product_strategies as policies
import product_strategies_io as excel
import result_semantics as sem
import scheduled_execution
import scheduled_replenishment
import warehouse_catalog
import warehouse_execution
import work_repository as wr

import test_daily_policy as daily_fixture
import test_monthly_first_fill as fill_fixture
import test_product_catalog as catalog_fixture
import test_product_strategies as fixture

DAY, STORE, SKU, KNOWN = fixture.DAY, fixture.STORE, fixture.SKU, fixture.KNOWN
SELLING = {'H':4,'I':28,'J':120,'K':8,'L':4,'O':6}


def request(maximum=None, minimum=None, **kw):
    return fixture.wanted(minimum, maximum=maximum, **kw)


def scope(*entries):
    return {'schema':1,'day':DAY,'items':{SKU:list(entries)}}


def candidate(q=24, **fields):
    return {'E':SKU,'D':'验收饮品','AU':'河北仓','K':8,'L':4,'G':'件','BD':6,'V':2,'AQ':q,'AP':36,'AL':0,
            'AS':q,'BV':2*q,'_candidate_qty':q,'_candidate_amount':2*q,'_must_sell':False,
            '_source':'资料匹配','_meta':{'blocking':[]}, **fields}


def constrained(rows, maximum=24, minimum=None):
    rule = {'id':'QA-01','revision':1,**request(maximum, minimum)}
    result = {'store':STORE,'rows':rows,'effective_settings':{'product_holding':scope(rule)},
              'supply_route':{'primary':'河北仓','secondary':'山东仓'}}
    limits.limit_candidates(result)
    return result


class StockLimitAcceptance(TestCase):
    setUp = fixture.StoreProductTests.setUp
    saved = fixture.StoreProductTests.saved
    job = fixture.StoreProductTests.job
    calc = fixture.StoreProductTests.calc

    def execution(self, result, sku=SKU):
        return sem.order_quantity(next(d for d in result['rows'] if d['E']==sku))

    def import_book(self, filename, headers, values):
        path=self.root/filename
        book=Workbook()
        try:
            book.active.title=excel.SHEET
            book.active.append(headers)
            book.active.append(values)
            book.save(path)
        finally:
            book.close()
        requests, notices, source=excel.scan(path)
        self.assertFalse(notices)
        return self.saved(*requests,source=source)

    def test_T01_legacy_policy_payload_and_floor_only_calculation(self):
        first,=self.saved(fixture.wanted(36))
        day=self.job()
        del day['product_holding']['items'][SKU][0]['maximum']
        legacy=self.calc(SELLING,settings=day)
        current=self.calc(SELLING)
        adopted=copy.deepcopy(current['rows'])
        for rule in adopted[0]['_product_holding']['policies']:
            if rule.get('maximum') is None:
                rule.pop('maximum',None)
        self.assertEqual(legacy['rows'],adopted)
        self.assertEqual((first['minimum'],first['start'],first['revision']),(36,'2026-12-01',1))
        self.assertNotIn('_product_limit',current['rows'][0])

    def test_T02_unconfigured_result_matches_all_execution_fields_and_budget(self):
        before=self.calc(SELLING,budget=48,second=True,settings=self.job(budget=48,attach=False))
        after=self.calc(SELLING,budget=48,second=True)
        for key in ('rows','baseline','summary','budget'):
            self.assertEqual(before[key],after[key])

    def test_T03_model_exceeds_upper(self):
        self.saved(request(24))
        result=self.calc(SELLING)
        self.assertGreater(result['rows'][0]['AS'],12)
        self.assertEqual(self.execution(result),12)
        self.assertEqual(result['rows'][0]['_product_limit']['model_target'],sem.pre_round_target(result['rows'][0]))

    def test_T04_low_original_demand_has_no_top_up(self):
        ordinary=self.calc({'H':1,'I':7,'J':30,'K':2,'L':1,'O':6})
        self.saved(request(100))
        limited=self.calc({'H':1,'I':7,'J':30,'K':2,'L':1,'O':6})
        self.assertEqual(self.execution(ordinary),self.execution(limited))

    def test_T05_existing_stock_over(self):
        self.saved(request(24))
        result=self.calc({**SELLING,'K':30,'L':0})
        self.assertEqual(self.execution(result),0)
        self.assertIn('product_limit_over',limits.flags(result['rows'][0]))

    def test_T06_effective_inbound_is_counted_once(self):
        self.saved(request(24))
        result=self.calc({**SELLING,'K':8,'L':20})
        self.assertEqual((self.execution(result),result['rows'][0]['_product_limit']['position']),(0,28))

    def test_T07_zero_upper_is_explicit_stop(self):
        self.saved(request(0))
        for position in (0,-1):
            with self.subTest(position=position):
                result=self.calc({**SELLING,'K':position,'L':0})
                self.assertEqual(self.execution(result),0)
                self.assertIn('product_limit_stop',limits.flags(result['rows'][0]))

    def test_T08_null_and_zero_lower_do_not_cap(self):
        ordinary=self.calc(SELLING)
        self.saved(request(None,0))
        current=self.calc(SELLING)
        self.assertEqual(self.execution(ordinary),self.execution(current))
        self.assertNotIn('_product_limit',current['rows'][0])

    def test_T09_interval_limits_ordinary_and_retains_floor(self):
        self.saved(request(30,24))
        low_sales=self.calc({'K':8,'L':4,'O':6})
        high_sales=self.calc(SELLING)
        self.assertEqual((self.execution(low_sales),self.execution(high_sales)),(12,18))
        self.assertEqual(high_sales['rows'][0]['_product_limit']['lower'],24)

    def test_T10_fixed_target_respects_carton(self):
        self.saved(request(12,12))
        self.assertEqual(self.execution(self.calc({**SELLING,'K':4,'L':2})),6)
        self.assertEqual(self.execution(self.calc({**SELLING,'K':5,'L':2})),0)

    def test_T11_conflict_rejected_and_frozen_legacy_conflict_is_isolated(self):
        first,=self.saved(request(None,24))
        preview=self.repo.preview([request(12,end=DAY)],self.stores,KNOWN,DAY)
        self.assertIn('下限 24 > 上限 12',preview['notices'][0]['reason'])
        self.assertIn('2026-12-01 至 '+DAY,preview['notices'][0]['reason'])
        with self.assertRaises(ValueError):
            self.repo.save(preview,self.stores,KNOWN,'验收')
        settings=self.job()
        settings['product_holding']['items'][SKU].append({**first,'id':'OLD','minimum':None,'maximum':12})
        result=self.calc(SELLING,settings=settings,second=True)
        self.assertEqual(self.execution(result),0)
        self.assertGreater(self.execution(result,'0002'),0)
        self.assertIn('product_limit_conflict',limits.flags(result['rows'][0]))
        self.assertEqual(len(result['rows'][0]['_product_limit']['policies']),2)

    def test_T12_multiple_limits_take_minimum_and_keep_all_sources(self):
        self.saved(request(40,12),request(24,18,end=DAY))
        result=self.calc(SELLING)
        audit=result['rows'][0]['_product_limit']
        self.assertEqual((audit['lower'],audit['upper'],len(audit['policies'])),(18,24,2))

    def test_T13_expiry_restores_long_limit_and_dated_relief_is_explicit(self):
        last,=self.saved(request(30))
        self.saved(request(24,start=DAY,end=DAY))
        self.saved(request(48,start=DAY,end=DAY))
        self.assertEqual(policies.active_range(self.repo.list(),DAY),(None,24))
        self.assertEqual(policies.active_range(self.repo.list(),'2026-12-10'),(None,30))
        self.saved({'id':last['id'],'expected':1,'end':'2026-12-09'},
                   request(48,start='2026-12-10',end='2026-12-12'),
                   request(30,start='2026-12-13'))
        self.assertEqual([policies.active_range(self.repo.list(),d)[1]
                          for d in ('2026-12-09','2026-12-10','2026-12-13')],[24,48,30])

    def test_T14_revision_replaces_old_maximum(self):
        p,=self.saved(request(12))
        second,=self.saved({'id':p['id'],'expected':1,'maximum':24})
        self.assertEqual((second['id'],second['revision']),(p['id'],2))
        self.assertEqual(policies.active_range(self.repo.list(),DAY),(None,24))
        self.assertEqual([d['maximum'] for d in self.repo.history(p['id'])],[24,12])

    def test_T15_carton_floor_and_fractional_steps(self):
        constrained_rows=[candidate(K=4,L=2),candidate(q=30,E='unmanaged')]
        constrained(constrained_rows,10)
        result=constrained_rows[0]
        self.assertEqual((result['_product_limit']['room'],result['_product_limit']['legal'],sem.order_quantity(result)),(4,0,0))
        self.assertIn('product_limit_carton',limits.flags(result))
        d=candidate(K=5,L=2)
        constrained([d],24)
        self.assertEqual((d['_product_limit']['room'],sem.order_quantity(d)),(17,12))
        d=candidate(q=.9,K=.1,L=.1,BD=.3)
        constrained([d],1)
        self.assertEqual(sem.order_quantity(d),.6)

    def test_T16_existing_one_box_path_is_capped(self):
        import one_box_exception
        import test_rules
        import model
        raw=model.calculate(test_rules.row(L=22))
        raw.update(BI=1,AN=10,AM=1,AH=5,L=0,G='件',AU='河北仓',E=SKU,
                   _meta={'blocking':[]},_source='资料匹配')
        changed, audit=one_box_exception.apply_one_box_exception(raw,test_rules.META)
        self.assertTrue(audit['applied'])
        self.assertEqual(changed['AS'],24)
        changed.update(_candidate_qty=24,_candidate_amount=changed['V']*24)
        constrained([changed],10)
        self.assertEqual(sem.order_quantity(changed),0)
        self.assertEqual(changed['AS'],24)

    def test_T17_monthly_first_fill_manual_reselection_and_extreme_recovery(self):
        sample=fill_fixture.MonthlyFirstFill()
        sample.setUp()
        self.addCleanup(sample.doCleanups)
        loaded,catalogs=sample.load(fields=('新店新品首铺数量','商品单位'),values=(18,'件'))
        # The existing fixture writes numeric cells into all optional columns
        # of its secondary warehouse. Supply the same verified unit in both.
        catalogs['河北仓']['items'][SKU]['商品单位']='件'
        loaded['warehouse_rows']['河北仓'][0][1]['product_identity']['unit']='件'
        settings=new_products.calculation_settings({'warehouses':engine.DEFAULT_WAREHOUSES,'exception':False,'budget':None,
                    'supply_route':{'primary':'河北仓','secondary':None}},fill_fixture.monthly(),'2026-11-12')
        settings['product_holding']=scope({'id':'QA-M','revision':1,**request(10,store='S1')})
        baseline=batch_service.calculate_store(loaded,'S1',settings|{'product_holding':None},None)
        current=batch_service.calculate_store(loaded,'S1',settings,None)
        self.assertGreaterEqual(self.execution(baseline),18)
        self.assertEqual(self.execution(current),6)
        rebuilt=new_products.original(json.loads(json.dumps(current)))
        self.assertEqual(self.execution(rebuilt),0)
        self.assertEqual(self.execution(new_products.apply(rebuilt,{SKU:24})),6)
        self.saved(request(3))
        recovery=self.calc({'N':45,'O':6})
        self.assertEqual(recovery['rows'][0]['AS'],6)
        self.assertEqual(self.execution(recovery),0)

    def test_T18_budget_reallocates_freed_funds_and_counts_actual_separately(self):
        baseline=self.calc(SELLING,budget=24,second=True)
        self.saved(request(12))
        current=self.calc(SELLING,budget=24,second=True)
        self.assertEqual(self.execution(current),0)
        self.assertGreater(self.execution(current,'0002'),self.execution(baseline,'0002'))
        self.assertEqual(current['budget']['spent'],24)
        stats=product_holding.impact(current)
        self.assertGreater(stats['theoretical_cut_value'],0)
        self.assertEqual(stats['capped_automatic'],0)

    def test_T19_two_warehouse_rows_share_one_allowance_and_normal_route_is_retained(self):
        a,b=candidate(q=6),candidate(q=12,AU='山东仓',BD=3)
        result=constrained([b,a])
        self.assertEqual((sem.order_quantity(a),sem.order_quantity(b)),(6,6))
        limits.validate(result)
        b['_execution_qty']=9
        with self.assertRaisesRegex(ValueError,'合计 15'):
            limits.validate(result)
        self.saved(request(24))
        loaded=fixture.mock_input(SELLING)
        loaded.update(catalogs={'河北仓':{},'山东仓':{}},
                      warehouse_rows={w:copy.deepcopy(loaded['normalized']) for w in ('河北仓','山东仓')})
        for warehouse, pairs in loaded['warehouse_rows'].items():
            pairs[0][0]['AU']=warehouse
        loaded['warehouse_rows']['河北仓'][0][1]['warehouse_available']=0
        settings={**self.job(),'supply_route':{'primary':'河北仓','secondary':'山东仓'}}
        d,=batch_service.calculate_store(loaded,STORE,settings,None)['rows']
        self.assertEqual((d['AU'],sem.order_quantity(d)),('山东仓',12))

    def test_carton_and_upper_limit_before_real_stock_allocation(self):
        from jst_allocation import allocate

        self.saved(request(11, 10))
        for available in (None, 0, 2):
            with self.subTest(available=available):
                result = self.calc({'O':3, 'meta_warehouse_available':available})
                row = result['rows'][0]
                self.assertEqual((self.execution(result), row['_product_limit']['legal']), (9, 9))
                self.assertIn('箱规', row['_product_holding']['reason'])
        demand = [{'sku':SKU, 'base_quantity':self.execution(result)}]
        item = {'商品状态':'启用', '出库箱规':3, '基本售价':2, '可用数':0}
        empty, = allocate(demand, {SKU:item}, {})
        self.assertEqual((empty['quantity'], empty['missing'], empty['reason']), ('0', '9', '无可用库存'))
        item.update(可用数=2)
        partial, = allocate(demand, {SKU:item}, {})
        self.assertEqual((partial['quantity'], partial['missing']), ('2', '7'))

    def test_T20_explicit_manual_excess_and_server_side_confirmation(self):
        self.saved(request(24))
        result=self.calc(SELLING)
        edit={'quantity':18,'kind':'manual','reason':'活动现场应急增加一箱'}
        with self.assertRaisesRegex(ValueError,'单商品行'):
            preissue.preview(result,{SKU:edit},DAY)
        edit['stock_limit_override']=True
        with self.assertRaisesRegex(ValueError,'单商品行'):
            preissue.preview(result,{SKU:{**edit,'batch_adjustment':{'mode':'values'}}},DAY)
        preview=preissue.preview(result,{SKU:edit},DAY)
        risk,=[r for r in preview['risks'] if r['kind']=='product_upper']
        self.assertIn('预计补后库存 30',risk['text'])
        self.assertIn('超出 6',risk['text'])
        with self.assertRaises(ValueError):
            preissue.finalize(preview,[r['id'] for r in preview['risks'] if r!=risk])
        final=preissue.finalize(preview,[r['id'] for r in preview['risks']])
        self.assertEqual(preissue.original(final),result)
        self.assertEqual(product_holding.impact(final)['manual_delta'],6)
        preissue.validate_result(final,DAY)
        altered=copy.deepcopy(final)
        altered['rows'][0]['_execution_qty']=24
        with self.assertRaises(ValueError):
            preissue.validate_result(altered,DAY)

    def test_T21_overstock_with_zero_still_signs_other_sku(self):
        p,=self.saved(request(24))
        day=wr.today()
        self.saved({'id':p['id'],'expected':1,'start':day})
        result=self.calc({**SELLING,'K':30,'L':0},day=day,second=True)
        repo=normal_orders.Repository(self.work)
        repo.confirm(self.order_payload(result,day),[STORE],None,{STORE:None})
        self.assertEqual(self.execution(repo.get(day,STORE)['payload']['result']),0)

    def test_T22_batch_only_upper_keeps_lower_and_validity(self):
        p,=self.saved(request(48,12))
        from product_strategy_batch import Edit, make_requests
        draft = {(STORE,SKU):Edit({'maximum':'24'},((p['id'],p['revision']),),p['unit'],
                                  active=((p['id'],p['revision']),))}
        requests = make_requests(draft,{},'库存控制',False,lambda _:None,None)
        updated,=self.saved(*requests)
        self.assertEqual((updated['id'],updated['start'],updated['minimum'],updated['maximum']),(p['id'],p['start'],12,24))

    def test_T23_clear_only_maximum_in_excel_and_zero_round_trip(self):
        p,=self.saved(request(24,12))
        updated,=self.import_book('clear.xlsx',['门店编码','商品编码','最高持有量'],[STORE,SKU,'清除'])
        self.assertEqual((updated['id'],updated['minimum'],updated['maximum']),(p['id'],12,None))
        stopped,=self.import_book('stop.xlsx',['门店编码','商品编码','最低持有量','最高持有量'],[STORE,SKU,'清除',0])
        self.assertEqual((stopped['minimum'],stopped['maximum']),(None,0))
        path=self.root/'export.xlsx'
        excel.export(path,'all',self.repo.list(),DAY)
        book=load_workbook(path,read_only=True,data_only=True)
        try:
            headers, values=list(book[excel.SHEET].values)
            self.assertEqual(values[headers.index('最高持有量')],0)
        finally:
            book.close()

    def test_T24_legacy_excel_blank_preserves_upper(self):
        p,=self.saved(request(24,12))
        changed,=self.import_book('previous.xlsx',['门店编码','商品编码','最低持有量'],[STORE,SKU,18])
        self.assertEqual((changed['id'],changed['minimum'],changed['maximum']),(p['id'],18,24))

    def test_T25_catalog_reload_retains_existing_interval(self):
        sample=catalog_fixture.CatalogAcceptance()
        sample.setUp()
        self.addCleanup(sample.doCleanups)
        saved,=sample.save([sample.req(minimum=12)|{'maximum':24}])
        after=catalog_fixture.archive(catalog_fixture.HB,catalog_fixture.row(name='刷新后名称',price=3))
        sample.catalogs.save(after)
        sample.cache.load(catalog_fixture.DAY)
        self.assertEqual(sample.repo.list()[0],saved)

    def test_unnamed_inventory_unit_can_fill_floor_and_limit_cartons(self):
        products = {SKU: {'name':'验收饮品', 'unit':''}}
        proposal = self.repo.preview([request(22,14,unit='')], self.stores, products, DAY)
        self.assertFalse(proposal['notices'])
        entry, = self.repo.save(proposal, self.stores, products, '验收')
        self.assertEqual(entry['unit'], '')

        needs_floor = self.calc({'K':2,'L':1,'O':6,'G':None})
        ceiling = self.calc({**SELLING,'G':'—'})
        self.assertEqual((self.execution(needs_floor), self.execution(ceiling)), (12, 6))
        self.assertEqual(needs_floor['rows'][0]['_product_holding']['unit'], 'SKU单位')
        self.assertEqual(ceiling['rows'][0]['_product_limit']['room'], 10)
        self.assertEqual(ceiling['rows'][0]['_product_limit']['problem'], '')

        blocked = self.calc({'K':2,'L':1,'O':6,'G':None,'meta_export_status':'停采'})
        self.assertEqual(self.execution(blocked), 0)
        self.assertIn('停采', blocked['rows'][0]['_product_holding']['reason'])

        update = {'id':entry['id'], 'expected':1, 'minimum':None, 'maximum':0}
        proposal = self.repo.preview([update], self.stores, products, DAY)
        self.repo.save(proposal, self.stores, products, '验收')
        stopped = self.calc({**SELLING,'G':None})
        self.assertEqual(self.execution(stopped), 0)
        self.assertIn('最高持有量为0', stopped['rows'][0]['_product_limit']['reason'])

    def test_T26_changed_inventory_unit_blocks_quantity_without_applying_other_unsafe_rules(self):
        self.saved(request(24))
        result=self.calc({**SELLING,'G':'箱'})
        self.assertEqual(self.execution(result),0)
        self.assertIn('库存单位',result['rows'][0]['_product_limit']['problem'])

    def order_payload(self,result,day):
        from version_info import MODEL_VERSION
        return {'schema':1,'model_version':MODEL_VERSION,'day':day,'results':{STORE:result},
                'states':{STORE:{'state':'已完成','name':'验收店'}},'input_dirty':False,'profile':None}

    def test_T27_historical_signed_limit_and_exception_keep_the_old_revision(self):
        day=wr.today()
        p,=self.saved(request(24,12,start=day))
        result=self.calc(SELLING,day=day)
        prepared=preissue.preview(result,{SKU:{'quantity':18,'kind':'manual','reason':'验收人工例外','stock_limit_override':True}},day)
        final=preissue.finalize(prepared,[r['id'] for r in prepared['risks']])
        repo=normal_orders.Repository(self.work)
        repo.confirm(self.order_payload(final,day),[STORE],None,{STORE:None})
        self.saved({'id':p['id'],'expected':1,'maximum':48})
        signed=repo.get(day,STORE)
        row=signed['payload']['result']['rows'][0]
        self.assertEqual(row['_product_limit']['upper'],24)
        self.assertEqual(row['_product_limit']['policies'][0]['revision'],1)
        self.assertEqual(row['_preissue']['stock_limit_exception']['excess'],6)
        trace=business_presenter.historical(repo,signed,'决策总览',SKU)
        self.assertIn('验收人工例外',str(trace))
        scoped=warehouse_execution.project(signed['payload'],'河北仓')
        self.assertEqual(scoped['result']['effective_settings']['product_holding']['items'][SKU][0]['maximum'],24)

    def test_T28_snapshot_is_frozen_when_strategy_changes(self):
        p,=self.saved(request(24))
        frozen=self.job()
        self.saved({'id':p['id'],'expected':1,'maximum':30})
        self.assertEqual(self.execution(self.calc(SELLING,settings=frozen)),12)
        self.assertEqual(self.execution(self.calc(SELLING)),18)

    def test_T29_scheduler_uses_frozen_upper_and_business_date(self):
        work,schedule,_,catalogs,manifest=fixture.schedule_fixture(self.root)
        for catalog in catalogs.values():
            catalog['items'][SKU]['商品单位']='件'
            catalog['revision']=warehouse_catalog.revision(catalog['items'])
            warehouse_catalog.Repository(self.root).save(catalog)
        self.saved(request(0,store='A',start=DAY,end=DAY))
        clock=lambda:datetime(2026,12,9,6,30,tzinfo=scheduled_replenishment.TZ)
        repo=scheduled_replenishment.Repository(work.path,clock)
        run=repo.manual(schedule)
        scheduled_execution.Runner(repo,fixture.LocalBackend(catalogs,manifest),self.root).execute(run['id'])
        self.assertEqual(repo.get(run['id'])['state'],'COMPLETE')
        result=repo.value(run['id'],'result:A')
        self.assertEqual(self.execution(result),0)
        self.assertEqual(result['effective_settings']['product_holding']['day'],DAY)
        next_day=scheduled_execution.freeze(self.root,schedule,'2026-12-10')
        self.assertNotIn('product_holding',next_day['jobs']['A'])

    def test_T30_unmatched_skus_and_store_remain_identical(self):
        original=self.calc(SELLING,second=True)
        self.saved(request(0,store='A'))
        self.assertEqual(original['rows'],self.calc(SELLING,second=True)['rows'])
        self.saved(request(24))
        self.assertEqual(original['rows'][1],self.calc(SELLING,second=True)['rows'][1])

    def test_holiday_and_daily_linked_additions_are_capped_after_post_processing(self):
        self.saved(request(24))
        fields={'H':1,'I':7,'J':30,'K':4,'L':2,'O':6}
        settings=self.job()
        settings['holiday_scenes']={'day':DAY,'items':{SKU:[dict(id='event',title='活动验收',version=1,
                      start=DAY,end=DAY,basis='neutral',pct=0,minimum=80)]}}
        result=self.calc(fields,settings=settings)
        self.assertGreater(result['rows'][0]['_holiday_scene']['target'],18)
        self.assertEqual(self.execution(result),18)
        daily=daily_fixture.result(daily_fixture.target(24))
        row,=daily['rows']
        row['E']=SKU
        daily['effective_settings']['daily_policies'][0]['sku']=SKU
        constrained([row],24)
        before=dict(row['_product_limit'])
        daily_policy.apply(daily)
        self.assertEqual(sem.order_quantity(row),18)
        self.assertGreater(row['_product_limit']['later_cut'],0)
        daily_policy.restore(daily)
        self.assertEqual(row['_product_limit'],before)

    def test_final_batch_and_saved_lists_do_not_create_an_exception(self):
        import test_preissue
        from final_list_bulk_ui import plan
        from preissue_ui import FinalModel
        self.saved(request(24))
        result=self.calc(SELLING)
        model=FinalModel({STORE:result},{},lambda *_:None)
        outcome=plan(model,[0],'add_units',12,'拟增加两箱')
        self.assertFalse(outcome['keys'])
        self.assertEqual(outcome['rows'][0][5],12)
        source=test_preissue.listing([SKU])
        edits=preissue.list_edits(result,source,'target',target=36,scopes=('available',))['edits']
        self.assertEqual(edits[SKU]['quantity'],12)
        self.assertFalse(edits[SKU].get('stock_limit_override'))

    def test_must_sell_and_hard_exclusions_keep_original_precedence(self):
        self.saved(request(3))
        must=priority_list.make_profile([{'sku':SKU,'name':'验收饮品'}],'必卖')
        for budget in (None,40):
            with self.subTest(budget=budget):
                data=fixture.mock_input({'O':6})
                data['config']['parameters']['minimum_reference_units']=7
                r=batch_service.calculate_store(data,STORE,self.job(budget=budget),must)
                self.assertEqual(self.execution(r),0)
                self.assertGreater(r['rows'][0]['_mandatory_holding']['required_quantity'],3)
        frozen=self.job(budget=40)
        frozen['product_holding']['items'][SKU][0]['maximum']=6
        data=fixture.mock_input({'O':6})
        data['config']['parameters']['minimum_reference_units']=12
        partial=batch_service.calculate_store(data,STORE,frozen,must)
        self.assertEqual(self.execution(partial),6)
        self.assertTrue(partial['rows'][0]['_holding_gap'])
        for change in ({'S':'禁用'},{'meta_export_status':'停采'}):
            r=self.calc({**SELLING,**change})
            self.assertEqual(self.execution(r),0)
            self.assertTrue(sem.exclusion_reason(r['rows'][0]))
