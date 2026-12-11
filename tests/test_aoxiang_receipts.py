"""Isolated formal receipt tests, retaining original signed/payment facts."""
import copy
import json
import sqlite3
import sys
import threading
import unittest
from contextlib import closing
from pathlib import Path

import openpyxl
sys.path[:0] = [str(Path(__file__).resolve().parents[1] / 'src')]
import test_aoxiang_purchase_tasks as fixture
import aoxiang_receipts as receipts
from aoxiang_receipt_scope import assess, review_stamp
import order_lifecycle as lc
import purchases
import work_repository as wr
from aoxiang_directory import atomic_json, file_hash
from runtime_support import Cancelled


class ReceiptTests(unittest.TestCase):
    def setUp(self):
        self.f = fixture.PurchaseTaskTests()
        self.f.setUp()
        self.package = self.f.package()
        self.p = self.package['intent']

    def tearDown(self):
        self.f.tearDown()

    def observation(self, quantity='5', amount='0.70'):
        scope = {'orderId': 'PO1', 'store': 'T', 'supplier': '2078246', 'status': '已完成',
                 # 0.99 / 7 -> 0.14, so the platform order is 0.98;
                 # the immutable confirmed payment remains 0.99.
                 'quantity': '7', 'amount': '0.98', 'receivedQuantity': quantity, 'receivedAmount': amount}
        main = {**scope, 'skuCount': '1', '_sourceRow': 5}
        row = {**scope, 'sku': self.p['rows'][0]['sku'], 'name': '合成商品', 'unit': '包', '_sourceRow': 5,
               'createdAt': '2026-11-01 12:00:00', 'updatedAt': '2026-11-02 12:00:00'}
        files = []
        for source, values in [('D16', main), ('D17', row)]:
            file = self.f.root / (source + '.xlsx')
            wb = openpyxl.Workbook()
            ws = wb.active
            ws.title = '采购主单详情' if source == 'D16' else '采购子单详情'
            ws.append(list(values))
            for _ in range(3):
                ws.append([])
            ws.append(list(values.values()))
            wb.save(file)
            wb.close()
            files.append({'source': source, 'file': str(file), 'sha256': file_hash(file)})
        return {'schema': 1, 'operation': 'purchase.receipt.observation', 'purchaseId': self.p['id'],
                'runId': 'r1', 'identity': self.p['identity'], 'basis': self.p['basis'], 'orderId': 'PO1',
                'supplierCode': '2078246', 'observedAt': '2026-11-02T04:00:00Z', 'platformCompletedAt': None,
                'terminal': True, 'eligible': True, 'main': main, 'rows': [row], 'issues': [], 'files': files,
                'quantityBasis': 'native_actual_inventory_quantity_no_conversion'}

    def manifest(self, o):
        file = self.f.root / 'observation.json'
        atomic_json(file, o)
        return {'file': str(file), 'sha256': file_hash(file)}

    def prepare(self, manifest):
        return receipts.prepare(self.f.f.path, self.package, manifest, self.f.config, self.f.suppliers)

    def sync(self, manifest, **kw):
        return receipts.synchronize(self.f.f.path, self.package, manifest, self.f.config, self.f.suppliers, **kw)

    def without_upstream(self):
        with closing(purchases.connect(self.f.f.path)) as db, db:
            db.execute("DELETE FROM lifecycle_versions WHERE stage='return'")
            lc.flow.schema(db)
            head = self.f.f.h
            db.execute('INSERT INTO lifecycle_routes VALUES(?,?,2)', (head['oid'],head['revision']))
        self.f.f.save('payment', [{'付款单商品数量':7,'实际金额':.99}])
        self.assertTrue(self.f.f.view()['documents']['payment']['payload']['pending'])
        self.package = self.f.package()
        self.p = self.package['intent']

    def test_same_purchase_sync_without_upstream_and_after_a_return_update(self):
        self.without_upstream()
        m = self.manifest(self.observation())
        plan = self.prepare(m)
        self.f.f.save('return')
        first, = lc.commit(self.f.f.path, plan)
        repeat = self.sync(m)
        view = self.f.f.view()
        paid = view['documents']['payment']
        saved = view['documents']['receipt']
        self.assertEqual((first['version'],repeat['version'],repeat['changed']), (1,1,False))
        self.assertEqual(view['status'], '已收齐')
        self.assertEqual(saved['payload']['basis']['dependencies'], {'payment':lc.rules.basis_token(paid)})
        self.assertEqual(saved['payload']['raw_rows'][0]['document_number'], 'PO1')
        self.assertEqual(saved['payload']['rows'][0]['base_quantity'], '5')

    def test_same_linked_purchase_manually_registers_without_upstream(self):
        self.without_upstream()
        f = self.f.f
        target = f.path.parent/'aoxiang/component-state/state.sqlite'
        target.parent.mkdir(parents=True)
        with closing(sqlite3.connect(target)) as db, db:
            db.execute('CREATE TABLE purchase_creates(id TEXT,state TEXT,platform_order TEXT,payload TEXT)')
            db.execute('INSERT INTO purchase_creates VALUES(?,?,?,?)',
                       (self.p['id'],'BOUND','PO1',json.dumps({'intent':self.p,'binding':{'orderId':'PO1'}})))
        with self.assertRaisesRegex(ValueError, '已关联'):
            f.save('receipt',[{'收货单号':'WRONG','实际收货数量':5}])
        self.assertFalse(f.view()['present']['receipt'])
        f.save('receipt',[{'收货单号':'PO1','实际收货数量':5}])
        saved = f.view()['documents']['receipt']
        self.assertFalse(saved['payload']['pending'])
        self.assertEqual(saved['payload']['aoxiang_manual_receipt']['purchase_id'], self.p['id'])
        self.assertEqual(saved['payload']['raw_rows'][0]['document_number'], 'PO1')
        self.assertEqual(f.view()['status'], '已收齐')

    def test_amount_only_review_uses_same_purchase_without_upstream(self):
        self.without_upstream()
        f = self.f.f
        f.save('payment',[{'付款单商品数量':7,'实际金额':1.09}])
        m = self.manifest(self.observation())
        with self.assertRaises(receipts.ReceiptPaymentReview):
            self.prepare(m)
        change = assess(f.path,[{'key':'p','basis':self.p['basis']}])['p']['payment_review']
        self.assertEqual(change['difference'], '0.10')
        approval = {'stamp':review_stamp(change,self.p['id'],'PO1',m['sha256']),
                    'reviewer':'隔离核对人','basis':'核对原采购及实付凭据'}
        posted = self.sync(m, approval=approval)
        self.assertEqual(posted['version'], 1)
        saved = f.view()['documents']['receipt']['payload']
        self.assertEqual(saved['aoxiang_payment_review']['order_id'], 'PO1')
        self.assertEqual(saved['aoxiang_payment_review']['new_amount'], '1.09')
        self.assertEqual(saved['rows'][0]['amount'], '0.7')

    def test_new_payment_keeps_posted_receipt_visible_but_inactive(self):
        from daily_batch import project
        from daily_order_rounds import schema
        from lifecycle_facts import current

        self.without_upstream()
        f = self.f.f
        posted = self.sync(self.manifest(self.observation()))
        original = f.view()['documents']['receipt']
        with closing(purchases.connect(f.path)) as db, db:
            schema(db)
        f.save('payment',[{'付款单商品数量':7,'实际金额':1.09}])

        view = lc.tracking_snapshot(f.path, f.h, fulfillment=True, trace=True)
        self.assertEqual(view['status'], '已收齐')
        self.assertEqual(view['documents']['receipt']['version'], posted['version'])
        self.assertEqual(view['documents']['receipt']['digest'], original['digest'])
        self.assertEqual(view['fulfillment_facts']['receipt']['quantity'], '5')
        self.assertEqual(view['fulfillment_facts']['purchase']['source'], 'PO1')
        self.assertFalse(view['health']['payment'])
        self.assertEqual(view['retained_receipt']['current_payment_version'],
                         view['retained_receipt']['payment_version']+1)

        records = project(f.path, f.root/'order-index.sqlite3',
                          {'platform_tracking':True, '_fulfillment':True})
        record = next(record for record in records if record['number'] == f.h['number'])
        self.assertEqual(record['status'], '已结束')
        self.assertEqual(record['platform_tracking']['ax_numbers'], ['PO1'])
        self.assertTrue(record['platform_tracking']['receipt_needs_review'])
        self.assertFalse(record['platform_tracking']['linked_purchase'])
        self.assertEqual(record['fulfilment_facts']['receipt']['quantity'], '5')

        with closing(purchases.connect(f.path)) as db, db:
            self.assertIsNone(current(db,f.h,'receipt'))
            from jst_order_store import record_allocation_round
            record_allocation_round(db,f.h,'new-allocation')
        self.assertNotIn('retained_receipt', lc.tracking_snapshot(f.path, f.h))

    def test_short_received_and_repeat_after_lost_ack_no_new_version_or_original_changes(self):
        before = self.f.f.old_tables()
        old = self.f.f.view()['documents']
        m = self.manifest(self.observation())
        first = self.sync(m)
        self.assertEqual(first['version'], 1)
        second = self.sync(m)
        self.assertFalse(second['changed'])
        self.assertEqual(second['version'], 1)
        view = self.f.f.view()
        self.assertEqual(view['documents']['payment'], old['payment'])
        self.assertEqual(view['documents']['return'], old['return'])
        self.assertEqual(self.f.f.old_tables(), before)
        p = view['documents']['receipt']['payload']
        self.assertEqual(p['rows'][0]['base_quantity'], '5')
        self.assertEqual(p['rows'][0]['difference'], '-2')
        self.assertEqual(p['raw_rows'][0]['sources'][0]['row'], 5)
        self.assertIsNone(p['raw_rows'][0]['document_date'])
        self.assertEqual(len(p['files']), 3)
        for f in p['files']:
            with closing(purchases.connect(self.f.f.path)) as db:
                self.assertIsNotNone(db.execute('SELECT content FROM lifecycle_files WHERE sha=?', (f['sha'],)).fetchone())

    def test_real_zero_is_kept_null_blank_missing_and_mixed_status_never_become_zero(self):
        self.assertEqual(self.prepare(self.manifest(self.observation('0', '0')))['plans'][0]['payload']['rows'][0]['base_quantity'], '0')
        for kind in ('blank', 'null', 'missing', 'duplicate', 'mixed', 'unit', 'order', 'amount'):
            with self.subTest(kind=kind):
                o = self.observation()
                if kind == 'blank': o['rows'][0]['receivedQuantity'] = ''
                if kind == 'null': o['rows'][0]['receivedQuantity'] = None
                if kind == 'missing': o['rows'] = []
                if kind == 'duplicate': o['rows'] *= 2
                if kind == 'mixed': o['rows'][0]['status'] = '待提交'
                if kind == 'unit': o['rows'][0]['unit'] = ''
                if kind == 'order': o['rows'][0]['orderId'] = 'OTHER'
                if kind == 'amount': o['rows'][0]['amount'] = '1'
                with self.assertRaises(ValueError): self.prepare(self.manifest(o))
        self.assertFalse(self.f.f.view()['present']['receipt'])

    def test_payment_change_rejected_and_concurrent_update_at_commit_uses_original_lock_guard(self):
        m = self.manifest(self.observation())
        plan = self.prepare(m)
        self.f.f.save('payment', [{'付款单商品数量': 8, '实际金额': .99}])
        with self.assertRaises(wr.Conflict): lc.commit(self.f.f.path, plan)
        with self.assertRaisesRegex(ValueError, '付款单已更新'): self.prepare(m)
        self.assertFalse(self.f.f.view()['present']['receipt'])

    def test_manual_receipt_and_other_observation_not_overwritten(self):
        m = self.manifest(self.observation())
        plan = self.prepare(m)
        self.f.f.save('receipt', [{'实际收货数量': 3}])
        old = self.f.f.view()['documents']['receipt']
        with self.assertRaises(wr.Conflict): lc.commit(self.f.f.path, plan)
        with self.assertRaisesRegex(ValueError, '已有人工收货'): self.sync(m)
        self.assertEqual(self.f.f.view()['documents']['receipt'], old)

    def test_correction_preserves_original_receipt_and_interrupted_acknowledgement(self):
        import order_amendments as corrections
        from aoxiang_receipt_scope import assess, formal_receipt_exists

        path, head = self.f.f.path, self.f.f.h
        manifest = self.manifest(self.observation())
        original = self.sync(manifest)
        source = self.f.root / 'package-index.json'
        atomic_json(source, {k: self.package[k] for k in (
            'id','package_file','package_sha256','plan_file','plan_sha256')})
        basis = self.p['basis']
        record = {'id': self.p['id'], 'scope': {'orderId':'PO1'}, 'basis': basis,
                  'manifest': manifest, 'state':'READY'}
        sku = self.p['rows'][0]['sku']
        snapshot = corrections.read(path,head,'receipt')
        plan = corrections.prepare(path,head,'receipt',snapshot['token'],[
            {'action':'set','sku':sku,'quantity':'4','amount':'0.56'}],
            '隔离经办','按原收货记录修正实收数量')
        lc.commit(path,plan['write'])
        amended = self.f.f.view()['documents']['receipt']
        self.assertEqual(amended['version'],2)
        self.assertIsNone(amended['payload']['raw_rows'][0]['document_date'])
        self.assertEqual(amended['payload']['raw_rows'][0]['document_number'],'PO1')
        self.assertEqual(amended['payload']['raw_rows'][0]['base_quantity'],'4')
        self.assertEqual(receipts.existing_receipt(path,head,source,record)['version'],original['version'])

        snapshot = corrections.read(path,head,'payment')
        plan = corrections.prepare(path,head,'payment',snapshot['token'],[
            {'action':'set','sku':sku,'quantity':'8','amount':'1.20'}],
            '隔离经办','核对付款后更正数量')
        lc.commit(path,plan['write'])
        states = assess(path,[{'key':'p','basis':basis}])
        self.assertFalse(states['p']['eligible'])
        self.assertTrue(states['p']['retain_receipt'])
        self.assertTrue(formal_receipt_exists(path,basis))
        confirmed = {**record,'state':'SYNCED','hostReceipt':original}
        retained = receipts.existing_receipt(path,head,source,confirmed)
        receipts.verify_acknowledgement(confirmed, record, retained)
        self.assertEqual(len(lc.history(path,head,'receipt')),2)

    def test_changed_files_and_cancel_do_not_write_formal_receipt(self):
        m = self.manifest(self.observation())
        plan = self.prepare(m)
        event = threading.Event(); event.set()
        with self.assertRaises(Cancelled): self.sync(m, cancel=event)
        with Path(plan['files'][1]['path']).open('ab') as stream: stream.write(b'changed')
        with self.assertRaisesRegex(ValueError, '原件已变化'): self.prepare(m)
        with self.assertRaisesRegex(ValueError, '原文件在预览后变化'): lc.commit(self.f.f.path, plan)
        self.assertFalse(self.f.f.view()['present']['receipt'])


if __name__ == '__main__':
    unittest.main()
