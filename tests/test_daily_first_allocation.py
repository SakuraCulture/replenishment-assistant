"""A signed operating revision is not itself an earlier allocated order."""
from contextlib import closing
from copy import deepcopy
from unittest import TestCase

import daily_order_rounds as rounds
import jst_one_click as click
import jst_order_store as generations
from jst_ui import preview_fresh
import operations_flow
import test_jst_one_click as fixtures
import work_repository as wr


class Handoff(TestCase):
    def test_update_only_exact_signed_scope_and_generations(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from allocation_visit import PreviewScope
        from fulfillment_layout import OrderLayout

        heads = [dict(oid='a', warehouse=wh, revision=1, digest='signed', execution_epoch=0)
                 for wh in ('河北仓','山东仓')]
        versions = tuple(('a', h['warehouse'], 1) for h in heads)
        bridge = SimpleNamespace(signed_batch=True, handoff_operations=versions,
                                 saved_handoff=('jst', heads), advance_after_allocation=Mock())
        scope = PreviewScope(versions)
        plans = [dict(head=h, gid='g'+str(i)) for i, h in enumerate(heads)]
        receipts = [dict(head=p['head'], allocated_gid=p['gid']) for p in reversed(plans)]
        shared = {'payload': {'plans': plans}}
        advance = OrderLayout.advance_one_click
        for stale in [receipts[:1], receipts*2, [receipts[0]]*2,
                      [receipts[0], dict(receipts[1], allocated_gid='other')],
                      [receipts[0], dict(receipts[1], head=dict(heads[0], revision=2))]]:
            advance(bridge, scope, shared, stale)
        advance(bridge, PreviewScope([('a','河北仓',2), versions[1]]), shared, receipts)
        scope.retired.set()
        advance(bridge, scope, shared, receipts)
        bridge.advance_after_allocation.assert_not_called()
        advance(bridge, PreviewScope(versions), shared, receipts)
        bridge.advance_after_allocation.assert_called_once_with(
            versions, dict(prepare_platform=True, generated_heads=plans[::-1]))


class FirstAllocation(TestCase):
    def setUp(self):
        self.case = f = fixtures.OneClick()
        self.addCleanup(f.doCleanups)
        f.setUp()
        self.path, self.heads, self.port = f.path, f.heads, f.component
        with closing(f.seed.work.connect()) as db, db:
            rounds.schema(db)
            operations_flow.schema(db)
            db.execute('INSERT INTO lifecycle_routes VALUES(?,?,2)',
                       (self.heads[0]['oid'], self.heads[0]['revision']))
        f.save_return(self.heads, quantity=36)
        operations_flow.adopt(self.path, self.heads)
        self.plan, failures, _ = preview_fresh(self.path, self.heads, self.port, False)
        self.assertFalse(failures)
        self.assertEqual([p['old_round'] for p in self.plan['payload']['plans']],
                         ['operations:1', 'operations:1'])
        self.prepared = f.preflight()
        self.assertEqual(len(self.prepared['ready']), 2)

    def test_share_first_operations_dual_and_repeat(self):
        selected = self.prepared['ready']
        shared = click.use_plan(self.prepared, self.plan, {})
        self.assertIsNotNone(shared, self.prepared['skipped'])
        self.assertEqual([p['old_round'] for p in shared['payload']['plans']],
                         ['operations:1', 'operations:1'])
        first = click.execute(self.path, selected, self.port, shared=shared)
        self.assertTrue(all(x.get('internal') for x in first), first)
        click.execute(self.path, selected, self.port, shared=shared)
        actions = [c[0] for c in self.port.calls]
        self.assertEqual(actions.count('sync.start'), 2)
        self.assertEqual(actions.count('order.import'), 2)
        with closing(wr.read_connection(self.path)) as db:
            for head in self.heads:
                gid = generations.active(db, head)
                p, _ = generations.read_generation(db, gid)
                self.assertEqual(p['batch_id'], self.plan['payload']['new_batch']['batch_id'])
                self.assertEqual(generations.allocation_round(db, head)[0], gid)
                self.assertEqual(db.execute('SELECT count(*) FROM jst_generations WHERE oid=? AND warehouse=?',
                                           (head['oid'], head['warehouse'])).fetchone()[0], 1)

    def test_mismatched_markers_and_manual_plans_are_not_new(self):
        for change in ({'old_round': 'operations:2'}, {'old_round': 'missing-generation'},
                       {'old': 'previous'}, {'held_others': {'0001': '12'}},
                       {'manual_correction': {'description': 'correct'}},
                       {'platform_at_preview': ['task']}, {'previous_payment': {'redo': 'abc'}}):
            with self.subTest(change=change):
                altered = deepcopy(self.plan)
                altered['payload']['plans'][0].update(change)
                altered['digest'] = generations.digest(altered['payload'])
                s = click.shared_scope(altered, self.prepared['ready'])
                self.assertEqual([p['head']['warehouse'] for p in s['payload']['plans']],
                                 [self.plan['payload']['plans'][1]['head']['warehouse']])
        self.assertFalse(self.port.orders)

    def test_previous_generation_survives_operations_correction(self):
        import jst_batches
        import operations_rework
        import order_lifecycle

        f = self.case.seed
        head = self.heads[0]
        saved = jst_batches.execute(self.path, self.plan)
        self.assertFalse(saved['errors'])
        with closing(wr.read_connection(self.path)) as db:
            gid = generations.active(db, head)
        change = f.plan(f.scan('operations', [{'门店确认数量': 10}]))
        order_lifecycle.commit(self.path, operations_rework.impact(self.path, change))
        with closing(wr.read_connection(self.path)) as db:
            self.assertTrue(rounds.hold(db, gid))
            self.assertEqual(generations.allocation_round(db, head)[0], 'operations:2')
            basis = order_lifecycle.upstream(db, head, 'payment')
            self.assertIsNone(click._first_allocation_round(db, head, basis))
        ready = self.case.preflight([head])['ready']
        self.assertFalse(any(e['mode'] == 'allocate' for e in ready))
        self.assertFalse(self.port.orders)

    def test_incomplete_evidence_or_settled_marker_is_not_first(self):
        p = self.plan['payload']['plans'][0]
        with closing(self.case.seed.work.connect()) as db, db:
            for changed in (None, {'version': 1}, {'version': 1, 'digest': 'wrong'}):
                basis = deepcopy(p['basis'])
                basis['dependencies']['operations'] = changed
                self.assertIsNone(click._first_allocation_round(db, p['head'], basis))
            db.execute('UPDATE jst_allocation_rounds SET payment_version=1 WHERE oid=? AND warehouse=?',
                       click._key(p['head']))
            self.assertIsNone(click._first_allocation_round(db, p['head'], p['basis']))

    def test_changed_round_during_approval_blocks_affected_only(self):
        selected = self.prepared['ready']
        shared = click.use_plan(self.prepared, self.plan, {})
        self.assertIsNotNone(shared, self.prepared['skipped'])
        with closing(self.case.seed.work.connect()) as db, db:
            generations.record_allocation_round(db, self.heads[0], 'operations:2')
        response = click.execute(self.path, selected, self.port, shared=shared)
        self.assertFalse(response[0].get('internal'))
        self.assertTrue(response[1].get('internal'), response)
        self.assertEqual(sum(row[0]=='order.import' for row in self.port.calls), 1)
        with closing(wr.read_connection(self.path)) as db:
            self.assertFalse(generations.active(db, self.heads[0]))
