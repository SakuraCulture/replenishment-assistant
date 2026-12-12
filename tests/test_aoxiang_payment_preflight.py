"""Local-only procurement preflight and unchanged final payment validation."""
import hashlib
import sqlite3
import sys
import threading
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tests")]
import test_lifecycle as fixture
from test_aoxiang_purchase import config
import archive_orders
import jst_cancellation
import jst_order_store
import order_lifecycle as lc
import operations_flow
from aoxiang_purchase import preflight_payment, freeze_payment, PaymentPreparationError
from runtime_support import Cancelled


class PaymentPreflight(unittest.TestCase):
    def setUp(self):
        self.f = fixture.LifecycleTests()
        self.f.setUp()
        self.addCleanup(self.f.tearDown)
        self.suppliers = {"山东仓": "ZXC2025", "河北仓": "2078246"}

    def paid(self, modern=False):
        self.f.save("return")
        if modern:
            operations_flow.adopt(self.f.path, [self.f.h])
        self.f.save("payment", [{"付款单商品数量": 7, "实际金额": .99}])

    def check_error(self, code, **kw):
        with self.assertRaises(PaymentPreparationError) as caught:
            preflight_payment(self.f.path, self.f.h, **kw)
        self.assertEqual(caught.exception.code, code)
        self.assertEqual(caught.exception.details["head"]["number"], self.f.h["number"])
        return caught.exception

    def test_missing_payment_explains_exact_order_and_next_step(self):
        error = self.check_error("PAYMENT_MISSING")
        self.assertIn("付款核对", str(error))
        self.assertIn(self.f.h["number"], str(error))
        self.assertIsNone(error.details["payment"])

    def test_saved_actual_payment_works_without_upstream(self):
        self.f.save("payment", [{"付款单商品数量": 7, "实际金额": .99}])
        current = self.f.view()["documents"]["payment"]
        self.assertTrue(current["payload"]["pending"])
        chosen = preflight_payment(self.f.path, self.f.h, require_quantity=True)
        self.assertEqual(chosen["payment"]["version"], 1)
        plan = freeze_payment(self.f.path, self.f.h, config(), self.suppliers, expected_payment=chosen["payment"])
        self.assertEqual(plan["total_quantity"], "7")
        self.assertEqual(plan["payment"], current)

    def cancelled_order(self, successor=None):
        head = self.f.h
        with closing(self.f.work.connect()) as db, db:
            lc.flow.schema(db)
            db.execute('INSERT INTO lifecycle_routes VALUES(?,?,2)', (head['oid'], head['revision']))
            jst_cancellation.record(db, dict(
                stage='CANCELLED', internal='QA-OLD-INTERNAL', gid='QA-OLD-GENERATION',
                online='QA-OLD-ONLINE', payload={'head': head}))
            if successor:
                db.execute('UPDATE jst_cancellations SET successor=?,release=? WHERE online=?',
                           (successor, lc.wr.dumps({'head': head}), 'QA-OLD-ONLINE'))
        return head

    def review_correction(self, head):
        with closing(sqlite3.connect(self.f.path)) as db:
            stamp = jst_cancellation.review_context(db, head)['stamp']
        return jst_cancellation.save_review(
            self.f.path, head, stamp, 'correct', '测试核对人', '原单取消记录和本轮实付凭据')

    def test_cancelled_correction_tracks_current_payment_and_does_not_send_staff_upstream(self):
        import daily_batch
        from business_flow import home_projection
        from fulfillment_data import display_group
        self.f.save('payment', [{'付款单商品数量': 5, '实际金额': 10}])
        head = self.cancelled_order('QA-SUCCESSOR')
        self.f.save('payment', [{'付款单商品数量': 7, '实际金额': 12.25}])
        def project():
            rows = daily_batch.project(self.f.path, self.f.path.parent/'test-cache.db',
                                       {'platform_tracking':True, 'search': head['number']})
            return next(r for r in rows if r['number']==head['number'])
        hold = project()
        self.assertEqual((hold['status'],hold['next']),('待付款','payment'))
        self.assertTrue(hold.get('cancelled_payment_hold'))
        self.assertFalse(home_projection([hold],[])['production']['allocation'])
        self.review_correction(head)
        approved = project()
        self.assertEqual((approved['status'],approved['next']),('待建采购','payment'))
        self.assertTrue(approved['reviewed_payment'])
        self.assertFalse(approved['present']['return'] or approved['present']['operations'])
        self.assertFalse(display_group(approved,'payment','payment_check'))
        self.assertFalse(display_group(approved,'payment','attention'))
        self.assertEqual(home_projection([approved],[])['production']['purchase'],[approved])
        self.f.save('payment', [{'付款单商品数量': 6, '实际金额': 12.25}])
        self.assertTrue(project()['cancelled_payment_hold'])

    def test_review_and_preview_use_saved_correction_with_unconfirmed_successor(self):
        self.f.save('payment', [{'付款单商品数量': 5, '实际金额': 10}])
        head = self.cancelled_order('QA-SUCCESSOR')
        self.f.save('payment', [{'付款单商品数量': 7, '实际金额': 12.25}])
        with closing(sqlite3.connect(self.f.path)) as db:
            doc = lc.current(db, head, 'payment')
            self.assertEqual((doc['version'], doc['payload']['pending']), (2, True))
            self.assertEqual(jst_cancellation.read(db,head)['payment_version'], 1)
            self.assertIsNone(lc.current(db, head, 'return'))
            self.assertIsNone(lc.current(db, head, 'operations'))
            self.assertIsNone(jst_order_store.active(db, head))
            self.assertIsNone(jst_cancellation.orders.read_warehouse_order(db, head))
        with self.assertRaisesRegex(PaymentPreparationError, '付款待重新核对'):
            preflight_payment(self.f.path, head, require_quantity=True)
        approved = self.review_correction(head)
        self.assertEqual((approved['payment_version'], approved['payment_digest']), (2, doc['digest']))
        self.assertEqual(approved['execution_online'], 'QA-SUCCESSOR')
        self.assertEqual(self.review_correction(head)['id'], approved['id'])

        chosen = preflight_payment(self.f.path, head, require_quantity=True)['payment']
        self.assertEqual(chosen['cancellation_review'],
                         {'cancelled': 'QA-OLD-ONLINE', 'execution': 'QA-SUCCESSOR', 'review': approved['id']})
        plan = freeze_payment(self.f.path, head, config(), self.suppliers, expected_payment=chosen)
        self.assertEqual((plan['total_quantity'], plan['payment_total_amount']), ('7', '12.25'))
        self.assertEqual(plan['payment'], doc)
        self.assertEqual(len(lc.history(self.f.path, head, 'payment')), 2)

    def test_review_correction_names_missing_paid_fields(self):
        head = self.cancelled_order('QA-SUCCESSOR')
        with self.assertRaisesRegex(ValueError, '尚无已确认付款单'):
            self.review_correction(head)
        self.f.save('payment', [{'付款单商品数量': None, '实际金额': 12}])
        with self.assertRaisesRegex(ValueError, '0001.*实付数量'):
            self.review_correction(head)
        self.f.save('payment', [{'付款单商品数量': 7, '实际金额': 12}])
        with closing(self.f.work.connect()) as db, db:
            doc = lc.current(db, head, 'payment')
            payload = doc['payload']
            # A retained historical version can have an incomplete amount.
            for key in ('rows', 'raw_rows'):
                payload[key][0]['amount'] = None
            db.execute('UPDATE lifecycle_versions SET payload=?,digest=? WHERE oid=? AND warehouse=? AND stage=? AND version=?',
                       (lc.wr.dumps(payload), lc.fingerprint(payload), head['oid'], head['warehouse'], 'payment', doc['version']))
        with self.assertRaisesRegex(ValueError, '0001.*缺少实付金额'):
            self.review_correction(head)
        with closing(sqlite3.connect(self.f.path)) as db:
            self.assertIsNone(jst_cancellation.latest_review(db, 'QA-OLD-ONLINE'))

    def test_platform_matches_saved_payment_with_no_upstream(self):
        from jst_order_payment import existing_payment
        self.f.save('payment', [{'付款单商品数量':7,'实际金额':12.25}])
        saved = self.f.view()['documents']['payment']
        self.assertTrue(saved['payload']['pending'])
        comparison = existing_payment({'internal':'QA-JST','file':{'sha':'isolated'},'totals':{'freight':'0'},
            'rows':[{'sku':'0001','quantity':'7','amount':'12.25','currency':'CNY'}]}, saved)
        self.assertEqual((comparison['version'],comparison['changed_skus']), (1,0))

    def test_real_blank_quantity_keeps_payment_out_of_purchase(self):
        self.f.save("payment", [{"付款单商品数量": None, "实际金额": .99}])
        error = self.check_error("PAYMENT_PENDING")
        self.assertIn("0001", str(error))
        self.assertEqual(error.details["payment"]["version"], 1)

    def test_comparison_only_row_is_outside_paid_sku_scope(self):
        self.paid()
        with closing(sqlite3.connect(self.f.path)) as db, db:
            doc = lc.current(db, self.f.h, "payment")["payload"]
            doc["pending"] = True
            doc["rows"].append({"sku": "comparison-only", "quantity_origin": "missing", "base_quantity": None, "amount": None})
            db.execute("UPDATE lifecycle_versions SET payload=?,digest=? WHERE stage='payment'",
                       (lc.wr.dumps(doc), lc.fingerprint(doc)))
        plan = freeze_payment(self.f.path, self.f.h, config(), self.suppliers)
        self.assertEqual([r["sku"] for r in plan["rows"]], ["0001"])

    def test_legacy_valid_payment_remains_valid_and_returns_only_identity(self):
        self.paid()
        before = self.f.view()
        result = preflight_payment(self.f.path, self.f.h)
        self.assertEqual(result["flow_version"], 1)
        self.assertEqual(result["payment"], {k: before["documents"]["payment"][k] for k in ("version", "digest")})
        self.assertNotIn("rows", result)
        self.assertEqual(self.f.view(), before)
        plan = freeze_payment(self.f.path, self.f.h, config(), self.suppliers)
        self.assertEqual(plan["total_quantity"], "7")
        self.assertEqual(plan["total_amount"], "0.98")

    def test_no_signed_result_or_receipt_snapshot_on_normal_preflight(self):
        self.paid(modern=True)
        with patch("order_lifecycle.snapshot", side_effect=AssertionError("large snapshot should wait for freeze")):
            result = preflight_payment(self.f.path, self.f.h)
        self.assertEqual(result["flow_version"], 2)

    def test_calendar_age_does_not_expire_payment(self):
        self.paid()
        with closing(sqlite3.connect(self.f.path)) as db, db:
            db.execute("UPDATE lifecycle_versions SET saved='2000-01-01T00:00:00+08:00'")
        self.assertTrue(preflight_payment(self.f.path, self.f.h))
        self.assertEqual(freeze_payment(self.f.path, self.f.h, config(), self.suppliers)["total_quantity"], "7")

    def test_return_and_operations_changes_use_the_same_paid_version(self):
        self.paid(modern=True)
        paid = preflight_payment(self.f.path, self.f.h)["payment"]
        self.f.save("operations", [{"门店确认数量": 3}])
        self.assertEqual(preflight_payment(self.f.path, self.f.h)["payment"], paid)
        self.f.save("return", [{"门店确认数量": 9}])
        self.assertEqual(preflight_payment(self.f.path, self.f.h)["payment"], paid)
        self.assertEqual(freeze_payment(self.f.path, self.f.h, config(), self.suppliers)["total_quantity"], "7")

    def test_adding_operations_keeps_the_paid_version(self):
        self.paid()
        before = preflight_payment(self.f.path, self.f.h)
        operations_flow.adopt(self.f.path, [self.f.h])
        after = preflight_payment(self.f.path, self.f.h)
        self.assertEqual((before["flow_version"], after["flow_version"]), (1, 2))
        self.assertEqual(before["payment"], after["payment"])

    def test_preflight_does_not_authorize_stale_freeze_after_payment_change(self):
        self.paid()
        token = preflight_payment(self.f.path, self.f.h)["payment"]
        self.f.save("payment", [{"付款单商品数量": 9, "实际金额": 12}])
        with self.assertRaises(PaymentPreparationError) as caught:
            freeze_payment(self.f.path, self.f.h, config(), self.suppliers, expected_payment=token)
        self.assertEqual(caught.exception.code, "PAYMENT_SELECTION_CHANGED")

    def test_preflight_and_error_paths_do_not_write_database(self):
        self.paid()
        before = hashlib.sha256(self.f.path.read_bytes()).hexdigest()
        with closing(sqlite3.connect(self.f.path)) as db:
            db.execute("BEGIN")
            before_changes = db.total_changes
            preflight_payment(self.f.path, self.f.h, db=db)
            self.assertEqual(db.total_changes, before_changes)
        self.assertEqual(hashlib.sha256(self.f.path.read_bytes()).hexdigest(), before)
        self.f.save("payment", [{"付款单商品数量": None}])
        before = hashlib.sha256(self.f.path.read_bytes()).hexdigest()
        self.check_error("PAYMENT_PENDING")
        self.assertEqual(hashlib.sha256(self.f.path.read_bytes()).hexdigest(), before)

    def test_cancelled_and_deleted_source_still_block(self):
        self.paid()
        cancel = threading.Event(); cancel.set()
        with self.assertRaises(Cancelled):
            preflight_payment(self.f.path, self.f.h, cancel=cancel)
        archive_orders.change(self.f.path, self.f.h, True)
        with self.assertRaisesRegex(lc.wr.Conflict, "回收站|可见性|删除"):
            preflight_payment(self.f.path, self.f.h)

    def test_missing_database_is_not_created(self):
        target = self.f.root / "missing.sqlite3"
        with self.assertRaises(sqlite3.OperationalError):
            preflight_payment(target, self.f.h)
        self.assertFalse(target.exists())

    def test_original_snapshot_integrity_errors_are_not_relabelled(self):
        self.paid()
        with closing(sqlite3.connect(self.f.path)) as db, db:
            db.execute("UPDATE lifecycle_versions SET digest='bad' WHERE stage='payment'")
        with self.assertRaisesRegex(ValueError, "快照校验失败") as caught:
            preflight_payment(self.f.path, self.f.h)
        self.assertNotIsInstance(caught.exception, PaymentPreparationError)

    def test_new_route_without_operations_can_use_confirmed_payment(self):
        self.f.save("return")
        with closing(sqlite3.connect(self.f.path)) as db, db:
            operations_flow.schema(db)
            db.execute("INSERT INTO lifecycle_routes VALUES(?,?,2)", (self.f.h["oid"], self.f.h["revision"]))
        self.f.save("payment")
        result = preflight_payment(self.f.path, self.f.h, require_quantity=True)
        self.assertEqual(result["payment"]["version"], 1)
        self.assertEqual(result["flow_version"], 2)

    def test_schema_one_payment_keeps_original_health_semantics(self):
        self.paid()
        with closing(sqlite3.connect(self.f.path)) as db, db:
            doc = lc.current(db, self.f.h, "payment")
            doc["payload"]["schema"] = 1
            # Historical schema-1 health deliberately did not use dependency tokens.
            doc["payload"]["basis"]["dependencies"] = {}
            db.execute("UPDATE lifecycle_versions SET payload=?,digest=? WHERE stage='payment'",
                       (lc.wr.dumps(doc["payload"]), lc.fingerprint(doc["payload"])))
        self.assertTrue(self.f.view()["health"]["payment"])
        self.assertTrue(preflight_payment(self.f.path, self.f.h))

    def test_complete_legacy_feedback_uses_canonical_completeness_check(self):
        with closing(sqlite3.connect(self.f.path)) as db, db:
            db.execute("CREATE TABLE merchant_feedback(oid TEXT,revision INTEGER,version INTEGER,saved TEXT,payload TEXT)")
            db.execute("INSERT INTO merchant_feedback VALUES(?,?,?,?,?)", (self.f.h["oid"], 1, 1, lc.wr.now(), lc.wr.dumps({"values": {"0001": 5}, "warehouses": {}})))
        self.f.save("payment", [{"付款单商品数量": 7, "实际金额": .99}])
        self.assertTrue(preflight_payment(self.f.path, self.f.h))
        self.assertEqual(freeze_payment(self.f.path, self.f.h, config(), self.suppliers)["total_quantity"], "7")


if __name__ == "__main__":
    unittest.main(verbosity=2)
