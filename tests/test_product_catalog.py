"""Catalog releases, selection and version maintenance acceptance."""
from contextlib import closing
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from openpyxl import Workbook

from app_defaults import WAREHOUSES
import new_product_focus
from product_catalog import Cache, Catalog, Query, parse_codes
from product_strategy_impact import preview as impact
from product_strategy_ui import prepare_data, save_checked
import product_strategies as policies
import product_strategies_io as excel
from warehouse_catalog import Repository as WarehouseRepository, revision
from work_repository import Conflict, Repository, read_connection

HB, SD = WAREHOUSES
DAY = '2026-12-09'
STORES = {'S1':{'name':'甲店'}, 'S2':{'name':'乙店'}, 'S3':{'name':'丙店'}}


def row(code='0001', *, name='饮用水 1.5L', unit='瓶', tags='必卖清单,主推', status='启用',
        price=3, barcode='69880001', **fields):
    return {'商品编码':code,'商品名称':name,'商品单位':unit,'商品条码':barcode,
            '商品标签':tags,'商品状态':status,'分类':'饮品','采购单价':price,
            '基本售价':4.5,'标准装箱数量':12,'出库箱规':6,'可用数':300,
            '首次入库时间':'2026-12-06','虚拟分类':'',**fields}


def archive(warehouse, *rows, time='19:00'):
    contents = {r['商品编码']:r for r in rows}
    return {'schema':1,'items':contents,'kind':'jst_full_archive','warehouse':warehouse,
            'imported_at':DAY+'T'+time+':00','revision':revision(contents),
            'source_path':'test.xlsx','catalog_details':['采购单价'],
            'source_rows':len(rows),'quarantine_count':0,'quarantined':[],'first_inbound_column':True}


class CatalogAcceptance(TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        self.work = Repository(self.folder)
        self.path = self.work.path
        self.catalogs = WarehouseRepository(self.folder)
        self.repo = policies.Repository(self.path)
        missing = row('0004',name='待核用品',unit='',barcode='',price=None)
        missing.pop('商品标签')
        self.catalogs.save(archive(HB,row(),row('0002',name='纯净水',tags='',barcode='69880002'),missing))
        self.catalogs.save(archive(SD,row(tags='主推,常备',price=4,基本售价=5.5),row('0003',name='矿泉水',barcode='69880003',tags='非必卖',
                                                                  分类='学习/办公用品', 一级类目='食品',二级类目='茶水')))
        self.cache = Cache(self.catalogs,self.path)

    def save(self, requests, *, day=DAY):
        draft,products,signatures = prepare_data(self.repo,self.cache,day,requests,STORES,lambda _:None,None)
        self.assertFalse(draft['notices'])
        return save_checked(self.repo,self.cache,draft,STORES,products,signatures,'验收人员',None,lambda _:None,None)

    @staticmethod
    def req(store='S1',sku='0001',minimum=24):
        return {'store':store,'sku':sku,'minimum':minimum,'reason':'库存保障'}

    def test_T01_T02_T03_T04_both_axes_share_immediately_effective_store_sku_entries(self):
        saved = self.save([self.req(), self.req(sku='0002',minimum=12),self.req(store='S2',minimum=48)])
        by_store = self.repo.list(('S1',))
        by_product = self.repo.list(sku='0001')
        self.assertEqual({p['minimum'] for p in by_store},{12,24})
        self.assertEqual({p['minimum'] for p in by_product},{24,48})
        self.assertEqual(next(p for p in by_store if p['sku']=='0001'),by_product[0])
        self.assertTrue(all(p['start']==DAY and p['end'] is None and p['unit']=='瓶' for p in saved))

    def test_T05_T06_version_update_and_temporary_coverage_preserve_original_dates(self):
        first, = self.save([self.req()],day='2026-12-06')
        changed, = self.save([{'id':first['id'],'expected':1,'minimum':12}])
        self.assertEqual((changed['start'],changed['minimum'],changed['revision']),('2026-12-06',12,2))
        self.save([{**self.req(minimum=36),'start':DAY,'end':'2026-12-10'}])
        live = self.repo.list(sku='0001')
        self.assertEqual(policies.active_max(live,'2026-12-10'),36)
        self.assertEqual(policies.active_max(live,'2026-12-11'),12)
        self.assertEqual(self.repo.history(first['id'])[-1]['minimum'],24)

    def test_T08_T09_T10_reuse_head_and_keep_other_publication_on_read_error(self):
        first = self.cache.load(DAY)
        self.assertIs(self.cache.load(DAY),first)
        before = deepcopy(self.catalogs.catalogs()[SD])
        self.catalogs.save(archive(HB,row(name='目录新名称'),time='20:00'))
        second = self.cache.load(DAY)
        self.assertEqual(second.products['0001'].name,'目录新名称')
        self.assertEqual(second.meta[SD]['revision'],before['revision'])
        self.catalogs._file(SD).write_text('{损坏的测试缓存','utf-8')
        retained = self.cache.load(DAY)
        self.assertIn(SD,retained.errors)
        self.assertEqual(retained.meta[SD]['revision'],before['revision'])
        self.assertEqual(retained.products['0001'].sites[SD].price,4)
        self.assertEqual(retained.products['0001'].sites[SD].sale_price.amount,5.5)

    def test_T11_T12_T13_T14_search_uses_exact_identity_and_warehouse_tag_semantics(self):
        catalog = self.cache.load(DAY)
        for spec in (Query(search='饮用水 1.5L'),Query(search='0001',exact=True),Query(search='69880001',exact=True)):
            self.assertEqual(catalog.query(spec), ['0001'])
        self.assertEqual(catalog.query(Query(category=('食品','茶水'))),['0003'])
        self.assertEqual(catalog.query(Query(tags=frozenset(('主推','常备')),tag_mode='all',warehouse=SD)),['0001'])
        self.assertEqual(catalog.query(Query(tags=frozenset(('主推','常备')),tag_mode='all',warehouse=HB)),[])
        self.assertEqual(catalog.query(Query(tags=frozenset(('主推','常备')),tag_mode='any',warehouse='两仓均命中')),
                         ['0001'])
        self.assertEqual(catalog.query(Query(tags=frozenset(('必卖清单',)),warehouse='两仓均命中')),[])
        self.assertEqual(catalog.query(Query(tag_mode='none',warehouse=HB)),['0002'])
        self.assertEqual(catalog.query(Query(tags=frozenset(('主推',)),excluded=frozenset(('常备',)))),['0001'])
        hb, sd = (catalog.products['0001'].sites[wh] for wh in WAREHOUSES)
        self.assertTrue(hb.must_sell)
        self.assertFalse(sd.must_sell)
        self.assertEqual(catalog.query(Query(price=(5,None),warehouse=HB)),[])
        self.assertEqual(catalog.query(Query(price=(5,None),warehouse=SD)),['0001'])

    def test_T16_T19_T20_T21_catalog_change_does_not_edit_saved_records(self):
        saved, = self.save([self.req()])
        first = self.cache.load(DAY)
        selected = {'0001','0002'}
        self.catalogs.save(archive(HB,row(tags='新标签'),row('0004',unit='',barcode='')))
        later = self.cache.load(DAY)
        self.assertIsNot(first,later)
        self.assertEqual(selected - later.products.keys(),{'0002'})
        self.assertEqual(self.repo.list(),[saved])
        self.assertIn('新标签',later.choices['tags'])
        self.catalogs.save(archive(SD,row('0003',barcode='69880003')))
        self.catalogs.save(archive(HB,row('0004',unit='',barcode='')))
        final = self.cache.load(DAY)
        self.assertNotIn('0001',final.products)
        self.assertEqual(self.repo.list(),[saved])
        stopped, = self.save([{'id':saved['id'],'expected':1,'enabled':False}])
        self.assertFalse(stopped['enabled'])

    def test_T17_T18_missing_unit_allows_save_and_confirmed_change_still_requires_review(self):
        current, = self.save([self.req()])
        unnamed, = self.save([{**self.req(sku='0004'),'maximum':48}])
        self.assertEqual((unnamed['unit'], unnamed['minimum'], unnamed['maximum']), ('',24,48))
        self.assertFalse(self.cache.load(DAY).products['0004'].issue_for(''))

        self.catalogs.save(archive(HB,row(unit='—'),row('0004',unit='',barcode='')))
        self.catalogs.save(archive(SD,row(unit='')))
        confirmed, = self.save([{'id':current['id'],'expected':1,'minimum':18}])
        self.assertEqual(confirmed['unit'], '瓶')
        self.assertEqual(confirmed['unit_evidence'], current['unit_evidence'])

        self.catalogs.save(archive(HB,row(unit='箱'),row('0004',unit='',barcode='')))
        self.catalogs.save(archive(SD,row(unit='箱')))
        latest = self.cache.load(DAY)
        self.assertIn('从「瓶」变为「箱」',latest.products['0001'].issue_for('瓶'))
        invalid = self.repo.preview([{'id':current['id'],'expected':2,'minimum':12}],STORES,
                                    latest.validation(('0001',)),DAY)
        self.assertIn('库存单位已变化',invalid['notices'][0]['reason'])
        self.assertEqual(self.repo.list(sku='0001'), [confirmed])

    def test_T23_exact_code_and_distinct_barcodes_do_not_merge_other_skus(self):
        self.catalogs.save(archive(SD,row(barcode='6923299'),row('X',barcode='69880002')))
        catalog = self.cache.load(DAY)
        self.assertIn('各仓条码不同', ' '.join(catalog.products['0001'].issues))
        self.assertIn('多个商品编码', ' '.join(catalog.products['0002'].issues))
        self.assertIn('多个商品编码', ' '.join(catalog.products['X'].issues))
        self.assertFalse(any(v['issue'] for v in catalog.validation(('0001','0002','X')).values()))
        saved = self.save([self.req(sku='0002'), self.req(sku='X')])
        self.assertEqual({p['sku'] for p in saved}, {'0002','X'})
        self.assertEqual(set(catalog.query(Query(search='69880002',exact=True))),{'0002','X'})
        self.assertEqual(set(catalog.products['0001'].sites),set(WAREHOUSES))

    def test_T24_frozen_snapshot_and_preview_guard_keep_adopted_sources(self):
        first, = self.save([self.req()])
        jobs = {'S1':{}}
        with closing(read_connection(self.path)) as db:
            policies.attach(db,jobs,DAY)
        requests = [{'id':first['id'],'expected':1,'minimum':12}]
        draft,products,signatures = prepare_data(self.repo,self.cache,DAY,requests,STORES,lambda _:None,None)
        self.catalogs.save(archive(SD,row(name='新资料',price=5)))
        with self.assertRaisesRegex(Conflict,'仓商品资料'):
            save_checked(self.repo,self.cache,draft,STORES,products,signatures,'人员',None,lambda _:None,None)
        self.save(requests)
        self.assertEqual(jobs['S1']['product_holding']['items']['0001'][0]['minimum'],24)

    def test_T27_bulk_codes_are_matched_exactly_and_deduplicated(self):
        matched,missing,repeated,invalid = parse_codes(['0001','0001','0002','无记录',None],self.cache.load(DAY).products)
        self.assertEqual((matched,missing,repeated),(('0001','0002'),('无记录',),(('0001',2),)))
        self.assertTrue(invalid)

    def test_T28_config_preview_does_not_invent_inventory_impact(self):
        draft,_,_ = prepare_data(self.repo,self.cache,DAY,[self.req()],STORES,lambda _:None,None)
        self.assertEqual(draft['pairs'][0]['after'],24)
        self.assertIn('暂不可计算',impact(draft,DAY,{},lambda _:None,None)[0][-1])

    def test_T29_excel_can_create_modify_and_reject_ambiguous_matches(self):
        old, = self.save([self.req()])
        path = self.folder/'策略.xlsx'
        with closing(Workbook()) as book:
            sheet = book.active
            sheet.title = excel.SHEET
            sheet.append(('门店编码','商品编码','最低持有量','经营原因'))
            sheet.append(('S1','0001',12,None))
            sheet.append(('S2','0002',10,'补货保障'))
            book.save(path)
        requests,notices,source = excel.scan(path)
        self.assertFalse(notices)
        draft,products,signatures = prepare_data(self.repo,self.cache,DAY,requests,STORES,lambda _:None,None)
        self.assertEqual([r['before']['id'] if r['before'] else None for r in draft['changes']],[old['id'],None])
        save_checked(self.repo,self.cache,draft,STORES,products,signatures,'维护人',source,lambda _:None,None)
        self.save([{**self.req(minimum=21),'name':'另一个长期策略'}])
        invalid = self.repo.preview(requests,STORES,products,DAY)
        self.assertTrue(any('多条' in n['reason'] for n in invalid['notices']))

    def test_static_list_and_product_status_have_separate_evidence(self):
        profile = new_product_focus.empty('2026-12')
        profile['items'] = [{'sku':'0001','focused':True}]
        profile['revision'] = new_product_focus.revision(profile)
        disabled = archive(HB,row(status='禁用'))
        catalog = Catalog({HB:disabled,SD:self.catalogs.catalogs()[SD]}, {}, DAY, {'饮品':'快销'}, profile)
        self.assertEqual(catalog.query(Query(attribute='静态新品',warehouse=HB)),[])
        self.assertEqual(catalog.query(Query(attribute='静态新品',warehouse=SD)),['0001'])
        self.assertEqual(catalog.query(Query(attribute='动态新品',warehouse=HB)),[])
        self.assertEqual(catalog.products['0001'].sites[SD].model,'快销')
