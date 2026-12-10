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

    def test_revised_demand_replaces_outdated_submit_with_allocation(self):
        from business_decisions import jst_decisions
        from business_flow import home_projection

        head = {'oid':'order', 'warehouse':'河北仓', 'gid':'original-allocation', 'next':'payment',
                'health':{'operations':True}, 'flow_version':2, 'generation_current':False}
        backend = {'ref':('order','河北仓'), 'gid':'original-allocation', 'stage':'PREVIEWED', 'internal':None}
        self.assertEqual(jst_decisions([backend],[head]), [])
        self.assertEqual(home_projection([head],[])['production']['allocation'],[head])
        live = {**head,'generation_current':True}
        self.assertEqual(jst_decisions([backend],[live]), [('submit',backend)])
        uncertain = {**backend,'stage':'IMPORT_UNKNOWN'}
        self.assertEqual(jst_decisions([uncertain],[head]), [('original',uncertain)])

    def test_prepared_allocation_never_expands_or_replaces_original_scope(self):
        from types import SimpleNamespace
        from fulfillment_layout import OrderLayout
        from order_keys import execution_reference

        a = dict(oid='one', warehouse='河北仓', revision=1, digest='signed')
        b = dict(a, warehouse='山东仓')
        ops = (('one', '河北仓', 3),)
        base = ('allocation', None, False)
        exact = (*base, (execution_reference(a),), ops)
        expanded = (*base, (execution_reference(a), execution_reference(b)), ops)
        newer = (*base, exact[3], (('one', '河北仓', 4),))
        pending = {('one', '河北仓'):exact}
        route = lambda: None
        center = SimpleNamespace(allocation_pending=pending, allocation_routes={key:route for key in (exact,expanded,newer)})
        ctrl = SimpleNamespace(saved_handoff=('jst', [a]), handoff_operations=ops,
                               page=SimpleNamespace(host=SimpleNamespace(production_tasks=center)))
        self.assertIs(OrderLayout.prepared_allocation(ctrl), route)
        for key in (expanded,newer):
            pending[('one','河北仓')] = key
            self.assertIsNone(OrderLayout.prepared_allocation(ctrl))

    def test_equal_clock_ticks_keep_fifo_after_summary_failure(self):
        from time import monotonic
        from unittest.mock import patch
        from PySide6.QtTest import QTest
        from PySide6.QtWidgets import QApplication, QMainWindow
        from production_tasks import Center

        app = QApplication.instance() or QApplication([])
        host = QMainWindow()
        host.closing = False
        center = Center(host)
        calls = []
        def run(name, progress, cancel):
            calls.append(name)
            return name
        def outcome(_):
            raise RuntimeError('summary failure')
        with patch('production_tasks.monotonic', return_value=monotonic()):
            first = center.submit(run, ('first',), 'first', resources=('shared',), outcome=outcome)
            second = center.submit(run, ('second',), 'second', resources=('shared',))
        with self.assertLogs(level='ERROR'):
            deadline = monotonic() + 5
            while monotonic() < deadline and (first.worker or second.worker):
                QTest.qWait(10)
        self.assertEqual((calls,first.state,second.state), (['first','second'],'REVIEW','COMPLETE'))
        self.assertIsNone(first.worker)
        self.assertIsNone(second.worker)
        app.processEvents()

    def test_only_verified_store_sources_can_prove_unchanged_inputs(self):
        loaded = {'intake': {'hashes': {'shared': 'sha-shared', 'two': 'sha-two'},
                             'files': [{'path': 'shared', 'verified_stores': {'A': {}, 'B': {}}},
                                       {'path': 'two', 'verified_stores': {'B': {}}},
                                       {'path': 'bad', 'verified_stores': {'A': {}}, 'error': 'broken'}]}}
        actual = files_by_store(loaded)
        self.assertEqual(actual, {'A': {'shared': 'sha-shared'},
                                  'B': {'shared': 'sha-shared', 'two': 'sha-two'}})
