# -*- coding: utf-8 -*-
"""Fulfillment engine, supplier management, product mapping, and reconciliation."""

from __future__ import annotations

import datetime
import html
import json
import logging
import re
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from .messages import BotMessages
from .security import (
    EncryptionNotConfiguredError,
    decrypt_secret,
    encrypt_secret,
    mask_secret,
    redact_secrets,
    sign_webhook_payload,
    utc_timestamp,
    validate_external_url,
)
from .storage import ExtensionsStorage, utc_now_iso
from .supplier_adapters import (
    SupplierAPIError,
    UnsupportedSupplierProtocolError,
    get_adapter_for_supplier,
)


DEFAULT_MAPPING_MIN_PROFIT = 50.0


class FulfillmentEngine:
    """Coordinates supplier CRUD, product mappings, order fulfillment, and reconciliation."""

    def __init__(
        self,
        storage: ExtensionsStorage,
        get_store_data_fn: Optional[Callable[[], Dict[str, Any]]] = None,
        parse_price_fn: Optional[Callable[[str], Any]] = None,
        send_message_fn: Optional[Callable[..., Any]] = None,
        get_admin_ids_fn: Optional[Callable[[], List[int]]] = None,
        central_wallet: Any = None,
        delivery_send_fn: Optional[Callable[[int, str], Optional[bool]]] = None,
    ) -> None:
        self.storage = storage
        self.messages = BotMessages(storage)
        self.get_store_data_fn = get_store_data_fn or (lambda: {})
        self.parse_price_fn = parse_price_fn
        self.send_message_fn = send_message_fn
        self.get_admin_ids_fn = get_admin_ids_fn or (lambda: [])
        self.central_wallet = central_wallet
        self.delivery_send_fn = delivery_send_fn
        self.delivery_send_with_copy_fn = None

    # ------------------------------------------------------------------
    # Admin Notification & Webhook Helpers
    # ------------------------------------------------------------------
    def _notify_admins(self, text: str) -> None:
        if not self.send_message_fn:
            return
        for admin_id in self.get_admin_ids_fn():
            try:
                self.send_message_fn(admin_id, text)
            except Exception:
                pass

    @staticmethod
    def _delivery_text(value: Any) -> str:
        if not value:
            return ""
        if isinstance(value, str):
            text = value.strip()
        elif isinstance(value, (dict, list)):
            if isinstance(value, dict) and set(value) == {"result"}:
                return FulfillmentEngine._delivery_text(value["result"])
            text = json.dumps(value, ensure_ascii=False)
        else:
            return ""
        # A delivery may contain a supplied credential. Block requests for the
        # recipient's own secrets and payloads containing administrative keys.
        if re.search(
            r'(?is)(?:request|send|share|enter|provide|أرسل|ارسل|أدخل|ادخل|شارك)'
            r'.{0,60}(?:password|2fa|otp|verification code|كلمة المرور|رمز التحقق|كود التحقق)'
            r'|"(?:api[_ -]?key|access[_ -]?token|bot[_ -]?token|2fa[_ -]?key|otp[_ -]?secret)"\s*:',
            text,
        ):
            return ""
        return text if len(text) <= 3200 else ""

    @staticmethod
    def _supplier_delivery_text(value: Any) -> Tuple[str, str]:
        """Discard unsafe supplier instructions independently of the delivered artifacts."""
        request = re.compile(
            r"(?i)\b(?:request|send|share|enter|provide|submit|upload|type|paste|give|forward|input|log in|sign in)\b"
            r"|أرسل|ارسل|أدخل|ادخل|شارك|زوّد|زود|اكتب|انسخ"
        )
        personal = re.compile(
            r"(?i)password|passcode|\bpin\b|2[ -]?fa|\botp\b|verification code|security code|"
            r"كلمة المرور|كلمة السر|رمز التحقق|كود التحقق|المصادقة الثنائية"
        )
        admin_secret = re.compile(
            r"(?i)(?:\b(?:x[ _-]?)?api[ _-]?key\b|\b(?:access|bot|refresh)[ _-]?token\b|"
            r"\b(?:2fa[ _-]?key|otp[ _-]?secret|client[ _-]?secret)\b)\s*[:=]|"
            r"\bsk_(?:live|test)_[a-z0-9_-]+|\b\d{7,12}:[a-z0-9_-]{30,}\b|"
            r"\bBearer\s+[a-z0-9._-]{16,}"
        )
        artifact = re.compile(
            r"(?i)https?://\S+|(?:code|key|license|serial|رمز التفعيل|كود التفعيل|الكود)\s*[:：]\s*\S+"
            r"|^(?=[a-z0-9_-]*\d)[a-z0-9_-]{4,}$"
        )
        dropped = False
        identified = False

        def clean(item, field=""):
            nonlocal dropped, identified
            if isinstance(item, dict):
                result = {}
                for key, child in item.items():
                    label = re.sub(r"[^a-z0-9]", "", key.lower())
                    if (label.endswith(("apikey", "bottoken", "accesstoken", "refreshtoken", "clientsecret",
                                       "2fakey", "otpsecret")) or admin_secret.search(key)
                            or label in {"secret", "token", "instructions", "instruction", "notes", "note", "status", "orderid",
                                         "cost", "currency", "message"}):
                        dropped = True
                        continue
                    safe = clean(child, label)
                    if safe:
                        result[key] = safe
                return result
            if isinstance(item, list):
                return [safe for child in item if (safe := clean(child, field))]
            if isinstance(item, int) and not isinstance(item, bool):
                if field in {"code", "activationcode", "redeemcode", "licensekey"}:
                    identified = True
                    return str(item)
                return None
            if not isinstance(item, str):
                return None
            kept = []
            parts = re.split(r"[\n\r]+|[;؛]+\s*|(?<=[.!؟])\s+", item)
            for index, part in enumerate(parts):
                part = part.strip()
                if not part:
                    continue
                next_part = parts[index + 1].strip() if index + 1 < len(parts) else ""
                asks_for_secret = request.search(part) and (
                    personal.search(part) or (part.endswith(":") and personal.search(next_part))
                )
                follows_request = index and personal.search(part) and (
                    request.search(parts[index - 1]) and parts[index - 1].rstrip().endswith(":")
                )
                if admin_secret.search(part) or asks_for_secret or follows_request:
                    dropped = True
                    continue
                if artifact.search(part) or field in {
                    "code", "key", "license", "serial", "serialnumber", "serialkey",
                    "activation", "activationcode", "activationcodes", "activationlink",
                    "redeemcode", "redeemlink", "invitelink", "downloadlink", "licensekey",
                    "voucher", "vouchercode", "productkey", "subscriptioncode", "giftcardcode",
                    "accountdetails", "accountinfo", "logindetails", "accessdetails",
                }:
                    identified = True
                kept.append(part)
            return "\n".join(kept)

        if isinstance(value, dict) and set(value) == {"result"}:
            value = value["result"]
        if not value:
            return "", "رد المورد لا يحتوي على بيانات تسليم قابلة للإرسال."
        safe = clean(value)
        if not safe or (dropped and not identified):
            return "", "لم يبقَ كود تفعيل أو رابط صالح بعد استبعاد التعليمات أو الحقول غير الآمنة."
        text = safe if isinstance(safe, str) else json.dumps(safe, ensure_ascii=False)
        if len(text) > 3200:
            return "", "بيانات التسليم تتجاوز الحد المسموح لرسالة Telegram."
        return text, ""

    def send_customer_delivery(self, order_id: int, *, allow_retry: bool = False) -> Dict[str, Any]:
        """Send stored data to the recorded Telegram buyer without calling a supplier."""
        with self.storage.immediate_transaction() as conn:
            row = conn.execute("SELECT * FROM api_orders WHERE id = ?", (order_id,)).fetchone()
            eligible = {"delivery_ready", "delivery_failed"} if allow_retry else {"delivery_ready"}
            if not row or row["source"] != "telegram" or row["order_status"] not in eligible:
                return {"ok": False, "message": "لا توجد رسالة تسليم قابلة للإرسال لهذا الطلب."}
            order = dict(row)
            payload = json.loads(order["delivery_payload_json"])
            raw_delivery = payload.get("result") if isinstance(payload, dict) and "result" in payload else payload
            delivery_text, reason = self._supplier_delivery_text(raw_delivery)
            expected_user = int(order["customer_user_id"] or 0)
            if not delivery_text or expected_user <= 0 or not self.delivery_send_fn:
                reason = reason or ("لا توجد بيانات تسليم محفوظة قابلة للإرسال." if not delivery_text
                                    else "تعذّر إرسال التسليم: معرّف العميل أو مرسل Telegram غير متاح.")
                conn.execute("UPDATE api_orders SET sanitized_error = ? WHERE id = ?", (reason, order_id))
                return {"ok": False, "message": reason}
            conn.execute(
                "UPDATE api_orders SET order_status = 'delivery_sending', updated_at = ? WHERE id = ?",
                (utc_now_iso(), order_id),
            )
        esc = html.escape
        message = (
            "🎉 <b>مبروك! تم تجهيز طلبك بنجاح.</b>\n"
            f"🔢 <b>رقم الطلب:</b> <code>#{esc(order['order_ref'])}</code>\n"
            f"🛍 <b>المنتج:</b> {esc(order['product_name'] or order['local_product_key'])}\n"
            f"📦 <b>الباقة:</b> {esc(order['package_name'] or order['local_package_id'])}\n\n"
            f"📦 <b>بيانات التسليم:</b>\n<code>{esc(delivery_text)}</code>\n\n"
            "احتفظ ببيانات التفعيل لنفسك. "
            + self.messages.render("thanks", "شكراً لتعاملك مع GoPro Store!")
        )
        message = self.messages.render(
            "delivered", message, order_ref=order["order_ref"],
            product_name=order["product_name"] or order["local_product_key"],
            package_name=order["package_name"] or order["local_package_id"],
            price=order["selling_price"], delivery_data=delivery_text,
        )
        if isinstance(payload, dict) and "result" in payload:
            rich = self.storage.get_meta(f"manual_delivery_html.{order_id}")
            escaped = html.escape(delivery_text)
            if rich and f"<code>{escaped}</code>" in message:
                message = message.replace(f"<code>{escaped}</code>", rich, 1)
        try:
            if self.delivery_send_with_copy_fn is not None:
                result = self.delivery_send_with_copy_fn(expected_user, message, delivery_text)
            else:
                result = self.delivery_send_fn(expected_user, message)
        except Exception:
            result = None
        status = "completed" if result is True else ("delivery_failed" if result is False else "delivery_uncertain")
        error = {
            "completed": "",
            "delivery_failed": "رفض Telegram رسالة التسليم. يمكن إعادة الإرسال دون شراء.",
            "delivery_uncertain": "نتيجة إرسال Telegram غير مؤكدة. راجع المحادثة قبل أي تدخل.",
        }[status]
        now = utc_now_iso()
        with self.storage.connection() as conn:
            conn.execute(
                """
                UPDATE api_orders SET order_status = ?, sanitized_error = ?, updated_at = ?,
                    completed_at = CASE WHEN ? = 'completed' THEN ? ELSE completed_at END
                WHERE id = ? AND order_status = 'delivery_sending'
                """,
                (status, error, now, status, now, order_id),
            )
        if error:
            self._notify_admins(f"⚠️ تسليم الطلب <code>#{esc(order['order_ref'])}</code>\n{error}")
        return {"ok": result is True, "status": status, "message": error or "تم تسليم الطلب للعميل."}

    def _complete_supplier_order(
        self, order: Dict[str, Any], attempt_id: int, supplier: Dict[str, Any],
        mapping_id: int, external_id: str, cost: float, delivery: Any, *,
        from_creation: bool = False, delivery_issue: str = "",
    ) -> Dict[str, Any]:
        order_id = order["id"]
        telegram = order["source"] == "telegram"
        error = ""
        if telegram:
            # One safety filter and one delivery contract for every REST supplier.
            delivery, reason = self._supplier_delivery_text(delivery)
            error = "" if delivery else delivery_issue or reason
            payload = json.dumps({"result": delivery}, ensure_ascii=False)
        else:
            payload = json.dumps(delivery if isinstance(delivery, dict) else {"result": delivery}, ensure_ascii=False)
        status = ("delivery_ready" if delivery else "awaiting_delivery") if telegram else "completed"
        now = utc_now_iso()
        margin = float(order["selling_price"]) - cost - float(order.get("fees") or 0.0)
        with self.storage.immediate_transaction() as conn:
            current = conn.execute(
                "SELECT order_status, fulfillment_status FROM api_orders WHERE id = ?", (order_id,),
            ).fetchone()
            expected = ("supplier_dispatching",) if from_creation else ("processing", "supplier_outcome_unknown", "awaiting_delivery")
            if current["order_status"] not in expected:
                return {"ok": True, "status": current["order_status"], "message": "سبق تسجيل نتيجة هذا الطلب."}
            latest = conn.execute(
                "SELECT id FROM fulfillment_attempts WHERE order_id = ? ORDER BY id DESC LIMIT 1", (order_id,),
            ).fetchone()
            if not latest or latest["id"] != attempt_id:
                return {"ok": False, "status": current["order_status"], "message": "تغيرت محاولة التنفيذ أثناء التسوية."}
            first_completion = current["fulfillment_status"] != "completed"
            if not first_completion:
                # Recovery changes delivery only. Never reprice or book a completed purchase.
                conn.execute(
                    """
                    UPDATE api_orders SET order_status = ?, delivery_payload_json = ?,
                        sanitized_error = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (status, payload, error, now, order_id),
                )
                if status == "awaiting_delivery":
                    return {"ok": False, "status": status, "message": error}
            else:
                conn.execute(
                    """
                    UPDATE fulfillment_attempts SET status = 'completed', external_order_id = ?, supplier_cost = ?,
                        response_summary_json = ?, updated_at = ? WHERE id = ?
                    """,
                    (external_id, cost, json.dumps({"delivery_available": bool(delivery)}), now, attempt_id),
                )
                conn.execute(
                    """
                    UPDATE api_orders SET supplier_id = ?, mapping_id = ?, external_order_id = ?, supplier_cost = ?,
                        gross_margin = ?, fulfillment_status = 'completed', order_status = ?, delivery_payload_json = ?,
                        sanitized_error = ?, updated_at = ?, completed_at = ?
                    WHERE id = ?
                    """,
                    (supplier["id"], mapping_id, external_id, cost, margin, status, payload,
                     error, now, now if status == "completed" else "", order_id),
                )
        if first_completion and self.central_wallet is not None:
            self.central_wallet.record_supplier_spend(
                supplier_id=int(supplier["id"]), order_ref=order["order_ref"], cost=cost,
                funding_mode=(supplier.get("funding_mode") or "prepaid_balance").lower(),
                idempotency_key=f"spend-{order['order_ref']}",
            )
        if status == "delivery_ready":
            result = self.send_customer_delivery(order_id)
            return {**result, "external_order_id": external_id, "supplier_id": supplier["id"]}
        if status == "awaiting_delivery":
            self._notify_admins(f"⚠️ الطلب <code>#{html.escape(order['order_ref'])}</code>\n{error}")
        else:
            self.dispatch_client_webhook(order_id, "order.completed")
        return {"ok": True, "status": status, "external_order_id": external_id,
                "supplier_id": supplier["id"], "delivery": delivery, "message": error or "تمت تسوية الطلب."}

    def dispatch_client_webhook(self, order_id: int, event_type: str) -> None:
        """Send signed webhook notification if the order belongs to an API client."""
        import requests

        order = self.get_order(order_id)
        if not order or not order.get("api_client_id"):
            return
        with self.storage.connection() as conn:
            client = conn.execute(
                "SELECT * FROM api_clients WHERE id = ?",
                (order["api_client_id"],),
            ).fetchone()
        if not client or not client["webhook_url"]:
            return

        try:
            target_url = validate_external_url(client["webhook_url"])
        except ValueError as exc:
            with self.storage.connection() as conn:
                conn.execute(
                    """
                    INSERT INTO webhook_deliveries (client_id, order_id, event_type, target_url, status, sanitized_error, created_at)
                    VALUES (?, ?, ?, ?, 'blocked', ?, ?)
                    """,
                    (client["id"], order_id, event_type, client["webhook_url"], str(exc), utc_now_iso()),
                )
            return

        try:
            secret = decrypt_secret(client["encrypted_webhook_secret"] or "")
        except EncryptionNotConfiguredError as exc:
            with self.storage.connection() as conn:
                conn.execute(
                    """
                    INSERT INTO webhook_deliveries (client_id, order_id, event_type, target_url, status, sanitized_error, created_at)
                    VALUES (?, ?, ?, ?, 'disabled_no_encryption_key', ?, ?)
                    """,
                    (client["id"], order_id, event_type, target_url, str(exc)[:250], utc_now_iso()),
                )
            return
        payload = {
            "event": event_type,
            "order_ref": order["order_ref"],
            "order_status": order["order_status"],
            "fulfillment_status": order["fulfillment_status"],
            "payment_status": order["payment_status"],
            "product_key": order["local_product_key"],
            "package_id": order["local_package_id"],
            "quantity": order["quantity"],
            "selling_price": order["selling_price"],
            "currency": order["currency"],
            "delivery": json.loads(order["delivery_payload_json"] or "{}"),
            "timestamp": utc_now_iso(),
        }
        body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        ts = utc_timestamp()
        headers = {
            "Content-Type": "application/json",
            "X-GoPro-Event": event_type,
            "X-GoPro-Timestamp": str(ts),
        }
        if secret:
            headers["X-GoPro-Signature"] = sign_webhook_payload(secret, ts, body_bytes)

        status = "failed"
        http_status: Optional[int] = None
        err_txt = ""
        try:
            resp = requests.post(target_url, data=body_bytes, headers=headers, timeout=10, allow_redirects=False)
            http_status = resp.status_code
            status = "delivered" if 200 <= resp.status_code < 300 else "failed"
            if status != "delivered":
                err_txt = f"HTTP {resp.status_code}"
        except requests.RequestException as exc:
            err_txt = redact_secrets(str(exc), [secret])

        with self.storage.connection() as conn:
            conn.execute(
                """
                INSERT INTO webhook_deliveries (client_id, order_id, event_type, target_url, status, http_status, sanitized_error, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (client["id"], order_id, event_type, target_url, status, http_status, err_txt[:250], utc_now_iso()),
            )

    # ------------------------------------------------------------------
    # Supplier CRUD & Testing
    # ------------------------------------------------------------------
    def create_supplier(
        self,
        *,
        name: str,
        base_url: str,
        adapter_type: str = "generic_rest",
        auth_type: str = "bearer",
        api_secret: str = "",
        extra_auth: str = "",
        auth_header_name: str = "Authorization",
        auth_query_param: str = "api_key",
        payment_model: str = "prepaid_wallet",
        currency: str = "EGP",
        credit_limit: float = 0.0,
        low_balance_threshold: float = 0.0,
        balance_refresh_minutes: int = 15,
        timeout_seconds: int = 20,
        max_retries: int = 1,
        headers: Optional[Dict[str, Any]] = None,
        params: Optional[Dict[str, Any]] = None,
        endpoints: Optional[Dict[str, Any]] = None,
        request_mapping: Optional[Dict[str, Any]] = None,
        response_mapping: Optional[Dict[str, Any]] = None,
        webhook_config: Optional[Dict[str, Any]] = None,
        actor_id: Any = "system",
    ) -> int:
        clean_url = validate_external_url(base_url)
        now = utc_now_iso()
        enc_secret = encrypt_secret(api_secret) if api_secret else ""
        enc_extra = encrypt_secret(extra_auth) if extra_auth else ""

        with self.storage.connection() as conn:
            cursor = conn.execute(
                """
                INSERT INTO suppliers (
                    name, adapter_type, base_url, auth_type, auth_header_name, auth_query_param,
                    encrypted_secret, encrypted_extra_auth, payment_model, currency, credit_limit,
                    low_balance_threshold, balance_refresh_minutes, enabled, status, timeout_seconds,
                    max_retries, headers_json, params_json, endpoints_json, request_mapping_json,
                    response_mapping_json, webhook_config_json, capabilities_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 'untested', ?, ?, ?, ?, ?, ?, ?, ?, '{}', ?, ?)
                """,
                (
                    name.strip(),
                    adapter_type.strip().lower(),
                    clean_url.rstrip("/"),
                    auth_type.strip().lower(),
                    auth_header_name.strip() or "Authorization",
                    auth_query_param.strip() or "api_key",
                    enc_secret,
                    enc_extra,
                    payment_model.strip().lower(),
                    currency.strip().upper() or "EGP",
                    float(credit_limit),
                    float(low_balance_threshold),
                    max(1, int(balance_refresh_minutes)),
                    max(3, min(120, int(timeout_seconds))),
                    max(0, min(5, int(max_retries))),
                    json.dumps(headers or {}, ensure_ascii=False),
                    json.dumps(params or {}, ensure_ascii=False),
                    json.dumps(endpoints or {}, ensure_ascii=False),
                    json.dumps(request_mapping or {}, ensure_ascii=False),
                    json.dumps(response_mapping or {}, ensure_ascii=False),
                    json.dumps(webhook_config or {}, ensure_ascii=False),
                    now,
                    now,
                ),
            )
            supplier_id = int(cursor.lastrowid)

        self.storage.add_audit_log("admin", actor_id, "supplier_created", "supplier", supplier_id, details={"name": name})
        return supplier_id

    def update_supplier(self, supplier_id: int, fields: Dict[str, Any], actor_id: Any = "system") -> bool:
        supplier = self.get_supplier(supplier_id)
        if not supplier:
            return False

        updates: Dict[str, Any] = {}
        if "name" in fields:
            updates["name"] = str(fields["name"]).strip()
        if "adapter_type" in fields:
            updates["adapter_type"] = str(fields["adapter_type"]).strip().lower()
        if "base_url" in fields:
            updates["base_url"] = validate_external_url(str(fields["base_url"])).rstrip("/")
        if "auth_type" in fields:
            updates["auth_type"] = str(fields["auth_type"]).strip().lower()
        if "auth_header_name" in fields:
            updates["auth_header_name"] = str(fields["auth_header_name"]).strip()
        if "auth_query_param" in fields:
            updates["auth_query_param"] = str(fields["auth_query_param"]).strip()
        if "api_secret" in fields and fields["api_secret"]:
            updates["encrypted_secret"] = encrypt_secret(str(fields["api_secret"]))
        if "extra_auth" in fields and fields["extra_auth"]:
            updates["encrypted_extra_auth"] = encrypt_secret(str(fields["extra_auth"]))
        if "payment_model" in fields:
            updates["payment_model"] = str(fields["payment_model"]).strip().lower()
        if "currency" in fields:
            updates["currency"] = str(fields["currency"]).strip().upper()
        if "credit_limit" in fields:
            updates["credit_limit"] = float(fields["credit_limit"])
        if "low_balance_threshold" in fields:
            updates["low_balance_threshold"] = float(fields["low_balance_threshold"])
        if "balance_refresh_minutes" in fields:
            updates["balance_refresh_minutes"] = max(1, int(fields["balance_refresh_minutes"]))
        if "timeout_seconds" in fields:
            updates["timeout_seconds"] = max(3, min(120, int(fields["timeout_seconds"])))
        if "max_retries" in fields:
            updates["max_retries"] = max(0, min(5, int(fields["max_retries"])))
        if "enabled" in fields:
            updates["enabled"] = 1 if fields["enabled"] else 0
        if "funding_mode" in fields:
            updates["funding_mode"] = str(fields["funding_mode"]).strip().lower()
        if "auto_funding_allowed" in fields:
            updates["auto_funding_allowed"] = 1 if fields["auto_funding_allowed"] else 0
        if "max_auto_topup" in fields:
            updates["max_auto_topup"] = max(0.0, float(fields["max_auto_topup"]))
        if "min_balance_trigger" in fields:
            updates["min_balance_trigger"] = max(0.0, float(fields["min_balance_trigger"]))
        if "daily_spend_limit" in fields:
            updates["daily_spend_limit"] = max(0.0, float(fields["daily_spend_limit"]))

        for json_col, key in (
            ("headers_json", "headers"),
            ("params_json", "params"),
            ("endpoints_json", "endpoints"),
            ("request_mapping_json", "request_mapping"),
            ("response_mapping_json", "response_mapping"),
            ("webhook_config_json", "webhook_config"),
        ):
            if key in fields:
                val = fields[key]
                updates[json_col] = val if isinstance(val, str) else json.dumps(val or {}, ensure_ascii=False)

        if not updates:
            return True

        updates["updated_at"] = utc_now_iso()
        cols_sql = ", ".join(f"{k} = ?" for k in updates.keys())
        vals = list(updates.values()) + [supplier_id]
        with self.storage.connection() as conn:
            conn.execute(f"UPDATE suppliers SET {cols_sql} WHERE id = ?", tuple(vals))
        self.storage.add_audit_log("admin", actor_id, "supplier_updated", "supplier", supplier_id, details={"keys": list(updates.keys())})
        return True

    def toggle_supplier(self, supplier_id: int, enabled: bool, actor_id: Any = "system") -> bool:
        return self.update_supplier(supplier_id, {"enabled": enabled}, actor_id=actor_id)

    def delete_supplier(self, supplier_id: int, actor_id: Any = "system") -> bool:
        """Remove a supplier and its mappings safely without touching local products or order history."""
        supplier = self.get_supplier(supplier_id)
        if not supplier:
            return False
        with self.storage.connection() as conn:
            conn.execute("DELETE FROM suppliers WHERE id = ?", (supplier_id,))
        self.storage.add_audit_log("admin", actor_id, "supplier_deleted", "supplier", supplier_id, details={"name": supplier["name"]})
        return True

    def get_supplier(self, supplier_id: int, mask_secrets: bool = False) -> Optional[Dict[str, Any]]:
        with self.storage.connection() as conn:
            row = conn.execute("SELECT * FROM suppliers WHERE id = ?", (supplier_id,)).fetchone()
        if not row:
            return None
        data = dict(row)
        if mask_secrets:
            try:
                raw_secret = decrypt_secret(data.get("encrypted_secret") or "")
            except Exception:
                raw_secret = ""
            data["masked_secret"] = mask_secret(raw_secret)
            data.pop("encrypted_secret", None)
            data.pop("encrypted_extra_auth", None)
        return data

    def list_suppliers(self, only_enabled: bool = False, mask_secrets: bool = True) -> List[Dict[str, Any]]:
        query = "SELECT * FROM suppliers"
        if only_enabled:
            query += " WHERE enabled = 1"
        query += " ORDER BY id ASC"
        with self.storage.connection() as conn:
            rows = conn.execute(query).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            if mask_secrets:
                try:
                    raw = decrypt_secret(item.get("encrypted_secret") or "")
                except Exception:
                    raw = ""
                item["masked_secret"] = mask_secret(raw)
                item.pop("encrypted_secret", None)
                item.pop("encrypted_extra_auth", None)
            result.append(item)
        return result

    def test_supplier_connection(self, supplier_id: int) -> Dict[str, Any]:
        supplier = self.get_supplier(supplier_id)
        if not supplier:
            return {"ok": False, "status": "not_found", "message": "المورد غير موجود."}
        try:
            adapter = get_adapter_for_supplier(supplier, decrypt_secret)
            caps = adapter.get_capabilities()
            res = adapter.test_connection()
            status = "connected" if res.get("ok") else res.get("status", "error")
            err = "" if res.get("ok") else res.get("message", "")
            with self.storage.connection() as conn:
                conn.execute(
                    """
                    UPDATE suppliers
                    SET status = ?, last_error = ?, last_checked_at = ?, capabilities_json = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (status, err[:300], utc_now_iso(), json.dumps(caps, ensure_ascii=False), utc_now_iso(), supplier_id),
                )
            return res
        except (UnsupportedSupplierProtocolError, EncryptionNotConfiguredError) as exc:
            msg = str(exc)
            st = "disabled_no_encryption_key" if isinstance(exc, EncryptionNotConfiguredError) else "unsupported_protocol"
            with self.storage.connection() as conn:
                conn.execute(
                    "UPDATE suppliers SET status = ?, last_error = ?, last_checked_at = ?, updated_at = ? WHERE id = ?",
                    (st, msg[:300], utc_now_iso(), utc_now_iso(), supplier_id),
                )
            return {"ok": False, "status": st, "message": msg}
        except (SupplierAPIError, ValueError) as exc:
            msg = redact_secrets(str(exc))
            with self.storage.connection() as conn:
                conn.execute(
                    "UPDATE suppliers SET status = 'error', last_error = ?, last_checked_at = ?, updated_at = ? WHERE id = ?",
                    (msg[:300], utc_now_iso(), utc_now_iso(), supplier_id),
                )
            return {"ok": False, "status": "error", "message": msg}

    def discover_supplier_products(self, supplier_id: int, search: str = "") -> Dict[str, Any]:
        supplier = self.get_supplier(supplier_id)
        if not supplier:
            return {"ok": False, "items": [], "message": "المورد غير موجود."}
        try:
            adapter = get_adapter_for_supplier(supplier, decrypt_secret)
            items = adapter.list_products(search=search)
            return {"ok": True, "items": items, "message": f"تم جلب {len(items)} منتج."}
        except (UnsupportedSupplierProtocolError, SupplierAPIError, EncryptionNotConfiguredError, ValueError) as exc:
            return {"ok": False, "items": [], "message": redact_secrets(str(exc))}

    # ------------------------------------------------------------------
    # Supplier Balance Management
    # ------------------------------------------------------------------
    def refresh_supplier_balance(self, supplier_id: int) -> Dict[str, Any]:
        supplier = self.get_supplier(supplier_id)
        if not supplier:
            return {"supported": False, "balance": None, "status": "not_found", "message": "المورد غير موجود."}
        now = utc_now_iso()
        try:
            adapter = get_adapter_for_supplier(supplier, decrypt_secret)
            res = adapter.get_balance()
        except (UnsupportedSupplierProtocolError, SupplierAPIError, EncryptionNotConfiguredError, ValueError) as exc:
            err = redact_secrets(str(exc))
            with self.storage.connection() as conn:
                conn.execute(
                    """
                    INSERT INTO supplier_balance_snapshots (supplier_id, balance, currency, supported, status, raw_message, fetched_at)
                    VALUES (?, NULL, ?, 0, 'error', ?, ?)
                    """,
                    (supplier_id, supplier["currency"], err[:250], now),
                )
            self._notify_admins(f"⚠️ تعذر تحديث رصيد المورد <b>{supplier['name']}</b>:\n<code>{err}</code>")
            return {"supported": False, "balance": None, "currency": supplier["currency"], "status": "error", "message": err}

        bal = res.get("balance")
        curr = res.get("currency") or supplier["currency"]
        supported = 1 if res.get("supported") else 0
        status = res.get("status", "unknown")
        threshold = float(supplier.get("low_balance_threshold") or 0.0)
        low_alert_sent = 0
        if supported and bal is not None and threshold > 0 and float(bal) <= threshold:
            low_alert_sent = 1
            self._notify_admins(
                f"🚨 <b>تنبيه انخفاض رصيد المورد!</b>\n"
                f"🏢 المورد: <b>{supplier['name']}</b>\n"
                f"💰 الرصيد الحالي: <b>{bal} {curr}</b>\n"
                f"⚠️ الحد الأدنى للتنبيه: {threshold} {curr}"
            )

        with self.storage.connection() as conn:
            conn.execute(
                """
                INSERT INTO supplier_balance_snapshots (supplier_id, balance, currency, supported, status, raw_message, low_alert_sent, fetched_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (supplier_id, bal, curr, supported, status, str(res.get("message", ""))[:250], low_alert_sent, now),
            )
        return res

    def get_supplier_balance_summary(self, supplier_id: int) -> Dict[str, Any]:
        supplier = self.get_supplier(supplier_id, mask_secrets=True)
        if not supplier:
            return {}
        with self.storage.connection() as conn:
            snap = conn.execute(
                "SELECT * FROM supplier_balance_snapshots WHERE supplier_id = ? ORDER BY id DESC LIMIT 1",
                (supplier_id,),
            ).fetchone()
            stats = conn.execute(
                """
                SELECT
                    COALESCE(SUM(CASE WHEN order_status = 'completed' THEN supplier_cost ELSE 0 END), 0) AS total_purchases,
                    SUM(CASE WHEN order_status IN ('processing', 'fulfillment_pending', 'supplier_outcome_unknown') THEN 1 ELSE 0 END) AS pending_orders,
                    SUM(CASE WHEN order_status = 'completed' THEN 1 ELSE 0 END) AS completed_orders,
                    SUM(CASE WHEN order_status IN ('failed', 'requires_admin_attention') THEN 1 ELSE 0 END) AS failed_orders
                FROM api_orders
                WHERE supplier_id = ?
                """,
                (supplier_id,),
            ).fetchone()
        return {
            "supplier": supplier,
            "latest_snapshot": dict(snap) if snap else None,
            "total_purchases": float(stats["total_purchases"] or 0.0),
            "pending_orders": int(stats["pending_orders"] or 0),
            "completed_orders": int(stats["completed_orders"] or 0),
            "failed_orders": int(stats["failed_orders"] or 0),
        }

    def topup_supplier_balance(
        self,
        supplier_id: int,
        amount: float,
        admin_id: Any,
        *,
        authorized: bool = False,
    ) -> Dict[str, Any]:
        if not authorized:
            return {"ok": False, "message": "يتطلب شحن رصيد المورد تأكيداً صريحاً من المشرف المصرح له."}
        if amount <= 0:
            return {"ok": False, "message": "قيمة الشحن يجب أن تكون أكبر من صفر."}
        supplier = self.get_supplier(supplier_id)
        if not supplier:
            return {"ok": False, "message": "المورد غير موجود."}
        try:
            adapter = get_adapter_for_supplier(supplier, decrypt_secret)
            res = adapter.topup_balance(amount)
            self.storage.add_audit_log(
                "admin", admin_id, "supplier_topup", "supplier", supplier_id,
                details={"amount": amount, "currency": supplier["currency"]},
            )
            self.refresh_supplier_balance(supplier_id)
            return {"ok": True, "message": "تم تنفيذ طلب شحن رصيد المورد بنجاح.", "data": res}
        except (UnsupportedSupplierProtocolError, SupplierAPIError, EncryptionNotConfiguredError, ValueError) as exc:
            err = redact_secrets(str(exc))
            self.storage.add_audit_log(
                "admin", admin_id, "supplier_topup", "supplier", supplier_id,
                status="failed", details={"amount": amount, "error": err},
            )
            return {"ok": False, "message": err}

    # ------------------------------------------------------------------
    # Individual Product Mapping CRUD & Preview
    # ------------------------------------------------------------------
    @staticmethod
    def _validated_priority(value: Any) -> int:
        try:
            if isinstance(value, bool) or str(value).strip() != str(int(value)) and not str(value).strip().isdecimal():
                raise ValueError
            priority = int(value)
        except (ValueError, TypeError, OverflowError):
            raise ValueError("الأولوية يجب أن تكون عدداً صحيحاً موجباً.") from None
        if not 1 <= priority <= 2147483647:
            raise ValueError("الأولوية يجب أن تكون بين 1 و2147483647.")
        return priority

    @staticmethod
    def _priority_rows(conn, product_key, package_id):
        return conn.execute(
            "SELECT id, priority FROM supplier_product_mappings "
            "WHERE local_product_key = ? AND local_package_id = ? ORDER BY priority, id",
            (product_key, package_id),
        ).fetchall()

    @classmethod
    def _reserve_priority(cls, conn, product_key, package_id, requested, mapping_id=None):
        """Reserve requested rank, swap the previous rank where possible, and repair legacy ties atomically."""
        rows = cls._priority_rows(conn, product_key, package_id)
        current = next((int(r["priority"]) for r in rows if r["id"] == mapping_id), None)
        siblings = [r for r in rows if r["id"] != mapping_id]
        used = {requested}
        pending = []
        for row in siblings:
            rank = int(row["priority"])
            if rank > 0 and rank not in used:
                used.add(rank)
            else:
                pending.append(row)
        changed = []
        for row in pending:
            rank = current if current is not None and current > 0 and current not in used else 1
            while rank in used:
                rank += 1
            used.add(rank)
            conn.execute(
                "UPDATE supplier_product_mappings SET priority = ?, updated_at = ? WHERE id = ?",
                (rank, utc_now_iso(), row["id"]),
            )
            changed.append({"mapping_id": row["id"], "old_priority": row["priority"], "new_priority": rank})
        return changed

    def create_mapping(
        self,
        *,
        supplier_id: int,
        local_product_key: str,
        local_package_id: str,
        selector_type: str,
        external_selector_value: str,
        external_product_name: str = "",
        external_url: str = "",
        custom_params: Optional[Dict[str, Any]] = None,
        custom_body: Optional[Dict[str, Any]] = None,
        priority: int = 10,
        supplier_cost: float = 0.0,
        supplier_currency: str = "EGP",
        max_acceptable_cost: Optional[float] = None,
        min_profit: Optional[float] = DEFAULT_MAPPING_MIN_PROFIT,
        selection_strategy: str = "priority",
        pause_on_cost_breach: bool = True,
        notes: str = "",
        actor_id: Any = "system",
    ) -> int:
        if external_url:
            external_url = validate_external_url(external_url)
        priority = self._validated_priority(priority)
        now = utc_now_iso()
        with self.storage.immediate_transaction() as conn:
            changed = self._reserve_priority(conn, local_product_key, local_package_id, priority)
            cursor = conn.execute(
                """
                INSERT INTO supplier_product_mappings (
                    supplier_id, local_product_key, local_package_id, selector_type,
                    external_selector_value, external_product_name, external_url,
                    custom_params_json, custom_body_json, priority, enabled,
                    supplier_cost, supplier_currency, max_acceptable_cost, min_profit,
                    availability_status, selection_strategy, pause_on_cost_breach,
                    notes, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, 'unknown', ?, ?, ?, ?, ?)
                """,
                (
                    int(supplier_id),
                    local_product_key,
                    local_package_id,
                    selector_type.strip().lower(),
                    external_selector_value.strip(),
                    external_product_name.strip(),
                    external_url.strip(),
                    json.dumps(custom_params or {}, ensure_ascii=False),
                    json.dumps(custom_body or {}, ensure_ascii=False),
                    int(priority),
                    float(supplier_cost),
                    supplier_currency.strip().upper() or "EGP",
                    float(max_acceptable_cost) if max_acceptable_cost is not None else None,
                    float(min_profit) if min_profit is not None else None,
                    selection_strategy.strip().lower(),
                    1 if pause_on_cost_breach else 0,
                    notes,
                    now,
                    now,
                ),
            )
            mapping_id = int(cursor.lastrowid)

        self.storage.add_audit_log(
            "admin", actor_id, "mapping_created", "mapping", mapping_id,
            details={"supplier_id": supplier_id, "local_product": local_product_key, "local_package": local_package_id, "priority": priority, "reordered": changed},
        )
        return mapping_id

    def update_mapping(self, mapping_id: int, fields: Dict[str, Any], actor_id: Any = "system") -> bool:
        mapping = self.get_mapping(mapping_id)
        if not mapping:
            return False
        allowed = {
            "supplier_id", "selector_type", "external_selector_value", "external_product_name",
            "external_url", "priority", "enabled", "supplier_cost", "supplier_currency",
            "max_acceptable_cost", "min_profit", "availability_status", "selection_strategy",
            "pause_on_cost_breach", "notes",
        }
        updates: Dict[str, Any] = {}
        for k, v in fields.items():
            if k in allowed:
                if k == "external_url" and v:
                    v = validate_external_url(str(v))
                updates[k] = v
        for json_col, key in (("custom_params_json", "custom_params"), ("custom_body_json", "custom_body")):
            if key in fields:
                val = fields[key]
                updates[json_col] = val if isinstance(val, str) else json.dumps(val or {}, ensure_ascii=False)
        if not updates:
            return True
        updates["updated_at"] = utc_now_iso()
        sql = ", ".join(f"{k} = ?" for k in updates.keys())
        reordered = []
        with self.storage.immediate_transaction() as conn:
            current = conn.execute("SELECT local_product_key, local_package_id FROM supplier_product_mappings WHERE id = ?", (mapping_id,)).fetchone()
            if not current:
                return False
            if "priority" in updates:
                updates["priority"] = self._validated_priority(updates["priority"])
                reordered = self._reserve_priority(conn, current["local_product_key"], current["local_package_id"], updates["priority"], mapping_id)
            conn.execute(f"UPDATE supplier_product_mappings SET {sql} WHERE id = ?", tuple(list(updates.values()) + [mapping_id]))
        self.storage.add_audit_log("admin", actor_id, "mapping_updated", "mapping", mapping_id, details={"keys": list(updates.keys()), "reordered": reordered})
        return True

    def delete_mapping(self, mapping_id: int, actor_id: Any = "system") -> bool:
        """Disconnect a supplier mapping without modifying or deleting the local product."""
        with self.storage.connection() as conn:
            cur = conn.execute("DELETE FROM supplier_product_mappings WHERE id = ?", (mapping_id,))
        if cur.rowcount:
            self.storage.add_audit_log("admin", actor_id, "mapping_deleted", "mapping", mapping_id)
            return True
        return False

    def get_mapping(self, mapping_id: int) -> Optional[Dict[str, Any]]:
        with self.storage.connection() as conn:
            row = conn.execute(
                """
                SELECT m.*, s.name AS supplier_name, s.enabled AS supplier_enabled
                FROM supplier_product_mappings m
                JOIN suppliers s ON s.id = m.supplier_id
                WHERE m.id = ?
                """,
                (mapping_id,),
            ).fetchone()
        return dict(row) if row else None

    def list_mappings(
        self,
        *,
        local_product_key: Optional[str] = None,
        local_package_id: Optional[str] = None,
        supplier_id: Optional[int] = None,
        only_enabled: bool = False,
    ) -> List[Dict[str, Any]]:
        clauses: List[str] = []
        params: List[Any] = []
        if local_product_key is not None:
            clauses.append("m.local_product_key = ?")
            params.append(local_product_key)
        if local_package_id is not None:
            clauses.append("m.local_package_id = ?")
            params.append(local_package_id)
        if supplier_id is not None:
            clauses.append("m.supplier_id = ?")
            params.append(supplier_id)
        if only_enabled:
            clauses.append("m.enabled = 1 AND s.enabled = 1")
        where_sql = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        with self.storage.connection() as conn:
            rows = conn.execute(
                f"""
                SELECT m.*, s.name AS supplier_name, s.enabled AS supplier_enabled, s.currency AS supplier_base_currency
                FROM supplier_product_mappings m
                JOIN suppliers s ON s.id = m.supplier_id
                {where_sql}
                ORDER BY m.priority ASC, m.id ASC
                """,
                tuple(params),
            ).fetchall()
        return [dict(r) for r in rows]

    def has_active_mappings(self, local_product_key: str, local_package_id: str) -> bool:
        return len(self.list_mappings(local_product_key=local_product_key, local_package_id=local_package_id, only_enabled=True)) > 0

    def _get_local_retail_price(self, product_key: str, package_id: str) -> Optional[float]:
        store = self.get_store_data_fn() or {}
        prod = store.get(product_key)
        if not prod:
            return None
        pkg = next((p for p in prod.get("packages", []) if p.get("id") == package_id), None)
        if not pkg:
            return None
        raw = str(pkg.get("retail_price", "0"))
        if self.parse_price_fn:
            amt = self.parse_price_fn(raw)
            return float(amt) if amt is not None else None
        digits = "".join(ch for ch in raw if ch.isdigit() or ch == ".")
        return float(digits) if digits else None

    def preview_mapping(self, mapping_id: int) -> Dict[str, Any]:
        """Dry-run test of a product mapping without placing a purchase order."""
        mapping = self.get_mapping(mapping_id)
        if not mapping:
            return {"ok": False, "message": "الربط غير موجود."}
        supplier = self.get_supplier(mapping["supplier_id"])
        if not supplier:
            return {"ok": False, "message": "المورد غير موجود."}

        local_price = self._get_local_retail_price(mapping["local_product_key"], mapping["local_package_id"])
        custom_params = json.loads(mapping.get("custom_params_json") or "{}")

        try:
            adapter = get_adapter_for_supplier(supplier, decrypt_secret)
            details = adapter.get_product_details(
                mapping["selector_type"],
                mapping["external_selector_value"],
                custom_params=custom_params,
            )
            live_cost = details.get("price")
            effective_cost = float(live_cost) if live_cost is not None else float(mapping["supplier_cost"] or 0.0)
            avail = details.get("available")
            avail_str = "available" if avail is True else ("unavailable" if avail is False else "unknown")

            with self.storage.connection() as conn:
                conn.execute(
                    "UPDATE supplier_product_mappings SET availability_status = ?, updated_at = ? WHERE id = ?",
                    (avail_str, utc_now_iso(), mapping_id),
                )

            margin = (local_price - effective_cost) if local_price is not None else None
            return {
                "ok": True,
                "local_price": local_price,
                "supplier_cost": effective_cost,
                "live_price_supported": details.get("supported", False),
                "available": avail,
                "margin": margin,
                "details": details,
                "message": "تمت معاينة الربط بنجاح بدون تنفيذ أي عملية شراء.",
            }
        except (UnsupportedSupplierProtocolError, SupplierAPIError, EncryptionNotConfiguredError, ValueError) as exc:
            return {"ok": False, "message": redact_secrets(str(exc)), "local_price": local_price}

    # ------------------------------------------------------------------
    # Supplier Selection & Cost/Profit Guardrails
    # ------------------------------------------------------------------
    def _rank_candidates(self, candidates: List[Dict[str, Any]], manual_mapping_id: Optional[int] = None) -> List[Dict[str, Any]]:
        if manual_mapping_id is not None:
            return [c for c in candidates if c["id"] == manual_mapping_id]
        if not candidates:
            return []

        strategy = (candidates[0].get("selection_strategy") or "priority").lower()
        if strategy == "manual":
            # Manual mode stops automatic selection unless admin chooses mapping explicitly
            return []

        # Attach latest balance snapshot for balance-aware sorting
        with self.storage.connection() as conn:
            bal_map: Dict[int, Optional[float]] = {}
            for c in candidates:
                sid = c["supplier_id"]
                if sid not in bal_map:
                    snap = conn.execute(
                        "SELECT balance, supported FROM supplier_balance_snapshots WHERE supplier_id = ? ORDER BY id DESC LIMIT 1",
                        (sid,),
                    ).fetchone()
                    bal_map[sid] = float(snap["balance"]) if (snap and snap["supported"] and snap["balance"] is not None) else None

        if strategy == "lowest_cost":
            return sorted(candidates, key=lambda c: (float(c.get("supplier_cost") or 0.0), int(c.get("priority") or 10)))
        if strategy == "available_balance":
            return sorted(
                candidates,
                key=lambda c: (
                    0 if (bal_map.get(c["supplier_id"]) is not None and bal_map[c["supplier_id"]] >= float(c.get("supplier_cost") or 0.0)) else 1,
                    -(bal_map.get(c["supplier_id"]) or 0.0),
                    int(c.get("priority") or 10),
                ),
            )
        if strategy == "availability":
            avail_rank = {"available": 0, "unknown": 1, "unavailable": 2}
            return sorted(
                candidates,
                key=lambda c: (avail_rank.get(c.get("availability_status", "unknown"), 1), int(c.get("priority") or 10)),
            )
        # Default: priority order
        return sorted(candidates, key=lambda c: (int(c.get("priority") or 10), int(c["id"])))

    def _check_cost_guardrails(
        self,
        mapping: Dict[str, Any],
        unit_selling_price: float,
        candidate_cost: float,
    ) -> Tuple[bool, str]:
        max_cost = mapping.get("max_acceptable_cost")
        min_profit = mapping.get("min_profit")
        if max_cost is not None and candidate_cost > float(max_cost):
            return False, f"تكلفة المورد ({candidate_cost}) تجاوزت الحد الأقصى المسموح ({max_cost})."
        profit = unit_selling_price - candidate_cost
        if min_profit is not None and profit < float(min_profit):
            return False, f"هامش الربح ({profit:.2f}) أقل من الحد الأدنى المطلوب ({min_profit})."
        if self.central_wallet is not None:
            global_min_profit = float(self.central_wallet.get_wallet().get("min_profit_margin") or 0.0)
            if global_min_profit > 0 and profit < global_min_profit:
                return False, f"هامش الربح ({profit:.2f}) أقل من الحد الأدنى العام للمحفظة المركزية ({global_min_profit})."
        return True, ""

    # ------------------------------------------------------------------
    # Order Creation, Fulfillment, Anti-Duplicate & Reconciliation
    # ------------------------------------------------------------------
    def create_order_record(
        self,
        *,
        order_ref: str,
        source: str,
        local_product_key: str,
        local_package_id: str,
        product_name: str,
        package_name: str,
        quantity: int,
        selling_price: float,
        currency: str = "EGP",
        payment_status: str = "awaiting_payment",
        legacy_request_id: Optional[int] = None,
        api_client_id: Optional[int] = None,
        customer_user_id: Optional[int] = None,
        customer_ref: str = "",
        idempotency_key: str = "",
        customer_email: str = "",
        customer_phone: str = "",
        custom_fields: Optional[Dict[str, Any]] = None,
    ) -> int:
        now = utc_now_iso()
        order_status = "payment_confirmed" if payment_status == "payment_confirmed" else "awaiting_payment"
        fulfillment_status = "fulfillment_pending"
        with self.storage.immediate_transaction() as conn:
            if legacy_request_id is not None:
                existing = conn.execute(
                    "SELECT id FROM api_orders WHERE legacy_request_id = ? ORDER BY id LIMIT 1",
                    (legacy_request_id,),
                ).fetchone()
                if existing:
                    if payment_status == "payment_confirmed":
                        conn.execute(
                            """
                            UPDATE api_orders SET payment_status = ?, order_status = ?, updated_at = ?
                            WHERE id = ? AND order_status = 'awaiting_payment'
                            """,
                            (payment_status, order_status, now, existing["id"]),
                        )
                    return int(existing["id"])

            cursor = conn.execute(
                """
                INSERT INTO api_orders (
                    order_ref, source, legacy_request_id, api_client_id, customer_user_id,
                    customer_ref, idempotency_key, local_product_key, local_package_id,
                    product_name, package_name, quantity, customer_email, customer_phone,
                    custom_fields_json, selling_price, currency, payment_status,
                    fulfillment_status, order_status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    order_ref,
                    source,
                    legacy_request_id,
                    api_client_id,
                    customer_user_id,
                    customer_ref or (str(customer_user_id) if customer_user_id else ""),
                    idempotency_key,
                    local_product_key,
                    local_package_id,
                    product_name,
                    package_name,
                    int(quantity),
                    customer_email or "",
                    customer_phone or "",
                    json.dumps(custom_fields or {}, ensure_ascii=False),
                    float(selling_price),
                    currency,
                    payment_status,
                    fulfillment_status,
                    order_status,
                    now,
                    now,
                ),
            )
            return int(cursor.lastrowid)

    def get_order(self, order_id: int) -> Optional[Dict[str, Any]]:
        with self.storage.connection() as conn:
            row = conn.execute("SELECT * FROM api_orders WHERE id = ?", (order_id,)).fetchone()
        return dict(row) if row else None

    def get_order_by_ref(self, order_ref: str) -> Optional[Dict[str, Any]]:
        with self.storage.connection() as conn:
            row = conn.execute("SELECT * FROM api_orders WHERE order_ref = ?", (order_ref,)).fetchone()
        return dict(row) if row else None

    def list_orders(self, *, status_filter: Optional[str] = None, limit: int = 20, offset: int = 0) -> List[Dict[str, Any]]:
        where = ""
        params: List[Any] = []
        if status_filter:
            where = "WHERE order_status = ?"
            params.append(status_filter)
        params.extend([limit, offset])
        with self.storage.connection() as conn:
            rows = conn.execute(
                f"SELECT * FROM api_orders {where} ORDER BY id DESC LIMIT ? OFFSET ?",
                tuple(params),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_supplier_order_history(self, supplier_id: int, limit: int = 20) -> List[Dict[str, Any]]:
        with self.storage.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM api_orders WHERE supplier_id = ? ORDER BY id DESC LIMIT ?",
                (supplier_id, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_supplier_errors(self, supplier_id: int, limit: int = 20) -> List[Dict[str, Any]]:
        with self.storage.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM fulfillment_attempts
                WHERE supplier_id = ? AND status IN ('confirmed_failed', 'timeout_unknown', 'error')
                ORDER BY id DESC LIMIT ?
                """,
                (supplier_id, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def fulfill_order(self, order_id: int, *, manual_mapping_id: Optional[int] = None) -> Dict[str, Any]:
        """Reserve a payment-confirmed order before any supplier or funding call."""
        with self.storage.immediate_transaction() as conn:
            row = conn.execute("SELECT * FROM api_orders WHERE id = ?", (order_id,)).fetchone()
            if not row:
                return {"ok": False, "status": "not_found", "message": "الطلب غير موجود."}
            order = dict(row)
            status = order["order_status"]
            if order["payment_status"] != "payment_confirmed":
                return {"ok": False, "status": "unpaid", "message": "لا يمكن التنفيذ قبل تأكيد الدفع."}
            if order["fulfillment_status"] == "completed" or status not in (
                "payment_confirmed", "failed", "requires_admin_attention",
            ):
                return {"ok": False, "status": status, "message": "حالة الطلب لا تسمح بشراء جديد."}
            unresolved = conn.execute(
                """
                SELECT 1 FROM fulfillment_attempts WHERE order_id = ?
                AND status IN ('dispatching', 'processing', 'timeout_unknown', 'completed')
                """, (order_id,),
            ).fetchone()
            if unresolved:
                return {"ok": False, "status": status, "message": "يوجد تنفيذ سابق؛ يلزم التحقق قبل أي شراء."}
            conn.execute(
                "UPDATE api_orders SET order_status = 'supplier_dispatching', updated_at = ? WHERE id = ?",
                (utc_now_iso(), order_id),
            )
        try:
            return self._fulfill_reserved_order(order, manual_mapping_id)
        except Exception:
            now = utc_now_iso()
            error = "تعذّر تأكيد نتيجة محاولة التنفيذ. افحص حالة الطلب قبل أي شراء."
            with self.storage.immediate_transaction() as conn:
                conn.execute(
                    """
                    UPDATE api_orders SET order_status = 'supplier_outcome_unknown',
                        fulfillment_status = 'supplier_outcome_unknown', sanitized_error = ?, updated_at = ?
                    WHERE id = ? AND (
                        order_status = 'supplier_dispatching' OR
                        (order_status = 'processing' AND EXISTS (
                            SELECT 1 FROM fulfillment_attempts WHERE order_id = ? AND status = 'dispatching'
                        ))
                    )
                    """, (error, now, order_id, order_id),
                )
                conn.execute(
                    """
                    UPDATE fulfillment_attempts SET status = 'timeout_unknown', sanitized_error = ?, updated_at = ?
                    WHERE order_id = ? AND status = 'dispatching'
                    """, (error, now, order_id),
                )
            self._notify_admins(f"⚠️ الطلب <code>#{html.escape(order['order_ref'])}</code>\n{error}")
            current = self.get_order(order_id)
            return {"ok": False, "status": current["order_status"], "message": error}

    def _fulfill_reserved_order(self, order: Dict[str, Any], manual_mapping_id: Optional[int]) -> Dict[str, Any]:
        order_id = order["id"]
        candidates = self.list_mappings(
            local_product_key=order["local_product_key"],
            local_package_id=order["local_package_id"],
            only_enabled=True,
        )
        if not candidates:
            # Local fulfillment (no external supplier linked)
            if order["source"] == "telegram":
                with self.storage.connection() as conn:
                    conn.execute(
                        """
                        UPDATE api_orders
                        SET fulfillment_status = 'local_manual', order_status = 'completed',
                            gross_margin = selling_price, updated_at = ?, completed_at = ?
                        WHERE id = ?
                        """,
                        (utc_now_iso(), utc_now_iso(), order_id),
                    )
                return {"ok": True, "status": "completed", "mode": "local"}
            # Exported API order for a local unmapped product -> requires manual fulfillment by admin
            with self.storage.connection() as conn:
                conn.execute(
                    """
                    UPDATE api_orders
                    SET fulfillment_status = 'requires_admin_attention',
                        order_status = 'requires_admin_attention',
                        sanitized_error = 'المنتج محلي ويتطلب تسليماً يدوياً من الإدارة.',
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (utc_now_iso(), order_id),
                )
            self._notify_admins(
                f"📥 <b>طلب API لمنتج محلي يحتاج تسليم:</b> <code>#{order['order_ref']}</code>\n"
                f"المنتج: {order['local_product_key']} / {order['local_package_id']}"
            )
            return {"ok": True, "status": "requires_admin_attention", "mode": "local_pending"}

        ranked = self._rank_candidates(candidates, manual_mapping_id=manual_mapping_id)
        if not ranked:
            with self.storage.connection() as conn:
                conn.execute(
                    """
                    UPDATE api_orders
                    SET fulfillment_status = 'requires_admin_attention',
                        order_status = 'requires_admin_attention',
                        sanitized_error = 'المنتج مضبوط على اختيار المورد يدوياً بواسطة الإدارة.',
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (utc_now_iso(), order_id),
                )
            self._notify_admins(
                f"🛠 <b>طلب يتطلب اختيار المورد يدوياً:</b> <code>#{order['order_ref']}</code>\n"
                f"المنتج: {order['local_product_key']} / {order['local_package_id']}"
            )
            return {"ok": False, "status": "requires_admin_attention", "message": "يتطلب اختيار المورد يدوياً."}

        qty = max(1, int(order.get("quantity") or 1))
        unit_selling = (float(order.get("selling_price") or 0.0) - float(order.get("fees") or 0.0)) / qty
        custom_fields = json.loads(order.get("custom_fields_json") or "{}")

        # Track already confirmed-failed suppliers for this order if retrying
        with self.storage.connection() as conn:
            prev_attempts = conn.execute(
                "SELECT COUNT(*) AS cnt FROM fulfillment_attempts WHERE order_id = ?",
                (order_id,),
            ).fetchone()
            attempt_counter = int(prev_attempts["cnt"] or 0)

        last_failure_reason = ""
        for mapping in ranked:
            supplier = self.get_supplier(mapping["supplier_id"])
            if not supplier or not supplier.get("enabled"):
                continue

            try:
                adapter = get_adapter_for_supplier(supplier, decrypt_secret)
            except (UnsupportedSupplierProtocolError, EncryptionNotConfiguredError) as exc:
                last_failure_reason = str(exc)
                continue

            # Live product details check when supported (price & availability)
            live_cost: Optional[float] = None
            try:
                details = adapter.get_product_details(
                    mapping["selector_type"],
                    mapping["external_selector_value"],
                    custom_params=json.loads(mapping.get("custom_params_json") or "{}"),
                )
                if details.get("supported"):
                    if details.get("available") is False:
                        with self.storage.connection() as conn:
                            conn.execute(
                                "UPDATE supplier_product_mappings SET availability_status = 'unavailable', updated_at = ? WHERE id = ?",
                                (utc_now_iso(), mapping["id"]),
                            )
                        last_failure_reason = f"المنتج غير متوفر لدى {supplier['name']}."
                        continue
                    if details.get("price") is not None:
                        live_cost = float(details["price"])
            except SupplierAPIError as exc:
                if exc.unavailable:
                    last_failure_reason = str(exc)
                    continue
            except Exception:
                pass

            unit_cost = live_cost if live_cost is not None else float(mapping.get("supplier_cost") or 0.0)
            guard_ok, guard_reason = self._check_cost_guardrails(mapping, unit_selling, unit_cost)
            if not guard_ok:
                last_failure_reason = guard_reason
                if mapping.get("pause_on_cost_breach", 1):
                    with self.storage.connection() as conn:
                        conn.execute(
                            """
                            UPDATE api_orders
                            SET fulfillment_status = 'paused_cost_limit',
                                order_status = 'requires_admin_attention',
                                supplier_id = ?, mapping_id = ?,
                                sanitized_error = ?, updated_at = ?
                            WHERE id = ?
                            """,
                            (supplier["id"], mapping["id"], guard_reason[:300], utc_now_iso(), order_id),
                        )
                    self._notify_admins(
                        f"⚠️ <b>إيقاف التنفيذ التلقائي للطلب #{order['order_ref']} بسبب حد التكلفة/الربح!</b>\n"
                        f"🏢 المورد: <b>{supplier['name']}</b>\n"
                        f"📝 السبب: {guard_reason}\n"
                        "💡 تم الحفاظ على الطلب المدفوع ولم يتم تعديل سعر البيع المحلي."
                    )
                    return {"ok": False, "status": "requires_admin_attention", "message": guard_reason}
                continue

            # Pre-check balance & optional explicitly authorized central wallet funding
            needed = unit_cost * qty
            funding_mode = (supplier.get("funding_mode") or "prepaid_balance").lower()
            if funding_mode == "auto_per_order" and self.central_wallet is not None:
                fund_ok, fund_reason = self.central_wallet.can_auto_fund(supplier, needed, action="order", require_actual_funds=False)
                if not fund_ok:
                    last_failure_reason = fund_reason
                    continue

            if supplier.get("payment_model") == "prepaid_wallet" and adapter.get_capabilities().get("balance"):
                try:
                    bal_res = adapter.get_balance()
                    cur_bal = float(bal_res["balance"]) if bal_res.get("supported") and bal_res.get("balance") is not None else None
                except Exception:
                    cur_bal = None

                if cur_bal is not None and cur_bal < needed:
                    if funding_mode != "auto_topup" or self.central_wallet is None:
                        last_failure_reason = f"رصيد المورد {supplier['name']} غير كافٍ ({cur_bal} < {needed})."
                        continue
                    topup_amt = max(needed - cur_bal, float(supplier.get("min_balance_trigger") or 0.0))
                    top_ok, top_msg = self.central_wallet.execute_auto_topup(
                        supplier, topup_amt, idempotency_key=f"autotopup-{order['order_ref']}-sup-{supplier['id']}",
                    )
                    if not top_ok:
                        with self.storage.connection() as conn:
                            conn.execute(
                                """
                                UPDATE api_orders SET order_status = 'supplier_outcome_unknown',
                                    fulfillment_status = 'supplier_outcome_unknown', sanitized_error = ?, updated_at = ?
                                WHERE id = ?
                                """,
                                ("يلزم مراجعة نتيجة شحن المورد قبل التنفيذ.", utc_now_iso(), order_id),
                            )
                        self._notify_admins(
                            f"⚠️ راجع شحن المورد للطلب <code>#{html.escape(order['order_ref'])}</code> قبل التنفيذ."
                        )
                        return {"ok": False, "status": "supplier_outcome_unknown", "message": top_msg}

            attempt_counter += 1
            attempt_idem = f"{order['order_ref']}-att-{attempt_counter}-sup-{supplier['id']}"
            attempt_ctx = {
                "order_ref": order["order_ref"],
                "telegram_delivery": order["source"] == "telegram",
                "idempotency_key": attempt_idem,
                "selector_type": mapping["selector_type"],
                "selector_value": mapping["external_selector_value"],
                "product_id": mapping["external_selector_value"],
                "quantity": qty,
                "customer_email": order.get("customer_email") or "",
                "customer_phone": order.get("customer_phone") or "",
                "custom_params": json.loads(mapping.get("custom_params_json") or "{}"),
                "custom_body": {
                    **json.loads(mapping.get("custom_body_json") or "{}"),
                    **custom_fields,
                },
            }

            with self.storage.connection() as conn:
                cur = conn.execute(
                    """
                    INSERT INTO fulfillment_attempts (
                        order_id, attempt_no, supplier_id, mapping_id, idempotency_key,
                        status, supplier_cost, currency, request_summary_json, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, 'dispatching', ?, ?, ?, ?, ?)
                    """,
                    (
                        order_id,
                        attempt_counter,
                        supplier["id"],
                        mapping["id"],
                        attempt_idem,
                        unit_cost * qty,
                        supplier["currency"],
                        json.dumps({"selector": mapping["external_selector_value"], "qty": qty}, ensure_ascii=False),
                        utc_now_iso(),
                        utc_now_iso(),
                    ),
                )
                attempt_id = int(cur.lastrowid)
                conn.execute(
                    """
                    UPDATE api_orders
                    SET fulfillment_status = 'processing',
                        supplier_id = ?, mapping_id = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (supplier["id"], mapping["id"], utc_now_iso(), order_id),
                )

            try:
                res = adapter.create_order(attempt_ctx)
            except SupplierAPIError as exc:
                safe_err = redact_secrets(str(exc))
                if exc.ambiguous_timeout or not exc.confirmed_not_executed:
                    with self.storage.connection() as conn:
                        conn.execute(
                            """
                            UPDATE fulfillment_attempts
                            SET status = 'timeout_unknown', sanitized_error = ?, confirmed_not_executed = 0, updated_at = ?
                            WHERE id = ?
                            """,
                            (safe_err[:300], utc_now_iso(), attempt_id),
                        )
                        conn.execute(
                            """
                            UPDATE api_orders
                            SET fulfillment_status = 'supplier_outcome_unknown',
                                order_status = 'supplier_outcome_unknown',
                                sanitized_error = ?, updated_at = ?
                            WHERE id = ?
                            """,
                            (safe_err[:300], utc_now_iso(), order_id),
                        )
                    self._notify_admins(
                        f"⚠️ <b>نتيجة المورد غير مؤكدة (Timeout) للطلب #{order['order_ref']}!</b>\n"
                        f"🏢 المورد: <b>{supplier['name']}</b>\n"
                        "🛑 تم إيقاف التحويل التلقائي لمورد احتياطي منعاً لتكرار الشراء.\n"
                        "يرجى فحص الطلب من قسم <b>طلبات الـ API</b> وتسويته."
                    )
                    return {
                        "ok": False,
                        "status": "supplier_outcome_unknown",
                        "message": safe_err,
                    }

                # Confirmed pre-fulfillment failure: safe to record and fail over to backup
                with self.storage.connection() as conn:
                    conn.execute(
                        """
                        UPDATE fulfillment_attempts
                        SET status = 'confirmed_failed', sanitized_error = ?, confirmed_not_executed = 1, updated_at = ?
                        WHERE id = ?
                        """,
                        (safe_err[:300], utc_now_iso(), attempt_id),
                    )
                last_failure_reason = safe_err
                continue

            # Order accepted/completed by supplier
            ext_id = res.get("external_order_id") or ""
            total_cost = float(res["cost"]) if res.get("cost") is not None else (unit_cost * qty)
            margin = float(order["selling_price"]) - total_cost - float(order.get("fees") or 0.0)
            if res.get("status") == "completed":
                return self._complete_supplier_order(
                    order, attempt_id, supplier, mapping["id"], ext_id, total_cost, res.get("delivery"),
                    from_creation=True, delivery_issue=res.get("delivery_issue", ""),
                )

            # Async processing by supplier
            now = utc_now_iso()
            with self.storage.connection() as conn:
                conn.execute(
                    """
                    UPDATE fulfillment_attempts
                    SET status = 'processing', external_order_id = ?, supplier_cost = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (ext_id, total_cost, now, attempt_id),
                )
                conn.execute(
                    """
                    UPDATE api_orders
                    SET fulfillment_status = 'processing', order_status = 'processing',
                        supplier_id = ?, mapping_id = ?, external_order_id = ?,
                        supplier_cost = ?, gross_margin = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (supplier["id"], mapping["id"], ext_id, total_cost, margin, now, order_id),
                )
            return {
                "ok": True,
                "status": "processing",
                "external_order_id": ext_id,
                "supplier_id": supplier["id"],
            }

        # All eligible suppliers failed with confirmed_not_executed
        with self.storage.connection() as conn:
            conn.execute(
                """
                UPDATE api_orders
                SET fulfillment_status = 'failed', order_status = 'requires_admin_attention',
                    sanitized_error = ?, updated_at = ?
                WHERE id = ?
                """,
                ((last_failure_reason or "فشل التنفيذ لدى جميع الموردين المتاحين.")[:300], utc_now_iso(), order_id),
            )
        self._notify_admins(
            f"❌ <b>فشل التنفيذ التلقائي للطلب #{order['order_ref']}</b>\n"
            f"📝 السبب: {last_failure_reason or 'غير متاح لدى الموردين'}\n"
            "يرجى المراجعة من قسم طلبات الـ API."
        )
        return {"ok": False, "status": "requires_admin_attention", "message": last_failure_reason}

    def _record_delivery_lookup_issue(self, order_id: int, message: str) -> Dict[str, Any]:
        with self.storage.connection() as conn:
            conn.execute(
                """
                UPDATE api_orders SET sanitized_error = ?, updated_at = ?, reconcile_attempts = reconcile_attempts + 1
                WHERE id = ? AND order_status = 'awaiting_delivery' AND fulfillment_status = 'completed'
                """,
                (message, utc_now_iso(), order_id),
            )
        return {"ok": False, "status": "awaiting_delivery", "message": message}

    def reconcile_order(self, order_id: int) -> Dict[str, Any]:
        """Query the latest supplier for an order in processing or supplier_outcome_unknown state."""
        order = self.get_order(order_id)
        if not order:
            return {"ok": False, "message": "الطلب غير موجود."}
        if order["order_status"] == "supplier_dispatching":
            return {"ok": False, "status": order["order_status"], "message": "إرسال الطلب للمورد ما زال جارياً."}
        if order["order_status"] not in ("processing", "supplier_outcome_unknown", "awaiting_delivery"):
            return {"ok": True, "status": order["order_status"], "message": "الطلب لا يحتاج تسوية."}

        recovery = order["order_status"] == "awaiting_delivery" and order["fulfillment_status"] == "completed"
        with self.storage.connection() as conn:
            attempt = conn.execute(
                "SELECT * FROM fulfillment_attempts WHERE order_id = ? ORDER BY id DESC LIMIT 1",
                (order_id,),
            ).fetchone()
        if not attempt:
            reason = "تعذّر الاسترجاع: لا توجد محاولة تنفيذ مرتبطة بالطلب."
            return self._record_delivery_lookup_issue(order_id, reason) if recovery else {"ok": False, "message": reason}
        if attempt["status"] == "dispatching":
            return {"ok": False, "status": order["order_status"], "message": "إرسال الطلب ما زال جارياً؛ راجع المورد إذا استمر."}

        supplier = self.get_supplier(attempt["supplier_id"])
        if not supplier:
            reason = "تعذّر الاسترجاع: المورد المرتبط بمحاولة التنفيذ غير متاح."
            return self._record_delivery_lookup_issue(order_id, reason) if recovery else {"ok": False, "message": reason}
        external_id = attempt["external_order_id"] or order["external_order_id"]
        if recovery and (not external_id or (order["external_order_id"] and order["external_order_id"] != external_id)):
            return self._record_delivery_lookup_issue(order_id, "تعذّر الاسترجاع: مرجع الطلب الخارجي غائب أو غير متطابق.")
        lookup_id = external_id or attempt["idempotency_key"]
        try:
            adapter = get_adapter_for_supplier(supplier, decrypt_secret)
            res = adapter.get_order_status(lookup_id, extra_context={
                "idempotency_key": attempt["idempotency_key"],
                "telegram_delivery": order["source"] == "telegram",
            })
        except (UnsupportedSupplierProtocolError, SupplierAPIError, EncryptionNotConfiguredError, ValueError) as exc:
            if recovery:
                if getattr(exc, "raw_code", "") == "delivery_order_mismatch":
                    return self._record_delivery_lookup_issue(order_id, "لم يُرسل التسليم: مرجع الطلب في رد المورد غير متطابق.")
                http_status = getattr(exc, "http_status", None)
                detail = f" (HTTP {http_status})" if isinstance(http_status, int) else ""
                return self._record_delivery_lookup_issue(order_id, f"تعذّر استعلام المورد عن بيانات التسليم{detail}. راجع نقطة الاستعلام ومرجع المورد.")
            with self.storage.connection() as conn:
                conn.execute(
                    "UPDATE api_orders SET reconcile_attempts = reconcile_attempts + 1, updated_at = ? WHERE id = ?",
                    (utc_now_iso(), order_id),
                )
            return {"ok": False, "status": order["order_status"], "message": redact_secrets(str(exc))}

        if not res.get("supported"):
            reason = "نقطة الاستعلام عن حالة الطلب غير متاحة لدى المورد."
            if recovery:
                return self._record_delivery_lookup_issue(order_id, reason)
            return {"ok": False, "status": order["order_status"], "message": reason}

        norm = res.get("status")
        now = utc_now_iso()
        if recovery and norm != "completed":
            return self._record_delivery_lookup_issue(order_id, "رد الاستعلام الحالي لا يؤكد اكتمال الطلب لدى المورد.")
        if norm == "completed":
            total_cost = float(order["supplier_cost"]) if recovery else float(res["cost"]) if res.get("cost") is not None else float(attempt["supplier_cost"] or 0.0)
            ext_id = res.get("external_order_id") or attempt["external_order_id"] or ""
            return self._complete_supplier_order(
                order, attempt["id"], supplier, attempt["mapping_id"], ext_id, total_cost, res.get("delivery"),
                delivery_issue=res.get("delivery_issue", ""),
            )

        if order["fulfillment_status"] == "completed":
            # A later supplier response cannot reopen a completed purchase.
            with self.storage.connection() as conn:
                conn.execute("UPDATE api_orders SET updated_at = ? WHERE id = ?", (now, order_id))
            return {"ok": False, "status": order["order_status"], "message": "بيانات التسليم لم تتوفر بعد."}

        if norm == "failed":
            confirmed = res.get("confirmed_not_executed") is True
            failure_note = (
                "أكد المورد عدم تنفيذ الطلب؛ يمكن إعادة المحاولة بعد مراجعة الإدارة."
                if confirmed else "أبلغ المورد بحالة فشل دون تأكيد عدم التنفيذ؛ الشراء الجديد موقوف."
            )
            with self.storage.immediate_transaction() as conn:
                current = conn.execute("SELECT order_status FROM api_orders WHERE id = ?", (order_id,)).fetchone()
                if current["order_status"] not in ("processing", "supplier_outcome_unknown"):
                    return {"ok": False, "status": current["order_status"], "message": "تغيرت حالة الطلب أثناء التسوية."}
                latest = conn.execute(
                    "SELECT id FROM fulfillment_attempts WHERE order_id = ? ORDER BY id DESC LIMIT 1", (order_id,),
                ).fetchone()
                if latest["id"] != attempt["id"]:
                    return {"ok": False, "status": current["order_status"], "message": "تغيرت محاولة التنفيذ أثناء التسوية."}
                conn.execute(
                    "UPDATE fulfillment_attempts SET status = ?, confirmed_not_executed = ?, updated_at = ? WHERE id = ?",
                    ("confirmed_failed" if confirmed else "timeout_unknown", int(confirmed), now, attempt["id"]),
                )
                conn.execute(
                    """
                    UPDATE api_orders
                    SET fulfillment_status = ?, order_status = 'requires_admin_attention',
                        sanitized_error = ?, reconcile_attempts = reconcile_attempts + 1, updated_at = ?
                    WHERE id = ?
                    """,
                    ("failed" if confirmed else "supplier_outcome_unknown", failure_note, now, order_id),
                )
            self._notify_admins(
                f"⚠️ أبلغ المورد بفشل الطلب <code>#{html.escape(order['order_ref'])}</code>. راجع الطلب من لوحة الإدارة."
            )
            return {"ok": confirmed, "status": "requires_admin_attention", "message": failure_note}

        with self.storage.connection() as conn:
            conn.execute(
                "UPDATE api_orders SET reconcile_attempts = reconcile_attempts + 1, updated_at = ? WHERE id = ?",
                (now, order_id),
            )
        return {"ok": True, "status": order["order_status"], "message": f"حالة المورد الحالية: {norm}"}

    def admin_resolve_manual_delivery(self, order_id: int, admin_id: Any, delivery_text: str, *, delivery_html=None) -> Dict[str, Any]:
        order = self.get_order(order_id)
        if not order:
            return {"ok": False, "message": "الطلب غير موجود."}
        status = "delivery_ready" if order["source"] == "telegram" else "completed"
        if not self._delivery_text(delivery_text):
            return {"ok": False, "message": "أرسل بيانات تسليم صالحة وآمنة."}
        now = utc_now_iso()
        payload = json.dumps({"result": delivery_text}, ensure_ascii=False)
        with self.storage.immediate_transaction() as conn:
            updated = conn.execute(
                """
                UPDATE api_orders
                SET fulfillment_status = 'completed', order_status = ?,
                    delivery_payload_json = ?, sanitized_error = '', updated_at = ?, completed_at = ?
                WHERE id = ? AND order_status NOT IN
                    ('completed', 'cancelled', 'refunded', 'delivery_sending', 'delivery_uncertain',
                     'supplier_dispatching', 'processing', 'supplier_outcome_unknown')
                """,
                (status, payload, now, now if status == "completed" else "", order_id),
            )
            if not updated.rowcount:
                return {"ok": False, "message": "حالة الطلب الحالية لا تسمح بالتسليم اليدوي."}
        if delivery_html is not None:
            self.storage.set_meta(f"manual_delivery_html.{order_id}", delivery_html)
        self.storage.add_audit_log("admin", admin_id, "order_manual_delivery", "order", order_id)
        if status == "delivery_ready":
            return self.send_customer_delivery(order_id)
        self.dispatch_client_webhook(order_id, "order.completed")
        return {"ok": True, "message": "تم تسليم الطلب يدوياً وإغلاقه بنجاح."}

    def admin_mark_refunded(self, order_id: int, admin_id: Any, notes: str = "", force: bool = False) -> Dict[str, Any]:
        now = utc_now_iso()
        with self.storage.immediate_transaction() as conn:
            row = conn.execute("SELECT * FROM api_orders WHERE id = ?", (order_id,)).fetchone()
            if not row:
                return {"ok": False, "message": "الطلب غير موجود."}
            order = dict(row)
            if order["order_status"] in ("supplier_dispatching", "processing", "delivery_sending"):
                return {"ok": False, "message": "يوجد إجراء جارٍ لهذا الطلب؛ انتظر نتيجته قبل الاسترداد."}
            if order["order_status"] == "refunded":
                return {"ok": False, "message": "تم استرداد هذا الطلب مسبقاً."}
            if order["order_status"] == "supplier_outcome_unknown" and not force:
                return {
                    "ok": False,
                    "message": "لا يمكن استرداد الطلب تلقائياً ما دامت نتيجة المورد غير مؤكدة (Unknown). قم بالتسوية أولاً أو أكد الإجراء يدوياً.",
                }
            if order["source"] == "exported_api" and order["payment_status"] == "payment_confirmed" and order.get("api_client_id"):
                refund_amt = float(order.get("selling_price") or 0.0)
                if refund_amt > 0:
                    cli = conn.execute("SELECT balance FROM api_clients WHERE id = ?", (order["api_client_id"],)).fetchone()
                    if cli:
                        new_bal = round(float(cli["balance"]) + refund_amt, 2)
                        conn.execute("UPDATE api_clients SET balance = ?, updated_at = ? WHERE id = ?", (new_bal, now, order["api_client_id"]))
                        conn.execute(
                            """
                            INSERT INTO api_client_transactions (
                                client_id, order_ref, trans_type, amount, balance_after, idempotency_key, description, created_at
                            ) VALUES (?, ?, 'order_refund', ?, ?, ?, ?, ?)
                            """,
                            (order["api_client_id"], order["order_ref"], refund_amt, new_bal, f"refund-{order['order_ref']}", f"استرداد طلب #{order['order_ref']}", now),
                        )
            conn.execute(
                """
                UPDATE api_orders
                SET payment_status = 'refunded', order_status = 'refunded',
                    sanitized_error = ?, updated_at = ?
                WHERE id = ?
                """,
                (notes[:300], now, order_id),
            )
        self.storage.add_audit_log("admin", admin_id, "order_refunded", "order", order_id, details={"notes": notes})
        self.dispatch_client_webhook(order_id, "order.refunded")
        return {"ok": True, "message": "تم تحديث حالة الطلب إلى مسترد (Refunded) وإعادة الرصيد عند الاستحقاق."}


class BackgroundReconciler:
    """Periodic daemon worker resuming uncertain orders and refreshing supplier balances."""

    def __init__(self, engine: FulfillmentEngine, interval_seconds: int = 60) -> None:
        self.engine = engine
        self.interval_seconds = max(10, int(interval_seconds))
        self._stop_event = threading.Event()
        self._start_lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        with self._start_lock:
            if self._thread and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(target=self._run_loop, name="GoProReconciler", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()

    def run_once(self) -> None:
        cutoff = (datetime.datetime.now(datetime.timezone.utc) -
                  datetime.timedelta(seconds=self.interval_seconds)).isoformat(timespec="seconds")
        with self.engine.storage.connection() as conn:
            pending_rows = conn.execute(
                """
                SELECT id, order_status, updated_at FROM api_orders
                WHERE order_status IN ('processing', 'supplier_outcome_unknown', 'awaiting_delivery', 'delivery_ready')
                    AND updated_at <= ?
                ORDER BY updated_at ASC, id ASC LIMIT 25
                """,
                (cutoff,),
            ).fetchall()
        for row in pending_rows:
            if self._stop_event.is_set():
                return
            with self.engine.storage.immediate_transaction() as conn:
                reserved = conn.execute(
                    """
                    UPDATE api_orders SET updated_at = ? WHERE id = ? AND updated_at = ? AND order_status = ?
                    """,
                    (utc_now_iso(), row["id"], row["updated_at"], row["order_status"]),
                ).rowcount
            if not reserved:
                continue
            try:
                if row["order_status"] == "delivery_ready":
                    self.engine.send_customer_delivery(int(row["id"]))
                else:
                    self.engine.reconcile_order(int(row["id"]))
            except Exception:
                logging.getLogger(__name__).warning("Unable to reconcile local order id %s.", row["id"])

        now_ts = time.time()
        for supplier in self.engine.list_suppliers(only_enabled=True, mask_secrets=False):
            refresh_secs = max(60, int(supplier.get("balance_refresh_minutes") or 15) * 60)
            with self.engine.storage.connection() as conn:
                snap = conn.execute(
                    "SELECT fetched_at FROM supplier_balance_snapshots WHERE supplier_id = ? ORDER BY id DESC LIMIT 1",
                    (supplier["id"],),
                ).fetchone()
            should_refresh = True
            if snap and snap["fetched_at"]:
                try:
                    last_dt = datetime.datetime.fromisoformat(snap["fetched_at"])
                    if (now_ts - last_dt.timestamp()) < refresh_secs:
                        should_refresh = False
                except Exception:
                    pass
            if should_refresh:
                try:
                    self.engine.refresh_supplier_balance(int(supplier["id"]))
                except Exception:
                    pass

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.run_once()
            except Exception:
                logging.getLogger(__name__).warning("Supplier reconciliation cycle could not complete.")
            self._stop_event.wait(self.interval_seconds)
