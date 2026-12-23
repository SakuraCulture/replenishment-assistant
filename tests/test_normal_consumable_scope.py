"""Zero-quantity rows in saved daily work must never become ordinary order lines."""
import copy
import unittest
from unittest.mock import patch

import normal_delivery
import preissue
import result_semantics as sem
from test_material_orders import catalog
from test_preissue import row, edit
import test_signing_failures as fixture


class SavedScope(unittest.TestCase):
    def setUp(self):
        f = self.f = fixture.SigningFailures()
        f.setUp()
        self.addCleanup(f.tearDown)
        self.payload = f.payload()
        catalog(f.root, '山东仓', 5, sku='basket', category='家居日用')
        catalog(f.root, '河北仓', 5, sku='basket')
        self.result = self.payload['results']['S1']
        basket = row('basket', 0, 1)
        basket.update(AU='山东仓', H=0, I=0, J=0, _category='家居日用')
        self.result['rows'].append(basket)
        self.result['summary'] = sem.summarize(self.result['rows'])

    def test_zero_new_in_adjusted_job_is_audit_only(self):
        day = self.payload['day']
        plan = preissue.preview(self.result, {'a':edit(48)}, day)
        edited = self.payload['results']['S1'] = preissue.finalize(plan, [r['id'] for r in plan['risks']])
        source = copy.deepcopy(edited)
        batch = normal_delivery.prepare_batch(self.f.repo, self.payload, ['S1'])
        self.assertEqual(source, edited)
        self.assertEqual(sum(x['new'] for x in batch['plans'][0]['files']), 0)
        normal_delivery.execute_batch(self.f.repo, batch, self.f.output)
        saved = self.f.work.get_job(day)['payload']
        signed = self.f.repo.get(day, 'S1')['payload']['result']
        preissue.validate_result(signed, day)
        self.assertEqual(preissue.original(signed), self.result)
        self.assertEqual(signed['summary'], edited['summary'])
        self.assertEqual([r['E'] for _,r in sem.signed_rows(signed['rows'], None)], ['a','b'])
        self.assertTrue(normal_delivery.prepare_batch(self.f.repo, saved, ['S1'])['plans'][0]['same'])

    def test_positive_and_unknown_stay_blocked(self):
        for qty in [1, None, -1, False]:
            with self.subTest(qty=qty), self.assertRaisesRegex(ValueError, '仅可通过物料单'):
                self.result['rows'][-1]['_execution_qty'] = qty
                preissue.verify_order_scope(self.result, {'basket'})
        self.result['rows'][-1]['_execution_qty'] = 1
        with self.assertRaisesRegex(ValueError, '仅可通过物料单'):
            normal_delivery.prepare_batch(self.f.repo, self.payload, ['S1'])
        with self.assertRaisesRegex(ValueError, '仅可通过物料单'):
            self.f.repo.confirm(self.payload, ['S1'], None, {'S1':None})

    def test_budget_and_local_category(self):
        r = self.result['rows'][0]
        r.update(_category='门店耗材', _budget_active=True, _allocated_qty=0)
        preissue.verify_order_scope(self.result)
        r['_allocated_qty'] = 1
        with self.assertRaisesRegex(ValueError, '仅可通过物料单'):
            preissue.verify_order_scope(self.result)

    def test_catalog_recheck_in_transaction(self):
        with patch('store_consumables.current_codes', side_effect=[{'basket'}, {'basket','a'}]):
            with self.assertRaisesRegex(ValueError, '仅可通过物料单'):
                self.f.repo.confirm(self.payload, ['S1'], None, {'S1':None})
        self.assertFalse(self.f.repo.headers())
