"""Incremental update invariants. All files and journals belong to the test only."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from scheduled_snapshots import Rows
from store_inputs import check, merge
from store_recalc import compare, capture, delta_summary, change_summary
from store_update_log import Receipt
from store_update_session import scope_message


def batch(path, *stores, digest='sha'):
    names = {s: '店' + s for s in stores}
    report = dict(path=path, verified_stores={s: {'days': ['2026-12-16'], 'rows': 1} for s in names},
                  rows=len(names), stores=len(names), error='')
    source = dict(files=[report], stores=names, headers=['编码'], hashes={path: digest},
                  selected=[dict(path=path, values={'编码': s}) for s in names], conflicts=[],
                  products=None, duplicates=0)
    rows = [({'B': s, '_source': '资料匹配'}, {}) for s in names]
    return dict(stores=names, intake=source, hashes={path: digest}, sales=[path],
                config={'sales_fields': {'store_code': '编码'}, 'category_profiles': {}},
                normalized=rows, warehouse_rows={'河北仓': list(rows)}, catalogs={'河北仓': {'revision': 'A'}},
                blocked={})


class StoreSnapshots(unittest.TestCase):
    def test_combined_book_keeps_other_owners_and_unmodified_objects(self):
        old = batch('both', '甲', '乙')
        copy = deepcopy(old)
        new = batch('single', '乙', digest='new')
        out = merge(old, new)
        self.assertEqual(old, copy)
        self.assertIs(out['intake']['selected'][0], old['intake']['selected'][0])
        self.assertIs(out['normalized'][0], old['normalized'][0])
        self.assertIs(out['normalized'][1], new['normalized'][0])
        self.assertEqual(out['hashes'], {'both': 'sha', 'single': 'new'})
        self.assertEqual(out['intake']['files'][0]['rows'], 1)
        self.assertEqual(list(out['intake']['files'][0]['verified_stores']), ['甲'])
        self.assertEqual(len(out['warehouse_rows']['河北仓']), 2)
        self.assertTrue(out['intake']['frozen'])

    def test_same_path_cannot_replace_the_source_of_another_store(self):
        with self.assertRaisesRegex(ValueError, '其他门店'):
            merge(batch('both','甲','乙'), batch('both','乙', digest='different'))

    def test_failed_file_does_not_own_prior_rows(self):
        old = batch('one','甲')
        old['intake']['files'].append(dict(path='two', error='损坏'))
        out = merge(old, batch('two','乙'))
        self.assertEqual(out['sales'], ['one','two'])
        self.assertFalse(any(f.get('error') for f in out['intake']['files']))

    def test_replacing_single_owner_does_not_retain_old_hash(self):
        out = merge(batch('before','甲'), batch('after','甲', digest='updated'))
        self.assertEqual(out['hashes'], {'after':'updated'})
        self.assertEqual(out['sales'], ['after'])
        self.assertEqual(out['intake']['hashes'], out['hashes'])

    def test_plan_extension_does_not_invalidate_configuration_or_other_conflicts(self):
        old = batch('one','甲')
        old['blocked']['甲'] = 1
        old['config']['category_profiles']['水'] = {'threshold': 12}
        out = merge(old, batch('two','乙'))
        self.assertIs(out['config']['category_profiles']['水'], old['config']['category_profiles']['水'])
        self.assertEqual(out['blocked'], {'甲':1})
        self.assertEqual(list(out['stores']), ['甲','乙'])

    def test_changed_shared_warehouse_or_category_requires_review(self):
        old, new = batch('one','甲'), batch('two','乙')
        new['catalogs']['河北仓']['revision']='new'
        with self.assertRaisesRegex(ValueError,'仓资料'):
            merge(old,new)
        new = batch('two','乙')
        old['config']['category_profiles']['酒']=1
        new['config']['category_profiles']['酒']=2
        with self.assertRaisesRegex(ValueError, '分类参数'):
            merge(old,new)

    def test_scheduled_keeps_other_store_lazy_even_with_missing_source(self):
        old, new = batch('one','甲','乙'), batch('two','乙')
        ref = Mock()
        ref.read.side_effect=AssertionError('untouched store should not be materialized')
        for row_group, key in ((old,'normalized'),(old['intake'],'selected'),(old['warehouse_rows'],'河北仓')):
            row_group[key] = Rows((), {'甲':(ref,1),'乙':(ref,1)})
        out = merge(old,new)
        self.assertIs(out['normalized'].parts['甲'][0], ref)
        self.assertEqual(list(out['normalized'].for_stores(['乙'])), new['normalized'])
        self.assertEqual(len(out['intake']['selected']), 2)
        ref.read.assert_not_called()

    def test_do_not_guess_owner_by_name_or_expand_plan(self):
        p = str(Path('甲.xlsx').resolve())
        item = dict(report=batch(p,'乙')['intake']['files'][0], names={'乙':'乙'}, hash='hash')
        with patch('store_inputs.checked_files', return_value=[item]), patch('source_archive.capture') as ingest:
            result = check([p], batch('one','甲'), dict(codes=['甲'], plan=['甲','乙'], replace=True))
            self.assertIn('编码不一致', result['errors'][p])
            self.assertIsNone(result['loaded'])
            result = check([p], batch('one','甲'), dict(codes=[], plan=['甲'], replace=True))
            self.assertIn('计划外', result['errors'][p])
            ingest.assert_not_called()

    def test_filter_duplicates_before_adoption(self):
        paths = [str(Path(p+'.xlsx').resolve()) for p in ('x','y')]
        items = [dict(report=batch(p,'甲')['intake']['files'][0], names={'甲':'甲'}, hash='sha') for p in paths]
        with patch('store_inputs.checked_files', return_value=items):
            result = check(paths, batch('original','乙'), dict(codes=['甲'], plan=['甲','乙'], replace=True))
            self.assertEqual(result['choices'], {p:['甲'] for p in paths})
            self.assertEqual(result['codes'], [])
            self.assertIsNone(result['loaded'])

    def test_receipt_isolation_cancel_and_late_callback(self):
        with TemporaryDirectory() as tmp:
            host = SimpleNamespace(loaded=batch('both','甲','乙'), job_day='2026-12-17', active_plan=None,
                                   profile={}, repository=SimpleNamespace(folder=tmp))
            request = dict(codes=['乙'], replace=True, proof={}, command_id='old-task', pinned={})
            first = Receipt(host)
            first.start(['new'], request)
            second = Receipt(host)
            record = second.read()
            self.assertEqual(record['command_id'], 'old-task')
            second.start(['new'], request, previous=record['id'])
            self.assertFalse(first.current(host))
            self.assertTrue(second.current(host))
            host.job_day = '2026-12-18'
            self.assertFalse(second.current(host))
            self.assertIsNone(Receipt(host).read())
            host.job_day = '2026-12-17'
            second.write('已取消')
            self.assertIsNone(Receipt(host).read())
            second.write('已核对，沿用原快照')
            self.assertIsNone(Receipt(host).read())

    def test_number_and_amount_compare_by_warehouse_and_sku(self):
        a = {'lines':[['甲','001','水',3,6],['乙','001','水',None,None],['乙','002','茶',3,10]]}
        b = {'lines':[['乙','001','水',3,6],['乙','002','茶',3,11],['乙','003','酒',3,9]]}
        diff = compare(a,b)
        self.assertEqual(diff['counts'], {'取消':1,'待核':1,'金额变化':1,'新增':1})
        self.assertEqual(len(a['lines']), 3)

    def test_capture_keeps_manual_separate_and_does_not_price_unknown_at_zero(self):
        rows=[{'AU':'河北仓','E':'001','D':'水','_source':'资料匹配','_execution_qty':10,'_execution_amount':30,
               '_preissue':{'automatic_quantity':8,'automatic_amount':24}},
              {'AU':'山东仓','E':'002','D':'茶','_source':'资料匹配','_execution_qty':2,'_execution_amount':None}]
        host=SimpleNamespace(results={'甲':{'rows':rows}}, states={'甲':{}}, loaded=batch('a','甲'),
                             preissue_drafts={'甲':{'edits':{'001':{'quantity':10, 'reason':'陈列'}}}})
        data=capture(host,'甲')
        self.assertEqual((data['quantity'],data['amount'],data['unknown_amount']), (10,24,1))
        self.assertEqual(data['manual'][0][2:4], [10,'陈列'])
        self.assertIsNone(data['lines'][1][4])

    def test_net_change_separates_units_from_sku_count(self):
        original = dict(quantity=192, amount=595.75, unknown_qty=0, unknown_amount=0)
        current = dict(original, quantity=205, amount=632.75)
        item = dict(before=original, after=current, counts={'增加': 1})
        self.assertEqual(delta_summary(item), '自动建议净变化  +13 件 · +37.00 元')
        self.assertIn('仅金额变化 0 款', change_summary(item))
        self.assertIn('增加 1 款', change_summary(item))
        self.assertIn('-13 件 · -37.00 元', delta_summary(dict(item, before=current, after=original)))
        self.assertIn('0 件 · 0.00 元', delta_summary(dict(item, after=original)))

    def test_net_difference_does_not_price_unknown_at_zero(self):
        a = dict(quantity=5, amount=27, unknown_qty=0, unknown_amount=0, lines=[['鲁','水','饮料',5,27]])
        b = dict(a, amount=0, unknown_amount=1, lines=[['鲁','水','饮料',5,None]])
        diff = compare(a,b)
        self.assertEqual(diff['counts'], {'待核':1})
        self.assertIn('0 件 · 金额待核', delta_summary(diff))
        self.assertIn('数量待核 · 金额待核', delta_summary(compare(b,dict(a,unknown_qty=1))))
        self.assertIn('0 件 · -27.00 元', delta_summary(compare(a,dict(a,amount=0))))
        self.assertEqual(compare(b,b)['counts'], {'待核':1})

    def test_explicit_scope_deduplicates_only_identical_store_codes(self):
        message = scope_message(['甲','乙'], ['乙','乙','丙'])
        self.assertEqual(message,'本批 3 家 · 本次更新 2 家、重算 2 家 · 其余 1 家保留原结果')
