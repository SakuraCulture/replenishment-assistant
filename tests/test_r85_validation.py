"""Regression coverage for the daily workbench's frozen scope and evidence."""
from contextlib import closing
import json
import sqlite3
from unittest import TestCase

import browser_startup
import jst_review
import order_keys
from work_repository import Conflict


class DailySafeguards(TestCase):
    def test_blank_allocation_evidence_does_not_manufacture_stockout(self):
        store = dict(warehouse='山东仓')
        pending = store, dict(sku='1', issue='待核', demand=14, quantity=0, missing=14)
        verified = store, dict(sku='2', demand=8, quantity=5, before=5, missing=3)
        self.assertIsNone(jst_review.verified_quantity(pending[1]))
        self.assertEqual(0, jst_review.verified_quantity(dict(quantity=0)))
        unknown = jst_review.quantities([pending])
        self.assertIsNone(unknown['missing'])
        self.assertIsNone(unknown['quantity'])
        together = jst_review.quantities([pending, verified])
        self.assertEqual((22, 5, 3, 1, 14), tuple(together[k] for k in
                         ('demand','quantity','missing','pending','pending_demand')))

    def test_inconclusive_heartbeat_retains_connection_repair_instructions(self):
        client = object()
        waiting = browser_startup.ax_health(None, dict(login_error={'code':'WAIT_BROWSER_SETUP'}), client)
        self.assertEqual('CONFIG_REQUIRED', waiting['state'])
        self.assertIn('edge://inspect', str(waiting))
        self.assertIs(waiting, browser_startup.ax_health(waiting, {}, client))
        self.assertIsNot(waiting, browser_startup.ax_health(waiting, {}, object()))
        good = browser_startup.ax_health(waiting, dict(state='CONNECTED', login_state='VERIFIED'), client)
        self.assertEqual('READY', good['state'])
        self.assertNotEqual('READY', browser_startup.ax_health(good, {}, client)['state'])

    def test_archive_and_change_after_select(self):
        head = dict(oid='a', revision=3, digest='d', warehouse='河北仓', execution_epoch=1)
        legacy = order_keys.execution_reference(head)
        original = dict(head, demand_basis=order_keys.demand_basis(None, None))
        changed = dict(original, demand_basis=order_keys.demand_basis(dict(version=1,digest='v1'),None))
        stale = {tuple(json.loads(json.dumps(order_keys.execution_reference(original))))}
        self.assertTrue(order_keys.selected_reference(original, stale))
        self.assertTrue(order_keys.selected_reference(changed, {legacy}))
        self.assertFalse(order_keys.selected_reference(changed, stale))
        self.assertFalse(order_keys.selected_reference(dict(original,warehouse='山东仓'), stale))
        with closing(sqlite3.connect(':memory:')) as db:
            order_keys.validate_demand_basis(db, original)
            with self.assertRaisesRegex(Conflict,'河北仓'):
                order_keys.validate_demand_basis(db, changed)

    def test_changed_operations_or_return_serial_invalidates_selection_even_when_amount_matches(self):
        doc = dict(version=2, digest='same')
        revised = dict(doc, version=3)
        self.assertEqual(4, len({order_keys.demand_basis(r,o) for r in (doc,revised) for o in (doc,revised)}))
