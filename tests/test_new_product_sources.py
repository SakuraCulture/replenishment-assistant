import copy
import tempfile
import unittest

import new_product_sources as sources
import new_products
import preissue
import result_semantics as sem
from test_warehouse_recent import DAY, monthly
import warehouse_newness as wn


SD, HB = '山东仓', '河北仓'


def catalog(warehouse):
    dates = {'old': '2026-10-07', 'edge': '2026-10-08', 'today': DAY,
             'blank': None, 'bad': '2026-02-30', 'future': '2026-11-23',
             'retired': DAY, 'disabled': DAY, 'supply': DAY}
    items = {sku: {wn.FIRST_INBOUND: day, wn.VIRTUAL_CATEGORY: '', '商品状态': '启用'} for sku, day in dates.items()}
    items['retired'][wn.VIRTUAL_CATEGORY]='淘汰品'
    items['disabled']['商品状态']='禁用'
    items['supply']['分类']='门店耗材'
    return {'warehouse':warehouse, 'kind':'jst_full_archive','first_inbound_column':True,
            'revision':warehouse+'-v1','items':items}


class NewProductSources(unittest.TestCase):
    def setUp(self):
        self.catalogs={w:catalog(w) for w in (SD,HB)}
        self.profile=monthly(['old','blank','retired'])
        self.context=sources.freeze(DAY,{SD:sources.STATIC,HB:sources.DYNAMIC},self.profile,self.catalogs)

    def row(self,warehouse,sku,context=None):
        context=self.context if context is None else context
        cat=self.catalogs[warehouse]
        base=wn.decide(wn.source(cat,cat['items'][sku]),DAY)
        row={'E':sku,'AU':warehouse,'_source':'资料匹配', 'J':0,'K':0,'L':0,'N':0}
        meta={'product_revision':cat['revision'],'warehouse_newness':base}
        sources.classify(row,meta,context,sources.member_sets(context))
        return {**row,'_meta':meta}

    def test_static_only_selects_current_month_and_preserves_previous_candidates(self):
        self.assertEqual(sem.new_product_group(self.row(SD,'old')), '本月新品')
        self.assertTrue(new_products.is_new(self.row(SD,'blank')))
        for sku in ('edge','today'):
            row=self.row(SD,sku)
            self.assertEqual(row['_meta']['new_product_source']['state'],'未入选')
            self.assertTrue(new_products.is_new(row))
            self.assertFalse(preissue.current_month(row))
            self.assertEqual(sem.new_product_group({**row,'_preissue':{'current_month':True}},['today']),'往期新品')
            for field in ('J','K','L','N'):
                self.assertIsNone(sem.new_product_group({**row, field:1}))
        for sku in ('retired','disabled','supply'):
            self.assertFalse(new_products.is_new(self.row(SD,sku)))
        changed=self.row(SD,'today')
        changed['_meta']['product_revision']='另一个版本'
        sources.classify(changed,changed['_meta'],self.context,sources.member_sets(self.context))
        self.assertEqual(changed['_meta']['new_product_source']['state'],'待核')
        self.assertIsNone(sem.new_product_group(changed))

    def test_frozen_legacy_static_keeps_its_original_export_scope(self):
        old=sources.freeze(DAY,{SD:sources.STATIC,HB:sources.DYNAMIC},self.profile,self.catalogs,
                           rule=sources.LEGACY_RULE)
        self.assertEqual(sem.new_product_group(self.row(SD,'old',old)), '本月新品')
        self.assertIsNone(sem.new_product_group(self.row(SD,'edge',old)))
        self.assertEqual(sem.new_product_group(self.row(HB,'old',old)), '往期新品')
        self.assertEqual(sources.list_rows(old),sources.list_rows(self.context))

    def test_confirmed_empty_static_list_still_exports_eligible_store_rows(self):
        ctx=sources.freeze(DAY,{SD:sources.STATIC,HB:sources.STATIC},monthly([]),self.catalogs)
        for wh in (SD,HB):
            row=self.row(wh,'today',ctx)
            self.assertEqual(sem.new_product_group(row),'往期新品')
            self.assertFalse(preissue.current_month(row))

    def test_dynamic_boundaries_and_pending(self):
        self.assertEqual(self.context['warehouses'][HB]['members'],['edge','today'])
        self.assertEqual(set(self.context['warehouses'][HB]['pending']),{'blank','bad','future'})
        self.assertEqual(sem.new_product_group(self.row(HB,'old')), '往期新品')
        for sku in ('blank','bad','future'):
            self.assertIn('待核',new_products.blocked_reason(self.row(HB,sku)))
        for sku in ('disabled','retired','supply'):
            self.assertEqual(self.row(HB,sku)['_meta']['new_product_source']['state'],'排除')

    def test_static_confirmed_list_required_only_on_used_route(self):
        ctx=sources.freeze(DAY,{SD:sources.STATIC,HB:sources.DYNAMIC},None,self.catalogs)
        with self.assertRaisesRegex(ValueError,'确认'):sources.require_static(ctx,[SD])
        sources.require_static(ctx,[HB,None])

    def test_missing_archive_column_never_uses_focus(self):
        self.catalogs[HB]['first_inbound_column']=False
        ctx=sources.freeze(DAY,{HB:sources.DYNAMIC},self.profile,self.catalogs)
        self.assertEqual(ctx['warehouses'][HB]['members'],[])
        self.assertIn('首次入库',ctx['warehouses'][HB]['issue'])

    def test_old_settings_survive_archive_and_list_replacement(self):
        saved=copy.deepcopy(self.context)
        self.catalogs[HB]['items']['old'][wn.FIRST_INBOUND]=DAY
        updated=sources.freeze(DAY,{SD:sources.STATIC},monthly(['edge']),self.catalogs)
        self.assertNotEqual(saved['focus']['revision'],updated['focus']['revision'])
        self.assertNotIn('old',saved['warehouses'][HB]['members'])
        self.assertIn('old',updated['warehouses'][HB]['members'])
        self.assertEqual(self.context,saved)

    def test_manual_defaults_persist_each_warehouse_independently(self):
        with tempfile.TemporaryDirectory() as folder:
            self.assertEqual(sources.load_manual_defaults(folder), {})
            sources.save_manual_default(folder, SD, sources.STATIC)
            self.assertEqual(sources.load_manual_defaults(folder), {SD:sources.STATIC})
            sources.save_manual_default(folder, HB, sources.DYNAMIC)
            persisted = sources.load_manual_defaults(folder)
            self.assertEqual(persisted, {SD:sources.STATIC, HB:sources.DYNAMIC})
            sources.save_manual_default(folder, SD, sources.DYNAMIC)
            ctx = sources.freeze(DAY, persisted, self.profile, self.catalogs)
            self.assertEqual(ctx, self.context)
            self.assertEqual(sources.load_manual_defaults(folder), {SD:sources.DYNAMIC, HB:sources.DYNAMIC})
