# -*- coding: utf-8 -*-
"""Isolated regression & feature test suite for GoPro Store Bot upgrade.

Uses strictly temporary directories, simulated local HTTP suppliers, and Flask
test_client(). Never writes to protected production files or calls external APIs.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import py_compile
import shutil
import sqlite3
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List

from flask import Flask

os.environ.setdefault("GOPRO_ENCRYPTION_KEY", "test-only-encryption-key-not-for-prod")
os.environ.setdefault("GOPRO_ALLOW_LOCAL_HTTP", "1")

from gopro_ext import initialize_extensions
from gopro_ext.exported_api import create_exported_api_blueprint
from gopro_ext.security import (
    EncryptionNotConfiguredError,
    decrypt_secret,
    encrypt_secret,
    is_encryption_key_configured,
    redact_secrets,
    sign_webhook_payload,
    validate_external_url,
    verify_webhook_signature,
)
from gopro_ext.supplier_adapters import UnsupportedSupplierProtocolError, get_adapter_for_supplier


REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROTECTED_FILES = [
    "store_data.json",
    "admins.json",
    "resellers.json",
    "coupons.json",
    "user_roles.json",
    "shop_bot.sqlite3",
]


def _file_sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


class MockSupplierState:
    """Thread-safe simulated external supplier server state."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.balance = 1000.0
        self.product_price = 400.0
        self.product_available = True
        self.mode = "ok"  # ok | timeout | insufficient | unavailable | fail_confirmed
        self.orders_received: List[Dict[str, Any]] = []
        self.reconcile_status = "completed"


def start_mock_supplier(state: MockSupplierState):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def _send(self, code: int, payload: Dict[str, Any]):
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _auth_ok(self) -> bool:
            return self.headers.get("Authorization") == "Bearer sup_secret_123"

        def do_GET(self):
            if not self._auth_ok():
                self._send(401, {"error": "unauthorized"})
                return
            if self.path.startswith("/v1/balance"):
                self._send(200, {"balance": state.balance, "currency": "EGP"})
                return
            if self.path.startswith("/v1/products/"):
                pid = self.path.split("/")[-1]
                if pid == "canva_1y":
                    self._send(200, {
                        "id": "canva_1y",
                        "name": "Canva Pro 1 Year",
                        "price": state.product_price,
                        "currency": "EGP",
                        "available": state.product_available,
                    })
                else:
                    self._send(404, {"error": "not found"})
                return
            if self.path.startswith("/v1/products"):
                self._send(200, {
                    "products": [
                        {"id": "canva_1y", "name": "Canva Pro 1 Year", "price": state.product_price, "available": state.product_available},
                        {"id": "extra_99", "name": "Unwanted Item 99", "price": 99.0, "available": True},
                    ]
                })
                return
            if self.path.startswith("/v1/orders/"):
                oid = self.path.split("/")[-1]
                self._send(200, {
                    "order_id": oid,
                    "status": state.reconcile_status,
                    "cost": state.product_price,
                    "delivery": "CANVA-INVITE-RECONCILED",
                })
                return
            self._send(404, {"error": "unknown"})

        def do_POST(self):
            if not self._auth_ok():
                self._send(401, {"error": "unauthorized"})
                return
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            if self.path == "/v1/orders":
                if state.mode == "timeout":
                    time.sleep(3.5)
                    self._send(200, {"order_id": "LATE-1", "status": "completed"})
                    return
                if state.mode == "insufficient":
                    self._send(402, {"error": "insufficient balance"})
                    return
                if state.mode == "unavailable":
                    self._send(400, {"error": "product out of stock"})
                    return
                if state.mode == "fail_confirmed":
                    self._send(200, {"status": "failed", "error": "rejected"})
                    return
                with state.lock:
                    state.orders_received.append(body)
                    state.balance -= state.product_price
                    ext_id = f"SUP-ORD-{len(state.orders_received)}"
                self._send(200, {
                    "order_id": ext_id,
                    "status": "completed",
                    "cost": state.product_price,
                    "delivery": f"KEY-{ext_id}",
                })
                return
            self._send(404, {"error": "unknown"})

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, f"http://127.0.0.1:{srv.server_port}"


class GoProUpgradeTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.baseline_hashes = {f: _file_sha256(os.path.join(REPO_ROOT, f)) for f in PROTECTED_FILES}
        self.tmpdir = tempfile.TemporaryDirectory()
        self.ext_db = os.path.join(self.tmpdir.name, "ext.sqlite3")
        self.legacy_db = os.path.join(self.tmpdir.name, "legacy_ro.sqlite3")
        shutil.copyfile(os.path.join(REPO_ROOT, "shop_bot.sqlite3"), self.legacy_db)

        with open(os.path.join(REPO_ROOT, "store_data.json"), "r", encoding="utf-8") as f:
            self.store_data = json.load(f)
        # Ensure test product exists in isolated store copy
        self.store_data["canva_test"] = {
            "name": "Canva Pro Test",
            "available": True,
            "description": "Local controlled description",
            "packages": [
                {
                    "id": "canva_1y",
                    "label": "سنة كاملة",
                    "retail_price": "550ج",
                    "reseller_price": "500ج",
                    "friend_price": "480ج",
                    "requires_email": True,
                    "available": True,
                }
            ],
        }

        self.sent_messages: List[Any] = []
        self.wallet_credits: List[Any] = []

        self.ext = initialize_extensions(
            get_store_data_fn=lambda: self.store_data,
            get_user_roles_fn=lambda: {},
            send_message_fn=lambda uid, txt, **kw: self.sent_messages.append((uid, txt)),
            get_admin_ids_fn=lambda: [999001],
            wallet_credit_fn=lambda uid, amt, desc, ref: self.wallet_credits.append((uid, amt, desc, ref)),
            db_path=self.ext_db,
            legacy_db_path=self.legacy_db,
            # The test exercises supplier failover and successful Telegram
            # delivery; use a deterministic sender instead of a live bot.
            delivery_send_fn=lambda uid, txt: True,
        )

        self.mock_primary_state = MockSupplierState()
        self.mock_primary_srv, self.primary_url = start_mock_supplier(self.mock_primary_state)
        self.mock_backup_state = MockSupplierState()
        self.mock_backup_state.product_price = 420.0
        self.mock_backup_srv, self.backup_url = start_mock_supplier(self.mock_backup_state)

    def tearDown(self) -> None:
        self.mock_primary_srv.shutdown()
        self.mock_primary_srv.server_close()
        self.mock_backup_srv.shutdown()
        self.mock_backup_srv.server_close()
        self.tmpdir.cleanup()
        for f in PROTECTED_FILES:
            self.assertEqual(
                self.baseline_hashes[f],
                _file_sha256(os.path.join(REPO_ROOT, f)),
                f"Protected file {f} was modified during tests!",
            )

    def _create_supplier(self, name: str, url: str, timeout_s: int = 3) -> int:
        return self.ext.fulfillment.create_supplier(
            name=name,
            base_url=url,
            auth_type="bearer",
            api_secret="sup_secret_123",
            payment_model="prepaid_wallet",
            low_balance_threshold=200.0,
            timeout_seconds=timeout_s,
            max_retries=0,
            endpoints={
                "test": {"method": "GET", "path": "/v1/balance"},
                "balance": {"method": "GET", "path": "/v1/balance"},
                "products_list": {"method": "GET", "path": "/v1/products", "items_path": "products"},
                "product_details": {"method": "GET", "path": "/v1/products/{selector_value}"},
                "create_order": {"method": "POST", "path": "/v1/orders"},
                "order_status": {"method": "GET", "path": "/v1/orders/{external_order_id}"},
            },
            request_mapping={
                "product_id": "{selector_value}",
                "quantity": "{quantity}",
                "email": "{customer_email}",
                "idempotency_key": "{idempotency_key}",
            },
            response_mapping={
                "external_order_id_path": "order_id",
                "status_path": "status",
                "cost_path": "cost",
                "delivery_path": "delivery",
            },
        )

    def test_security_ssrf_encryption_and_webhooks(self):
        enc = encrypt_secret("super_secret_token_999")
        self.assertEqual(decrypt_secret(enc), "super_secret_token_999")
        self.assertNotIn("super_secret_token_999", redact_secrets("Bearer super_secret_token_999", ["super_secret_token_999"]))
        with self.assertRaises(ValueError):
            validate_external_url("http://169.254.169.254/latest/meta-data/")
        with self.assertRaises(ValueError):
            validate_external_url("https://192.168.1.10/api")
        with self.assertRaises(ValueError):
            validate_external_url("http://example.com/api", allow_local_http=False)

        body = b'{"event":"order.completed"}'
        ts = int(time.time())
        sig = sign_webhook_payload("whsec_test", ts, body)
        self.assertTrue(verify_webhook_signature("whsec_test", ts, body, sig, now_ts=ts))
        self.assertFalse(verify_webhook_signature("whsec_test", ts - 1000, body, sig, now_ts=ts))

    def test_supplier_priority_swap_and_uniqueness_per_package(self):
        svc = self.ext.fulfillment
        s1 = self._create_supplier("RankPrimary", self.primary_url, timeout_s=3)
        s2 = self._create_supplier("RankBackup", self.backup_url, timeout_s=3)
        def add(supplier, package, rank, selector):
            return svc.create_mapping(supplier_id=supplier, local_product_key="canva_test",
                local_package_id=package, selector_type="product_id",
                external_selector_value=selector, priority=rank)
        m1 = add(s1, "canva_1y", 1, "first")
        m2 = add(s2, "canva_1y", 2, "second")
        other = add(s1, "different_package", 1, "other")
        self.assertTrue(svc.update_mapping(m2, {"priority": 1}))
        self.assertEqual(svc.get_mapping(m1)["priority"], 2)
        self.assertEqual(svc.get_mapping(m2)["priority"], 1)
        self.assertEqual(svc.get_mapping(other)["priority"], 1)
        svc.update_mapping(m2, {"priority": 3})
        self.assertEqual(svc.get_mapping(m2)["priority"], 3)
        with self.assertRaises(ValueError):
            svc.update_mapping(m2, {"priority": 0})
        m3 = add(s1, "canva_1y", 2, "third")
        self.assertEqual(svc.get_mapping(m3)["priority"], 2)
        rows = svc.list_mappings(local_product_key="canva_test", local_package_id="canva_1y")
        self.assertEqual(len({row["priority"] for row in rows}), len(rows))
        self.assertEqual(len(self.mock_primary_state.orders_received), 0)
        self.assertEqual(len(self.mock_backup_state.orders_received), 0)

    def test_supplier_mapping_cost_guardrail_timeout_and_backup_failover(self):
        s1 = self._create_supplier("PrimarySup", self.primary_url, timeout_s=3)
        s2 = self._create_supplier("BackupSup", self.backup_url, timeout_s=3)

        self.assertTrue(self.ext.fulfillment.test_supplier_connection(s1)["ok"])
        disc = self.ext.fulfillment.discover_supplier_products(s1, search="canva")
        self.assertTrue(disc["ok"])
        self.assertEqual(len(disc["items"]), 1)

        # Map ONLY one product without importing extra_99
        m1 = self.ext.fulfillment.create_mapping(
            supplier_id=s1,
            local_product_key="canva_test",
            local_package_id="canva_1y",
            selector_type="product_id",
            external_selector_value="canva_1y",
            priority=1,
            supplier_cost=400.0,
            max_acceptable_cost=450.0,
            min_profit=100.0,
        )
        m2 = self.ext.fulfillment.create_mapping(
            supplier_id=s2,
            local_product_key="canva_test",
            local_package_id="canva_1y",
            selector_type="product_id",
            external_selector_value="canva_1y",
            priority=2,
            supplier_cost=420.0,
            max_acceptable_cost=450.0,
            min_profit=100.0,
        )
        self.assertEqual(len(self.ext.fulfillment.list_mappings()), 2)

        # Preview without placing order
        prev = self.ext.fulfillment.preview_mapping(m1)
        self.assertTrue(prev["ok"])
        self.assertEqual(prev["margin"], 150.0)
        self.assertEqual(len(self.mock_primary_state.orders_received), 0)

        # Unpaid order MUST NOT fulfill
        unpaid_id = self.ext.fulfillment.create_order_record(
            order_ref="ORD-UNPAID", source="telegram", local_product_key="canva_test",
            local_package_id="canva_1y", product_name="Canva", package_name="1Y",
            quantity=1, selling_price=550.0, payment_status="awaiting_payment", customer_user_id=101,
        )
        self.assertFalse(self.ext.fulfillment.fulfill_order(unpaid_id)["ok"])
        self.assertEqual(len(self.mock_primary_state.orders_received), 0)

        # Cost increase above limit pauses fulfillment, preserves local price 550
        self.mock_primary_state.product_price = 500.0
        cost_order_id = self.ext.fulfillment.create_order_record(
            order_ref="ORD-COST", source="telegram", local_product_key="canva_test",
            local_package_id="canva_1y", product_name="Canva", package_name="1Y",
            quantity=1, selling_price=550.0, payment_status="payment_confirmed", customer_user_id=101,
        )
        cost_res = self.ext.fulfillment.fulfill_order(cost_order_id)
        self.assertEqual(cost_res["status"], "requires_admin_attention")
        self.assertEqual(self.store_data["canva_test"]["packages"][0]["retail_price"], "550ج")
        self.mock_primary_state.product_price = 400.0

        # Confirmed pre-execution failure fails over safely to BackupSup
        self.mock_primary_state.mode = "insufficient"
        failover_id = self.ext.fulfillment.create_order_record(
            order_ref="ORD-FAILOVER", source="telegram", local_product_key="canva_test",
            local_package_id="canva_1y", product_name="Canva", package_name="1Y",
            quantity=1, selling_price=550.0, payment_status="payment_confirmed", customer_user_id=101,
        )
        fo_res = self.ext.fulfillment.fulfill_order(failover_id)
        self.assertTrue(fo_res["ok"], f"Expected safe failover to BackupSup, got: {fo_res!r}")
        self.assertEqual(fo_res["supplier_id"], s2)
        self.assertEqual(len(self.mock_backup_state.orders_received), 1)

        # Ambiguous timeout MUST NOT fail over to BackupSup!
        self.mock_primary_state.mode = "timeout"
        to_id = self.ext.fulfillment.create_order_record(
            order_ref="ORD-TIMEOUT", source="telegram", local_product_key="canva_test",
            local_package_id="canva_1y", product_name="Canva", package_name="1Y",
            quantity=1, selling_price=550.0, payment_status="payment_confirmed", customer_user_id=101,
        )
        to_res = self.ext.fulfillment.fulfill_order(to_id)
        self.assertEqual(to_res["status"], "supplier_outcome_unknown")
        self.assertEqual(len(self.mock_backup_state.orders_received), 1)
        # Reconcile uncertain order
        rec = self.ext.fulfillment.reconcile_order(to_id)
        self.assertTrue(rec["ok"])
        self.assertEqual(rec["status"], "completed")

        # Unsupported protocol reports clearly
        with self.assertRaises(UnsupportedSupplierProtocolError):
            get_adapter_for_supplier({"adapter_type": "soap_proprietary", "base_url": self.primary_url}, lambda x: x)

        # Disconnecting mapping preserves local product
        self.assertTrue(self.ext.fulfillment.delete_mapping(m2))
        self.assertIn("canva_test", self.store_data)

    def test_exported_api_auth_permissions_idempotency_and_concurrency(self):
        s1 = self._create_supplier("ApiSup", self.primary_url)
        self.ext.fulfillment.create_mapping(
            supplier_id=s1, local_product_key="canva_test", local_package_id="canva_1y",
            selector_type="product_id", external_selector_value="canva_1y", supplier_cost=400.0,
        )
        created = self.ext.exported_api.create_client(
            client_name="PartnerBot", payment_policy="prepaid", initial_balance=500.0, rate_limit_per_min=30,
        )
        api_key = created["api_key"]
        cid = created["client_id"]
        self.ext.exported_api.set_product_permission(
            client_id=cid, local_product_key="canva_test", local_package_id="canva_1y", custom_price=450.0, enabled=True,
        )

        app = Flask("test_api")
        app.register_blueprint(create_exported_api_blueprint(self.ext.exported_api))
        client = app.test_client()
        hdrs = {"Authorization": f"Bearer {api_key}"}

        # Invalid auth
        self.assertEqual(client.get("/api/v1/products").status_code, 401)
        # Authorized catalog shows ONLY authorized product at custom price 450
        r_prods = client.get("/api/v1/products", headers=hdrs)
        self.assertEqual(r_prods.status_code, 200)
        self.assertEqual(len(r_prods.get_json()["products"]), 1)
        self.assertEqual(r_prods.get_json()["products"][0]["variants"][0]["price"], 450.0)

        # Unauthorized product rejected
        r_unauth = client.post(
            "/api/v1/orders",
            headers={**hdrs, "Idempotency-Key": "k-unauth"},
            json={"product_id": "chatgpt", "package_id": "plus_shared", "quantity": 1},
        )
        self.assertEqual(r_unauth.status_code, 403)

        # Concurrent order placement with balance 500 and price 450 -> ONLY ONE succeeds!
        results: List[int] = []
        def _place(idx: int):
            with app.test_client() as c:
                resp = c.post(
                    "/api/v1/orders",
                    headers={**hdrs, "Idempotency-Key": f"concurrent-{idx}"},
                    json={"product_id": "canva_test", "package_id": "canva_1y", "quantity": 1, "customer_email": "a@b.com"},
                )
                results.append(resp.status_code)

        t1 = threading.Thread(target=_place, args=(1,))
        t2 = threading.Thread(target=_place, args=(2,))
        t1.start(); t2.start(); t1.join(); t2.join()
        self.assertEqual(sorted(results), [201, 402])

        # Idempotent replay does NOT double-debit
        r_bal = client.get("/api/v1/balance", headers=hdrs)
        self.assertEqual(r_bal.get_json()["balance"], 50.0)

        # Revocation blocks access immediately
        self.ext.exported_api.revoke_client(cid)
        self.assertEqual(client.get("/api/v1/balance", headers=hdrs).status_code, 403)

    def test_analytics_referrals_discounts_and_reward_preservation(self):
        # Analytics unique user counting
        day1 = datetime.datetime(2026, 11, 1, 10, 0, tzinfo=datetime.timezone.utc)
        day2 = datetime.datetime(2026, 11, 2, 10, 0, tzinfo=datetime.timezone.utc)
        self.ext.analytics.record_user_event(7001, username="alice", now_dt=day1)
        self.ext.analytics.record_user_event(7001, username="alice", now_dt=day1)
        self.ext.analytics.record_user_event(7002, username="bob", now_dt=day2)
        m = self.ext.analytics.get_metrics(now_dt=day2)
        self.assertEqual(m["new_users_today"], 1)
        self.assertEqual(m["new_users_this_month"], 2)
        self.assertEqual(m["daily_active_users"], 1)
        self.assertEqual(m["monthly_active_users"], 2)

        # Referral attribution safeguards
        code = self.ext.referrals.get_or_create_referral_code(7001)
        self.assertFalse(self.ext.referrals.register_referral_start(referred_user_id=7001, ref_code=code, is_existing_user=False)[0])  # self-referral
        self.assertFalse(self.ext.referrals.register_referral_start(referred_user_id=7002, ref_code=code, is_existing_user=True)[0])   # existing user
        self.assertTrue(self.ext.referrals.register_referral_start(referred_user_id=8001, ref_code=code, is_existing_user=False)[0])
        self.assertFalse(self.ext.referrals.register_referral_start(referred_user_id=8001, ref_code=code, is_existing_user=False)[0])  # duplicate

        # Fixed discount campaign & non-destructive checkout application
        camp_disc = self.ext.referrals.create_campaign(
            name="خصم 50ج", required_referrals=1, reward_type="fixed_discount",
            target_product_key="canva_test", target_package_id="canva_1y", fixed_discount=50.0,
        )
        ok_claim, _, _ = self.ext.referrals.claim_reward(7001, camp_disc)
        self.assertTrue(ok_claim)
        # Second duplicate claim blocked
        self.assertFalse(self.ext.referrals.claim_reward(7001, camp_disc)[0])

        avail_discs = self.ext.referrals.get_available_discounts_for_order(7001, "canva_test", "canva_1y")
        self.assertEqual(len(avail_discs), 1)
        ok_res, disc_amt, _ = self.ext.referrals.reserve_discount_for_request(avail_discs[0]["id"], 7001, 555, 550.0)
        self.assertTrue(ok_res)
        self.assertEqual(disc_amt, 50.0)
        self.ext.referrals.consume_reserved_discount(555, "ORD-555")
        self.assertEqual(len(self.ext.referrals.get_available_discounts_for_order(7001, "canva_test", "canva_1y")), 0)

        # Supplier-funded free reward failure preserves entitlement
        s1 = self._create_supplier("RefSup", self.primary_url)
        self.ext.fulfillment.create_mapping(
            supplier_id=s1, local_product_key="canva_test", local_package_id="canva_1y",
            selector_type="product_id", external_selector_value="canva_1y", supplier_cost=400.0,
        )
        self.mock_primary_state.mode = "insufficient"
        camp_free = self.ext.referrals.create_campaign(
            name="Canva Free", required_referrals=1, reward_type="free_subscription",
            target_product_key="canva_test", target_package_id="canva_1y",
            auto_fulfill=True, allow_paid_supplier_auto_fulfill=True,
        )
        ok_free, _, info_free = self.ext.referrals.claim_reward(7001, camp_free)
        self.assertFalse(ok_free)
        self.assertEqual(info_free["status"], "failed_preserved")

    def test_syntax_and_additional_api_referral_security(self):
        # 1. Compile all source files to ensure zero syntax errors
        py_files = [
            os.path.join(REPO_ROOT, "main.py"),
            os.path.join(REPO_ROOT, "keep_alive.py"),
        ]
        ext_dir = os.path.join(REPO_ROOT, "gopro_ext")
        for fname in os.listdir(ext_dir):
            if fname.endswith(".py"):
                py_files.append(os.path.join(ext_dir, fname))
        for p in py_files:
            py_compile.compile(p, doraise=True)

        # 2. Exported API: idempotent replay, order ownership, HTTPS, rate limit, manual policy
        s1 = self._create_supplier("ExtraApiSup", self.primary_url)
        self.ext.fulfillment.create_mapping(
            supplier_id=s1, local_product_key="canva_test", local_package_id="canva_1y",
            selector_type="product_id", external_selector_value="canva_1y", supplier_cost=400.0,
        )
        c1 = self.ext.exported_api.create_client(
            client_name="ClientOne", payment_policy="prepaid", initial_balance=1000.0, rate_limit_per_min=5,
        )
        c2 = self.ext.exported_api.create_client(
            client_name="ClientTwo", payment_policy="manual", initial_balance=0.0, rate_limit_per_min=10,
        )
        self.ext.exported_api.set_product_permission(
            client_id=c1["client_id"], local_product_key="canva_test", local_package_id="canva_1y", custom_price=450.0,
        )
        self.ext.exported_api.set_product_permission(
            client_id=c2["client_id"], local_product_key="canva_test", local_package_id="canva_1y", custom_price=450.0,
        )

        app = Flask("test_extra_api")
        app.register_blueprint(create_exported_api_blueprint(self.ext.exported_api))
        client = app.test_client()
        h1 = {"Authorization": f"Bearer {c1['api_key']}"}
        h2 = {"Authorization": f"Bearer {c2['api_key']}"}

        # Idempotent replay does NOT double charge
        r1 = client.post(
            "/api/v1/orders",
            headers={**h1, "Idempotency-Key": "idem-same-key"},
            json={"product_id": "canva_test", "package_id": "canva_1y", "quantity": 1, "customer_email": "x@y.com"},
        )
        self.assertEqual(r1.status_code, 201)
        ord_ref = r1.get_json()["order_id"]

        r2 = client.post(
            "/api/v1/orders",
            headers={**h1, "Idempotency-Key": "idem-same-key"},
            json={"product_id": "canva_test", "package_id": "canva_1y", "quantity": 1, "customer_email": "x@y.com"},
        )
        self.assertEqual(r2.status_code, 200)
        self.assertTrue(r2.get_json().get("idempotent_replay"))
        self.assertEqual(client.get("/api/v1/balance", headers=h1).get_json()["balance"], 550.0)

        # Cross-client order ownership isolation
        self.assertEqual(client.get(f"/api/v1/orders/{ord_ref}", headers=h2).status_code, 404)

        # Manual payment policy does NOT auto-fulfill
        r_man = client.post(
            "/api/v1/orders",
            headers={**h2, "Idempotency-Key": "manual-1"},
            json={"product_id": "canva_test", "package_id": "canva_1y", "quantity": 1, "customer_email": "m@y.com"},
        )
        self.assertEqual(r_man.status_code, 201)
        self.assertEqual(r_man.get_json()["payment_status"], "awaiting_payment")
        self.assertEqual(r_man.get_json()["status"], "awaiting_payment")

        # HTTPS enforcement
        os.environ["GOPRO_REQUIRE_HTTPS"] = "1"
        try:
            self.assertEqual(client.get("/api/v1/balance", headers=h1).status_code, 403)
            self.assertEqual(
                client.get("/api/v1/balance", headers={**h1, "X-Forwarded-Proto": "https"}).status_code,
                200,
            )
        finally:
            os.environ["GOPRO_REQUIRE_HTTPS"] = "0"

        # Rate limit enforcement (limit=5, already made >=4 requests above)
        statuses = [client.get("/api/v1/balance", headers=h1).status_code for _ in range(4)]
        self.assertIn(429, statuses)

        # 3. Percentage discount cap, stacking policy, expired/disabled campaigns, concurrent claim
        code = self.ext.referrals.get_or_create_referral_code(9001)
        self.ext.referrals.register_referral_start(referred_user_id=9002, ref_code=code, is_existing_user=False)

        expired_camp = self.ext.referrals.create_campaign(
            name="Expired", required_referrals=1, reward_type="fixed_discount",
            target_product_key="canva_test", target_package_id="canva_1y", fixed_discount=50.0,
            expires_at="2020-01-01T00:00:00+00:00",
        )
        self.assertFalse(self.ext.referrals.claim_reward(9001, expired_camp)[0])

        disabled_camp = self.ext.referrals.create_campaign(
            name="Disabled", required_referrals=1, reward_type="fixed_discount",
            target_product_key="canva_test", target_package_id="canva_1y", fixed_discount=50.0,
            enabled=False,
        )
        self.assertFalse(self.ext.referrals.claim_reward(9001, disabled_camp)[0])

        pct_camp = self.ext.referrals.create_campaign(
            name="30% Max 100", required_referrals=1, reward_type="percentage_discount",
            target_product_key="canva_test", target_package_id="canva_1y",
            percentage_discount=30.0, max_discount=100.0, allow_stacking=False,
        )
        claim_results: List[bool] = []
        def _claim():
            ok, _, _ = self.ext.referrals.claim_reward(9001, pct_camp)
            claim_results.append(ok)

        tc1 = threading.Thread(target=_claim)
        tc2 = threading.Thread(target=_claim)
        tc1.start(); tc2.start(); tc1.join(); tc2.join()
        self.assertEqual(sorted(claim_results), [False, True])

        # Stacking blocked when has_coupon=True
        self.assertEqual(len(self.ext.referrals.get_available_discounts_for_order(9001, "canva_test", "canva_1y", has_coupon=True)), 0)
        discs = self.ext.referrals.get_available_discounts_for_order(9001, "canva_test", "canva_1y", has_coupon=False)
        self.assertEqual(len(discs), 1)
        # 30% of 550 = 165, capped at max_discount 100
        self.assertEqual(self.ext.referrals.calculate_discount_amount(discs[0], 550.0), 100.0)

    def test_missing_encryption_key_disables_only_affected_features(self):
        # Create an encrypted supplier while key IS configured
        s1 = self._create_supplier("EncryptedSup", self.primary_url)
        self.ext.fulfillment.create_mapping(
            supplier_id=s1, local_product_key="canva_test", local_package_id="canva_1y",
            selector_type="product_id", external_selector_value="canva_1y", supplier_cost=400.0,
        )

        prev_key = os.environ.pop("GOPRO_ENCRYPTION_KEY", None)
        try:
            self.assertFalse(is_encryption_key_configured())
            with self.assertRaises(EncryptionNotConfiguredError):
                encrypt_secret("secret_value")
            with self.assertRaises(EncryptionNotConfiguredError):
                self._create_supplier("NewEncryptedSup", self.primary_url)

            # Weak placeholder key is also rejected (no insecure default)
            os.environ["GOPRO_ENCRYPTION_KEY"] = "changeme"
            self.assertFalse(is_encryption_key_configured())
            os.environ.pop("GOPRO_ENCRYPTION_KEY", None)

            # Affected supplier fulfillment fails gracefully without crashing
            res_test = self.ext.fulfillment.test_supplier_connection(s1)
            self.assertFalse(res_test["ok"])
            self.assertEqual(res_test["status"], "disabled_no_encryption_key")

            oid = self.ext.fulfillment.create_order_record(
                order_ref="ORD-NOKEY", source="telegram", local_product_key="canva_test",
                local_package_id="canva_1y", product_name="Canva", package_name="1Y",
                quantity=1, selling_price=550.0, payment_status="payment_confirmed", customer_user_id=101,
            )
            res_ful = self.ext.fulfillment.fulfill_order(oid)
            self.assertFalse(res_ful["ok"])
            self.assertEqual(res_ful["status"], "requires_admin_attention")

            # Unaffected features (analytics, referrals, non-webhook API clients) keep working
            self.ext.analytics.record_user_event(6001, username="unaffected")
            self.assertGreaterEqual(self.ext.analytics.get_metrics()["total_unique_users"], 1)
            code = self.ext.referrals.get_or_create_referral_code(6001)
            self.assertTrue(len(code) >= 6)
            cli = self.ext.exported_api.create_client(client_name="NoWebhookClient", payment_policy="prepaid", initial_balance=100.0)
            self.assertIn("api_key", cli)
        finally:
            if prev_key is not None:
                os.environ["GOPRO_ENCRYPTION_KEY"] = prev_key

    def test_central_wallet_and_self_service_customer_api(self):
        # 1. Central wallet: accounting vs actual funds, negative balance prevention, default auto-funding disabled
        w0 = self.ext.central_wallet.get_wallet()
        self.assertEqual(w0["auto_funding_enabled"], 0)
        ok_neg, _, _ = self.ext.central_wallet.adjust_balance(amount=-100.0, bucket="actual", description="bad")
        self.assertFalse(ok_neg)

        ok_acc, w1, _ = self.ext.central_wallet.adjust_balance(amount=2000.0, bucket="accounting", description="accounting seed")
        self.assertTrue(ok_acc)
        self.assertEqual(w1["accounting_balance"], 2000.0)
        self.assertEqual(w1["actual_available_funds"], 0.0)

        ok_act, w2, _ = self.ext.central_wallet.adjust_balance(amount=1000.0, bucket="actual", description="actual funds")
        self.assertTrue(ok_act)
        self.assertEqual(w2["actual_available_funds"], 1000.0)

        s1 = self._create_supplier("WalletSup", self.primary_url)
        sup_row = self.ext.fulfillment.get_supplier(s1)
        # Auto-funding blocked by default
        can_fund, _ = self.ext.central_wallet.can_auto_fund(sup_row, 200.0, action="order")
        self.assertFalse(can_fund)

        # Enable global & supplier auto-funding + check daily/topup limits & unsupported topup capability
        self.ext.central_wallet.update_settings({"auto_funding_enabled": True, "daily_spend_limit": 800.0, "max_auto_topup_amount": 300.0, "min_profit_margin": 50.0})
        self.ext.fulfillment.update_supplier(s1, {"funding_mode": "auto_topup", "auto_funding_allowed": True, "max_auto_topup": 300.0})
        sup_row = self.ext.fulfillment.get_supplier(s1)
        # Supplier mock has no topup endpoint -> must reject unsupported auto_topup cleanly
        can_top, reason_top = self.ext.central_wallet.can_auto_fund(sup_row, 200.0, action="topup")
        self.assertFalse(can_top)
        self.assertIn("لا تدعم", reason_top)

        # Switch to auto_per_order and verify spending limit + profit summary
        self.ext.fulfillment.update_supplier(s1, {"funding_mode": "auto_per_order"})
        sup_row = self.ext.fulfillment.get_supplier(s1)
        self.assertTrue(self.ext.central_wallet.can_auto_fund(sup_row, 400.0, action="order")[0])
        self.assertFalse(self.ext.central_wallet.can_auto_fund(sup_row, 900.0, action="order")[0])  # > daily_spend_limit 800

        # Duplicate spend idempotency check
        self.ext.central_wallet.record_supplier_spend(supplier_id=s1, order_ref="ORD-SP-1", cost=400.0, funding_mode="auto_per_order", idempotency_key="spend-ORD-SP-1")
        self.ext.central_wallet.record_supplier_spend(supplier_id=s1, order_ref="ORD-SP-1", cost=400.0, funding_mode="auto_per_order", idempotency_key="spend-ORD-SP-1")
        self.assertEqual(self.ext.central_wallet.get_wallet()["actual_available_funds"], 600.0)

        # 2. Self-service customer API: registration (auto & manual), topup approval, key rotation preserving balance/orders, refund
        self.ext.fulfillment.create_mapping(
            supplier_id=s1, local_product_key="canva_test", local_package_id="canva_1y",
            selector_type="product_id", external_selector_value="canva_1y", supplier_cost=400.0,
        )
        # Manual approval mode first
        self.ext.exported_api.update_api_controls(self_service_api_enabled=True, approval_mode="manual")
        ok_m, _, res_m = self.ext.exported_api.register_self_service_client(50001, "ManualUser")
        self.assertTrue(ok_m)
        self.assertEqual(res_m["approval_status"], "pending")
        self.assertIsNone(res_m["api_key"])
        approved_res = self.ext.exported_api.approve_client(res_m["client_id"])
        self.assertIsNotNone(approved_res["api_key"])

        # Auto approval mode for second customer
        self.ext.exported_api.update_api_controls(self_service_api_enabled=True, approval_mode="auto")
        ok_a, _, res_a = self.ext.exported_api.register_self_service_client(50002, "AutoUser")
        self.assertTrue(ok_a)
        key1 = res_a["api_key"]
        cid_a = res_a["client_id"]

        # Manual topup request + admin approval
        ok_t, _, top_info = self.ext.exported_api.create_topup_request(50002, 1000.0)
        self.assertTrue(ok_t)
        self.ext.exported_api.submit_topup_receipt(top_info["topup_id"], "file_id_123")
        app_t, _, _ = self.ext.exported_api.approve_topup_request(top_info["topup_id"], admin_id=999001)
        self.assertTrue(app_t)
        # Duplicate topup approval blocked
        self.assertFalse(self.ext.exported_api.approve_topup_request(top_info["topup_id"], admin_id=999001)[0])

        # Apply 10% client discount, min balance 100, daily limit 2
        self.ext.exported_api.update_client_settings(cid_a, {"discount_percent": 10.0, "min_balance_required": 100.0, "daily_order_limit": 2})

        app = Flask("test_self_service")
        app.register_blueprint(create_exported_api_blueprint(self.ext.exported_api))
        client = app.test_client()

        # Order with key1: 550 * 0.90 = 495
        r_ord = client.post(
            "/api/v1/orders",
            headers={"Authorization": f"Bearer {key1}", "Idempotency-Key": "self-ord-1"},
            json={"product_id": "canva_test", "package_id": "canva_1y", "quantity": 1, "customer_email": "self@example.com"},
        )
        self.assertEqual(r_ord.status_code, 201)
        self.assertEqual(r_ord.get_json()["total_price"], 495.0)
        ord_ref = r_ord.get_json()["order_id"]

        # Rotate key -> old key immediately invalid, new key works & preserves balance/orders
        ok_rot, _, rot_data = self.ext.exported_api.customer_rotate_key(50002)
        self.assertTrue(ok_rot)
        key2 = rot_data["api_key"]
        self.assertEqual(client.get("/api/v1/balance", headers={"Authorization": f"Bearer {key1}"}).status_code, 401)
        r_bal2 = client.get("/api/v1/balance", headers={"Authorization": f"Bearer {key2}"})
        self.assertEqual(r_bal2.status_code, 200)
        self.assertEqual(r_bal2.get_json()["balance"], 505.0)
        self.assertEqual(client.get(f"/api/v1/orders/{ord_ref}", headers={"Authorization": f"Bearer {key2}"}).status_code, 200)

        # Profit summary reflects completed order (495 - 400 = 95)
        prof = self.ext.central_wallet.get_profit_summary()
        self.assertGreaterEqual(prof["total_net_profit"], 95.0)

        # Atomic refund restores balance once without duplicate refund
        ord_row = self.ext.fulfillment.get_order_by_ref(ord_ref)
        ref1 = self.ext.fulfillment.admin_mark_refunded(ord_row["id"], 999001, "refund test")
        self.assertTrue(ref1["ok"])
        ref2 = self.ext.fulfillment.admin_mark_refunded(ord_row["id"], 999001, "dup refund")
        self.assertFalse(ref2["ok"])
        self.assertEqual(self.ext.exported_api.get_client(cid_a)["balance"], 1000.0)

        # Revoke customer key -> blocked
        self.assertTrue(self.ext.exported_api.customer_revoke_key(50002)[0])
        self.assertEqual(client.get("/api/v1/balance", headers={"Authorization": f"Bearer {key2}"}).status_code, 403)


if __name__ == "__main__":
    unittest.main()
