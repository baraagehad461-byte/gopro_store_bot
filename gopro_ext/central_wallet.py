# -*- coding: utf-8 -*-
"""Central Supplier Wallet accounting, funding policies, limits, and profit tracking."""

from __future__ import annotations

import datetime
from typing import Any, Dict, List, Optional, Tuple

from .security import EncryptionNotConfiguredError, decrypt_secret, redact_secrets
from .storage import ExtensionsStorage, utc_now_iso
from .supplier_adapters import SupplierAPIError, UnsupportedSupplierProtocolError, get_adapter_for_supplier

FUNDING_MODE_LABELS = {
    "prepaid_balance": "رصيد مسبق لدى المورد",
    "auto_per_order": "دفع تلقائي لكل طلب",
    "auto_topup": "شحن تلقائي لرصيد المورد",
    "manual": "تمويل يدوي",
}


class CentralWalletService:
    """Manages centralized supplier funds, accounting vs actual balances, and spending controls."""

    def __init__(self, storage: ExtensionsStorage) -> None:
        self.storage = storage

    def get_wallet(self) -> Dict[str, Any]:
        with self.storage.connection() as conn:
            row = conn.execute("SELECT * FROM central_supplier_wallet WHERE id = 1").fetchone()
        if not row:
            return {
                "id": 1,
                "accounting_balance": 0.0,
                "actual_available_funds": 0.0,
                "currency": "EGP",
                "auto_funding_enabled": 0,
                "daily_spend_limit": 0.0,
                "max_auto_topup_amount": 0.0,
                "min_profit_margin": 0.0,
            }
        return dict(row)

    def update_settings(self, fields: Dict[str, Any], actor_id: Any = "system") -> Dict[str, Any]:
        allowed = {
            "currency",
            "auto_funding_enabled",
            "daily_spend_limit",
            "max_auto_topup_amount",
            "min_profit_margin",
        }
        updates: Dict[str, Any] = {}
        for k, v in fields.items():
            if k not in allowed:
                continue
            if k == "auto_funding_enabled":
                updates[k] = 1 if v else 0
            elif k == "currency":
                updates[k] = str(v).strip().upper() or "EGP"
            else:
                updates[k] = max(0.0, float(v))
        if updates:
            updates["updated_at"] = utc_now_iso()
            sql = ", ".join(f"{k} = ?" for k in updates.keys())
            with self.storage.connection() as conn:
                conn.execute(f"UPDATE central_supplier_wallet SET {sql} WHERE id = 1", tuple(updates.values()))
            self.storage.add_audit_log(
                "admin", actor_id, "central_wallet_settings_updated", "central_wallet", 1,
                details=updates,
            )
        return self.get_wallet()

    def adjust_balance(
        self,
        *,
        amount: float,
        bucket: str = "both",
        trans_type: str = "manual_adjustment",
        description: str = "",
        actor_id: Any = "admin",
        supplier_id: Optional[int] = None,
        order_ref: str = "",
        idempotency_key: str = "",
        status: str = "completed",
        reject_duplicate: bool = False,
    ) -> Tuple[bool, Dict[str, Any], str]:
        """Atomically adjust accounting_balance, actual_available_funds, or both."""
        if bucket not in ("accounting", "actual", "both"):
            return False, self.get_wallet(), "نوع الرصيد غير صالح."

        now = utc_now_iso()
        with self.storage.immediate_transaction() as conn:
            if idempotency_key:
                dup = conn.execute(
                    "SELECT * FROM central_wallet_transactions WHERE idempotency_key = ?",
                    (idempotency_key,),
                ).fetchone()
                if dup:
                    w = dict(conn.execute("SELECT * FROM central_supplier_wallet WHERE id = 1").fetchone())
                    return not reject_duplicate, w, "تم تسجيل هذه المعاملة مسبقاً؛ راجع حالتها قبل إعادة الإرسال."

            row = conn.execute("SELECT * FROM central_supplier_wallet WHERE id = 1").fetchone()
            acc = float(row["accounting_balance"])
            act = float(row["actual_available_funds"])

            new_acc = round(acc + float(amount), 2) if bucket in ("accounting", "both") else acc
            new_act = round(act + float(amount), 2) if bucket in ("actual", "both") else act

            if new_acc < 0 or new_act < 0:
                return False, dict(row), "الرصيد غير كافٍ؛ لا يُسمح بالرصيد السالب."

            conn.execute(
                """
                UPDATE central_supplier_wallet
                SET accounting_balance = ?, actual_available_funds = ?, updated_at = ?
                WHERE id = 1
                """,
                (new_acc, new_act, now),
            )
            conn.execute(
                """
                INSERT INTO central_wallet_transactions (
                    supplier_id, order_ref, trans_type, balance_bucket, amount,
                    accounting_after, actual_after, idempotency_key, status,
                    description, actor_id, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    supplier_id,
                    order_ref,
                    trans_type,
                    bucket,
                    float(amount),
                    new_acc,
                    new_act,
                    idempotency_key,
                    status,
                    description or trans_type,
                    str(actor_id),
                    now,
                ),
            )
            updated_wallet = dict(conn.execute("SELECT * FROM central_supplier_wallet WHERE id = 1").fetchone())

        self.storage.add_audit_log(
            "admin" if str(actor_id).isdigit() else "system",
            actor_id,
            f"central_wallet_{trans_type}",
            "central_wallet",
            1,
            details={"amount": amount, "bucket": bucket, "order_ref": order_ref},
        )
        return True, updated_wallet, "تم تحديث المحفظة المركزية بنجاح."

    def get_today_spend(self, supplier_id: Optional[int] = None) -> float:
        today_prefix = datetime.datetime.now(datetime.timezone.utc).date().isoformat()
        with self.storage.connection() as conn:
            if supplier_id is not None:
                row = conn.execute(
                    """
                    SELECT COALESCE(SUM(ABS(amount)), 0.0) AS s
                    FROM central_wallet_transactions
                    WHERE supplier_id = ? AND amount < 0 AND status IN ('completed', 'pending_reconciliation')
                      AND substr(created_at, 1, 10) = ?
                    """,
                    (int(supplier_id), today_prefix),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT COALESCE(SUM(ABS(amount)), 0.0) AS s
                    FROM central_wallet_transactions
                    WHERE amount < 0 AND status IN ('completed', 'pending_reconciliation')
                      AND substr(created_at, 1, 10) = ?
                    """,
                    (today_prefix,),
                ).fetchone()
        return float(row["s"] or 0.0) if row else 0.0

    def can_auto_fund(
        self,
        supplier: Dict[str, Any],
        amount: float,
        *,
        action: str = "order",
        require_actual_funds: bool = True,
    ) -> Tuple[bool, str]:
        """Validate whether automatic funding is explicitly enabled, supported, and within limits."""
        wallet = self.get_wallet()
        if not wallet.get("auto_funding_enabled"):
            return False, "التمويل التلقائي معطل على مستوى المحفظة المركزية."
        if not supplier.get("auto_funding_allowed"):
            return False, f"التمويل التلقائي غير مفعل للمورد {supplier['name']}."

        mode = (supplier.get("funding_mode") or "prepaid_balance").lower()
        if mode == "manual":
            return False, f"المورد {supplier['name']} مضبوط على التمويل اليدوي فقط."
        if action == "topup" and mode != "auto_topup":
            return False, f"طريقة تمويل المورد ({mode}) لا تسمح بالشحن التلقائي."
        if action == "order" and mode not in ("auto_per_order", "auto_topup", "prepaid_balance"):
            return False, f"طريقة تمويل غير مدعومة: {mode}."

        # Verify actual adapter capability without simulating unsupported features
        try:
            adapter = get_adapter_for_supplier(supplier, decrypt_secret)
            caps = adapter.get_capabilities()
        except (UnsupportedSupplierProtocolError, EncryptionNotConfiguredError) as exc:
            return False, str(exc)

        if action == "topup" and not caps.get("balance_topup"):
            return False, f"واجهة API المورد {supplier['name']} لا تدعم الشحن التلقائي للرصيد."
        if action == "order" and not caps.get("order_creation"):
            return False, f"واجهة API المورد {supplier['name']} لا تدعم إنشاء الطلبات."

        amt = float(amount)
        if amt <= 0:
            return False, "قيمة التمويل يجب أن تكون موجبة."

        global_max_topup = float(wallet.get("max_auto_topup_amount") or 0.0)
        sup_max_topup = float(supplier.get("max_auto_topup") or 0.0)
        if action == "topup":
            if global_max_topup > 0 and amt > global_max_topup:
                return False, f"قيمة الشحن ({amt}) تتجاوز الحد الأقصى التلقائي العام ({global_max_topup})."
            if sup_max_topup > 0 and amt > sup_max_topup:
                return False, f"قيمة الشحن ({amt}) تتجاوز الحد الأقصى التلقائي للمورد ({sup_max_topup})."

        global_daily = float(wallet.get("daily_spend_limit") or 0.0)
        if global_daily > 0 and (self.get_today_spend() + amt) > global_daily:
            return False, f"تجاوز حد الإنفاق اليومي العام للمحفظة ({global_daily})."

        sup_daily = float(supplier.get("daily_spend_limit") or 0.0)
        if sup_daily > 0 and (self.get_today_spend(int(supplier["id"])) + amt) > sup_daily:
            return False, f"تجاوز حد الإنفاق اليومي للمورد ({sup_daily})."

        if require_actual_funds and float(wallet.get("actual_available_funds") or 0.0) < amt:
            return False, f"الأموال الفعلية المتاحة في المحفظة المركزية ({wallet.get('actual_available_funds')}) غير كافية ({amt})."

        return True, ""

    def execute_auto_topup(
        self,
        supplier: Dict[str, Any],
        amount: float,
        *,
        idempotency_key: str,
        actor_id: Any = "system",
    ) -> Tuple[bool, str]:
        """Execute an authorized automatic top-up for a supplier with strict idempotency."""
        ok, reason = self.can_auto_fund(supplier, amount, action="topup", require_actual_funds=True)
        if not ok:
            return False, reason
        if not idempotency_key:
            return False, "يلزم معرف ثابت لعملية الشحن التلقائي."

        # Reserve/debit central funds BEFORE external API call
        deb_ok, _, deb_msg = self.adjust_balance(
            amount=-float(amount),
            bucket="both",
            trans_type="supplier_auto_topup",
            description=f"شحن تلقائي لرصيد المورد {supplier['name']}",
            actor_id=actor_id,
            supplier_id=int(supplier["id"]),
            idempotency_key=idempotency_key,
            status="pending_reconciliation",
            reject_duplicate=True,
        )
        if not deb_ok:
            return False, deb_msg

        try:
            adapter = get_adapter_for_supplier(supplier, decrypt_secret)
            adapter.topup_balance(float(amount), metadata={"idempotency_key": idempotency_key})
            with self.storage.connection() as conn:
                conn.execute(
                    "UPDATE central_wallet_transactions SET status = 'completed' WHERE idempotency_key = ? AND status = 'pending_reconciliation'",
                    (idempotency_key,),
                )
            return True, f"تم شحن رصيد المورد {supplier['name']} بمبلغ {amount} بنجاح."
        except SupplierAPIError as exc:
            safe_err = redact_secrets(str(exc))
            if exc.ambiguous_timeout or not exc.confirmed_not_executed:
                # Uncertain outcome: NEVER auto-refund or retry blindly
                with self.storage.connection() as conn:
                    conn.execute(
                        "UPDATE central_wallet_transactions SET status = 'pending_reconciliation', description = ? WHERE idempotency_key = ?",
                        (f"شحن معلق غير مؤكد: {safe_err}"[:250], idempotency_key),
                    )
                return False, f"نتيجة شحن المورد غير مؤكدة؛ تم تعليق المعاملة للتسوية: {safe_err}"
            # Confirmed not executed -> reverse central debit once
            reversed_ok, _, _ = self.adjust_balance(
                amount=float(amount),
                bucket="both",
                trans_type="topup_reversal",
                description=f"استرداد تلقائي لفشل مؤكد في شحن المورد {supplier['name']}",
                actor_id="system",
                supplier_id=int(supplier["id"]),
                idempotency_key=f"rev-{idempotency_key}",
            )
            if reversed_ok:
                self._mark_topup_reversed(idempotency_key)
            return False, safe_err
        except (UnsupportedSupplierProtocolError, EncryptionNotConfiguredError, ValueError) as exc:
            reversed_ok, _, _ = self.adjust_balance(
                amount=float(amount),
                bucket="both",
                trans_type="topup_reversal",
                description=f"استرداد لتعذر تنفيذ شحن المورد {supplier['name']}",
                actor_id="system",
                supplier_id=int(supplier["id"]),
                idempotency_key=f"rev-{idempotency_key}",
            )
            if reversed_ok:
                self._mark_topup_reversed(idempotency_key)
            return False, redact_secrets(str(exc))

    def _mark_topup_reversed(self, idempotency_key: str) -> None:
        with self.storage.connection() as conn:
            conn.execute(
                "UPDATE central_wallet_transactions SET status = 'reversed' WHERE idempotency_key = ? AND status = 'pending_reconciliation'",
                (idempotency_key,),
            )

    def record_supplier_spend(
        self,
        *,
        supplier_id: int,
        order_ref: str,
        cost: float,
        funding_mode: str,
        idempotency_key: str,
    ) -> Tuple[bool, str]:
        """Record supplier order spend in central wallet ledger (accounting + actual when applicable)."""
        if cost <= 0:
            return True, ""
        # prepaid_balance tracks accounting ledger; auto_per_order debits both if funds exist or accounting safely
        wallet = self.get_wallet()
        if funding_mode == "auto_per_order" and float(wallet.get("actual_available_funds") or 0.0) >= cost:
            bucket = "both"
        elif float(wallet.get("accounting_balance") or 0.0) >= cost:
            bucket = "accounting"
        else:
            # Record audit transaction at 0 balance impact if external prepaid supplier wallet funded independently
            now = utc_now_iso()
            with self.storage.immediate_transaction() as conn:
                if idempotency_key:
                    dup = conn.execute(
                        "SELECT 1 FROM central_wallet_transactions WHERE idempotency_key = ?",
                        (idempotency_key,),
                    ).fetchone()
                    if dup:
                        return True, "recorded"
                conn.execute(
                    """
                    INSERT INTO central_wallet_transactions (
                        supplier_id, order_ref, trans_type, balance_bucket, amount,
                        accounting_after, actual_after, idempotency_key, status,
                        description, actor_id, created_at
                    ) VALUES (?, ?, 'external_supplier_spend', 'external_prepaid', ?, ?, ?, ?, 'completed', ?, 'system', ?)
                    """,
                    (
                        supplier_id,
                        order_ref,
                        -float(cost),
                        float(wallet.get("accounting_balance") or 0.0),
                        float(wallet.get("actual_available_funds") or 0.0),
                        idempotency_key,
                        f"شراء من رصيد المورد المستقل للطلب #{order_ref}",
                        now,
                    ),
                )
            return True, "recorded_external"

        ok, _, msg = self.adjust_balance(
            amount=-float(cost),
            bucket=bucket,
            trans_type="supplier_order_spend",
            description=f"تكلفة تنفيذ الطلب #{order_ref}",
            actor_id="system",
            supplier_id=supplier_id,
            order_ref=order_ref,
            idempotency_key=idempotency_key,
        )
        return ok, msg

    def get_transactions(self, limit: int = 20, offset: int = 0) -> List[Dict[str, Any]]:
        with self.storage.connection() as conn:
            rows = conn.execute(
                """
                SELECT t.*, COALESCE(s.name, '') AS supplier_name
                FROM central_wallet_transactions t
                LEFT JOIN suppliers s ON s.id = t.supplier_id
                ORDER BY t.id DESC LIMIT ? OFFSET ?
                """,
                (limit, offset),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_profit_summary(self) -> Dict[str, Any]:
        with self.storage.connection() as conn:
            row = conn.execute(
                """
                SELECT
                    COUNT(*) AS completed_count,
                    COALESCE(SUM(selling_price), 0.0) AS total_selling,
                    COALESCE(SUM(supplier_cost), 0.0) AS total_supplier_cost,
                    COALESCE(SUM(fees), 0.0) AS total_fees,
                    COALESCE(SUM(gross_margin), 0.0) AS total_net_profit
                FROM api_orders
                WHERE order_status = 'completed'
                """
            ).fetchone()
        return {
            "completed_count": int(row["completed_count"] or 0),
            "total_selling": round(float(row["total_selling"] or 0.0), 2),
            "total_supplier_cost": round(float(row["total_supplier_cost"] or 0.0), 2),
            "total_fees": round(float(row["total_fees"] or 0.0), 2),
            "total_net_profit": round(float(row["total_net_profit"] or 0.0), 2),
        }
