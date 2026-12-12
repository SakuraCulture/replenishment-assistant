"""Audited layouts on synthetic frozen facts; no business files or platforms."""
import copy
from decimal import Decimal
from pathlib import Path
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import openpyxl
import analytics_template_export as export
from analytics_formula_cache import FormulaCache
from runtime_support import Cancelled
from xlsx_exports import stream_book


def fact(order='BH-001', sku='0001', group='必采', scope='纳入', values=(24, 20, 10, 25, 22, 18), price='2.5'):
    return {'day': '2026-11-14', 'store': 'STORE-1', 'store_name': '测试门店', 'warehouse': '河北仓',
            'order': order, 'sku': sku, 'name': '测试商品', 'unit': '瓶', 'group': group, 'scope': scope,
            'reasons': ['冻结准入缺失'] if scope == '待核' else ['对应仓禁用'] if scope == '排除' else [],
            'price': Decimal(price) if price is not None else None,
            'quantities': dict(zip(export.STAGES, [Decimal(str(v)) if v is not None else None for v in values])),
            'valid': dict.fromkeys(export.STAGES, True), 'states': dict.fromkeys(export.STAGES, '已确认'),
            'payment_amount': Decimal('999'), 'product_category': '测试三级类目', 'upstream_supplier': '冻结供应商',
            'references': {'signed_number': order, 'jst_numbers': ['00001234567890123456'], 'purchases': [{'number': 'AX-001'}]},
            'template_attributes': {'barcode': '0000000123', 'supply_state': '禁用', 'stock': Decimal(0),
                'monthly_sales': Decimal(30), 'in_transit': Decimal(0), 'target_holding': Decimal(50),
                'pack_size': Decimal(12), 'minimum_holding': Decimal(12), 'stock_snapshot_at': '2026-11-14 08:00',
                'warehouse_stock': Decimal(0)}}


class TemplateExportTests(unittest.TestCase):
    def write(self, rows, detail=False):
        root = tempfile.TemporaryDirectory(); self.addCleanup(root.cleanup)
        path = Path(root.name) / 'test.xlsx'
        with FormulaCache(root.name) as cache, stream_book() as book:
            book._analytics_formula_cache = cache.add
            names = (export.append_detail if detail else export.append_summary)(book, {}, rows)
            cache.save(book,path)
        formula = openpyxl.load_workbook(path, data_only=False)
        values = openpyxl.load_workbook(path, data_only=True)
        self.addCleanup(formula.close); self.addCleanup(values.close)
        return names, formula, values

    def test_detail_exact_columns_order_and_frozen_price(self):
        names, f, v = self.write([fact()], detail=True); s = v[names[0]]
        self.assertEqual(names, ['SKU完整明细'])
        self.assertEqual(s.max_column, 48)
        self.assertEqual([c.value for c in s[7]], export.DETAIL_HEADERS)
        self.assertEqual([s.cell(8, c).value for c in (6, 7, 8, 9, 14, 15)], [24, 20, 10, 25, 22, 18])
        self.assertEqual(s['R8'].value, 2.5)  # operations/return, no 100% cap.
        self.assertEqual(s['AC8'].value, 55)  # 22 * frozen V; never actual payment 999.
        self.assertEqual(s['C8'].value, '0001'); self.assertEqual(s['AH8'].value, '0000000123')
        self.assertEqual(s['AJ8'].value, '禁用'); self.assertEqual(s['AR8'].value, 0)
        self.assertEqual(s['AU8'].value, '00001234567890123456'); self.assertEqual(s['AV8'].value, 'AX-001')
        self.assertIn('范围：纳入', s['E8'].value)
        self.assertEqual(f[names[0]]['Y8'].value,
                         '=IF(COUNT(F8,X8)=2,F8*X8,IF(ISNUMBER(F8),IF(F8=0,0,"未留存"),IF(F8="","待核",F8)))')
        self.assertIn('目标持有量为趋势后需求加安全库存', s['A4'].value)
        self.assertIn('旧签发按当时口径展示', s['A4'].value)

    def test_detail_renders_saved_allocation_independently_of_downstream_quantities(self):
        row = fact()
        row['allocation_detail'] = {'stock': '0', 'before': 0, 'quantity': '0', 'reason': '无可用库存'}
        old = fact(sku='0002')
        old['allocation_detail'] = {'stock': '100', 'before': '40.5'}
        _, formulas, values = self.write([row, old, fact(sku='0003')], detail=True)
        sheet = values['SKU完整明细']
        self.assertEqual(sheet['J6'].value, '库存分配')
        self.assertEqual([cell.value for cell in sheet[7][8:14]], [
            '运营回传量', '分配时采用的仓可用库存', '本单分配前余额', '实际分配量', '缺口原因', '实际下单量'])
        self.assertEqual([cell.value for cell in sheet[8][9:14]], [0, 0, 0, '无可用库存', 22])
        self.assertEqual([cell.data_type for cell in sheet[8][9:13]], ['n', 'n', 'n', 's'])
        self.assertEqual([cell.value for cell in sheet[9][9:13]], [100, 40.5, '未留存', '未留存'])
        self.assertEqual([cell.value for cell in sheet[10][9:13]], ['未留存']*4)
        self.assertEqual(sheet['AQ7'].value, '门店补货建议更新时间')
        self.assertEqual(sheet['AR7'].value, '签发参考仓库存')
        self.assertEqual(sheet['AQ8'].value, '2026-11-14 08:00')
        self.assertEqual(sheet['AR8'].value, 0)
        self.assertEqual(sheet['T7'].value, '仓库分配数量比率')
        self.assertEqual(sheet['T8'].value, 0)
        self.assertEqual(sheet['T9'].value, '待核')
        self.assertEqual(formulas['SKU完整明细']['T8'].value,
                         '=IF(AND(ISNUMBER(I8),I8=0),"基数为0",IF(OR(L8="不适用",I8="不适用"),"不适用",'
                         'IF(COUNT(L8,I8)<2,"待核",L8/I8)))')

    def test_summary_three_layouts_all_and_empty_subclass(self):
        names, f, v = self.write([fact()])
        self.assertEqual(names, ['SKU种类', '商品货值', '商品数量'])
        s = v['商品数量']
        self.assertEqual([c.value for c in s[16]], export.SUMMARY_HEADERS)
        self.assertEqual(s.max_column, 30)
        self.assertEqual([s.cell(r, 5).value for r in range(17, 20)], ['ALL', '必采', '非必采'])
        self.assertEqual([s.cell(19, c).value for c in range(7, 19)], ['不适用', 0] * 6)
        self.assertEqual(s['G17'].value, 24); self.assertEqual(s['U17'].value, 2.5)
        self.assertEqual(s['A12'].value, 24)  # ALL once, not ALL + child rows.
        self.assertEqual(v['商品货值']['G17'].value, 60)
        self.assertEqual(s['AC17'].value, '00001234567890123456')
        self.assertIn('SUMIFS', f['商品数量']['A12'].value)
        self.assertNotIn('SUBTOTAL', f['商品数量']['A12'].value)

    def test_allocation_summary_compares_the_same_rows_and_keeps_confirmed_zero(self):
        comparable = fact(values=(24, 20, 40, 25, 22, 18))
        comparable['matched_allocation_quantity'] = Decimal(10)
        missing = fact(sku='0002', values=(24, 20, 120, 100, 2, 1))
        zero = fact(order='BH-002', values=(24, 20, 60, 50, 1, 1))
        zero['matched_allocation_quantity'] = Decimal(0)
        legacy = fact(order='BH-003')
        _, formulas, cached = self.write([comparable, missing, zero, legacy])
        sheet = cached['商品数量']
        self.assertEqual(sheet['W16'].value, '仓库分配数量比率')
        self.assertEqual((sheet['AA17'].value, sheet['AB17'].value, sheet['W17'].value), (25, 10, .4))
        self.assertEqual(sheet['M17'].value, 125)
        self.assertEqual((sheet['AA20'].value, sheet['AB20'].value, sheet['W20'].value), (50, 0, 0))
        self.assertEqual((sheet['AA23'].value, sheet['AB23'].value, sheet['W23'].value), ('待核',)*3)
        self.assertEqual((sheet['U12'].value, sheet['V12'].value), (75, 10))
        self.assertAlmostEqual(sheet['G6'].value, 10/75)
        self.assertTrue(formulas['商品数量']['W17'].value.endswith('AB17/AA17)))'))
        self.assertEqual(cached['SKU种类']['G6'].value, .5)
        self.assertAlmostEqual(cached['商品货值']['G6'].value, 10/75)

    def test_allocation_issue_is_pending_even_with_a_zero_placeholder(self):
        row = fact()
        row['allocation_detail'] = {'quantity': '0', 'reason': '库存待核', 'issue': True}
        _, _, cached = self.write([row], detail=True)
        sheet = cached['SKU完整明细']
        self.assertEqual((sheet['L8'].value, sheet['T8'].value), ('待核', '待核'))

    def test_missing_and_invalid_stage_unknown_not_zero(self):
        row = fact(price=None); row['valid']['operations'] = False
        row['quantities']['receipt'] = Decimal(-1)
        row['template_attributes']['target_holding'] = None
        _, _, v = self.write([row], detail=True); s = v['SKU完整明细']
        self.assertEqual(s['I8'].value, '待核'); self.assertEqual(s['O8'].value, '待核')
        self.assertEqual(s['X8'].value, '未留存'); self.assertEqual(s['Y8'].value, '未留存')
        self.assertEqual(s['R8'].value, '待核'); self.assertEqual(s['AN8'].value, '未留存')
        self.assertEqual(s['AK8'].value, 0)

    def test_detail_distinguishes_missing_fields_and_unneeded_stages(self):
        row = fact(values=(24, 20, 0, None, None, None))
        row['states'].update(operations='未启用／未留存', payment='无需此环节', receipt='无需此环节')
        row['valid'].update(operations=False, payment=False, receipt=False)
        _, _, values = self.write([row], detail=True)
        sheet = values['SKU完整明细']
        self.assertEqual([sheet[c].value for c in ('H8','I8','N8','O8')], [0,'未留存','不适用','不适用'])
        self.assertEqual([sheet[c].value for c in ('AA8','AB8','AC8','AD8')], [0,'未留存','不适用','不适用'])
        self.assertEqual([sheet[c].value for c in ('Q8','R8','U8')], [0,'基数为0','不适用'])
        self.assertEqual(sheet['Q8'].data_type, 'n')
        self.assertIn('未留存表示缺少原字段', sheet['A5'].value)

    def test_detail_rates_distinguish_zero_base_zero_execution_and_unconfirmed(self):
        rows = [fact(values=(24, 0, 0, 5, 0, None)),
                fact(sku='0002', values=(6, 1, 0, 0, 0, 0))]
        _, _, values = self.write(rows, detail=True)
        sheet = values['SKU完整明细']
        self.assertEqual([sheet.cell(8, c).value for c in range(16, 24)],
                         [0, '基数为0', '基数为0', '基数为0', '待核', '基数为0', '待核', '基数为0'])
        self.assertEqual(sheet['I8'].value, 5)  # Later addition stands even though its rate has no base.
        self.assertEqual(sheet['O8'].value, '未留存')
        self.assertEqual(sheet['V9'].value, 0)
        self.assertEqual(sheet['W9'].value, 0)
        self.assertEqual(sheet['V9'].data_type, 'n')

    def test_all_pending_and_all_excluded_orders_keep_identity(self):
        pending = fact('BH-PENDING', scope='待核')
        excluded = fact('BH-EXCLUDED', scope='排除')
        _, _, v = self.write([pending, excluded]); s = v['商品数量']
        self.assertEqual(s['B17'].value, 'BH-PENDING'); self.assertEqual(s['G17'].value, '待核')
        self.assertEqual(s['G18'].value, '待核'); self.assertEqual(s['G19'].value, '不适用')
        self.assertEqual(s['B20'].value, 'BH-EXCLUDED'); self.assertEqual(s['G20'].value, '不适用')
        self.assertEqual(s['A12'].value, '待核')
        self.assertEqual(s['S17'].value, '待核')
        self.assertEqual(s['S20'].value, '不适用')
        self.assertIn('基数为0时无法计算比率', s['A14'].value)
        _, _, d = self.write(export.select_detail_rows([pending, excluded]), detail=True)
        self.assertEqual(d['SKU完整明细'].max_row, 8)
        self.assertIn('范围：待核', d['SKU完整明细']['E8'].value)

    def test_detail_scope_keeps_zero_model_with_any_confirmed_positive_stage(self):
        positive = []
        for index, stage in enumerate(export.STAGES[1:], 1):
            row = fact(sku=stage, values=(0,) * len(export.STAGES))
            row['quantities'][stage] = Decimal(index)
            positive.append(row)
        all_zero = fact(sku='zero', values=(0, 0, 0, 0, 0, 0))
        unconfirmed = fact(sku='unconfirmed', values=(0, 0, 0, 0, 0, 3))
        unconfirmed['valid']['receipt'] = False
        excluded = fact(sku='excluded', scope='排除', values=(0, 2, 3, 4, 5, 6))
        pending = fact(sku='pending', scope='待核', values=(None, 0, 0, 0, 0, 0))
        selected = export.select_detail_rows([all_zero, *positive, unconfirmed, excluded, pending])
        self.assertEqual(selected, [*positive, pending])

    def test_pending_with_included_does_not_understate_group(self):
        rows = [fact(), fact(sku='0002', scope='待核'), fact(sku='0003', group='非必采', scope='排除')]
        _, _, v = self.write(rows)
        self.assertEqual(v['商品数量']['G17'].value, 24)
        self.assertEqual(v['商品数量']['H17'].value, 1)
        self.assertEqual(v['商品数量']['G19'].value, '不适用')

    def test_attribute_pending_group_and_cross_order_sku_count(self):
        rows = [fact(), fact(sku='0002', group='属性待核'), fact('BH-002')]
        _, _, v = self.write(rows); s = v['SKU种类']
        self.assertEqual(s['E20'].value, '属性待核'); self.assertEqual(s['G17'].value, 2)
        self.assertEqual(s['G21'].value, 1)
        self.assertEqual(s['A12'].value, 3)  # 0001 appears in two orders, counted twice.
        self.assertEqual(s['C12'].value, 3)

    def test_no_operations_backfill_and_invalid_stage_propagates(self):
        row = fact(); del row['valid']['operations']; del row['quantities']['operations']
        _, _, v = self.write([row]); s = v['商品数量']
        self.assertEqual(s['M17'].value, '待核'); self.assertEqual(s['G12'].value, '待核')
        self.assertEqual(s['U17'].value, '待核')
        self.assertEqual(s['K17'].value, 10)

    def test_mixed_missing_valid_zero_and_invalid_have_independent_counts(self):
        from analytics_stage_totals import display_index
        rows = [fact(values=(None, 0, 3, 3, 2, None)),
                fact(sku='b', values=(7, None, 0, 0, 0, None)),
                fact('other', group='非必采', values=(None, -1, 4, 4, 3, None), price=None)]
        rows[-1]['warehouse'] = '山东仓'
        rows[-1]['valid']['operations'] = False
        _, formulas, book = self.write(rows)
        sheet = book['商品数量']
        self.assertEqual([sheet.cell(17, c).value for c in range(7, 19)],
                         [7, 1, 0, 1, 3, 0, 3, 0, 2, 0, '待核', 2])
        self.assertEqual([sheet.cell(12, c).value for c in range(1, 13)],
                         [7, 2, 0, 2, 7, 0, 3, 1, 5, 0, '待核', 3])
        self.assertEqual(sheet['S17'].value, '待核')  # Never divide different partial cohorts.
        self.assertEqual(sheet['U17'].value, 1)
        self.assertEqual(sheet['G20'].value, '待核')  # Empty 必采 can't supply a zero.
        self.assertIn('COUNT(G18:G19)>0', formulas['商品数量']['G17'].value)
        self.assertIn('ISNUMBER(G17:G22)', formulas['商品数量']['A12'].value)
        self.assertEqual(book['商品货值']['F12'].value, 1)  # Missing price only affects value.
        self.assertEqual(book['SKU种类']['E12'].value, 2)  # Same SKU, separate orders.
        index = display_index(rows)
        for kind, name in [('quantity','商品数量'), ('value','商品货值'), ('skus','SKU种类')]:
            for key in ((), ('STORE-1',)):
                totals = index[key]['ALL']
                self.assertEqual(totals.get(kind), [book[name].cell(12,c).value for c in range(1,13,2)])
                self.assertEqual(totals.pending(kind), [book[name].cell(12,c).value for c in range(2,13,2)])

    def test_unneeded_stage_is_not_pending_and_fraction_is_visible(self):
        row = fact(values=(0.125, 0, 0, None, None, None))
        row['states'].update(payment='无需此环节', receipt='无需此环节')
        _, _, book = self.write([row])
        sheet = book['商品数量']
        self.assertEqual([sheet.cell(12,c).value for c in (7,8,9,10,11,12)],
                         ['待核',1,'不适用',0,'不适用',0])
        self.assertEqual(sheet['A12'].value, 0.125)
        self.assertNotEqual(sheet['A12'].number_format, export.INTEGER)

    def test_known_zero_needs_no_price_but_positive_quantity_does(self):
        row = fact(price=None, values=(0, None, 2, 3, 4, 0))
        _, _, book = self.write([row])
        self.assertEqual([book['商品货值'].cell(12,c).value for c in range(1,7)],
                         [0,0,'待核',1,'待核',1])
        self.assertEqual(book['商品数量']['E12'].value, 2)
        _, _, book = self.write([row], detail=True)
        self.assertEqual(book['SKU完整明细']['Y8'].value, 0)
        self.assertEqual(book['SKU完整明细']['AA8'].value, '未留存')

    def test_real_order_status_priority_and_empty_query(self):
        row = fact(); row['order_status'] = '已收齐'; row['states']['receipt'] = '无需此环节'
        _, _, v = self.write([row], detail=True)
        self.assertEqual(v['SKU完整明细']['E8'].value, '已收齐；范围：纳入')
        _, _, v = self.write([row]); self.assertEqual(v['商品数量']['F17'].value, '已收齐')
        names, _, v = self.write([])
        self.assertEqual(len(names), 3); self.assertEqual(v['商品数量']['A12'].value, '不适用')
        self.assertEqual(v['商品数量']['A6'].value, '不适用')

    def test_store_code_and_name_and_signed_source_attributes_survive(self):
        row = fact(); row['store'] = '0000123'
        row['template_attributes'].update(stock=Decimal('-2.5'), monthly_sales=Decimal('-3'),
                                          in_transit=Decimal('-4'), warehouse_stock=Decimal('-5'))
        _, _, v = self.write([row], detail=True); s = v['SKU完整明细']
        self.assertEqual(s['B8'].value, '测试门店（0000123）')
        self.assertEqual([s[c].value for c in ('AK8', 'AL8', 'AM8', 'AR8')], [-2.5, -3, -4, -5])
        _, _, v = self.write([row]); self.assertEqual(v['商品数量']['C17'].value, '测试门店（0000123）')

    def test_native_layout_filters_freeze_safe_text_and_formats(self):
        row = fact(); row['name'] = '=HYPERLINK("x")'
        _, f, _ = self.write([row], detail=True); s = f['SKU完整明细']
        self.assertEqual(s['D8'].data_type, 's'); self.assertEqual(s.freeze_panes, 'E8')
        self.assertEqual(s.auto_filter.ref, 'A7:AV8'); self.assertEqual(len(s.tables), 1)
        self.assertIn('AK6:AQ6', {str(m) for m in s.merged_cells.ranges})
        self.assertIn('J6:M6', {str(m) for m in s.merged_cells.ranges})
        self.assertTrue(s['M8'].alignment.wrap_text)
        self.assertEqual(s.column_dimensions['AS'].width, 27)
        self.assertEqual(s['P8'].number_format, '0.0%'); self.assertEqual(s['X8'].number_format, '#,##0.00')
        self.assertEqual(s['A7'].fill.fgColor.rgb, 'FF233B59')
        _, f, _ = self.write([row]); s = f['SKU种类']
        self.assertEqual(s.freeze_panes, 'E17'); self.assertEqual(s.auto_filter.ref, 'A16:AD19')
        self.assertTrue(s['A17'].font.bold); self.assertEqual(s['A17'].fill.fgColor.rgb, 'FFEAF1F8')

    def test_template_card_colors_centering_and_numeric_unavailable_spacing(self):
        row = fact(); row['quantities']['return'] = None; row['template_attributes']['minimum_holding'] = None
        _, f, _ = self.write([row]); s = f['商品数量']
        for coordinate in ('A6', 'D6', 'G6', 'J6', 'A9', 'D9', 'G9', 'J9', 'A12'):
            self.assertEqual(s[coordinate].alignment.horizontal, 'center', coordinate)
        for coordinate in ('A5', 'D5', 'Y15'):
            self.assertEqual(s[coordinate].fill.fgColor.rgb, 'FF207D77', coordinate)
        for coordinate in ('G5', 'J5', 'A8', 'D8', 'G8', 'J8'):
            self.assertEqual(s[coordinate].fill.fgColor.rgb, 'FF233B59', coordinate)
        for coordinate in ('I18', 'K18'):
            self.assertEqual(s[coordinate].alignment.horizontal, 'right', coordinate)
            self.assertEqual(s[coordinate].alignment.indent, 1, coordinate)
        self.assertIn('Y15:Z15', {str(m) for m in s.merged_cells.ranges})
        _, f, _ = self.write([row], detail=True); s = f['SKU完整明细']
        for coordinate in ('V6',):
            self.assertEqual(s[coordinate].fill.fgColor.rgb, 'FF207D77', coordinate)
        self.assertIn('V6:W6', {str(m) for m in s.merged_cells.ranges})
        for coordinate in ('G8', 'H8', 'AO8', 'AP8'):
            self.assertEqual(s[coordinate].alignment.horizontal, 'right', coordinate)
            self.assertEqual(s[coordinate].alignment.indent, 1, coordinate)
        self.assertEqual(s['AP8'].number_format, 'General')

    def test_cancel_before_sheet_writes(self):
        stop = threading.Event(); stop.set()
        with stream_book() as book:
            with self.assertRaises(Cancelled): export.append_summary(book, {}, [fact()], cancel=stop)
        with stream_book() as book:
            with self.assertRaises(Cancelled): export.append_detail(book, {}, [fact()], cancel=stop)


if __name__ == '__main__':
    unittest.main()
