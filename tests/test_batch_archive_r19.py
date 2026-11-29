"""Regressions for ordered encoder replies and tracking projection reuse."""
import os
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import history_snapshot
import normal_orders
from signing_encoding import Lane
from tracking_query import Query
import work_repository as wr
from test_signing_row_blocks import signing_fixture


class BatchArchive(unittest.TestCase):
    def test_two_processes_prepare_the_same_warehouse_results_in_order(self):
        fixture = signing_fixture([('B', ('河北仓', '山东仓'), 12), ('A', ('河北仓', '山东仓'), 24),
                                   ('C', ('河北仓', '山东仓'), 12)], count=3)
        with tempfile.TemporaryDirectory() as root:
            results = []
            wrap = Lane.receive
            for lanes in ('1', '2'):
                repo = normal_orders.Repository(wr.Repository(Path(root)/lanes))
                observed = []
                def receive(lane, ordinal):
                    self.assertNotEqual(lane.process.pid, os.getpid())
                    observed.append(ordinal)
                    return wrap(lane, ordinal)
                with patch.dict(os.environ, {'REPLENISHMENT_SIGNING_ENCODERS': lanes}), \
                     patch.object(Lane, 'fits', lambda lane, _: lane.allowed), patch.object(Lane, 'receive', receive):
                    heads = repo.confirm(fixture, ['B','A','C'], None, {}, headers_only=True)
                self.assertEqual(observed, [1] if lanes == '2' else [])
                self.assertEqual([head['store'] for head in heads], ['B','A','C'])
                results.append([(h['digest'], [(w['warehouse'], w['snapshot_digest'])
                                              for w in h['warehouse_heads']]) for h in heads])
            self.assertEqual(*results)

    def test_tracking_reuses_matching_query_and_invalidates_after_commit(self):
        with tempfile.TemporaryDirectory() as root:
            repo = normal_orders.Repository(wr.Repository(root))
            fixture = signing_fixture([('A', ('河北仓', '山东仓'), 12)], count=3)
            head, = repo.confirm(fixture, ['A'], None, {}, headers_only=True)
            cache = Query(repo.work.path, Path(root)/'query.sqlite3')
            self.addCleanup(cache.close)
            request = {'kind':'daily_batch', 'from':wr.today(), 'to':wr.today(), 'platform_tracking':True}
            with patch.object(history_snapshot, 'read', side_effect=AssertionError('现代仓单列表解码完整快照')):
                first = cache.read(request, None, lambda _: None)
                second = cache.read({**request, '_reuse_tracking_query':True}, None, lambda _: None)
                self.assertEqual(first['count'],2)
                self.assertEqual(first['tracking_metrics']['header_orders'],2)
                self.assertTrue(second['tracking_metrics']['reused'])
                with closing(repo.work.writer()) as db, db:
                    db.execute("UPDATE warehouse_execution_heads SET state='not_participating' WHERE oid=? AND warehouse='山东仓'", (head['oid'],))
                refreshed = cache.read({**request, '_reuse_tracking_query':True}, None, lambda _: None)
                self.assertFalse(refreshed['tracking_metrics']['reused'])
                self.assertEqual([r['warehouse'] for r in refreshed['records']], ['河北仓'])
            cache.close()


if __name__ == '__main__':
    unittest.main()
