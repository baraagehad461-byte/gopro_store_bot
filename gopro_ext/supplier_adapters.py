# -*- coding: utf-8 -*-
"""Modular external supplier adapters for GoPro Store Bot.

Supports configurable REST JSON suppliers via ``ConfigurableRestAdapter`` without
source code changes, and explicitly reports unsupported/proprietary protocols
when a dedicated adapter is required.
"""

from __future__ import annotations

import base64
import json
from abc import ABC, abstractmethod
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlsplit

import requests

from .security import redact_secrets, validate_external_url


class UnsupportedSupplierProtocolError(Exception):
    """Raised when a supplier specifies a protocol without an implemented adapter."""


class SupplierAPIError(Exception):
    """Structured error from a supplier API call.

    ``confirmed_not_executed`` is True ONLY when we are certain the supplier did
    not execute the purchase (e.g., validation/4xx/insufficient balance/unavailable).
    ``ambiguous_timeout`` is True when a request timed out or returned an uncertain
    5xx/transport error after dispatch, requiring reconciliation before any retry.
    """

    def __init__(
        self,
        message: str,
        *,
        http_status: Optional[int] = None,
        confirmed_not_executed: bool = False,
        ambiguous_timeout: bool = False,
        insufficient_balance: bool = False,
        unavailable: bool = False,
        raw_code: str = "",
    ) -> None:
        super().__init__(message)
        self.http_status = http_status
        self.confirmed_not_executed = confirmed_not_executed
        self.ambiguous_timeout = ambiguous_timeout
        self.insufficient_balance = insufficient_balance
        self.unavailable = unavailable
        self.raw_code = raw_code


def is_nice_store(base_url: str) -> bool:
    return urlsplit(base_url).hostname == "my-server-4511db.subhub.tr"


def extract_json_path(payload: Any, path: Optional[str], default: Any = None) -> Any:
    """Safely extract a nested field using dot notation (e.g. ``data.order.id``)."""
    if not path or payload is None:
        return default
    current = payload
    for part in str(path).split("."):
        if isinstance(current, dict):
            if part not in current:
                return default
            current = current[part]
        elif isinstance(current, list):
            if not part.isdigit():
                return default
            idx = int(part)
            if idx < 0 or idx >= len(current):
                return default
            current = current[idx]
        else:
            return default
    return current


def render_template_obj(template: Any, context: Dict[str, Any]) -> Any:
    """Recursively substitute ``{key}`` placeholders inside dict/list/str structures."""
    if isinstance(template, dict):
        return {k: render_template_obj(v, context) for k, v in template.items()}
    if isinstance(template, list):
        return [render_template_obj(v, context) for v in template]
    if isinstance(template, str):
        rendered = template
        for key, val in context.items():
            placeholder = "{" + str(key) + "}"
            if rendered == placeholder:
                return val
            if placeholder in rendered:
                rendered = rendered.replace(placeholder, "" if val is None else str(val))
        return rendered
    return template


# Common REST response envelopes and named delivery artifact fields.
_DELIVERY_FIELD_PRIORITY = (
    "delivered_keys", "delivery_data", "delivery_content", "delivery_text", "delivery",
    "delivered_data", "delivered_content", "delivered_key", "credentials",
    "activation_codes", "activation_code", "redeem_code", "license_key",
    "activation_link", "redeem_link", "invite_link", "download_link",
    "voucher_code", "voucher", "serial_key", "serial_number", "serial", "license",
    "activation", "product_key", "subscription_code", "gift_card_code", "account_details",
    "account_info", "login_details", "access_details",
)
_ENVELOPE_KEYS = frozenset({
    "data", "result", "order", "response", "payload", "output", "details",
    "body", "item", "activation", "delivery", "content", "record",
})

def _normalise_field_name(value: Any) -> str:
    return "".join(ch for ch in str(value).lower() if ch.isalnum())

def find_delivery_artifact(payload: Any) -> Any:
    """Find only a named delivery artifact in conventional response envelopes."""
    queue: List[Tuple[Any, int]] = [(payload, 0)]
    visited = set()
    priority = {_normalise_field_name(name): rank for rank, name in enumerate(_DELIVERY_FIELD_PRIORITY)}
    while queue:
        node, depth = queue.pop(0)
        if depth > 6 or id(node) in visited:
            continue
        if isinstance(node, dict):
            visited.add(id(node))
            candidates = []
            for key, value in node.items():
                label = _normalise_field_name(key)
                if label in priority and value not in (None, "", [], {}):
                    if isinstance(value, (str, dict, list)):
                        candidates.append((priority[label], label, value))
                    elif isinstance(value, int) and not isinstance(value, bool) and label in {
                        "activationcode", "activationcodes", "redeemcode", "licensekey"
                    }:
                        candidates.append((priority[label], label, str(value)))
            if candidates:
                _, label, value = min(candidates, key=lambda item: item[0])
                if label == "deliveredkeys" and isinstance(value, list) and all(isinstance(x, str) for x in value):
                    value = "\n".join(x.strip() for x in value if x.strip())
                return value
            for key, value in node.items():
                if _normalise_field_name(key) in _ENVELOPE_KEYS and isinstance(value, (dict, list)):
                    queue.append((value, depth + 1))
        elif isinstance(node, list):
            visited.add(id(node))
            for value in node[:50]:
                if isinstance(value, (dict, list)):
                    queue.append((value, depth + 1))
    return None

def first_json_value(payload: Any, paths: List[Optional[str]]) -> Any:
    for path in paths:
        if not path:
            continue
        value = extract_json_path(payload, path)
        if value is not None and value != "":
            return value
    return None


class BaseSupplierAdapter(ABC):
    """Abstract base class for external supplier integrations."""

    protocol_name: str = "base"

    def __init__(self, supplier_cfg: Dict[str, Any], secret: str = "", extra_auth: str = "") -> None:
        self.cfg = supplier_cfg
        self.secret = secret or ""
        self.extra_auth = extra_auth or ""

    @abstractmethod
    def get_capabilities(self) -> Dict[str, bool]:
        """Return capability flags supported by this supplier configuration."""

    @abstractmethod
    def test_connection(self) -> Dict[str, Any]:
        """Verify connectivity and authentication safely without placing an order."""

    @abstractmethod
    def list_products(self, search: str = "") -> List[Dict[str, Any]]:
        """Discover products when supported by the supplier."""

    @abstractmethod
    def get_product_details(self, selector_type: str, selector_value: str, custom_params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Fetch product details / availability / cost without purchasing."""

    @abstractmethod
    def get_balance(self) -> Dict[str, Any]:
        """Fetch supplier balance when supported, or report unsupported."""

    @abstractmethod
    def create_order(self, order_context: Dict[str, Any]) -> Dict[str, Any]:
        """Place a purchase/activation order with the supplier."""

    @abstractmethod
    def get_order_status(self, external_order_id: str, extra_context: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Reconcile an existing supplier order status."""

    @abstractmethod
    def topup_balance(self, amount: float, metadata: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Top up supplier balance if explicitly supported by API."""


class ConfigurableRestAdapter(BaseSupplierAdapter):
    """Config-driven REST/JSON adapter for common supplier HTTP APIs."""

    protocol_name = "generic_rest"

    def __init__(self, supplier_cfg: Dict[str, Any], secret: str = "", extra_auth: str = "") -> None:
        super().__init__(supplier_cfg, secret=secret, extra_auth=extra_auth)
        self.base_url = (supplier_cfg.get("base_url") or "").rstrip("/") + "/"
        self.auth_type = (supplier_cfg.get("auth_type") or "bearer").lower()
        self.auth_header_name = supplier_cfg.get("auth_header_name") or "Authorization"
        self.auth_query_param = supplier_cfg.get("auth_query_param") or "api_key"
        self.timeout_seconds = max(3, min(120, int(supplier_cfg.get("timeout_seconds") or 20)))
        self.max_retries = max(0, min(5, int(supplier_cfg.get("max_retries") or 1)))
        self.default_headers = self._parse_json_field(supplier_cfg.get("headers_json"), {})
        self.default_params = self._parse_json_field(supplier_cfg.get("params_json"), {})
        self.endpoints = self._parse_json_field(supplier_cfg.get("endpoints_json"), {})
        self.request_mapping = self._parse_json_field(supplier_cfg.get("request_mapping_json"), {})
        self.response_mapping = self._parse_json_field(supplier_cfg.get("response_mapping_json"), {})
        self.currency = supplier_cfg.get("currency") or "EGP"

    @staticmethod
    def _parse_json_field(raw: Any, fallback: Any) -> Any:
        if isinstance(raw, (dict, list)):
            return raw
        if not raw:
            return fallback
        try:
            return json.loads(raw)
        except (TypeError, ValueError):
            return fallback

    def _safe_error(self, msg: str) -> str:
        return redact_secrets(msg, extra_secrets=[self.secret, self.extra_auth])

    def _build_url(self, path_or_url: str, context: Optional[Dict[str, Any]] = None) -> str:
        rendered = str(render_template_obj(path_or_url, context or {}))
        if rendered.startswith("http://") or rendered.startswith("https://"):
            target = rendered
        else:
            target = urljoin(self.base_url, rendered.lstrip("/"))
        return validate_external_url(target)

    def _build_auth(self, headers: Dict[str, str], params: Dict[str, Any]) -> None:
        if self.auth_type == "none":
            return
        if self.auth_type == "bearer" and self.secret:
            headers[self.auth_header_name or "Authorization"] = f"Bearer {self.secret}"
        elif self.auth_type == "header_key" and self.secret:
            headers[self.auth_header_name or "X-API-Key"] = self.secret
        elif self.auth_type == "query_key" and self.secret:
            params[self.auth_query_param or "api_key"] = self.secret
        elif self.auth_type == "basic" and self.secret:
            creds = f"{self.secret}:{self.extra_auth}" if self.extra_auth else self.secret
            encoded = base64.b64encode(creds.encode("utf-8")).decode("ascii")
            headers[self.auth_header_name or "Authorization"] = f"Basic {encoded}"

    def _request(
        self,
        method: str,
        path_or_url: str,
        *,
        params: Optional[Dict[str, Any]] = None,
        json_body: Optional[Dict[str, Any]] = None,
        context: Optional[Dict[str, Any]] = None,
        allow_retry: bool = False,
        is_order_creation: bool = False,
    ) -> Tuple[int, Any]:
        target_url = self._build_url(path_or_url, context=context)
        req_headers: Dict[str, str] = {"Accept": "application/json"}
        req_headers.update({str(k): str(v) for k, v in self.default_headers.items()})
        req_params: Dict[str, Any] = dict(self.default_params)
        if params:
            req_params.update(params)
        self._build_auth(req_headers, req_params)

        http_method = method.upper().strip()
        attempts = (1 + self.max_retries) if (allow_retry and http_method in ("GET", "HEAD")) else 1

        last_err: Optional[Exception] = None
        for attempt in range(attempts):
            try:
                resp = requests.request(
                    method=http_method,
                    url=target_url,
                    headers=req_headers,
                    params=req_params or None,
                    json=json_body,
                    timeout=self.timeout_seconds,
                    allow_redirects=False,
                )
            except requests.Timeout as exc:
                last_err = exc
                if attempt + 1 < attempts:
                    continue
                raise SupplierAPIError(
                    self._safe_error(f"Supplier request timed out: {exc}"),
                    confirmed_not_executed=not is_order_creation,
                    ambiguous_timeout=is_order_creation,
                ) from exc
            except requests.ConnectionError as exc:
                last_err = exc
                if attempt + 1 < attempts:
                    continue
                # Connection errors on POST order creation can still be ambiguous if
                # connection dropped mid-response.
                raise SupplierAPIError(
                    self._safe_error(f"Supplier connection error: {exc}"),
                    confirmed_not_executed=not is_order_creation,
                    ambiguous_timeout=is_order_creation,
                ) from exc
            except requests.RequestException as exc:
                raise SupplierAPIError(
                    self._safe_error(f"Supplier HTTP client error: {exc}"),
                    confirmed_not_executed=not is_order_creation,
                    ambiguous_timeout=is_order_creation,
                ) from exc

            try:
                body_data = resp.json() if resp.content else {}
            except ValueError:
                body_data = {"raw_text": (resp.text or "")[:500]}

            if 200 <= resp.status_code < 300:
                return resp.status_code, body_data

            err_msg = (
                extract_json_path(body_data, "error.message")
                or extract_json_path(body_data, "message")
                or extract_json_path(body_data, "error")
                or f"HTTP {resp.status_code}"
            )
            err_lower = str(err_msg).lower()
            insufficient = any(tok in err_lower for tok in ("insufficient", "low balance", "not enough balance", "credit")) or resp.status_code == 402
            unavailable = any(tok in err_lower for tok in ("out of stock", "unavailable", "not available", "sold out"))

            if is_order_creation and (resp.status_code in (408, 429) or resp.status_code >= 500 or resp.is_redirect):
                raise SupplierAPIError(
                    self._safe_error(f"Ambiguous supplier response ({resp.status_code}): {err_msg}"),
                    http_status=resp.status_code,
                    confirmed_not_executed=False,
                    ambiguous_timeout=True,
                )

            if not is_order_creation and resp.status_code >= 500 and attempt + 1 < attempts:
                continue

            raise SupplierAPIError(
                self._safe_error(f"Supplier returned HTTP {resp.status_code}: {err_msg}"),
                http_status=resp.status_code,
                confirmed_not_executed=True,
                insufficient_balance=insufficient,
                unavailable=unavailable,
            )

        raise SupplierAPIError(self._safe_error(f"Supplier request failed: {last_err}"), confirmed_not_executed=not is_order_creation)

    def get_capabilities(self) -> Dict[str, bool]:
        ep = self.endpoints
        return {
            "test_connection": bool(ep.get("test") or ep.get("balance") or ep.get("products_list")),
            "product_discovery": bool(ep.get("products_list", {}).get("path")),
            "product_details": bool(ep.get("product_details", {}).get("path")),
            "balance": bool(ep.get("balance", {}).get("path")),
            "order_creation": bool(ep.get("create_order", {}).get("path")),
            "order_status": bool(ep.get("order_status", {}).get("path")),
            "balance_topup": bool(ep.get("topup", {}).get("path")),
            "webhooks": bool(self._parse_json_field(self.cfg.get("webhook_config_json"), {}).get("enabled")),
        }

    def test_connection(self) -> Dict[str, Any]:
        # Validate base URL first even if no dedicated test endpoint exists
        validate_external_url(self.base_url)
        ep = self.endpoints.get("test") or self.endpoints.get("balance") or self.endpoints.get("products_list")
        if not ep or not ep.get("path"):
            return {
                "ok": False,
                "status": "unconfigured_endpoint",
                "message": "لم يتم ضبط مسار اختبار اتصال أو رصيد أو منتجات لهذا المورد بعد.",
                "capabilities": self.get_capabilities(),
            }
        method = ep.get("method", "GET")
        code, data = self._request(method, ep["path"], allow_retry=(method.upper() == "GET"))
        return {
            "ok": True,
            "status": "connected",
            "http_status": code,
            "message": "تم الاتصال بالمورد والتحقق من الاستجابة بنجاح.",
            "capabilities": self.get_capabilities(),
            "sample_keys": list(data.keys())[:10] if isinstance(data, dict) else [],
        }

    def list_products(self, search: str = "") -> List[Dict[str, Any]]:
        ep = self.endpoints.get("products_list") or {}
        path = ep.get("path")
        if not path:
            raise SupplierAPIError("هذا المورد لا يدعم جلب قائمة المنتجات تلقائياً.", confirmed_not_executed=True)

        method = ep.get("method", "GET")
        _, data = self._request(method, path, allow_retry=(method.upper() == "GET"))
        items_path = ep.get("items_path", "products")
        raw_items = data if (items_path in ("", "$", None) and isinstance(data, list)) else extract_json_path(data, items_path)
        if raw_items is None and isinstance(data, dict):
            for candidate in ("data", "items", "products", "results"):
                if isinstance(data.get(candidate), list):
                    raw_items = data[candidate]
                    break
        if raw_items is None and isinstance(data, list):
            raw_items = data
        if not isinstance(raw_items, list):
            return []

        id_path = ep.get("id_path", "id")
        name_path = ep.get("name_path", "name")
        price_path = ep.get("price_path", "price")
        curr_path = ep.get("currency_path", "currency")
        avail_path = ep.get("available_path", "available")

        needle = (search or "").strip().lower()
        normalized: List[Dict[str, Any]] = []
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            ext_id = extract_json_path(item, id_path)
            ext_name = str(extract_json_path(item, name_path, "") or "")
            if needle and needle not in ext_name.lower() and needle not in str(ext_id or "").lower():
                continue
            normalized.append(
                {
                    "id": "" if ext_id is None else str(ext_id),
                    "name": ext_name or str(ext_id or ""),
                    "price": extract_json_path(item, price_path),
                    "currency": extract_json_path(item, curr_path, self.currency),
                    "available": extract_json_path(item, avail_path, True),
                    "raw": item,
                }
            )
        return normalized

    def get_product_details(
        self,
        selector_type: str,
        selector_value: str,
        custom_params: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        ep = self.endpoints.get("product_details") or {}
        path = ep.get("path")
        if not path:
            # Try discovery fallback if supported
            if self.endpoints.get("products_list", {}).get("path"):
                items = self.list_products()
                for item in items:
                    if str(item.get("id")) == str(selector_value) or item.get("name") == selector_value:
                        return {"supported": True, **item}
            return {
                "supported": False,
                "id": selector_value,
                "selector_type": selector_type,
                "available": None,
                "price": None,
                "currency": self.currency,
            }

        ctx = {
            "selector_type": selector_type,
            "selector_value": selector_value,
            "product_id": selector_value,
            **(custom_params or {}),
        }
        method = ep.get("method", "GET")
        req_params = render_template_obj(ep.get("params", {}), ctx) if ep.get("params") else None
        _, data = self._request(method, path, params=req_params, context=ctx, allow_retry=(method.upper() == "GET"))
        return {
            "supported": True,
            "id": str(extract_json_path(data, ep.get("id_path", "id"), selector_value)),
            "name": extract_json_path(data, ep.get("name_path", "name"), ""),
            "price": extract_json_path(data, ep.get("price_path", "price")),
            "currency": extract_json_path(data, ep.get("currency_path", "currency"), self.currency),
            "available": extract_json_path(data, ep.get("available_path", "available"), True),
            "raw": data,
        }

    def _read_supplier_state(self, endpoint: Dict[str, Any], context: Optional[Dict[str, Any]] = None) -> Tuple[int, Any]:
        if str(endpoint.get("method", "GET")).strip().upper() != "GET":
            raise SupplierAPIError("الاستعلام الآلي عن حالة المورد أو رصيده يتطلب نقطة GET موثقة.")
        return self._request("GET", endpoint["path"], context=context, allow_retry=True)

    def get_balance(self) -> Dict[str, Any]:
        ep = self.endpoints.get("balance") or {}
        path = ep.get("path")
        if not path:
            return {
                "supported": False,
                "balance": None,
                "currency": self.currency,
                "status": "unsupported",
                "message": "المورد لا يوفر نقطة نهاية للاستعلام عن الرصيد.",
            }
        _, data = self._read_supplier_state(ep)
        bal_path = ep.get("balance_path", "balance")
        curr_path = ep.get("currency_path", "currency")
        raw_bal = extract_json_path(data, bal_path)
        if raw_bal is None and isinstance(data, dict):
            for candidate in ("balance", "data.balance", "wallet.balance", "credit", "amount"):
                raw_bal = extract_json_path(data, candidate)
                if raw_bal is not None:
                    break
        if raw_bal is None:
            return {
                "supported": True,
                "balance": None,
                "currency": extract_json_path(data, curr_path, self.currency),
                "status": "unknown",
                "message": "تعذر قراءة حقل الرصيد من استجابة المورد.",
            }
        try:
            bal_float = float(raw_bal)
        except (TypeError, ValueError):
            bal_float = None
        return {
            "supported": True,
            "balance": bal_float,
            "currency": str(extract_json_path(data, curr_path, self.currency) or self.currency),
            "status": "ok" if bal_float is not None else "unknown",
            "message": "تم تحديث الرصيد بنجاح.",
        }

    def create_order(self, order_context: Dict[str, Any]) -> Dict[str, Any]:
        ep = self.endpoints.get("create_order") or {}
        path = ep.get("path")
        if not path:
            raise SupplierAPIError(
                "لم يتم ضبط نقطة نهاية إنشاء الطلب (create_order) لهذا المورد.",
                confirmed_not_executed=True,
            )

        body_template = self.request_mapping or {
            "selector_type": "{selector_type}",
            "product_id": "{selector_value}",
            "quantity": "{quantity}",
            "customer_email": "{customer_email}",
            "idempotency_key": "{idempotency_key}",
        }
        custom_body = order_context.get("custom_body") or {}
        merged_template = dict(body_template)
        if isinstance(custom_body, dict):
            merged_template.update(custom_body)

        body = render_template_obj(merged_template, order_context)
        params_tpl = ep.get("params") or order_context.get("custom_params") or {}
        req_params = render_template_obj(params_tpl, order_context) if params_tpl else None
        method = ep.get("method", "POST")

        _, data = self._request(
            method,
            path,
            params=req_params,
            json_body=body if method.upper() in ("POST", "PUT", "PATCH") else None,
            context=order_context,
            allow_retry=False,
            is_order_creation=True,
        )

        rm = self.response_mapping
        ext_id = first_json_value(data, [
            rm.get("external_order_id_path"), "order_id", "data.order_id", "order.id",
            "data.order.id", "data.id", "result.order_id", "result.id", "result.data.id",
            "response.order_id", "response.id", "payload.order_id", "payload.id", "id",
        ])
        configured_status_path = ep.get("status_path") or rm.get("status_path")
        raw_status_value = first_json_value(data, [
            configured_status_path, "data.order.status", "order.status", "result.order.status",
            "payload.order.status", "response.data.order.status", "result.data.status",
            "data.status", "response.data.status", "response.status", "payload.status", "status",
        ])
        cost_val = first_json_value(data, [rm.get("cost_path"), "cost", "data.cost", "order.cost", "data.order.cost"])
        delivery_path = ep.get("delivery_path") or rm.get("delivery_path")
        delivery, delivery_issue = self._delivery_result(
            data, delivery_path, bool(order_context.get("telegram_delivery")), creation=True,
        )
        raw_status = str(raw_status_value or ("completed" if delivery is not None else "processing")).lower()

        completed_set = {s.lower() for s in rm.get("completed_statuses", ["completed", "complete", "success", "successful", "delivered", "fulfilled", "done", "finished", "activated"])}
        failed_set = {s.lower() for s in rm.get("failed_statuses", ["failed", "rejected", "cancelled", "canceled", "unavailable", "insufficient_balance", "error"])}

        if raw_status in failed_set:
            err_txt = str(extract_json_path(data, rm.get("error_path", "error")) or raw_status)
            raise SupplierAPIError(
                self._safe_error(f"Supplier rejected order: {err_txt}"),
                confirmed_not_executed=True,
                insufficient_balance=("balance" in err_txt.lower() or raw_status == "insufficient_balance"),
                unavailable=("unavail" in err_txt.lower() or "stock" in err_txt.lower()),
            )

        normalized_status = "completed" if raw_status in completed_set else "processing"
        return {
            "external_order_id": "" if ext_id is None else str(ext_id),
            "status": normalized_status,
            "raw_status": raw_status,
            "cost": float(cost_val) if cost_val is not None else None,
            "delivery": delivery,
            "delivery_issue": delivery_issue,
            "raw": data,
        }

    def _delivery_result(
        self, data: Any, configured_path: Optional[str], telegram: bool, *, creation: bool,
    ) -> Tuple[Any, str]:
        delivery = self._extract_delivery(data, configured_path, telegram, creation=creation)
        if not telegram:
            return delivery, ""
        if delivery is None:
            issue = (
                "مسار التسليم المضبوط غير موجود أو لا يحتوي على حقل تسليم معروف."
                if configured_path else "لم يعثر محرك التسليم الموحد على حقل تسليم معروف في رد المورد."
            )
            return None, issue
        if not delivery or (isinstance(delivery, str) and not delivery.strip()):
            return None, "حقل التسليم موجود في رد المورد لكنه فارغ."
        return delivery, ""

    @staticmethod
    def _extract_delivery(data: Any, configured_path: Optional[str], telegram: bool, *, creation: bool) -> Any:
        if configured_path:
            selected = extract_json_path(data, configured_path)
            if selected not in (None, "", [], {}):
                leaf = _normalise_field_name(configured_path.split(".")[-1])
                if telegram and isinstance(selected, (dict, list)) and leaf in _ENVELOPE_KEYS:
                    nested = find_delivery_artifact(selected)
                    if nested is not None:
                        return nested
                else:
                    return selected
        if telegram:
            return find_delivery_artifact(data)
        delivery = extract_json_path(data, configured_path or "delivery")
        if delivery is None:
            delivery = extract_json_path(data, "data.delivery")
        if delivery is None:
            delivery = extract_json_path(data, "result")
            if delivery is None and creation:
                delivery = extract_json_path(data, "credentials")
        return delivery

    def get_order_status(self, external_order_id: str, extra_context: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        ep = self.endpoints.get("order_status") or {}
        path = ep.get("path")
        if not path:
            return {"supported": False, "status": "unknown"}

        ctx = {"external_order_id": external_order_id, "order_id": external_order_id, **(extra_context or {})}
        _, data = self._read_supplier_state(ep, ctx)
        rm = self.response_mapping
        configured_status_path = ep.get("status_path") or rm.get("status_path")
        raw_status_value = first_json_value(data, [
            configured_status_path, "data.order.status", "order.status", "result.order.status",
            "payload.order.status", "response.data.order.status", "result.data.status",
            "data.status", "response.data.status", "response.status", "payload.status", "status",
        ])
        delivery_path = ep.get("delivery_path") or rm.get("delivery_path")
        if is_nice_store(self.base_url):
            # The same order has a numeric order_id and an ORD-... public_id.
            # Validate the requested identifier against its own namespace.
            requested = str(external_order_id)
            internal_ids = {str(value) for path in ("order_id", "data.order_id", "order.order_id",
                            "data.order.order_id", "order.id", "data.order.id")
                            if (value := extract_json_path(data, path)) is not None}
            public_ids = {str(value) for path in ("public_id", "data.public_id", "order.public_id",
                          "data.order.public_id") if (value := extract_json_path(data, path)) is not None}
            reported = public_ids if requested.startswith("ORD-") and public_ids else internal_ids
            if reported and reported != {requested}:
                raise SupplierAPIError("مرجع الطلب في رد Nice Store لا يطابق المرجع المطلوب.",
                                       raw_code="delivery_order_mismatch")
        delivery, delivery_issue = self._delivery_result(
            data, delivery_path, bool(ctx.get("telegram_delivery")), creation=False,
        )
        if raw_status_value is None and delivery is not None:
            raw_status_value = "completed"
        raw_status = str(raw_status_value or "unknown").lower()
        cost_val = first_json_value(data, [rm.get("cost_path"), "cost", "data.cost", "order.cost", "data.order.cost"])

        completed_set = {s.lower() for s in rm.get("completed_statuses", ["completed", "complete", "success", "successful", "delivered", "fulfilled", "done", "finished", "activated"])}
        failed_set = {s.lower() for s in rm.get("failed_statuses", ["failed", "rejected", "cancelled", "canceled", "refunded", "error"])}
        if raw_status in completed_set:
            norm = "completed"
        elif raw_status in failed_set:
            norm = "failed"
        elif raw_status in ("unknown", ""):
            norm = "unknown"
        else:
            norm = "processing"

        return {
            "supported": True,
            "external_order_id": external_order_id,
            "status": norm,
            "confirmed_not_executed": (
                norm == "failed"
                and bool(ep.get("confirmed_not_executed_path"))
                and extract_json_path(data, ep["confirmed_not_executed_path"]) is True
            ),
            "raw_status": raw_status,
            "delivery": delivery,
            "delivery_issue": delivery_issue,
            "cost": float(cost_val) if cost_val is not None else None,
            "raw": data,
        }

    def topup_balance(self, amount: float, metadata: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        ep = self.endpoints.get("topup") or {}
        path = ep.get("path")
        if not path:
            raise SupplierAPIError("هذا المورد لا يدعم شحن الرصيد عبر الـ API.", confirmed_not_executed=True)
        ctx = {"amount": amount, **(metadata or {})}
        body = render_template_obj(ep.get("body", {"amount": "{amount}"}), ctx)
        method = ep.get("method", "POST")
        _, data = self._request(method, path, json_body=body, context=ctx, allow_retry=False, is_order_creation=True)
        return {"ok": True, "data": data}


ADAPTER_REGISTRY = {
    "generic_rest": ConfigurableRestAdapter,
}


def get_adapter_for_supplier(supplier_row: Dict[str, Any], decrypt_fn: Any) -> BaseSupplierAdapter:
    """Instantiate the appropriate modular adapter for a supplier record."""
    adapter_type = (supplier_row.get("adapter_type") or "generic_rest").strip().lower()
    adapter_cls = ADAPTER_REGISTRY.get(adapter_type)
    if adapter_cls is None:
        raise UnsupportedSupplierProtocolError(
            f"البروتوكول '{adapter_type}' غير مدعوم بالمحول العام؛ يتطلب إنشاء محول مخصص (Dedicated Adapter)."
        )
    secret = decrypt_fn(supplier_row.get("encrypted_secret") or "")
    extra_auth = decrypt_fn(supplier_row.get("encrypted_extra_auth") or "")
    return adapter_cls(supplier_row, secret=secret, extra_auth=extra_auth)
