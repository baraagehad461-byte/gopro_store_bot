# -*- coding: utf-8 -*-
"""Exported versioned HTTP REST API (``/api/v1``) and API client management."""

from __future__ import annotations

import json
import os
import secrets
import threading
import time
from collections import defaultdict, deque
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

from flask import Blueprint, jsonify, request

from .fulfillment import FulfillmentEngine
from .security import (
    encrypt_secret,
    generate_api_key,
    generate_webhook_secret,
    hash_api_key,
    mask_secret,
    validate_external_url,
    verify_api_key,
)
from .storage import ExtensionsStorage, utc_now_iso


class ExportedAPIService:
    """Manages external API clients, permissions, balances, rate limits, and orders."""

    def __init__(
        self,
        storage: ExtensionsStorage,
        fulfillment: FulfillmentEngine,
        get_store_data_fn: Callable[[], Dict[str, Any]],
        parse_price_fn: Optional[Callable[[str], Any]] = None,
    ) -> None:
        self.storage = storage
        self.fulfillment = fulfillment
        self.get_store_data_fn = get_store_data_fn
        self.parse_price_fn = parse_price_fn
        self._rate_lock = threading.Lock()
        self._rate_windows: Dict[int, Deque[float]] = defaultdict(deque)

    def _parse_amount(self, val: Any) -> float:
        if isinstance(val, (int, float)):
            return float(val)
        raw = str(val or "0")
        if self.parse_price_fn:
            parsed = self.parse_price_fn(raw)
            return float(parsed) if parsed is not None else 0.0
        digits = "".join(ch for ch in raw if ch.isdigit() or ch == ".")
        return float(digits) if digits else 0.0

    # ------------------------------------------------------------------
    # Client Credentials & Permissions Management
    # ------------------------------------------------------------------
    def create_client(
        self,
        *,
        client_name: str,
        reseller_user_id: Optional[int] = None,
        payment_policy: str = "prepaid",
        initial_balance: float = 0.0,
        currency: str = "EGP",
        credit_limit: float = 0.0,
        rate_limit_per_min: int = 60,
        allow_all_products: bool = False,
        allowed_operations: Optional[List[str]] = None,
        webhook_url: str = "",
        actor_id: Any = "system",
    ) -> Dict[str, Any]:
        clean_webhook = validate_external_url(webhook_url) if webhook_url else ""
        raw_key, key_prefix, key_hash = generate_api_key()
        webhook_secret = generate_webhook_secret() if clean_webhook else ""
        enc_wh_secret = encrypt_secret(webhook_secret) if webhook_secret else ""
        ops = allowed_operations or ["list_products", "get_product", "get_balance", "create_order", "get_order"]
        now = utc_now_iso()

        with self.storage.immediate_transaction() as conn:
            cursor = conn.execute(
                """
                INSERT INTO api_clients (
                    client_name, reseller_user_id, key_prefix, api_key_hash,
                    payment_policy, balance, currency, credit_limit, rate_limit_per_min,
                    allowed_operations_json, allow_all_products, webhook_url,
                    encrypted_webhook_secret, enabled, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                """,
                (
                    client_name.strip(),
                    int(reseller_user_id) if reseller_user_id else None,
                    key_prefix,
                    key_hash,
                    payment_policy.strip().lower(),
                    float(initial_balance),
                    currency.strip().upper() or "EGP",
                    float(credit_limit),
                    max(1, int(rate_limit_per_min)),
                    json.dumps(ops, ensure_ascii=False),
                    1 if allow_all_products else 0,
                    clean_webhook,
                    enc_wh_secret,
                    now,
                    now,
                ),
            )
            client_id = int(cursor.lastrowid)
            if float(initial_balance) != 0.0:
                conn.execute(
                    """
                    INSERT INTO api_client_transactions (client_id, trans_type, amount, balance_after, description, created_at)
                    VALUES (?, 'initial_deposit', ?, ?, 'رصيد افتتاحي لحساب API', ?)
                    """,
                    (client_id, float(initial_balance), float(initial_balance), now),
                )

        self.storage.add_audit_log(
            "admin", actor_id, "api_client_created", "api_client", client_id,
            details={"client_name": client_name, "key_prefix": key_prefix},
        )
        return {
            "client_id": client_id,
            "api_key": raw_key,
            "key_prefix": key_prefix,
            "webhook_secret": webhook_secret,
        }

    def rotate_client_key(self, client_id: int, actor_id: Any = "system") -> Optional[Dict[str, str]]:
        client = self.get_client(client_id)
        if not client:
            return None
        raw_key, key_prefix, key_hash = generate_api_key()
        now = utc_now_iso()
        with self.storage.connection() as conn:
            conn.execute(
                """
                UPDATE api_clients
                SET key_prefix = ?, api_key_hash = ?, revoked_at = '', enabled = 1, updated_at = ?
                WHERE id = ?
                """,
                (key_prefix, key_hash, now, client_id),
            )
        self.storage.add_audit_log("admin", actor_id, "api_key_rotated", "api_client", client_id, details={"key_prefix": key_prefix})
        return {"api_key": raw_key, "key_prefix": key_prefix}

    def revoke_client(self, client_id: int, actor_id: Any = "system") -> bool:
        now = utc_now_iso()
        with self.storage.connection() as conn:
            cur = conn.execute(
                "UPDATE api_clients SET enabled = 0, revoked_at = ?, updated_at = ? WHERE id = ?",
                (now, now, client_id),
            )
        if cur.rowcount:
            self.storage.add_audit_log("admin", actor_id, "api_client_revoked", "api_client", client_id)
            return True
        return False

    def toggle_client(self, client_id: int, enabled: bool, actor_id: Any = "system") -> bool:
        with self.storage.connection() as conn:
            cur = conn.execute(
                "UPDATE api_clients SET enabled = ?, revoked_at = ?, updated_at = ? WHERE id = ?",
                (1 if enabled else 0, "" if enabled else utc_now_iso(), utc_now_iso(), client_id),
            )
        if cur.rowcount:
            self.storage.add_audit_log("admin", actor_id, "api_client_toggled", "api_client", client_id, details={"enabled": enabled})
            return True
        return False

    def update_client_settings(self, client_id: int, fields: Dict[str, Any], actor_id: Any = "system") -> bool:
        allowed = {"payment_policy", "credit_limit", "rate_limit_per_min", "allow_all_products", "client_name"}
        updates: Dict[str, Any] = {}
        for k, v in fields.items():
            if k in allowed:
                updates[k] = v
        if "allowed_operations" in fields:
            updates["allowed_operations_json"] = json.dumps(fields["allowed_operations"], ensure_ascii=False)
        if "webhook_url" in fields:
            wh = str(fields["webhook_url"] or "").strip()
            updates["webhook_url"] = validate_external_url(wh) if wh else ""
        if not updates:
            return True
        updates["updated_at"] = utc_now_iso()
        sql = ", ".join(f"{k} = ?" for k in updates.keys())
        with self.storage.connection() as conn:
            cur = conn.execute(f"UPDATE api_clients SET {sql} WHERE id = ?", tuple(list(updates.values()) + [client_id]))
        if cur.rowcount:
            self.storage.add_audit_log("admin", actor_id, "api_client_updated", "api_client", client_id, details={"keys": list(updates.keys())})
            return True
        return False

    def set_product_permission(
        self,
        *,
        client_id: int,
        local_product_key: str,
        local_package_id: str = "*",
        custom_price: Optional[float] = None,
        enabled: bool = True,
        actor_id: Any = "system",
    ) -> None:
        now = utc_now_iso()
        with self.storage.connection() as conn:
            conn.execute(
                """
                INSERT INTO api_client_permissions (
                    client_id, local_product_key, local_package_id, custom_price, enabled, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(client_id, local_product_key, local_package_id) DO UPDATE SET
                    custom_price = excluded.custom_price,
                    enabled = excluded.enabled,
                    updated_at = excluded.updated_at
                """,
                (
                    client_id,
                    local_product_key,
                    local_package_id,
                    float(custom_price) if custom_price is not None else None,
                    1 if enabled else 0,
                    now,
                    now,
                ),
            )
        self.storage.add_audit_log(
            "admin", actor_id, "api_permission_set", "api_client", client_id,
            details={"product": local_product_key, "package": local_package_id, "custom_price": custom_price, "enabled": enabled},
        )

    def remove_product_permission(self, client_id: int, local_product_key: str, local_package_id: str = "*") -> bool:
        with self.storage.connection() as conn:
            cur = conn.execute(
                "DELETE FROM api_client_permissions WHERE client_id = ? AND local_product_key = ? AND local_package_id = ?",
                (client_id, local_product_key, local_package_id),
            )
        return cur.rowcount > 0

    def list_client_permissions(self, client_id: int) -> List[Dict[str, Any]]:
        with self.storage.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM api_client_permissions WHERE client_id = ? ORDER BY id ASC",
                (client_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def adjust_client_balance(
        self,
        client_id: int,
        amount: float,
        trans_type: str,
        description: str,
        actor_id: Any = "system",
    ) -> Tuple[bool, float, str]:
        now = utc_now_iso()
        with self.storage.immediate_transaction() as conn:
            row = conn.execute("SELECT balance FROM api_clients WHERE id = ?", (client_id,)).fetchone()
            if not row:
                return False, 0.0, "عميل الـ API غير موجود."
            new_bal = float(row["balance"]) + float(amount)
            if new_bal < 0:
                return False, float(row["balance"]), "لا يمكن أن يصبح الرصيد سالباً."
            conn.execute("UPDATE api_clients SET balance = ?, updated_at = ? WHERE id = ?", (new_bal, now, client_id))
            conn.execute(
                """
                INSERT INTO api_client_transactions (client_id, trans_type, amount, balance_after, description, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (client_id, trans_type, float(amount), new_bal, description, now),
            )
        self.storage.add_audit_log(
            "admin", actor_id, "api_balance_adjusted", "api_client", client_id,
            details={"amount": amount, "balance_after": new_bal, "type": trans_type},
        )
        return True, new_bal, "تم تحديث الرصيد بنجاح."

    def get_client(self, client_id: int) -> Optional[Dict[str, Any]]:
        with self.storage.connection() as conn:
            row = conn.execute("SELECT * FROM api_clients WHERE id = ?", (client_id,)).fetchone()
        if not row:
            return None
        d = dict(row)
        d.pop("api_key_hash", None)
        d.pop("encrypted_webhook_secret", None)
        return d

    def list_clients(self) -> List[Dict[str, Any]]:
        with self.storage.connection() as conn:
            rows = conn.execute("SELECT * FROM api_clients ORDER BY id DESC").fetchall()
        res = []
        for r in rows:
            d = dict(r)
            d.pop("api_key_hash", None)
            d.pop("encrypted_webhook_secret", None)
            res.append(d)
        return res

    def get_client_orders(self, client_id: int, limit: int = 20) -> List[Dict[str, Any]]:
        with self.storage.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM api_orders WHERE api_client_id = ? ORDER BY id DESC LIMIT ?",
                (client_id, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Authentication, Authorization & Rate Limiting
    # ------------------------------------------------------------------
    def authenticate_request(self, raw_key: str, remote_addr: str, endpoint: str) -> Tuple[Optional[Dict[str, Any]], Optional[Tuple[str, str, int]]]:
        if not raw_key:
            self.storage.log_auth_failure("", remote_addr, endpoint, "missing_api_key")
            return None, ("MISSING_API_KEY", "Missing API key in Authorization Bearer or X-API-Key header.", 401)

        key_hash = hash_api_key(raw_key)
        with self.storage.connection() as conn:
            row = conn.execute("SELECT * FROM api_clients WHERE api_key_hash = ?", (key_hash,)).fetchone()
        if not row or not verify_api_key(raw_key, row["api_key_hash"]):
            self.storage.log_auth_failure(raw_key[:10], remote_addr, endpoint, "invalid_api_key")
            return None, ("INVALID_API_KEY", "Invalid API credentials.", 401)

        if not row["enabled"] or row["revoked_at"]:
            self.storage.log_auth_failure(row["key_prefix"], remote_addr, endpoint, "revoked_or_disabled")
            return None, ("CREDENTIAL_REVOKED", "API credential is disabled or revoked.", 403)

        # Sliding-window rate limit check (60 seconds)
        limit = max(1, int(row["rate_limit_per_min"] or 60))
        now_ts = time.monotonic()
        with self._rate_lock:
            dq = self._rate_windows[int(row["id"])]
            while dq and (now_ts - dq[0]) > 60.0:
                dq.popleft()
            if len(dq) >= limit:
                return None, ("RATE_LIMITED", f"Rate limit exceeded ({limit} requests/minute).", 429)
            dq.append(now_ts)

        with self.storage.connection() as conn:
            conn.execute("UPDATE api_clients SET last_used_at = ? WHERE id = ?", (utc_now_iso(), row["id"]))
        return dict(row), None

    @staticmethod
    def operation_allowed(client: Dict[str, Any], op: str) -> bool:
        try:
            ops = json.loads(client.get("allowed_operations_json") or "[]")
        except ValueError:
            ops = []
        return op in ops or "*" in ops

    def _resolve_authorized_package(
        self,
        client: Dict[str, Any],
        product_key: str,
        package_id: str,
    ) -> Tuple[bool, Optional[Dict[str, Any]], Optional[Dict[str, Any]], float]:
        """Check product/package availability and client-level authorization + API price."""
        store = self.get_store_data_fn() or {}
        prod = store.get(product_key)
        if not prod or not prod.get("available", True):
            return False, None, None, 0.0
        pkg = next((p for p in prod.get("packages", []) if p.get("id") == package_id), None)
        if not pkg or not pkg.get("available", True):
            return False, prod, None, 0.0

        # Base price: reseller_price if client linked to reseller or has reseller_price, else retail_price
        if client.get("reseller_user_id") and pkg.get("reseller_price"):
            default_price = self._parse_amount(pkg["reseller_price"])
        else:
            default_price = self._parse_amount(pkg.get("retail_price"))

        perms = self.list_client_permissions(int(client["id"]))
        exact = next((p for p in perms if p["local_product_key"] == product_key and p["local_package_id"] == package_id), None)
        wildcard_pkg = next((p for p in perms if p["local_product_key"] == product_key and p["local_package_id"] == "*"), None)

        if exact is not None:
            if not exact["enabled"]:
                return False, prod, pkg, 0.0
            price = float(exact["custom_price"]) if exact["custom_price"] is not None else default_price
            return True, prod, pkg, price

        if wildcard_pkg is not None:
            if not wildcard_pkg["enabled"]:
                return False, prod, pkg, 0.0
            price = float(wildcard_pkg["custom_price"]) if wildcard_pkg["custom_price"] is not None else default_price
            return True, prod, pkg, price

        if client.get("allow_all_products"):
            return True, prod, pkg, default_price

        return False, prod, pkg, 0.0

    def get_authorized_catalog(self, client: Dict[str, Any]) -> List[Dict[str, Any]]:
        store = self.get_store_data_fn() or {}
        catalog: List[Dict[str, Any]] = []
        for prod_key, prod in store.items():
            if not prod.get("available", True):
                continue
            variants: List[Dict[str, Any]] = []
            for pkg in prod.get("packages", []):
                allowed, _, _, unit_price = self._resolve_authorized_package(client, prod_key, pkg["id"])
                if allowed:
                    variants.append(
                        {
                            "package_id": pkg["id"],
                            "label": pkg.get("label", ""),
                            "price": unit_price,
                            "currency": client.get("currency", "EGP"),
                            "requires_email": bool(pkg.get("requires_email", False)),
                            "available": True,
                        }
                    )
            if variants:
                catalog.append(
                    {
                        "product_id": prod_key,
                        "name": prod.get("name", prod_key),
                        "description": prod.get("description", ""),
                        "variants": variants,
                    }
                )
        return catalog

    def place_api_order(
        self,
        *,
        client: Dict[str, Any],
        product_id: str,
        package_id: str,
        quantity: int,
        idempotency_key: str,
        customer_email: str = "",
        customer_phone: str = "",
        customer_ref: str = "",
        custom_fields: Optional[Dict[str, Any]] = None,
    ) -> Tuple[int, Dict[str, Any]]:
        client_id = int(client["id"])
        if not idempotency_key or len(idempotency_key) < 4:
            return 400, {"error": {"code": "MISSING_IDEMPOTENCY_KEY", "message": "Idempotency-Key header or field is required."}}

        if not isinstance(quantity, int) or quantity < 1 or quantity > 1000:
            return 400, {"error": {"code": "INVALID_QUANTITY", "message": "quantity must be an integer between 1 and 1000."}}

        # Idempotent replay check before any debit
        with self.storage.connection() as conn:
            existing = conn.execute(
                "SELECT * FROM api_orders WHERE api_client_id = ? AND idempotency_key = ?",
                (client_id, idempotency_key),
            ).fetchone()
        if existing:
            return 200, self.serialize_order_for_client(dict(existing), idempotent_replay=True)

        allowed, prod, pkg, unit_price = self._resolve_authorized_package(client, product_id, package_id)
        if not prod:
            return 404, {"error": {"code": "PRODUCT_NOT_FOUND", "message": "Product not found or unavailable."}}
        if not pkg:
            return 404, {"error": {"code": "VARIANT_NOT_FOUND", "message": "Product variant/package not found or unavailable."}}
        if not allowed:
            return 403, {"error": {"code": "PRODUCT_NOT_AUTHORIZED", "message": "Your API key is not authorized to purchase this product."}}

        if pkg.get("requires_email") and not customer_email:
            return 400, {"error": {"code": "EMAIL_REQUIRED", "message": "customer_email is required for this product variant."}}

        total_price = round(float(unit_price) * int(quantity), 2)
        order_ref = f"API-{secrets.token_hex(4).upper()}"
        now = utc_now_iso()
        policy = (client.get("payment_policy") or "prepaid").lower()

        # Atomic payment authorization & balance debit
        with self.storage.immediate_transaction() as conn:
            # Double-check idempotency inside lock to prevent race condition
            dup = conn.execute(
                "SELECT * FROM api_orders WHERE api_client_id = ? AND idempotency_key = ?",
                (client_id, idempotency_key),
            ).fetchone()
            if dup:
                return 200, self.serialize_order_for_client(dict(dup), idempotent_replay=True)

            fresh_client = conn.execute("SELECT * FROM api_clients WHERE id = ?", (client_id,)).fetchone()
            if not fresh_client or not fresh_client["enabled"]:
                return 403, {"error": {"code": "CREDENTIAL_REVOKED", "message": "API credential is disabled."}}

            payment_status = "awaiting_payment"
            order_status = "awaiting_payment"

            if policy == "prepaid":
                bal = float(fresh_client["balance"])
                if bal < total_price:
                    return 402, {
                        "error": {
                            "code": "INSUFFICIENT_BALANCE",
                            "message": f"Insufficient client balance ({bal} < {total_price}).",
                        }
                    }
                new_bal = round(bal - total_price, 2)
                conn.execute("UPDATE api_clients SET balance = ?, updated_at = ? WHERE id = ?", (new_bal, now, client_id))
                conn.execute(
                    """
                    INSERT INTO api_client_transactions (
                        client_id, order_ref, trans_type, amount, balance_after, idempotency_key, description, created_at
                    ) VALUES (?, ?, 'order_debit', ?, ?, ?, ?, ?)
                    """,
                    (client_id, order_ref, -total_price, new_bal, idempotency_key, f"خصم طلب API #{order_ref}", now),
                )
                payment_status = "payment_confirmed"
                order_status = "payment_confirmed"
            elif policy == "postpaid":
                bal = float(fresh_client["balance"])
                limit = float(fresh_client["credit_limit"] or 0.0)
                if (bal - total_price) < -limit:
                    return 402, {
                        "error": {
                            "code": "CREDIT_LIMIT_EXCEEDED",
                            "message": "Order exceeds configured postpaid credit limit.",
                        }
                    }
                new_bal = round(bal - total_price, 2)
                conn.execute("UPDATE api_clients SET balance = ?, updated_at = ? WHERE id = ?", (new_bal, now, client_id))
                conn.execute(
                    """
                    INSERT INTO api_client_transactions (
                        client_id, order_ref, trans_type, amount, balance_after, idempotency_key, description, created_at
                    ) VALUES (?, ?, 'postpaid_debit', ?, ?, ?, ?, ?)
                    """,
                    (client_id, order_ref, -total_price, new_bal, idempotency_key, f"خصم آجل طلب API #{order_ref}", now),
                )
                payment_status = "payment_confirmed"
                order_status = "payment_confirmed"
            else:
                # Unverified / manual invoice policy: NEVER auto-fulfill
                payment_status = "awaiting_payment"
                order_status = "awaiting_payment"

            cur = conn.execute(
                """
                INSERT INTO api_orders (
                    order_ref, source, api_client_id, customer_ref, idempotency_key,
                    local_product_key, local_package_id, product_name, package_name,
                    quantity, customer_email, customer_phone, custom_fields_json,
                    selling_price, currency, payment_status, fulfillment_status,
                    order_status, created_at, updated_at
                ) VALUES (?, 'exported_api', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'fulfillment_pending', ?, ?, ?)
                """,
                (
                    order_ref,
                    client_id,
                    customer_ref or "",
                    idempotency_key,
                    product_id,
                    package_id,
                    prod.get("name", product_id),
                    pkg.get("label", package_id),
                    quantity,
                    customer_email,
                    customer_phone,
                    json.dumps(custom_fields or {}, ensure_ascii=False),
                    total_price,
                    client.get("currency", "EGP"),
                    payment_status,
                    order_status,
                    now,
                    now,
                ),
            )
            order_id = int(cur.lastrowid)

        if payment_status == "payment_confirmed":
            self.fulfillment.fulfill_order(order_id)

        final_order = self.fulfillment.get_order(order_id)
        return 201, self.serialize_order_for_client(final_order or {})

    @staticmethod
    def serialize_order_for_client(order: Dict[str, Any], *, idempotent_replay: bool = False) -> Dict[str, Any]:
        """Serialize order for external API clients WITHOUT exposing supplier identity/cost."""
        try:
            delivery = json.loads(order.get("delivery_payload_json") or "{}")
        except ValueError:
            delivery = {}
        payload = {
            "order_id": order.get("order_ref"),
            "product_id": order.get("local_product_key"),
            "package_id": order.get("local_package_id"),
            "quantity": order.get("quantity"),
            "total_price": order.get("selling_price"),
            "currency": order.get("currency", "EGP"),
            "payment_status": order.get("payment_status"),
            "fulfillment_status": order.get("fulfillment_status"),
            "status": order.get("order_status"),
            "customer_ref": order.get("customer_ref", ""),
            "delivery": delivery if order.get("order_status") == "completed" else {},
            "created_at": order.get("created_at"),
            "updated_at": order.get("updated_at"),
            "completed_at": order.get("completed_at") or None,
        }
        if idempotent_replay:
            payload["idempotent_replay"] = True
        return payload


def create_exported_api_blueprint(api_service: ExportedAPIService) -> Blueprint:
    """Create the Flask Blueprint serving versioned ``/api/v1`` endpoints."""
    bp = Blueprint("gopro_api_v1", __name__, url_prefix="/api/v1")

    def _error(code: str, message: str, status: int):
        return jsonify({"error": {"code": code, "message": message}}), status

    def _extract_token() -> str:
        auth = request.headers.get("Authorization", "")
        if auth.lower().startswith("bearer "):
            return auth[7:].strip()
        return (request.headers.get("X-API-Key") or "").strip()

    def _authenticate(required_op: str):
        if os.getenv("GOPRO_REQUIRE_HTTPS", "0") == "1":
            proto = (request.headers.get("X-Forwarded-Proto") or request.scheme or "").lower()
            if not request.is_secure and proto != "https":
                return None, _error("HTTPS_REQUIRED", "HTTPS is required for API requests.", 403)
        raw_key = _extract_token()
        client, err = api_service.authenticate_request(raw_key, request.remote_addr or "", request.path)
        if err:
            return None, _error(err[0], err[1], err[2])
        if not api_service.operation_allowed(client, required_op):
            return None, _error("OPERATION_FORBIDDEN", f"Credential is not authorized for operation '{required_op}'.", 403)
        return client, None

    @bp.route("/products", methods=["GET"])
    def api_list_products():
        client, err_resp = _authenticate("list_products")
        if err_resp:
            return err_resp
        return jsonify({"products": api_service.get_authorized_catalog(client)}), 200

    @bp.route("/products/<product_id>", methods=["GET"])
    def api_get_product(product_id: str):
        client, err_resp = _authenticate("get_product")
        if err_resp:
            return err_resp
        catalog = api_service.get_authorized_catalog(client)
        item = next((p for p in catalog if p["product_id"] == product_id), None)
        if not item:
            return _error("PRODUCT_NOT_FOUND", "Product not found or not authorized.", 404)
        return jsonify({"product": item}), 200

    @bp.route("/balance", methods=["GET"])
    def api_get_balance():
        client, err_resp = _authenticate("get_balance")
        if err_resp:
            return err_resp
        return jsonify(
            {
                "client_name": client["client_name"],
                "payment_policy": client["payment_policy"],
                "balance": client["balance"],
                "credit_limit": client["credit_limit"],
                "currency": client["currency"],
            }
        ), 200

    @bp.route("/orders", methods=["POST"])
    def api_create_order():
        client, err_resp = _authenticate("create_order")
        if err_resp:
            return err_resp
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return _error("INVALID_JSON", "Request body must be a JSON object.", 400)

        product_id = str(data.get("product_id") or "").strip()
        package_id = str(data.get("package_id") or data.get("variant_id") or "").strip()
        if not product_id or not package_id:
            return _error("MISSING_PRODUCT_FIELDS", "product_id and package_id are required.", 400)

        try:
            quantity = int(data.get("quantity", 1))
        except (TypeError, ValueError):
            return _error("INVALID_QUANTITY", "quantity must be a positive integer.", 400)

        idem_key = (request.headers.get("Idempotency-Key") or str(data.get("idempotency_key") or "")).strip()
        status_code, payload = api_service.place_api_order(
            client=client,
            product_id=product_id,
            package_id=package_id,
            quantity=quantity,
            idempotency_key=idem_key,
            customer_email=str(data.get("customer_email") or "").strip(),
            customer_phone=str(data.get("customer_phone") or "").strip(),
            customer_ref=str(data.get("customer_ref") or "").strip(),
            custom_fields=data.get("custom_fields") if isinstance(data.get("custom_fields"), dict) else None,
        )
        return jsonify(payload), status_code

    @bp.route("/orders/<order_id>", methods=["GET"])
    def api_get_order(order_id: str):
        client, err_resp = _authenticate("get_order")
        if err_resp:
            return err_resp
        order = api_service.fulfillment.get_order_by_ref(order_id)
        if not order and order_id.isdigit():
            order = api_service.fulfillment.get_order(int(order_id))
        if not order or order.get("api_client_id") != client["id"]:
            return _error("ORDER_NOT_FOUND", "Order not found.", 404)
        return jsonify(api_service.serialize_order_for_client(order)), 200

    return bp
