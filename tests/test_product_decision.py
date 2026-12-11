"""The common display remains scoped to the active product decision basis."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from final_list_preparation import prepare_rows
from test_final_workbench import no_sales_row
from test_preissue import result, row


class DailyScope(unittest.TestCase):
    def test_default_retains_actual_blockers_and_excludes_ordinary_zero_rows(self):
        idle = no_sales_row('0001')
        hidden = no_sales_row('0002')
        hidden['_meta']['admission'] = {'reasons': ['商品标签日配（默认排除）']}
        verify = no_sales_row('0003')
        verify['_meta']['admission'] = {'reasons': ['二类医疗资质待核验']}
        planned = dict(row('0004', 6, 1, 2), AG=8, AH=4)
        forecast = dict(row('0005', 0, 1, 2), K=0, I=7, J=30, AN=2, AG=8, AH=4)
        products = [idle, hidden, verify, planned, forecast]
        data = prepare_rows({'S1': result(products)}, {})
        expected = [False, False, True, True, True]
        self.assertEqual(['review_scope' in flags for flags in data.groups], expected)
        self.assertFalse(data.decisions[0].risks)
        self.assertIn('planned_clear', data.groups[3])
        self.assertIn('out_unplanned', data.groups[4])

    def test_zero_persisted_amount_is_not_counted_as_missing_price_again(self):
        products = [dict(row('no-price', 1, 1, 1), V=None, BV=None, _candidate_amount=None),
                    row('zero-price', 1, 1, 0)]
        data = prepare_rows({'S1': result(products)}, {})
        self.assertEqual(['unpriced' in flags for flags in data.groups], [True, False])


class OperationsDraft(unittest.TestCase):
    def test_pending_edit_uses_return_snapshot_and_preserves_original_fact(self):
        from test_order_redo_p1 import Dual
        import order_amendments as service
        import order_lifecycle as lifecycle

        with TemporaryDirectory() as tmp:
            case = Dual(Path(tmp), operations=True)
            wh = '河北仓'
            head = case.heads[wh]
            case.manual(wh, 'return', 12)
            old_return = lifecycle.history(case.path, head, 'return')[0]
            snap = service.read(case.path, head, 'operations')
            self.assertTrue(snap['draft_operations'])
            self.assertEqual(snap['basis']['00001']['quantity'], '0')
            edits = [{'action': 'set', 'sku': '00000', 'quantity': '9'}]
            plan = service.prepare(case.path, head, 'operations', snap['token'], edits, '验收人', '调低数量')
            self.assertEqual(lifecycle.history(case.path, head, 'operations'), [])
            lifecycle.commit(case.path, plan['write'])
            self.assertEqual(lifecycle.history(case.path, head, 'return')[0], old_return)
            current = service.read(case.path, head, 'operations')
            self.assertFalse(current['draft_operations'])
            self.assertEqual(current['rows'][0]['base_quantity'], '9')
            with self.assertRaisesRegex(ValueError, '版本或原执行已变化'):
                service.prepare(case.path, head, 'operations', snap['token'], edits, '验收人', '重复使用旧依据')
