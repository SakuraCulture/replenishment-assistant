"""Risk labels follow the actual review quantity. No stock or signing rule is changed."""
import copy
import importlib.util
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from test_preissue import row, result, edit
import test_preissue_ui as existing_ui
import final_list_filters as filters
import final_list_preparation as prep
import model
import preissue
import result_semantics as sem
import supply_review as supply


def sample(sku='a', available=0, inbound=5, target=2, qty=0, **overrides):
    data = dict(row(sku, qty, 1, 2), K=available, L=inbound, AP=target, AL=0,
                AW='可计算', _floor_rule=model.FLOOR_RULE, AQ=1, BJ=1, BK=0, BI=1)
    data['_meta'].update(export_row=3, product_row=4)
    data.update(overrides)
    return data


def prepared(*items, edits=None):
    return prep.prepare_rows({'S1': result(list(items))}, {'S1': {'edits': edits or {}}})


class SupplyReviewTests(unittest.TestCase):
    def test_neutral_coverage_preserves_original_review_and_outage(self):
        rec = sample(AQ=0)
        before = copy.deepcopy(rec)
        work = prepared(rec)
        self.assertTrue({'out', 'inbound_covered', 'review_scope'} <= work.groups[0])
        self.assertFalse({'risk', 'business_review', 'out_unplanned', 'stock_shortage'} & work.groups[0])
        self.assertEqual(sem.order_status(rec), supply.COVERED)
        self.assertEqual(supply.assess(rec, 0), work.decisions[0].supply)
        self.assertEqual((work.decisions[0].quantity, work.decisions[0].amount), (0, 0))
        self.assertEqual(work.results['S1']['rows'][0], before)

    def test_negative_stock_and_live_quantity_only_change_coverage_diagnostic(self):
        # Frozen Yixian cases, plus the exact boundary and a negative net position.
        for av, inbound, target, qty, gap in [(-3,10,10,0,3), (-1,3,4,0,2), (-3,10,10,3,0),
                                              (-3,10,7,0,0), (-5,1,1,0,5), (0,1,1.001,0,.001)]:
            with self.subTest(av=av, inbound=inbound, target=target, qty=qty):
                rec = sample('a', av, inbound, target, qty)
                work = prepared(rec)
                view = work.decisions[0]
                self.assertEqual(view.supply.position, av + inbound + qty)
                self.assertEqual(view.stock_shortage, Decimal(str(gap)))
                self.assertEqual(bool(gap), 'stock_shortage' in work.groups[0])
                self.assertEqual(filters.value(rec, 'stock_shortage', qty), view.stock_shortage)
                self.assertEqual(filters.value(rec, 'stock_shortage', qty, view, work.basis[0]), view.stock_shortage)
                self.assertEqual(view.held, preissue.holding(rec) + qty)
                self.assertEqual((view.quantity, view.amount), (qty, qty*2))
                self.assertEqual('out_unplanned' in work.groups[0], bool(gap and not qty))
                self.assertEqual('inbound_covered' in work.groups[0], not gap and not qty)

    def test_cause_comes_from_frozen_constraints(self):
        for fields, why in (({}, '库存额度限制'), ({'BI':0}, '普通补货资格未通过'),
                            ({'BK':1,'BR':4,'BU':0}, '单品资金限制'),
                            ({'_budget_gap':1}, '门店预算未满足')):
            rec = sample(target=7, **fields)
            note = supply.assess(rec, 0)
            self.assertEqual(note.text, '在途不足，本轮未补 · '+why)
            self.assertTrue(note.unplanned)
            self.assertEqual(note.gap, 2)
        self.assertIn('人工不补', supply.assess(rec, 0, edit(0)).text)

    def test_unknown_or_corrupt_values_never_become_covered(self):
        for change in ({'L':None}, {'L':-1}, {'L':'0'}, {'L':True}, {'L':float('nan')}, {'AP':None},
                       {'_product_limit':{'problem':'库存上下限冲突', 'position':None, 'upper':3}}):
            rec = sample()
            rec.update(change)
            note = supply.assess(rec, 0)
            self.assertIsNone(note.gap)
            self.assertEqual(note.group, 'out_pending')
            self.assertNotIn('out_unplanned', prepared(rec).groups[0])
        self.assertEqual(supply.assess(sample(inbound=0), 0).group, 'out_no_inbound')
        self.assertFalse(supply.assess(sample(), None).group)
        self.assertFalse(supply.assess(sample(available=None), 0).group)

    def test_excluded_no_sales_local_and_planned_items_remain_separate(self):
        for change in ({'H':0,'I':0,'J':0,'AN':0}, {'S':'禁用'}, {'_source':'地采商品'}, {'K':1},
                       {'_preview':True}):
            rec = sample()
            rec.update(change)
            self.assertFalse(supply.assess(rec, 0).group)
        self.assertFalse(supply.assess(sample(target=20), 3).group)
        self.assertTrue(supply.assess(sample(target=20), 3).gap)

    def test_frozen_target_and_delivery_warning_are_independent(self):
        rec = sample(inbound=1, target=1, AH=2, AR=0)
        self.assertIsNotNone(sem.inbound_risk(rec))
        work = prepared(rec)
        self.assertTrue({'inbound_covered', 'inbound_risk', 'risk'} <= work.groups[0])
        self.assertEqual(work.decisions[0].risks, (sem.inbound_risk(rec)['text'],))
        rec['_product_holding'] = {'effective_target':5}
        self.assertEqual(supply.assess(rec, 0).gap, 4)
        rec['_mandatory_holding'] = {'state':'已核验','minimum':6}
        self.assertEqual(supply.assess(rec, 0).gap, 5)
        rec['_product_limit'] = {'effective_target':4,'upper':3}
        self.assertEqual(supply.assess(rec, 0).gap, 2)


@unittest.skipUnless(importlib.util.find_spec('PySide6'), 'optional Qt runtime')
class SupplyUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        existing_ui.FinalUiTests.setUpClass.__func__(cls)

    setUp = existing_ui.FinalUiTests.setUp
    tearDown = existing_ui.FinalUiTests.tearDown
    create = existing_ui.FinalUiTests.create
    wait_task = existing_ui.FinalUiTests.wait_task

    def test_review_summary_and_risk_flags_follow_the_draft(self):
        import daily_review
        records = [sample(), sample('b', -3, 10, 10), sample('c', 0, 0), sample('d', 0, None)]
        packet = result(records)
        metrics = daily_review.collect_rows(packet)
        self.assertEqual([metrics[k] for k in ('out', 'inbound_covered', 'out_unplanned', 'out_pending')], [4,1,2,1])
        draft = {'edits':{'a':edit(2),'b':edit(3)}}
        other = daily_review.collect_rows(packet, draft)
        self.assertEqual([other[k] for k in ('out', 'inbound_covered', 'out_unplanned', 'out_pending')], [4,0,1,1])
        self.assertEqual(metrics['money'], other['money'])
        self.assertEqual(metrics['after'], other['after'])
        self.assertEqual(other['out_covered'], 2)

    def test_quick_groups_and_workbook_reflect_current_review(self):
        from PySide6.QtCore import Qt
        from openpyxl import load_workbook
        from preissue_ui import INVENTORY_COLUMN, RISK
        from final_list_layout import detail_html
        recs = [sample(AQ=0), sample('b', -3, 10, 10), sample('c', -1, 3, 4), sample('d', 0, 1, 1.001)]
        packet = self.host.results['S1'] = dict(result(recs), created='2026-12-14T11:45:02', enabled=False)
        packet.update(warehouses={'河北仓':(10, 2)})
        packet['config'].update(parameter_labels={}, weight_profiles={})
        original = copy.deepcopy(packet)
        d = self.create()
        self.app.processEvents()
        m = d.model
        self.assertEqual(d.quick_counts['inbound_covered'], 1)
        self.assertEqual(d.quick_counts['out_unplanned'], 3)
        self.assertEqual(m.risk_text(0), supply.COVERED)
        self.assertIsNone(m.index(0, RISK).data(Qt.ItemDataRole.ForegroundRole))
        self.assertIn('补后净持有量', detail_html(m, 1))
        self.assertEqual(m.index(1, INVENTORY_COLUMN+1).data(), '3')
        self.assertEqual(m.index(1, INVENTORY_COLUMN+2).data(), '7')
        self.assertEqual(m.index(3, INVENTORY_COLUMN+1).data(), '<0.01')
        self.assertIn('&lt;0.01', detail_html(m, 3))
        m.reason = '经营判断'
        self.assertTrue(m.setData(m.index(1, 9), 3))
        self.app.processEvents()
        self.assertEqual(d.quick_counts['inbound_short'], 2)
        self.assertEqual(m.index(1, INVENTORY_COLUMN+1).data(), '0')
        self.assertNotIn('本轮未补', m.risk_text(1))
        f = Path(self.tmp.name)/'当前明细.xlsx'
        with patch('export_locations.save_file', return_value=(str(f), '')):
            d.export_internal(False)
            self.wait_task()
        self.assertTrue(f.is_file(), d.message.text())
        wb = load_workbook(f, read_only=True, data_only=True)
        try:
            h, *data = list(wb['全部明细'].values)
            by_sku = {v[1]:dict(zip(h,v,strict=True)) for v in data}
            self.assertEqual(by_sku['a']['缺货归因'], supply.COVERED)
            self.assertEqual(by_sku['c']['补后缺口量'], 2)
            self.assertEqual(by_sku['c']['缺货归因'], m.decisions[2].supply.text)
            self.assertEqual(by_sku['d']['补后缺口量'], .001)
            self.assertIsNone(by_sku['b']['缺货归因'])
            self.assertNotIn('本轮未补', by_sku['b']['执行状态'])
            self.assertEqual([by_sku['b'][key] for key in ('执行补货','拟签发数量','拟签发货值','补后净持有量','补后缺口量')],
                             [0,3,6,10,0])
        finally:
            wb.close()
        self.assertEqual(original, packet)
        m.replace_edits({'S1':{}}, cleared=[('S1','b')])
        self.app.processEvents()
        self.assertEqual(d.quick_counts['inbound_short'], 3)
        self.assertEqual(m.index(1, INVENTORY_COLUMN+1).data(), '3')
