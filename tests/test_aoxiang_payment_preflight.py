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
