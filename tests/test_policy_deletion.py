"""Policy retirement must not discard warehouse evidence or let stale work send again."""
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import sqlite3
import unittest

import policy_calculation
import policy_progress
from runtime_support import Cancelled
import special_native
import special_plans as plans
import special_schedule as schedules
import special_settlement as settlement
import special_waves as waves
from tools.special_fixture import definition, setup
from work_repository import Conflict


class PolicyDeletion(unittest.TestCase):
    def setUp(self):
        sandbox = TemporaryDirectory()
        self.addCleanup(sandbox.cleanup)
        self.path = setup(Path(sandbox.name)/'policy', n=2)
        plans.set_enabled(self.path, 'policy', True)

    def publish(self, title, *, store='A', **options):
        draft = definition(title, [store], [dict(sku=sku, unit='件', target='2')
                                           for sku in ('FAIR', 'HOLD')], **options)
        at = plans.instant(plans.now())
        draft.update(start=(at-timedelta(hours=2)).isoformat(),
                     end=(at+timedelta(hours=2)).isoformat())
        return plans.publish(self.path, draft, '隔离经办')

    def test_only_requested_policy_leaves_daily_calculation(self):
        deleted = self.publish('旧政策', execution='daily')
        retained = self.publish('其他政策', execution='daily')
        opening = self.publish('开业计划', kind='opening')
        with plans.connection(self.path) as db:
            body = plans.read(db, deleted)
            old = policy_progress.freeze(db, ('A',), plans.now()[:10])['A']
        self.assertEqual({line['plan'] for line in old}, {deleted, retained})
        plans.delete_policy(self.path, deleted, body['version'], '隔离经办')
        self.assertEqual([a[0] for a in plans.all_plans(self.path, 'policy')], [retained])
        self.assertEqual(plans.all_plans(self.path, 'policy', deleted=True),
                         [(deleted, '旧政策', 1)])
        self.assertEqual([a[0] for a in plans.all_plans(self.path, 'opening')], [opening])
        with plans.connection(self.path) as db:
            live = policy_progress.freeze(db, ('A',), plans.now()[:10])['A']
            self.assertEqual(live, [line for line in old if line['plan'] == retained])
            self.assertEqual(plans.read(db, deleted), body)
            self.assertEqual(plans.latest(db, deleted, plans.POLICY_DELETION)['body']['version'], 1)
        draft = dict(store='A', rows=[{'E': 'FAIR', 'AU': '山东仓'}],
                     effective_settings={'daily_policies': old})
        with self.assertRaisesRegex(Conflict, '重新计算再签发'):
            with plans.connection(self.path, True) as db:
                policy_progress.publish(db, draft, [{'warehouse': '山东仓'}], plans.now()[:10])
        with self.assertRaises(plans.PolicyDeleted):
            policy_calculation.preview(self.path, None, deleted)

    def test_archive_keeps_original_orders_and_retires_only_its_tickets(self):
        removed = self.publish('含原仓单政策')
        pending = self.publish('其他独立政策', store='B')
        with plans.connection(self.path) as db:
            first, second = (r['id'] for r in plans.read(db, removed)['lines'])
        prior = waves.preview(self.path, removed, selection=[first])
        generated, = waves.claim(self.path, prior)
        oid = generated['head']['oid']
        stale = waves.preview(self.path, removed, selection=[second])
        schedules.register(self.path, stale)
        schedules.register(self.path, waves.preview(self.path, pending))
        with plans.connection(self.path) as db:
            package = settlement.package(db, oid)
            original_head = settlement.head(db, package)
        plans.delete_policy(self.path, removed, 1, '隔离经办')
        with plans.connection(self.path) as db:
            self.assertEqual(settlement.package(db, oid), package)
            self.assertEqual(settlement.head(db, package), original_head)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM special_runs WHERE plan=?',
                                        (removed,)).fetchone()[0], 1)
            with self.assertRaises(plans.PolicyDeleted):
                special_native.guard_jst(db, self.path, {'payload': {'head': {'oid': oid}}})
        self.assertEqual(waves.claim(self.path, prior), [generated])
        self.assertEqual(schedules.records(self.path, removed)[0][2], '已取消')
        self.assertEqual(schedules.records(self.path, pending)[0][2], '等待')
        for operation in (lambda: waves.claim(self.path, stale), lambda: schedules.register(self.path, stale),
                          lambda: waves.preview(self.path, removed),
                          lambda: plans.confirm(self.path, removed, 1, 'A', {}, '隔离经办'),
                          lambda: plans.observe(self.path, removed, [])):
            with self.assertRaises(plans.PolicyDeleted):
                operation()
        others = schedules.dispatch(self.path)
        self.assertEqual([(r[0],r[2]) for r in others], [(pending, '已处理')])

    def test_version_cancel_and_failed_ticket_update_are_atomic(self):
        key = self.publish('政策版本核对')
        opening = self.publish('开业计划', kind='opening')
        with plans.connection(self.path) as db:
            published = plans.read(db, key)
        plans.publish(self.path, published, '隔离经办', plan=key, expected=1, reason='新版本')
        with self.assertRaisesRegex(Conflict, '已修订'):
            plans.delete_policy(self.path, key, 1, '隔离经办')
        with self.assertRaises(ValueError):
            plans.delete_policy(self.path, opening, 1, '隔离经办')
        cancel = Event()
        cancel.set()
        with self.assertRaises(Cancelled):
            plans.delete_policy(self.path, key, 2, '隔离经办', cancel=cancel)
        schedules.register(self.path, waves.preview(self.path, key))
        with plans.connection(self.path, True) as db:
            db.execute("""CREATE TRIGGER test_ticket_update BEFORE UPDATE ON special_tickets
                         BEGIN SELECT RAISE(ABORT, 'ticket failed'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'ticket failed'):
            plans.delete_policy(self.path, key, 2, '隔离经办')
        self.assertEqual(plans.all_plans(self.path, 'policy'), [(key, '政策版本核对', 2)])
        self.assertEqual(schedules.records(self.path, key)[0][2], '等待')
        with plans.connection(self.path, True) as db:
            db.execute('DROP TRIGGER test_ticket_update')
        plans.delete_policy(self.path, key, 2, '隔离经办')
        with self.assertRaises(plans.PolicyDeleted):
            plans.delete_policy(self.path, key, 2, '隔离经办')
        with self.assertRaises(plans.PolicyDeleted):
            plans.publish(self.path, published, '隔离经办', plan=key, expected=2, reason='过时操作')
