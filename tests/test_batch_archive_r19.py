"""Regressions for ordered encoder replies and tracking projection reuse."""
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import history_snapshot
import normal_orders
import order_lifecycle
import purchases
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

    def test_verified_purchase_moves_only_its_warehouse_to_receipt(self):
        with tempfile.TemporaryDirectory() as root:
            folder = Path(root)
            work = wr.Repository(folder)
            repo = normal_orders.Repository(work)
            fixture = signing_fixture([('A', ('河北仓','山东仓'), 12)], count=3)
            repo.confirm(fixture, ['A'], None, {}, headers_only=True)
            heads = purchases.targets(work.path)
            head = next(h for h in heads if h['warehouse'] == '河北仓')
            state = folder/'aoxiang/component-state/state.sqlite'
            state.parent.mkdir(parents=True)
            basis = {**{k:head[k] for k in ('oid','revision','number','warehouse','store')},
                     'signedDigest':head['digest'], 'paymentVersion':1, 'paymentDigest':'旧付款摘要'}
            purchase = {'intent':{'basis':basis}, 'receipt':{'taskId':'原受理任务'}}
            number = 'PO-TEST-RECEIPT-ROUTE'
            with closing(sqlite3.connect(state)) as db, db:
                db.execute('CREATE TABLE purchase_creates(id TEXT PRIMARY KEY,state TEXT,platform_order TEXT,payload TEXT)')
                db.execute('INSERT INTO purchase_creates VALUES(?,?,?,?)', ('purchase-1','ACCEPTED',None,wr.dumps(purchase)))
            cache = Query(work.path,folder/'query.sqlite3')
            try:
                request = {'platform_tracking':True, 'stage_view':'receipt', 'stage_filter':'待处理'}
                scope = {'kind': 'daily_batch', 'platform_tracking': True, '_fulfillment': True,
                         'fulfillment_group': 'all', 'status': '全部未完成'}
                before = work.path.read_bytes(), state.read_bytes()
                overview = cache.read(scope, None, lambda _: None)
                self.assertEqual(overview['count'], 2)
                tracking = {h['warehouse']: h['platform_tracking'] for h in overview['records']}
                self.assertTrue(tracking['河北仓']['await_binding'])
                self.assertFalse(tracking['河北仓']['linked_purchase'])
                self.assertEqual(tracking['河北仓']['receipt_status'], '待绑定')
                self.assertIsNone(tracking['河北仓']['receipt_observed_at'])
                self.assertFalse(tracking['山东仓']['await_binding'])
                self.assertEqual(cache.read(request,None,lambda _:None)['count'],0)
                self.assertEqual((work.path.read_bytes(), state.read_bytes()), before)
                purchase['binding'] = {'orderId':number, 'status':'待提交'}
                with closing(sqlite3.connect(state)) as db, db:
                    db.execute('UPDATE purchase_creates SET state=?,platform_order=?,payload=?', ('BOUND',number,wr.dumps(purchase)))
                result = cache.read({**request, '_reuse_tracking_query':True},None,lambda _:None)
                self.assertFalse(result['tracking_metrics']['reused'])
                waiting, = result['records']
                self.assertEqual((waiting['number'],waiting['status'],waiting['next']), (head['number'],'待收货','receipt'))
                self.assertEqual(waiting['platform_tracking']['receipt_status'], '待收货')
                self.assertIsNone(waiting['platform_tracking']['receipt_observed_at'])
                self.assertFalse(waiting['health']['payment'])
                self.assertFalse(waiting['present']['receipt'])
                view = order_lifecycle.tracking_snapshot(work.path,head)
                self.assertEqual((view['status'],view['linked_purchase']), ('待收货',number))
                timestamp = '2026-12-04T12:05:00Z'
                with closing(sqlite3.connect(state)) as db, db:
                    db.execute('CREATE TABLE purchase_receipts(id TEXT PRIMARY KEY,payload TEXT)')
                    db.execute('INSERT INTO purchase_receipts VALUES(?,?)', ('purchase-1', wr.dumps({
                        'state': 'IDLE', 'summary': {'status': '部分入库', 'observedAt': timestamp},
                    })))
                partial, = cache.read(request, None, lambda _: None)['records']
                self.assertEqual(partial['platform_tracking']['receipt_observed_at'], timestamp)
                self.assertTrue(partial['platform_tracking']['receipt_partial'])
                with closing(sqlite3.connect(state)) as db, db:
                    db.execute('DELETE FROM purchase_receipts WHERE id=?', ('purchase-1',))
                duplicate = {**purchase, 'binding':{'orderId':number+'-2','status':'待提交'}}
                with closing(sqlite3.connect(state)) as db, db:
                    db.execute('INSERT INTO purchase_creates VALUES(?,?,?,?)',
                               ('purchase-2','BOUND',number+'-2',wr.dumps(duplicate)))
                self.assertEqual(cache.read(request,None,lambda _:None)['count'],0)
                duplicate['binding']['status'] = '已作废'
                with closing(sqlite3.connect(state)) as db, db:
                    db.execute('UPDATE purchase_creates SET payload=? WHERE id=?', (wr.dumps(duplicate),'purchase-2'))
                self.assertEqual(cache.read(request,None,lambda _:None)['count'],1)
                purchase['binding']['status'] = '已作废'
                with closing(sqlite3.connect(state)) as db, db:
                    db.execute('UPDATE purchase_creates SET payload=? WHERE id=?', (wr.dumps(purchase),'purchase-1'))
                self.assertEqual(cache.read(request,None,lambda _:None)['count'],0)
            finally:
                cache.close()


if __name__ == '__main__':
    unittest.main()
