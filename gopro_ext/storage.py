# -*- coding: utf-8 -*-
"""Isolated persistent SQLite storage for GoPro Store Bot extensions.

All new feature tables live in ``gopro_extensions.sqlite3`` (or ``GOPRO_EXTENSIONS_DB_PATH``),
completely separate from protected production files (``shop_bot.sqlite3``, ``store_data.json``,
``admins.json``, ``resellers.json``, ``coupons.json``, ``user_roles.json``).
"""

from __future__ import annotations

import datetime
import json
import os
import sqlite3
import threading
from contextlib import contextmanager
from typing import Any, Dict, Iterator, List, Optional

from .security import redact_secrets

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_EXT_DB_PATH = os.path.join(BASE_DIR, "gopro_extensions.sqlite3")
DEFAULT_LEGACY_DB_PATH = os.path.join(BASE_DIR, "shop_bot.sqlite3")


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 seconds format."""
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


class ExtensionsStorage:
    """Thread-safe SQLite manager for all new extension features."""

    def __init__(
        self,
        db_path: Optional[str] = None,
        legacy_db_path: Optional[str] = None,
    ) -> None:
        self.db_path = db_path or os.getenv("GOPRO_EXTENSIONS_DB_PATH") or DEFAULT_EXT_DB_PATH
        self.legacy_db_path = legacy_db_path or os.getenv("SHOP_BOT_DB_PATH") or DEFAULT_LEGACY_DB_PATH
        self._lock = threading.RLock()
        self.initialize()

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        """Yield a read/write SQLite connection with automatic commit/rollback."""
        with self._lock:
            conn = sqlite3.connect(self.db_path, timeout=30, isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("BEGIN")
            try:
                yield conn
                conn.execute("COMMIT")
            except BaseException:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.close()

    @contextmanager
    def immediate_transaction(self) -> Iterator[sqlite3.Connection]:
        """Yield a serialized IMMEDIATE transaction for atomic financial/claim operations."""
        with self._lock:
            conn = sqlite3.connect(self.db_path, timeout=30, isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.execute("COMMIT")
            except BaseException:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.close()

    @contextmanager
    def legacy_readonly_connection(self) -> Iterator[Optional[sqlite3.Connection]]:
        """Open ``shop_bot.sqlite3`` strictly in read-only mode (never creates or writes)."""
        if not self.legacy_db_path or not os.path.exists(self.legacy_db_path):
            yield None
            return
        abs_path = os.path.abspath(self.legacy_db_path).replace("\\", "/")
        uri_path = f"file:{abs_path}?mode=ro"
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = sqlite3.connect(uri_path, uri=True, timeout=10)
            conn.row_factory = sqlite3.Row
            yield conn
        except sqlite3.Error:
            yield None
        finally:
            if conn is not None:
                conn.close()

    def initialize(self) -> None:
        """Create extension tables and indexes idempotently."""
        parent = os.path.dirname(os.path.abspath(self.db_path))
        if parent and not os.path.exists(parent):
            os.makedirs(parent, exist_ok=True)

        with self._lock:
            conn = sqlite3.connect(self.db_path, timeout=30)
            conn.row_factory = sqlite3.Row
            try:
                conn.execute("PRAGMA journal_mode = WAL")
                conn.execute("PRAGMA foreign_keys = ON")

                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS ext_meta (
                        meta_key TEXT PRIMARY KEY,
                        meta_value TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS suppliers (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        name TEXT NOT NULL UNIQUE,
                        adapter_type TEXT NOT NULL DEFAULT 'generic_rest',
                        base_url TEXT NOT NULL,
                        auth_type TEXT NOT NULL DEFAULT 'bearer',
                        auth_header_name TEXT DEFAULT 'Authorization',
                        auth_query_param TEXT DEFAULT 'api_key',
                        encrypted_secret TEXT DEFAULT '',
                        encrypted_extra_auth TEXT DEFAULT '',
                        payment_model TEXT NOT NULL DEFAULT 'prepaid_wallet',
                        currency TEXT NOT NULL DEFAULT 'EGP',
                        credit_limit REAL NOT NULL DEFAULT 0.0,
                        low_balance_threshold REAL NOT NULL DEFAULT 0.0,
                        balance_refresh_minutes INTEGER NOT NULL DEFAULT 15,
                        enabled INTEGER NOT NULL DEFAULT 1,
                        status TEXT NOT NULL DEFAULT 'untested',
                        last_error TEXT DEFAULT '',
                        last_checked_at TEXT DEFAULT '',
                        timeout_seconds INTEGER NOT NULL DEFAULT 20,
                        max_retries INTEGER NOT NULL DEFAULT 1,
                        headers_json TEXT NOT NULL DEFAULT '{}',
                        params_json TEXT NOT NULL DEFAULT '{}',
                        endpoints_json TEXT NOT NULL DEFAULT '{}',
                        request_mapping_json TEXT NOT NULL DEFAULT '{}',
                        response_mapping_json TEXT NOT NULL DEFAULT '{}',
                        webhook_config_json TEXT NOT NULL DEFAULT '{}',
                        capabilities_json TEXT NOT NULL DEFAULT '{}',
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS supplier_product_mappings (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        supplier_id INTEGER NOT NULL,
                        local_product_key TEXT NOT NULL,
                        local_package_id TEXT NOT NULL,
                        selector_type TEXT NOT NULL DEFAULT 'product_id',
                        external_selector_value TEXT NOT NULL,
                        external_product_name TEXT DEFAULT '',
                        external_url TEXT DEFAULT '',
                        custom_params_json TEXT NOT NULL DEFAULT '{}',
                        custom_body_json TEXT NOT NULL DEFAULT '{}',
                        priority INTEGER NOT NULL DEFAULT 10,
                        enabled INTEGER NOT NULL DEFAULT 1,
                        supplier_cost REAL NOT NULL DEFAULT 0.0,
                        supplier_currency TEXT NOT NULL DEFAULT 'EGP',
                        max_acceptable_cost REAL,
                        min_profit REAL,
                        availability_status TEXT NOT NULL DEFAULT 'unknown',
                        selection_strategy TEXT NOT NULL DEFAULT 'priority',
                        pause_on_cost_breach INTEGER NOT NULL DEFAULT 1,
                        notes TEXT DEFAULT '',
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        FOREIGN KEY (supplier_id) REFERENCES suppliers(id) ON DELETE CASCADE
                    );
                    CREATE INDEX IF NOT EXISTS idx_mapping_local ON supplier_product_mappings(local_product_key, local_package_id, enabled);
                    CREATE INDEX IF NOT EXISTS idx_mapping_supplier ON supplier_product_mappings(supplier_id);

                    CREATE TABLE IF NOT EXISTS supplier_balance_snapshots (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        supplier_id INTEGER NOT NULL,
                        balance REAL,
                        currency TEXT DEFAULT 'EGP',
                        supported INTEGER NOT NULL DEFAULT 0,
                        status TEXT NOT NULL DEFAULT 'unknown',
                        raw_message TEXT DEFAULT '',
                        low_alert_sent INTEGER NOT NULL DEFAULT 0,
                        fetched_at TEXT NOT NULL,
                        FOREIGN KEY (supplier_id) REFERENCES suppliers(id) ON DELETE CASCADE
                    );
                    CREATE INDEX IF NOT EXISTS idx_sup_bal_sup ON supplier_balance_snapshots(supplier_id, id DESC);

                    CREATE TABLE IF NOT EXISTS api_clients (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        client_name TEXT NOT NULL,
                        reseller_user_id INTEGER,
                        key_prefix TEXT NOT NULL,
                        api_key_hash TEXT NOT NULL UNIQUE,
                        payment_policy TEXT NOT NULL DEFAULT 'prepaid',
                        balance REAL NOT NULL DEFAULT 0.0,
                        currency TEXT NOT NULL DEFAULT 'EGP',
                        credit_limit REAL NOT NULL DEFAULT 0.0,
                        rate_limit_per_min INTEGER NOT NULL DEFAULT 60,
                        allowed_operations_json TEXT NOT NULL DEFAULT '["list_products","get_product","get_balance","create_order","get_order"]',
                        allow_all_products INTEGER NOT NULL DEFAULT 0,
                        webhook_url TEXT DEFAULT '',
                        encrypted_webhook_secret TEXT DEFAULT '',
                        enabled INTEGER NOT NULL DEFAULT 1,
                        revoked_at TEXT DEFAULT '',
                        last_used_at TEXT DEFAULT '',
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_api_clients_hash ON api_clients(api_key_hash);

                    CREATE TABLE IF NOT EXISTS api_client_permissions (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        client_id INTEGER NOT NULL,
                        local_product_key TEXT NOT NULL,
                        local_package_id TEXT NOT NULL DEFAULT '*',
                        custom_price REAL,
                        enabled INTEGER NOT NULL DEFAULT 1,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        UNIQUE(client_id, local_product_key, local_package_id),
                        FOREIGN KEY (client_id) REFERENCES api_clients(id) ON DELETE CASCADE
                    );

                    CREATE TABLE IF NOT EXISTS api_client_transactions (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        client_id INTEGER NOT NULL,
                        order_ref TEXT DEFAULT '',
                        trans_type TEXT NOT NULL,
                        amount REAL NOT NULL,
                        balance_after REAL NOT NULL,
                        idempotency_key TEXT DEFAULT '',
                        description TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        FOREIGN KEY (client_id) REFERENCES api_clients(id) ON DELETE CASCADE
                    );
                    CREATE INDEX IF NOT EXISTS idx_api_tx_client ON api_client_transactions(client_id, id DESC);

                    CREATE TABLE IF NOT EXISTS api_orders (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        order_ref TEXT NOT NULL UNIQUE,
                        source TEXT NOT NULL,
                        legacy_request_id INTEGER,
                        api_client_id INTEGER,
                        customer_user_id INTEGER,
                        customer_ref TEXT DEFAULT '',
                        idempotency_key TEXT DEFAULT '',
                        local_product_key TEXT NOT NULL,
                        local_package_id TEXT NOT NULL,
                        product_name TEXT DEFAULT '',
                        package_name TEXT DEFAULT '',
                        quantity INTEGER NOT NULL DEFAULT 1,
                        customer_email TEXT DEFAULT '',
                        customer_phone TEXT DEFAULT '',
                        custom_fields_json TEXT NOT NULL DEFAULT '{}',
                        selling_price REAL NOT NULL DEFAULT 0.0,
                        supplier_cost REAL NOT NULL DEFAULT 0.0,
                        fees REAL NOT NULL DEFAULT 0.0,
                        gross_margin REAL NOT NULL DEFAULT 0.0,
                        currency TEXT NOT NULL DEFAULT 'EGP',
                        payment_status TEXT NOT NULL DEFAULT 'awaiting_payment',
                        fulfillment_status TEXT NOT NULL DEFAULT 'fulfillment_pending',
                        order_status TEXT NOT NULL DEFAULT 'awaiting_payment',
                        supplier_id INTEGER,
                        mapping_id INTEGER,
                        external_order_id TEXT DEFAULT '',
                        delivery_payload_json TEXT NOT NULL DEFAULT '{}',
                        sanitized_error TEXT DEFAULT '',
                        reconcile_attempts INTEGER NOT NULL DEFAULT 0,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        completed_at TEXT DEFAULT ''
                    );
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_api_orders_client_idem
                        ON api_orders(api_client_id, idempotency_key)
                        WHERE api_client_id IS NOT NULL AND idempotency_key != '';
                    CREATE INDEX IF NOT EXISTS idx_api_orders_status ON api_orders(order_status, fulfillment_status);
                    CREATE INDEX IF NOT EXISTS idx_api_orders_legacy ON api_orders(legacy_request_id);

                    CREATE TABLE IF NOT EXISTS fulfillment_attempts (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        order_id INTEGER NOT NULL,
                        attempt_no INTEGER NOT NULL,
                        supplier_id INTEGER NOT NULL,
                        mapping_id INTEGER,
                        idempotency_key TEXT NOT NULL UNIQUE,
                        status TEXT NOT NULL,
                        external_order_id TEXT DEFAULT '',
                        supplier_cost REAL DEFAULT 0.0,
                        currency TEXT DEFAULT 'EGP',
                        request_summary_json TEXT NOT NULL DEFAULT '{}',
                        response_summary_json TEXT NOT NULL DEFAULT '{}',
                        sanitized_error TEXT DEFAULT '',
                        confirmed_not_executed INTEGER NOT NULL DEFAULT 0,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        FOREIGN KEY (order_id) REFERENCES api_orders(id) ON DELETE CASCADE
                    );
                    CREATE INDEX IF NOT EXISTS idx_attempts_order ON fulfillment_attempts(order_id);

                    CREATE TABLE IF NOT EXISTS analytics_users (
                        user_id INTEGER PRIMARY KEY,
                        username TEXT DEFAULT '',
                        first_name TEXT DEFAULT '',
                        last_name TEXT DEFAULT '',
                        first_seen_at TEXT NOT NULL,
                        last_seen_at TEXT NOT NULL,
                        first_seen_date_local TEXT NOT NULL,
                        acquired_via_referral INTEGER NOT NULL DEFAULT 0,
                        referrer_user_id INTEGER
                    );
                    CREATE INDEX IF NOT EXISTS idx_analytics_users_date ON analytics_users(first_seen_date_local);

                    CREATE TABLE IF NOT EXISTS analytics_daily_activity (
                        activity_date_local TEXT NOT NULL,
                        user_id INTEGER NOT NULL,
                        events_count INTEGER NOT NULL DEFAULT 1,
                        last_event_at TEXT NOT NULL,
                        PRIMARY KEY (activity_date_local, user_id)
                    );
                    CREATE INDEX IF NOT EXISTS idx_analytics_daily_user ON analytics_daily_activity(user_id);

                    CREATE TABLE IF NOT EXISTS referral_codes (
                        user_id INTEGER PRIMARY KEY,
                        code TEXT NOT NULL UNIQUE,
                        created_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS referrals (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        referrer_user_id INTEGER NOT NULL,
                        referred_user_id INTEGER NOT NULL UNIQUE,
                        referral_code TEXT NOT NULL,
                        status TEXT NOT NULL DEFAULT 'valid',
                        eligibility_reason TEXT DEFAULT '',
                        verified_group INTEGER NOT NULL DEFAULT 0,
                        qualifying_purchase INTEGER NOT NULL DEFAULT 0,
                        activity_count INTEGER NOT NULL DEFAULT 0,
                        suspicious_flag INTEGER NOT NULL DEFAULT 0,
                        suspicious_reason TEXT DEFAULT '',
                        created_at TEXT NOT NULL,
                        validated_at TEXT DEFAULT ''
                    );
                    CREATE INDEX IF NOT EXISTS idx_referrals_referrer ON referrals(referrer_user_id, status);

                    CREATE TABLE IF NOT EXISTS referral_campaigns (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        name TEXT NOT NULL,
                        description TEXT DEFAULT '',
                        required_referrals INTEGER NOT NULL,
                        reward_type TEXT NOT NULL,
                        target_product_key TEXT DEFAULT '',
                        target_package_id TEXT DEFAULT '',
                        fixed_discount REAL NOT NULL DEFAULT 0.0,
                        percentage_discount REAL NOT NULL DEFAULT 0.0,
                        max_discount REAL,
                        wallet_credit_amount REAL NOT NULL DEFAULT 0.0,
                        starts_at TEXT DEFAULT '',
                        expires_at TEXT DEFAULT '',
                        enabled INTEGER NOT NULL DEFAULT 1,
                        max_total_claims INTEGER,
                        max_claims_per_user INTEGER NOT NULL DEFAULT 1,
                        repeatable INTEGER NOT NULL DEFAULT 0,
                        eligibility_mode TEXT NOT NULL DEFAULT 'start',
                        min_activity_events INTEGER NOT NULL DEFAULT 1,
                        count_previous_referrals INTEGER NOT NULL DEFAULT 1,
                        consume_referrals INTEGER NOT NULL DEFAULT 0,
                        allow_stacking INTEGER NOT NULL DEFAULT 0,
                        auto_fulfill INTEGER NOT NULL DEFAULT 0,
                        allow_paid_supplier_auto_fulfill INTEGER NOT NULL DEFAULT 0,
                        budget_limit REAL,
                        budget_spent REAL NOT NULL DEFAULT 0.0,
                        created_by INTEGER,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS referral_claims (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        claim_ref TEXT NOT NULL UNIQUE,
                        campaign_id INTEGER NOT NULL,
                        user_id INTEGER NOT NULL,
                        referrals_used INTEGER NOT NULL DEFAULT 0,
                        reward_type TEXT NOT NULL,
                        target_product_key TEXT DEFAULT '',
                        target_package_id TEXT DEFAULT '',
                        discount_code TEXT DEFAULT '',
                        status TEXT NOT NULL DEFAULT 'pending',
                        fulfillment_order_id INTEGER,
                        entitlement_preserved INTEGER NOT NULL DEFAULT 1,
                        notes TEXT DEFAULT '',
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        FOREIGN KEY (campaign_id) REFERENCES referral_campaigns(id) ON DELETE CASCADE
                    );
                    CREATE INDEX IF NOT EXISTS idx_ref_claims_user ON referral_claims(user_id, campaign_id);

                    CREATE TABLE IF NOT EXISTS referral_discount_usages (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        claim_id INTEGER NOT NULL,
                        campaign_id INTEGER NOT NULL,
                        user_id INTEGER NOT NULL,
                        target_product_key TEXT NOT NULL,
                        target_package_id TEXT DEFAULT '',
                        discount_type TEXT NOT NULL,
                        fixed_amount REAL NOT NULL DEFAULT 0.0,
                        percentage_amount REAL NOT NULL DEFAULT 0.0,
                        max_discount REAL,
                        allow_stacking INTEGER NOT NULL DEFAULT 0,
                        expires_at TEXT DEFAULT '',
                        status TEXT NOT NULL DEFAULT 'available',
                        reserved_request_id INTEGER,
                        used_order_ref TEXT DEFAULT '',
                        discount_applied REAL NOT NULL DEFAULT 0.0,
                        created_at TEXT NOT NULL,
                        used_at TEXT DEFAULT '',
                        FOREIGN KEY (claim_id) REFERENCES referral_claims(id) ON DELETE CASCADE
                    );
                    CREATE INDEX IF NOT EXISTS idx_ref_disc_user ON referral_discount_usages(user_id, status);

                    CREATE TABLE IF NOT EXISTS webhook_deliveries (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        client_id INTEGER,
                        order_id INTEGER,
                        event_type TEXT NOT NULL,
                        target_url TEXT NOT NULL,
                        status TEXT NOT NULL,
                        http_status INTEGER,
                        sanitized_error TEXT DEFAULT '',
                        created_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS api_auth_failures (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        key_prefix TEXT DEFAULT '',
                        remote_addr TEXT DEFAULT '',
                        endpoint TEXT NOT NULL,
                        reason TEXT NOT NULL,
                        created_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS audit_logs (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        actor_type TEXT NOT NULL,
                        actor_id TEXT NOT NULL,
                        action TEXT NOT NULL,
                        target_type TEXT DEFAULT '',
                        target_id TEXT DEFAULT '',
                        status TEXT NOT NULL DEFAULT 'ok',
                        details_json TEXT NOT NULL DEFAULT '{}',
                        created_at TEXT NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_audit_created ON audit_logs(id DESC);

                    CREATE TABLE IF NOT EXISTS central_supplier_wallet (
                        id INTEGER PRIMARY KEY CHECK (id = 1),
                        accounting_balance REAL NOT NULL DEFAULT 0.0,
                        actual_available_funds REAL NOT NULL DEFAULT 0.0,
                        currency TEXT NOT NULL DEFAULT 'EGP',
                        auto_funding_enabled INTEGER NOT NULL DEFAULT 0,
                        daily_spend_limit REAL NOT NULL DEFAULT 0.0,
                        max_auto_topup_amount REAL NOT NULL DEFAULT 0.0,
                        min_profit_margin REAL NOT NULL DEFAULT 0.0,
                        updated_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS central_wallet_transactions (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        supplier_id INTEGER,
                        order_ref TEXT DEFAULT '',
                        trans_type TEXT NOT NULL,
                        balance_bucket TEXT NOT NULL DEFAULT 'both',
                        amount REAL NOT NULL,
                        accounting_after REAL NOT NULL,
                        actual_after REAL NOT NULL,
                        idempotency_key TEXT DEFAULT '',
                        status TEXT NOT NULL DEFAULT 'completed',
                        description TEXT NOT NULL,
                        actor_id TEXT DEFAULT 'system',
                        created_at TEXT NOT NULL
                    );
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_cw_tx_idem
                        ON central_wallet_transactions(idempotency_key)
                        WHERE idempotency_key != '';
                    CREATE INDEX IF NOT EXISTS idx_cw_tx_created ON central_wallet_transactions(id DESC);

                    CREATE TABLE IF NOT EXISTS api_topup_requests (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        request_ref TEXT NOT NULL UNIQUE,
                        client_id INTEGER NOT NULL,
                        telegram_user_id INTEGER NOT NULL,
                        amount REAL NOT NULL,
                        currency TEXT NOT NULL DEFAULT 'EGP',
                        receipt_file_id TEXT DEFAULT '',
                        sender_phone TEXT DEFAULT '',
                        status TEXT NOT NULL DEFAULT 'awaiting_receipt',
                        admin_id INTEGER,
                        admin_notes TEXT DEFAULT '',
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        FOREIGN KEY (client_id) REFERENCES api_clients(id) ON DELETE CASCADE
                    );
                    CREATE INDEX IF NOT EXISTS idx_api_topups_status ON api_topup_requests(status, id DESC);
                    """
                )

                # Safe additive column migrations for existing gopro_extensions.sqlite3
                sup_cols = {row["name"] for row in conn.execute("PRAGMA table_info(suppliers)").fetchall()}
                sup_additions = {
                    "funding_mode": "TEXT NOT NULL DEFAULT 'prepaid_balance'",
                    "auto_funding_allowed": "INTEGER NOT NULL DEFAULT 0",
                    "max_auto_topup": "REAL NOT NULL DEFAULT 0.0",
                    "min_balance_trigger": "REAL NOT NULL DEFAULT 0.0",
                    "daily_spend_limit": "REAL NOT NULL DEFAULT 0.0",
                }
                for col, col_def in sup_additions.items():
                    if col not in sup_cols:
                        conn.execute(f"ALTER TABLE suppliers ADD COLUMN {col} {col_def}")

                cli_cols = {row["name"] for row in conn.execute("PRAGMA table_info(api_clients)").fetchall()}
                cli_additions = {
                    "telegram_user_id": "INTEGER",
                    "approval_status": "TEXT NOT NULL DEFAULT 'approved'",
                    "min_balance_required": "REAL NOT NULL DEFAULT 0.0",
                    "discount_percent": "REAL NOT NULL DEFAULT 0.0",
                    "daily_order_limit": "INTEGER NOT NULL DEFAULT 0",
                }
                for col, col_def in cli_additions.items():
                    if col not in cli_cols:
                        conn.execute(f"ALTER TABLE api_clients ADD COLUMN {col} {col_def}")
                conn.execute(
                    """
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_api_clients_tg_uid
                        ON api_clients(telegram_user_id)
                        WHERE telegram_user_id IS NOT NULL
                    """
                )

                now = utc_now_iso()
                conn.execute(
                    """
                    INSERT OR IGNORE INTO central_supplier_wallet (
                        id, accounting_balance, actual_available_funds, currency,
                        auto_funding_enabled, daily_spend_limit, max_auto_topup_amount,
                        min_profit_margin, updated_at
                    ) VALUES (1, 0.0, 0.0, 'EGP', 0, 0.0, 0.0, 0.0, ?)
                    """,
                    (now,),
                )
                for mk, mv in (
                    ("analytics_tracking_started_at", now),
                    ("schema_version", "2"),
                    ("self_service_api_enabled", "1"),
                    ("self_service_api_approval_mode", "auto"),
                ):
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO ext_meta (meta_key, meta_value, updated_at)
                        VALUES (?, ?, ?)
                        """,
                        (mk, mv, now),
                    )
                conn.commit()
            finally:
                conn.close()

    def get_meta(self, key: str, default: str = "") -> str:
        with self.connection() as conn:
            row = conn.execute("SELECT meta_value FROM ext_meta WHERE meta_key = ?", (key,)).fetchone()
            return str(row["meta_value"]) if row else default

    def set_meta(self, key: str, value: str) -> None:
        with self.connection() as conn:
            conn.execute(
                """
                INSERT INTO ext_meta (meta_key, meta_value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(meta_key) DO UPDATE SET
                    meta_value = excluded.meta_value,
                    updated_at = excluded.updated_at
                """,
                (key, value, utc_now_iso()),
            )

    def add_audit_log(
        self,
        actor_type: str,
        actor_id: Any,
        action: str,
        target_type: str = "",
        target_id: Any = "",
        status: str = "ok",
        details: Optional[Dict[str, Any]] = None,
    ) -> None:
        safe_details = redact_secrets(json.dumps(details or {}, ensure_ascii=False))
        with self.connection() as conn:
            conn.execute(
                """
                INSERT INTO audit_logs (actor_type, actor_id, action, target_type, target_id, status, details_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(actor_type),
                    str(actor_id),
                    str(action),
                    str(target_type),
                    str(target_id),
                    str(status),
                    safe_details,
                    utc_now_iso(),
                ),
            )

    def get_recent_audit_logs(self, limit: int = 20, offset: int = 0) -> List[Dict[str, Any]]:
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM audit_logs ORDER BY id DESC LIMIT ? OFFSET ?",
                (limit, offset),
            ).fetchall()
            return [dict(r) for r in rows]

    def log_auth_failure(self, key_prefix: str, remote_addr: str, endpoint: str, reason: str) -> None:
        with self.connection() as conn:
            conn.execute(
                """
                INSERT INTO api_auth_failures (key_prefix, remote_addr, endpoint, reason, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (key_prefix[:16], str(remote_addr)[:64], endpoint[:120], redact_secrets(reason)[:250], utc_now_iso()),
            )

    def get_auth_failures(self, limit: int = 20) -> List[Dict[str, Any]]:
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM api_auth_failures ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]
