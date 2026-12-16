"""Calculation and interaction regressions specific to the final decision workbench."""
import copy
from decimal import Decimal
import unittest

from final_list_bulk_ui import adjusted, plan
import final_list_insights as insights
from preissue_ui import FinalModel
from test_preissue import row, result
import test_preissue_ui as existing_ui


def no_sales_row(sku, quantity=0):
    return dict(row(sku, quantity, 1, 2), H=0, I=0, J=0, AN=0, AG=8, AH=4)


class AdjustmentTests(unittest.TestCase):
    def test_planned_counts_distinguish_stores_and_warehouses_after_edit(self):
        first = result([no_sales_row('a', 2), no_sales_row('b', 0)])
        second = result([dict(no_sales_row('a', 3), AU='山东仓')])
        first['rows'][0]['AU'] = '河北仓'
        model = FinalModel({'S1': first, 'S2': second}, {}, lambda *_: None)
        self.assertEqual(model.planned_counts(('S1', 'S2')), (1, 2))
        self.assertEqual(sum(t['items'] for t in model.rollups.values()), 2)
        self.assertEqual(sum(t['units'] for t in model.rollups.values()), 5)
        model.edits['S1']['a'] = {'kind': 'manual', 'quantity': 0}
        model.update_row(('S1', 'a'))
        self.assertEqual(model.planned_counts(('S1', 'S2')), (1, 1))
        self.assertEqual(model.planned_counts(('S1',)), (0, 0))

    def test_percent_operations_use_current_overlay_and_exact_pack_rounding(self):
        r = result([row('a', 24, 24, 2)])
        model = FinalModel({'S1': r}, {'S1': {'edits': {'a': {'quantity': 48, 'reason': '前次调整'}}}}, lambda *_: None)
        original = copy.deepcopy((model.edits, r))
        change = plan(model, [0], 'percent_up', 50, '本次调整')
        self.assertEqual(change['rows'][0][4:7], [48, 72, Decimal(24)])
        self.assertEqual(change['after_amount'] - change['before_amount'], Decimal(48))
        self.assertEqual(change['edits']['S1']['a']['reason'], '本次调整')
        self.assertEqual((model.edits, r), original)
        product = r['rows'][0]
        self.assertEqual(adjusted(product, Decimal(48), 'percent_of', Decimal(25), 'nearest')[1], 24)
        self.assertEqual(adjusted(product, Decimal(48), 'percent_of', Decimal(25), 'down')[1], 0)
        self.assertEqual(adjusted(product, Decimal(48), 'percent_down', Decimal(50), 'up')[1], 24)
        self.assertEqual(adjusted(product, Decimal(24), 'add_units', Decimal(13), 'nearest')[1], 48)
        self.assertEqual(adjusted(product, Decimal(24), 'subtract_units', Decimal(1), 'down')[1], 0)

    def test_depth_and_holding_include_every_inbound_unit_and_keep_bounds(self):
        product = dict(row('a', 24, 12, 2), K=1, L=7, AN=2, AM=1.5, J=900)
        self.assertEqual(insights.effective_daily(product), Decimal(3))
        self.assertEqual(adjusted(product, Decimal(24), 'days_up', Decimal(4), 'nearest')[1], 36)
        self.assertEqual(adjusted(product, Decimal(24), 'days_down', Decimal(4), 'nearest')[1], 12)
        self.assertEqual(adjusted(product, Decimal(0), 'depth_target', Decimal(10), 'nearest')[:2], (Decimal(22), 24))
        self.assertEqual(adjusted(product, Decimal(0), 'depth_min', Decimal(10), 'down')[1], 24)
        self.assertEqual(adjusted(product, Decimal(48), 'depth_min', Decimal(10), 'down')[1], 48)
        self.assertEqual(adjusted(product, Decimal(24), 'depth_max', Decimal(10), 'up')[1], 12)
        self.assertEqual(adjusted(product, Decimal(0), 'depth_max', Decimal(10), 'up')[1], 0)
        self.assertEqual(adjusted(product, Decimal(0), 'held_target', Decimal(30), 'nearest')[1], 24)
        self.assertEqual(adjusted(product, Decimal(0), 'held_min', Decimal(9), 'down')[1], 12)
        _, q, warning = adjusted(product, Decimal(24), 'held_max', Decimal(7), 'up')
        self.assertEqual(q, 0)
        self.assertIn('清零后仍超出', warning)
        fractional = dict(product, K=0, L=0, BD=.1)
        for mode, current, target in (
            ('held_min', Decimal('0.30000000000000004'), Decimal('.2')),
            ('held_max', Decimal('0.29999999999999993'), Decimal('.5')),
        ):
            self.assertEqual(adjusted(fractional, current, mode, target, 'nearest')[1], float(current))
        # Stock/holding adjustments do not require positive demand, while depth adjustments do.
        product['AN'] = 0
        self.assertEqual(adjusted(product, Decimal(0), 'held_min', Decimal(9), 'down')[1], 12)
        with self.assertRaisesRegex(ValueError, '有效日均'):
            adjusted(product, Decimal(0), 'depth_target', Decimal(10), 'nearest')

    def test_depth_edit_skips_missing_demand_and_zeroes_invalid_pack_for_signing(self):
        products = [dict(row('a', 24, 12, 2), AN=2, AM=1),
                    dict(row('b', 2, 1, 2), AN=0),
                    dict(row('c', 1, 1, 2), BD=0)]
        r = result(products)
        model = FinalModel({'S1':r}, {}, lambda *_: None)
        change = plan(model, [0, 1, 2], 'depth_target', 1, '保护期改量', allow_skips=True)
        self.assertEqual(change['keys'], [('S1', 'a')])
        self.assertEqual(change['skipped'], {1, 2})
        self.assertIn('有效日均需求', change['rows'][1][17])
        self.assertIn('箱规', change['rows'][2][17])
        self.assertEqual(set(change['edits']['S1']), {'a'})
        self.assertEqual([model.qty(i) for i in range(3)], [24, 2, 0])
        self.assertEqual(products[2]['AS'], 1)

    def test_depth_adjustment_skips_confirmed_no_sales(self):
        r = result([no_sales_row('idle', 3)])
        model = FinalModel({'S1': r}, {}, lambda *_: None)
        preview = plan(model, [0], 'depth_target', 10, '保护期改量', allow_skips=True)
        self.assertEqual(preview['skipped'], {0})
        self.assertEqual(preview['rows'][0][4:6], [3, 3])
        self.assertEqual(preview['rows'][0][15:17], ['无动销', '无动销'])
        self.assertIn('无动销，按天数调整不适用', preview['rows'][0][17])
        self.assertFalse(preview['changed'])

    def test_batch_edits_still_go_through_original_budget_gate(self):
        import preissue
        r = result([row('a', 24, 12, 2)], budget=48)
        m = FinalModel({'S1':r}, {}, lambda *_: None)
        batch = plan(m, [0], 'percent_up', '50', '增加库存', allow_skips=True)
        self.assertTrue(batch['changed'])
        preparation = preissue.preview(r, batch['edits']['S1'], '2026-12-08')
        self.assertTrue(preparation['errors'])
        self.assertFalse(preparation['can_apply'])


class WorkbenchUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        existing_ui.FinalUiTests.setUpClass.__func__(cls)

    setUp = existing_ui.FinalUiTests.setUp
    tearDown = existing_ui.FinalUiTests.tearDown
    create = existing_ui.FinalUiTests.create
    wait_task = existing_ui.FinalUiTests.wait_task

    def test_large_view_pages_keep_filter_and_bulk_scope_and_edit_identity(self):
        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import QStyleOptionViewItem

        self.host.results['S1'] = result([row(f'P{i:04}', 3, 3, 2) for i in range(6001)])
        dialog = self.create()
        self.assertEqual(dialog.proxy.rowCount(), 6001)
        self.assertEqual(dialog.display.rowCount(), dialog.display.size)
        dialog.check_visible(True)
        self.assertEqual(len(dialog.chosen()), 6001)
        dialog.change_page(1)
        index = dialog.display.index(0, 9)
        delegate = dialog.table.itemDelegateForColumn(9)
        editor = delegate.createEditor(dialog.table, QStyleOptionViewItem(), index)
        editor.lineEdit().setText('6')
        delegate.setModelData(editor, dialog.display, index)
        editor.deleteLater()
        self.assertEqual(set(dialog.model.edits['S1']), {'P0240'})
        self.assertEqual(dialog.model.edits['S1']['P0240']['quantity'], 6)
        dialog.search.setText('p0240')
        dialog.filter()
        self.assertEqual(dialog.proxy.rowCount(), 1)
        self.assertEqual(len(dialog.model.checked), 6001)
        self.assertEqual(dialog.display.rowCount(), 1)
        self.assertEqual(dialog.display.data(dialog.display.index(0, 9), Qt.ItemDataRole.EditRole), 6)

    def test_group_preferences_and_close_leave_the_active_filter_intact(self):
        dialog = self.create()
        groups = dialog.quick_list
        groups.select('business_review')
        groups.toggle_all(True)
        heading = groups.headings['business_review']
        heading.setChecked(False)
        self.assertEqual(dialog.proxy.quick, 'business_review')
        self.assertIn(heading.text(), groups.preferences['collapsed_groups'])
        groups.select('execution_blocked')
        self.assertTrue(heading.isChecked())
        self.assertEqual(dialog.proxy.quick, 'execution_blocked')
        dialog.reject()
        self.assertIsNone(dialog.table.model())
        self.assertIsNone(dialog.table.frozen.model())

    def test_view_switch_and_filters_do_not_change_store_money_or_selection(self):
        self.host.results['S1'] = result([
            dict(row('a', 24, 24, 2), D='饮料', F='0001', J=30, AG=7, AH=3, AN=2, AM=1.5),
            dict(row('b', 12, 12, 2), D='食品', F='0002', J=1, AG=7, AH=3, AN=1, AM=1),
        ])
        dialog = self.create()
        dialog.check_visible(True)
        before = dialog.overview.labels['total'].text()
        cover = dialog.overview.labels['coverage'].text()
        self.assertEqual(cover, '9.0天')
        dialog.column_view.setCurrentText('风险核对')
        self.assertFalse(dialog.table.isColumnHidden(14))
        dialog.column_view.setCurrentText('资金治理')
        self.assertFalse(dialog.table.isColumnHidden(26))
        self.assertTrue(dialog.table.isColumnHidden(14))
        dialog.search.setText('0002')
        dialog.filter()
        self.app.processEvents()
        self.assertEqual(dialog.proxy.rowCount(), 1)
        self.assertEqual(len(dialog.model.checked), 2)
        self.assertIn('筛选外 1 条', dialog.metrics.text())
        self.assertEqual(dialog.overview.labels['total'].text(), before)
        self.assertEqual(dialog.overview.labels['coverage'].text(), cover)
        dialog.table.setCurrentIndex(dialog.proxy.index(0, 4))
        self.assertIn('食品', dialog.detail_text.toPlainText())

    def test_quick_risk_counts_reacted_to_edit_in_place(self):
        self.host.results['S1'] = result([dict(row(), K=0, L=0, AN=1, AM=1, AG=6, AH=4, J=20)])
        d = self.create()
        self.app.processEvents()
        self.assertEqual(d.quick_counts['out_unplanned'], 0)
        d.model.reason = '暂不补货'
        resets = []
        d.model.modelReset.connect(lambda: resets.append(True))
        self.assertTrue(d.model.setData(d.model.index(0, 9), 0))
        self.app.processEvents()
        self.assertEqual(d.quick_counts['out_unplanned'], 1)
        d.model.replace_edits({'S1': {}}, cleared=[('S1', 'a')])
        self.app.processEvents()
        self.assertEqual(d.quick_counts['out_unplanned'], 0)
        self.assertEqual(resets, [])

    def test_no_sales_stays_out_of_review_and_missing_depth_filters(self):
        from PySide6.QtCore import Qt

        missing_sales = dict(no_sales_row('missing-sales'), H=None, AN=None,
                             _meta={'blocking': ['日销/14天日均缺失或格式无效'], 'notes': []})
        self.host.results['S1'] = result([
            no_sales_row('idle'),
            no_sales_row('planned', 2),
            dict(row('stockout', 0, 1, 2), AG=8, AH=4),
            missing_sales,
            dict(no_sales_row('missing-stock'), L=None),
            dict(no_sales_row('mandatory'), _must_sell=True),
        ])
        dialog = self.create()
        self.app.processEvents()
        model = dialog.model
        for column in (21, 15):
            self.assertEqual(model.index(0, column).data(), '无动销')
            self.assertIsNone(model.index(0, column).data(Qt.ItemDataRole.UserRole))
            self.assertEqual(model.index(2, column).data(), '0')
            self.assertEqual(model.index(3, column).data(), '待核')
            self.assertEqual(model.index(4, column).data(), '待核')
        self.assertEqual(model.qty(0), 0)
        self.assertEqual(model.qty(1), 2)
        self.assertEqual(model.risk_text(0), '')
        self.assertEqual(model.risk_text(1), '')
        self.assertIn('当前缺货，未安排补货', model.risk_text(2))
        self.assertIn('必采最低持有依据未留存', model.risk_text(5))
        self.assertEqual(dialog.quick_counts['business_review'], 2)
        self.assertEqual(dialog.quick_counts['execution_blocked'], 2)
        self.assertEqual(dialog.quick_counts['risk'], 4)
        self.assertEqual(dialog.quick_counts['planned_clear'], 1)
        dialog.table.setCurrentIndex(dialog.proxy.mapFromSource(model.index(0, 4)))
        self.assertEqual(dialog.detail_text.toPlainText().count('无动销'), 2)

        for key in ('before_depth', 'after_depth'):
            with self.subTest(key=key):
                dialog.set_business_filters({})
                dialog.table.setCurrentIndex(dialog.proxy.mapFromSource(model.index(0, 4)))
                dialog.set_business_filters({'numbers': {key: {'op': 'missing'}}})
                self.assertEqual({dialog.proxy.index(i, 3).data() for i in range(dialog.proxy.rowCount())},
                                 {'missing-sales', 'missing-stock'})
                self.assertEqual(dialog.detail_text.toPlainText(), '选择商品查看本次决策依据。')
                dialog.set_business_filters({'numbers': {key: {'op': 'eq', 'low': '0'}}})
                self.assertEqual(dialog.proxy.rowCount(), 1)
                self.assertEqual(dialog.proxy.index(0, 3).data(), 'stockout')

    def test_coverage_summary_for_confirmed_no_sales(self):
        self.host.results['S1'] = result([no_sales_row('idle'), dict(no_sales_row('on-hand'), K=12)])
        dialog = self.create()
        self.app.processEvents()
        self.assertEqual(dialog.overview.labels['coverage'].text(), '无动销')
        self.assertEqual(dialog.quick_counts['risk'], 0)
