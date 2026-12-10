"""Regressions for exact handoffs and source-scoped refresh."""
import unittest

from daily_batch import read
from order_keys import execution_reference
from production_preparation import files_by_store


class ProductionScopeTests(unittest.TestCase):
    def test_handoff_does_not_adopt_other_warehouse_or_new_revision(self):
        first = dict(oid='one', warehouse='河北仓', revision=1, digest='a', execution_epoch=9,
                     number='TEST-HB', status='待回传', locked=False, present={}, health={}, next='return')
        second = {**first, 'warehouse': '山东仓', 'number': 'TEST-SD'}
        request = {'scope': [['one', '河北仓']], 'scope_refs': [execution_reference(first)],
                   'stage_view': 'return', 'stage_filter': '待处理'}
        original = read(None, None, request, defer_page=True, projection=[first, second])
        self.assertEqual(original['records'], [first])
        for changed in ({'revision': 2}, {'execution_epoch': 10}, {'digest': 'b'}):
            with self.subTest(changed=changed):
                later = read(None, None, request, defer_page=True, projection=[{**first, **changed}, second])
                self.assertEqual(later['records'], [])

    def test_only_verified_store_sources_can_prove_unchanged_inputs(self):
        loaded = {'intake': {'hashes': {'shared': 'sha-shared', 'two': 'sha-two'},
                             'files': [{'path': 'shared', 'verified_stores': {'A': {}, 'B': {}}},
                                       {'path': 'two', 'verified_stores': {'B': {}}},
                                       {'path': 'bad', 'verified_stores': {'A': {}}, 'error': 'broken'}]}}
        actual = files_by_store(loaded)
        self.assertEqual(actual, {'A': {'shared': 'sha-shared'},
                                  'B': {'shared': 'sha-shared', 'two': 'sha-two'}})
