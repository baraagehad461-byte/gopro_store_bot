# -*- coding: utf-8 -*-
"""Persistent referral attribution, abuse prevention, campaigns, and rewards."""

from __future__ import annotations

import datetime
import html
import json
import logging
import re
import secrets
from sqlite3 import Error as SQLiteError
from typing import Any, Callable, Dict, List, Optional, Tuple

from .fulfillment import FulfillmentEngine
from .messages import BotMessages, REFERRAL_FIELDS, SAMPLE, render_plain
from .storage import ExtensionsStorage, utc_now_iso


REWARD_TYPE_LABELS = {
    "free_product": "منتج مجاني",
    "free_subscription": "اشتراك مجاني",
    "product_activation": "تفعيل منتج",
    "fixed_discount": "خصم مالي ثابت",
    "percentage_discount": "خصم بنسبة مئوية",
    "wallet_credit": "رصيد محفظة داخلي",
}

ELIGIBILITY_MODE_LABELS = {
    "start": "بدء استخدام البوت كمستخدم جديد",
    "verified_group": "الانضمام والتحقق من الجروب الرسمي",
    "qualifying_purchase": "إتمام عملية شراء مؤكدة",
    "activity": "تحقيق حد أدنى من التفاعل",
    "manual_review": "مراجعة واعتماد الإدارة يدوياً",
}


CAMPAIGN_COPY_FIELDS = {
    "banner_file_id", "reward_description", "benefits", "terms",
    "encouragement", "completed_message", "claim_button",
    "claim_received", "claim_approved", "claim_rejected", "claim_delivered",
}
CAMPAIGN_SETTINGS_FIELDS = {
    "name", "description", "required_referrals", "reward_type", "target_product_key",
    "target_package_id", "eligibility_mode", "starts_at", "expires_at", "enabled",
    "max_total_claims", "max_claims_per_user", "repeatable",
}


class ReferralService:
    """Handles referral links, validation, campaigns, claims, and discount checkout integration."""

    def __init__(
        self,
        storage: ExtensionsStorage,
        fulfillment: FulfillmentEngine,
        get_store_data_fn: Callable[[], Dict[str, Any]],
        parse_price_fn: Optional[Callable[[str], Any]] = None,
        wallet_credit_fn: Optional[Callable[[int, float, str, str], Any]] = None,
        send_message_fn: Optional[Callable[..., Any]] = None,
        get_admin_ids_fn: Optional[Callable[[], List[int]]] = None,
        delivery_send_fn: Optional[Callable[[int, str], Optional[bool]]] = None,
    ) -> None:
        self.storage = storage
        self.messages = BotMessages(storage)
        self.fulfillment = fulfillment
        self.get_store_data_fn = get_store_data_fn
        self.parse_price_fn = parse_price_fn
        self.wallet_credit_fn = wallet_credit_fn
        self.send_message_fn = send_message_fn
        self.delivery_send_fn = delivery_send_fn
        self.get_admin_ids_fn = get_admin_ids_fn or (lambda: [])

    def _notify_admins(self, text: str) -> None:
        if not self.send_message_fn:
            return
        for admin_id in self.get_admin_ids_fn():
            try:
                self.send_message_fn(admin_id, text)
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Referral Codes & Attribution
    # ------------------------------------------------------------------
    def get_or_create_referral_code(self, user_id: int) -> str:
        with self.storage.immediate_transaction() as conn:
            row = conn.execute("SELECT code FROM referral_codes WHERE user_id = ?", (int(user_id),)).fetchone()
            if row:
                return str(row["code"])
            for _ in range(10):
                code = secrets.token_hex(4).upper()
                exists = conn.execute("SELECT 1 FROM referral_codes WHERE code = ?", (code,)).fetchone()
                if not exists:
                    conn.execute(
                        "INSERT INTO referral_codes (user_id, code, created_at) VALUES (?, ?, ?)",
                        (int(user_id), code, utc_now_iso()),
                    )
                    return code
        raise RuntimeError("Failed to generate unique referral code.")

    def build_referral_link(self, user_id: int, bot_username: str) -> str:
        code = self.get_or_create_referral_code(user_id)
        uname = (bot_username or "").lstrip("@")
        return f"https://t.me/{uname}?start=ref_{code}"

    def register_referral_start(
        self,
        *,
        referred_user_id: int,
        ref_code: str,
        is_existing_user: bool,
        is_group_verified: bool = True,
    ) -> Tuple[bool, str]:
        """Validate and attribute a new referral start without allowing abuse."""
        clean_code = (ref_code or "").strip().upper()
        if clean_code.startswith("REF_"):
            clean_code = clean_code[4:]
        if not clean_code:
            return False, "كود الإحالة غير صالح."

        with self.storage.immediate_transaction() as conn:
            code_row = conn.execute("SELECT user_id FROM referral_codes WHERE code = ?", (clean_code,)).fetchone()
            if not code_row:
                return False, "رابط الإحالة غير معروف."
            referrer_id = int(code_row["user_id"])

            if referrer_id == int(referred_user_id):
                return False, "لا يمكنك دعوة نفسك."

            already = conn.execute("SELECT id FROM referrals WHERE referred_user_id = ?", (int(referred_user_id),)).fetchone()
            if already:
                return False, "تم تسجيل إحالة لهذا المستخدم مسبقاً."

            if is_existing_user:
                return False, "المستخدمون الحاليون غير مؤهلين كإحالات جديدة."

            now = utc_now_iso()
            status = "valid" if is_group_verified else "pending"
            conn.execute(
                """
                INSERT INTO referrals (
                    referrer_user_id, referred_user_id, referral_code, status,
                    eligibility_reason, verified_group, qualifying_purchase,
                    activity_count, created_at, validated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 0, 1, ?, ?)
                """,
                (
                    referrer_id,
                    int(referred_user_id),
                    clean_code,
                    status,
                    "start_verified" if is_group_verified else "awaiting_group_join",
                    1 if is_group_verified else 0,
                    now,
                    now if is_group_verified else "",
                ),
            )
            conn.execute(
                """
                UPDATE analytics_users
                SET acquired_via_referral = 1, referrer_user_id = ?
                WHERE user_id = ?
                """,
                (referrer_id, int(referred_user_id)),
            )
        if is_group_verified:
            self._notify_campaign_completion(referred_user_id, ("start", "verified_group", "activity"))
        return True, "تم تسجيل الإحالة بنجاح."

    def mark_user_group_verified(self, user_id: int) -> None:
        now = utc_now_iso()
        with self.storage.connection() as conn:
            changed = conn.execute(
                """
                UPDATE referrals
                SET verified_group = 1,
                    status = CASE WHEN status = 'pending' THEN 'valid' ELSE status END,
                    eligibility_reason = CASE WHEN eligibility_reason = 'awaiting_group_join' THEN 'group_verified' ELSE eligibility_reason END,
                    validated_at = CASE WHEN validated_at = '' THEN ? ELSE validated_at END
                WHERE referred_user_id = ? AND (verified_group = 0 OR status = 'pending')
                """,
                (now, int(user_id)),
            )

        if changed.rowcount:
            self._notify_campaign_completion(user_id, ("start", "verified_group", "qualifying_purchase", "activity"))

    def mark_user_qualifying_purchase(self, user_id: int) -> None:
        with self.storage.connection() as conn:
            changed = conn.execute(
                "UPDATE referrals SET qualifying_purchase = 1 WHERE referred_user_id = ? AND qualifying_purchase = 0",
                (int(user_id),),
            )

        if changed.rowcount:
            self._notify_campaign_completion(user_id, ("qualifying_purchase",))

    def increment_referred_activity(self, user_id: int) -> None:
        with self.storage.connection() as conn:
            changed = conn.execute(
                "UPDATE referrals SET activity_count = activity_count + 1 WHERE referred_user_id = ?",
                (int(user_id),),
            )

        if changed.rowcount:
            self._notify_campaign_completion(user_id, ("activity",))

    def flag_referral(self, referral_id: int, suspicious: bool, reason: str = "", actor_id: Any = "system") -> bool:
        with self.storage.connection() as conn:
            cur = conn.execute(
                "UPDATE referrals SET suspicious_flag = ?, suspicious_reason = ? WHERE id = ?",
                (1 if suspicious else 0, reason[:250], referral_id),
            )
        if cur.rowcount:
            self.storage.add_audit_log("admin", actor_id, "referral_flagged", "referral", referral_id, details={"suspicious": suspicious, "reason": reason})
            return True
        return False

    def approve_referral_manual(self, referral_id: int, actor_id: Any = "system") -> bool:
        with self.storage.connection() as conn:
            cur = conn.execute(
                "UPDATE referrals SET status = 'valid', suspicious_flag = 0, eligibility_reason = 'admin_approved', validated_at = ? WHERE id = ?",
                (utc_now_iso(), referral_id),
            )
        if cur.rowcount:
            self.storage.add_audit_log("admin", actor_id, "referral_approved_manual", "referral", referral_id)
            with self.storage.connection() as conn:
                approved = conn.execute("SELECT referred_user_id FROM referrals WHERE id = ?", (referral_id,)).fetchone()
            self._notify_campaign_completion(approved["referred_user_id"], ("manual_review", "start"))
            return True
        return False

    def list_referrals(self, *, only_suspicious: bool = False, limit: int = 30) -> List[Dict[str, Any]]:
        where = "WHERE suspicious_flag = 1" if only_suspicious else ""
        with self.storage.connection() as conn:
            rows = conn.execute(f"SELECT * FROM referrals {where} ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    def get_user_referral_stats(self, user_id: int) -> Dict[str, Any]:
        with self.storage.connection() as conn:
            rows = conn.execute(
                "SELECT status, suspicious_flag FROM referrals WHERE referrer_user_id = ?",
                (int(user_id),),
            ).fetchall()
            claims = conn.execute(
                """
                SELECT rc.*, c.name AS campaign_name
                FROM referral_claims rc
                JOIN referral_campaigns c ON c.id = rc.campaign_id
                WHERE rc.user_id = ?
                ORDER BY rc.id DESC LIMIT 20
                """,
                (int(user_id),),
            ).fetchall()
        total = len(rows)
        valid = sum(1 for r in rows if r["status"] == "valid" and not r["suspicious_flag"])
        pending = sum(1 for r in rows if r["status"] == "pending")
        flagged = sum(1 for r in rows if r["suspicious_flag"])
        return {
            "total_invitations": total,
            "valid_referrals": valid,
            "pending_referrals": pending,
            "flagged_referrals": flagged,
            "claims": [dict(c) for c in claims],
        }

    # ------------------------------------------------------------------
    # Campaign CRUD
    # ------------------------------------------------------------------
    def create_campaign(
        self,
        *,
        name: str,
        required_referrals: int,
        reward_type: str,
        description: str = "",
        target_product_key: str = "",
        target_package_id: str = "",
        fixed_discount: float = 0.0,
        percentage_discount: float = 0.0,
        max_discount: Optional[float] = None,
        wallet_credit_amount: float = 0.0,
        starts_at: str = "",
        expires_at: str = "",
        enabled: bool = True,
        max_total_claims: Optional[int] = None,
        max_claims_per_user: int = 1,
        repeatable: bool = False,
        eligibility_mode: str = "start",
        min_activity_events: int = 1,
        count_previous_referrals: bool = True,
        consume_referrals: bool = False,
        allow_stacking: bool = False,
        auto_fulfill: bool = False,
        allow_paid_supplier_auto_fulfill: bool = False,
        budget_limit: Optional[float] = None,
        created_by: Any = "system",
    ) -> int:
        if reward_type not in REWARD_TYPE_LABELS:
            raise ValueError(f"Unsupported reward_type: {reward_type}")
        if eligibility_mode not in ELIGIBILITY_MODE_LABELS:
            raise ValueError(f"Unsupported eligibility_mode: {eligibility_mode}")
        now = utc_now_iso()
        with self.storage.connection() as conn:
            cur = conn.execute(
                """
                INSERT INTO referral_campaigns (
                    name, description, required_referrals, reward_type,
                    target_product_key, target_package_id, fixed_discount, percentage_discount,
                    max_discount, wallet_credit_amount, starts_at, expires_at, enabled,
                    max_total_claims, max_claims_per_user, repeatable, eligibility_mode,
                    min_activity_events, count_previous_referrals, consume_referrals,
                    allow_stacking, auto_fulfill, allow_paid_supplier_auto_fulfill,
                    budget_limit, created_by, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    name.strip(),
                    description.strip(),
                    max(1, int(required_referrals)),
                    reward_type,
                    target_product_key.strip(),
                    target_package_id.strip(),
                    float(fixed_discount),
                    float(percentage_discount),
                    float(max_discount) if max_discount is not None else None,
                    float(wallet_credit_amount),
                    starts_at.strip(),
                    expires_at.strip(),
                    1 if enabled else 0,
                    int(max_total_claims) if max_total_claims is not None else None,
                    max(1, int(max_claims_per_user)),
                    1 if repeatable else 0,
                    eligibility_mode,
                    max(1, int(min_activity_events)),
                    1 if count_previous_referrals else 0,
                    1 if consume_referrals else 0,
                    1 if allow_stacking else 0,
                    1 if auto_fulfill else 0,
                    1 if allow_paid_supplier_auto_fulfill else 0,
                    float(budget_limit) if budget_limit is not None else None,
                    int(created_by) if str(created_by).isdigit() else None,
                    now,
                    now,
                ),
            )
            cid = int(cur.lastrowid)
        self.storage.add_audit_log("admin", created_by, "campaign_created", "campaign", cid, details={"name": name, "reward_type": reward_type})
        return cid

    def update_campaign(self, campaign_id: int, fields: Dict[str, Any], actor_id: Any = "system") -> bool:
        allowed = {
            "name", "description", "required_referrals", "reward_type",
            "target_product_key", "target_package_id", "fixed_discount", "percentage_discount",
            "max_discount", "wallet_credit_amount", "starts_at", "expires_at", "enabled",
            "max_total_claims", "max_claims_per_user", "repeatable", "eligibility_mode",
            "min_activity_events", "count_previous_referrals", "consume_referrals",
            "allow_stacking", "auto_fulfill", "allow_paid_supplier_auto_fulfill", "budget_limit",
        }
        updates = {k: v for k, v in fields.items() if k in allowed}
        if not updates:
            return True
        updates["updated_at"] = utc_now_iso()
        sql = ", ".join(f"{k} = ?" for k in updates.keys())
        with self.storage.connection() as conn:
            cur = conn.execute(f"UPDATE referral_campaigns SET {sql} WHERE id = ?", tuple(list(updates.values()) + [campaign_id]))
        if cur.rowcount:
            self.storage.add_audit_log("admin", actor_id, "campaign_updated", "campaign", campaign_id, details={"keys": list(updates.keys())})
            return True
        return False

    def campaign_copy(self, campaign_id: int) -> Dict[str, str]:
        raw = self.storage.get_meta(f"referral.copy.{campaign_id}")
        return json.loads(raw) if raw else {}

    def validate_campaign_edit(self, campaign: Dict[str, Any], key: str, value: Any) -> Any:
        if key in CAMPAIGN_COPY_FIELDS:
            if not isinstance(value, str):
                raise ValueError("استخدم نصاً لهذا الحقل.")
            if key == "banner_file_id" and value and not re.fullmatch(r"[A-Za-z0-9_-]{10,500}", value):
                raise ValueError("أرسل معرّف صورة Telegram صالحاً.")
            if key == "claim_button" and len(value) > 55:
                raise ValueError("نص الزر يجب ألا يزيد عن 55 حرفاً.")
            if value and key not in {"banner_file_id", "claim_button"}:
                allowed = REFERRAL_FIELDS | {"delivery_data"} if key == "claim_delivered" else REFERRAL_FIELDS
                required = {"delivery_data"} if key == "claim_delivered" else frozenset()
                render_plain(value, allowed, SAMPLE, required, max_length=700)
            return value
        if key not in CAMPAIGN_SETTINGS_FIELDS:
            raise ValueError("الحقل غير متاح للتعديل.")
        if key in {"required_referrals", "max_claims_per_user", "max_total_claims"}:
            if key == "max_total_claims" and value is None:
                return None
            if type(value) is not int or value < 1:
                raise ValueError("استخدم عدداً صحيحاً أكبر من صفر.")
        elif key in {"enabled", "repeatable"}:
            if type(value) is not bool:
                raise ValueError("استخدم true أو false.")
        elif not isinstance(value, str) or len(value) > (700 if key == "description" else 120):
            raise ValueError("قيمة النص غير صالحة.")
        elif key == "name" and not value.strip():
            raise ValueError("اسم الحملة مطلوب.")
        elif key == "reward_type" and value not in REWARD_TYPE_LABELS:
            raise ValueError("نوع المكافأة غير معروف.")
        elif key == "eligibility_mode" and value not in ELIGIBILITY_MODE_LABELS:
            raise ValueError("شرط الأهلية غير معروف.")
        elif key in {"starts_at", "expires_at"}:
            parsed = self._parse_iso_dt(value)
            other = self._parse_iso_dt(campaign.get("expires_at" if key == "starts_at" else "starts_at") or "")
            if value and not parsed:
                raise ValueError("أرسل تاريخ ISO أو نصاً فارغاً.")
            if parsed and other and ((key == "starts_at" and parsed > other) or (key == "expires_at" and parsed < other)):
                raise ValueError("تاريخ النهاية يجب أن يأتي بعد البداية.")
        if key in {"target_product_key", "target_package_id"}:
            product = value if key == "target_product_key" else campaign["target_product_key"]
            package = value if key == "target_package_id" else campaign["target_package_id"]
            if product:
                store = self.get_store_data_fn() or {}
                if product not in store or (package and not any(pkg.get("id") == package for pkg in store[product].get("packages", []))):
                    raise ValueError("معرّف المنتج أو الباقة غير مطابق للمتجر.")
            elif package:
                raise ValueError("اختر المنتج أولاً.")
        return value

    def save_campaign_edit(self, campaign_id: int, key: str, value: Any, admin_id: int) -> bool:
        campaign = self.get_campaign(campaign_id)
        if not campaign:
            return False
        value = self.validate_campaign_edit(campaign, key, value)
        if key not in CAMPAIGN_COPY_FIELDS:
            return self.update_campaign(campaign_id, {key: value}, actor_id=admin_id)
        meta_key = f"referral.copy.{campaign_id}"
        with self.storage.immediate_transaction() as conn:
            row = conn.execute("SELECT meta_value FROM ext_meta WHERE meta_key = ?", (meta_key,)).fetchone()
            settings = json.loads(row["meta_value"]) if row else {}
            settings[key] = value
            conn.execute(
                """
                INSERT INTO ext_meta (meta_key, meta_value, updated_at) VALUES (?, ?, ?)
                ON CONFLICT(meta_key) DO UPDATE SET meta_value = excluded.meta_value, updated_at = excluded.updated_at
                """,
                (meta_key, json.dumps(settings, ensure_ascii=False), utc_now_iso()),
            )
        return True

    def render_campaign_message(self, campaign_id, custom_key, template_key, default, **values):
        text = self.campaign_copy(campaign_id).get(custom_key)
        if text:
            try:
                allowed = REFERRAL_FIELDS | {"delivery_data"} if custom_key == "claim_delivered" else REFERRAL_FIELDS
                return render_plain(text, allowed, values, max_length=700)
            except ValueError:
                pass
        return self.messages.render(template_key, default, **values)

    def _notify_campaign_completion(self, referred_user_id, modes):
        try:
            self._send_campaign_completion(referred_user_id, modes)
        except (SQLiteError, ValueError):
            logging.getLogger(__name__).warning("Unable to evaluate a referral completion notification.")

    def _send_campaign_completion(self, referred_user_id, modes):
        if not self.send_message_fn:
            return
        with self.storage.connection() as conn:
            row = conn.execute(
                "SELECT referrer_user_id, activity_count FROM referrals WHERE referred_user_id = ? AND status = 'valid'",
                (referred_user_id,),
            ).fetchone()
            if not row:
                return
            if modes == ("activity",) and not conn.execute(
                "SELECT 1 FROM referral_campaigns WHERE enabled = 1 AND eligibility_mode = 'activity' AND min_activity_events = ?",
                (row["activity_count"],),
            ).fetchone():
                return
        referrer = row["referrer_user_id"]
        for item in self.get_customer_campaign_progress(referrer):
            campaign = item["campaign"]
            if not item["eligible"] or campaign["eligibility_mode"] not in modes:
                continue
            campaign_id = campaign["id"]
            text = self.render_campaign_message(
                campaign_id, "completed_message", "ref_done",
                f"🎉 مبروك! أكملت الإحالات المطلوبة لمكافأة <b>{html.escape(campaign['name'])}</b>. افتح مركز المكافآت للمطالبة.",
                referral_count=item["current_referrals"], required_referrals=item["required_referrals"],
                remaining_referrals=0, reward_name=campaign["name"],
            )
            with self.storage.immediate_transaction() as conn:
                inserted = conn.execute(
                    "INSERT OR IGNORE INTO ext_meta (meta_key, meta_value, updated_at) VALUES (?, '1', ?)",
                    (f"referral.completed.{campaign_id}.{referrer}", utc_now_iso()),
                ).rowcount
            if inserted:
                try:
                    self.send_message_fn(referrer, text)
                except Exception:
                    self._notify_admins("⚠️ تعذّر تأكيد إشعار اكتمال حملة إحالات. يمكن للعميل فتح مركز المكافآت للمطالبة.")

    def get_campaign(self, campaign_id: int) -> Optional[Dict[str, Any]]:
        with self.storage.connection() as conn:
            row = conn.execute("SELECT * FROM referral_campaigns WHERE id = ?", (campaign_id,)).fetchone()
        return dict(row) if row else None

    def list_campaigns(self, only_enabled: bool = False) -> List[Dict[str, Any]]:
        where = "WHERE enabled = 1" if only_enabled else ""
        with self.storage.connection() as conn:
            rows = conn.execute(f"SELECT * FROM referral_campaigns {where} ORDER BY id DESC").fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Campaign Eligibility & Claim Execution
    # ------------------------------------------------------------------
    @staticmethod
    def _parse_iso_dt(value: str) -> Optional[datetime.datetime]:
        if not value:
            return None
        try:
            dt = datetime.datetime.fromisoformat(value.strip())
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=datetime.timezone.utc)
            return dt
        except ValueError:
            return None

    def _count_eligible_referrals_in_conn(self, conn: Any, user_id: int, campaign: Dict[str, Any]) -> int:
        mode = campaign.get("eligibility_mode") or "start"
        clauses = ["referrer_user_id = ?", "status = 'valid'", "suspicious_flag = 0"]
        params: List[Any] = [int(user_id)]

        if not campaign.get("count_previous_referrals", 1):
            clauses.append("created_at >= ?")
            params.append(campaign["created_at"])

        if mode == "verified_group":
            clauses.append("verified_group = 1")
        elif mode == "qualifying_purchase":
            clauses.append("qualifying_purchase = 1")
        elif mode == "activity":
            clauses.append("activity_count >= ?")
            params.append(max(1, int(campaign.get("min_activity_events") or 1)))
        elif mode == "manual_review":
            clauses.append("eligibility_reason = 'admin_approved'")

        where_sql = " AND ".join(clauses)
        total_valid = int(conn.execute(f"SELECT COUNT(*) AS c FROM referrals WHERE {where_sql}", tuple(params)).fetchone()["c"])

        if campaign.get("consume_referrals"):
            consumed = int(
                conn.execute(
                    """
                    SELECT COALESCE(SUM(referrals_used), 0) AS s
                    FROM referral_claims
                    WHERE user_id = ? AND campaign_id = ? AND status NOT IN ('cancelled', 'rejected')
                    """,
                    (int(user_id), int(campaign["id"])),
                ).fetchone()["s"]
            )
            return max(0, total_valid - consumed)
        return total_valid

    def get_customer_campaign_progress(self, user_id: int, now_dt: Optional[datetime.datetime] = None) -> List[Dict[str, Any]]:
        now = now_dt or datetime.datetime.now(datetime.timezone.utc)
        campaigns = self.list_campaigns(only_enabled=True)
        out: List[Dict[str, Any]] = []
        with self.storage.connection() as conn:
            for camp in campaigns:
                starts = self._parse_iso_dt(camp.get("starts_at") or "")
                expires = self._parse_iso_dt(camp.get("expires_at") or "")
                if starts and now < starts:
                    continue
                if expires and now > expires:
                    continue

                valid_count = self._count_eligible_referrals_in_conn(conn, user_id, camp)
                req = int(camp["required_referrals"])
                remaining = max(0, req - valid_count)
                user_claims = int(
                    conn.execute(
                        """
                        SELECT COUNT(*) AS c FROM referral_claims
                        WHERE user_id = ? AND campaign_id = ? AND status NOT IN ('cancelled', 'rejected')
                        """,
                        (int(user_id), int(camp["id"])),
                    ).fetchone()["c"]
                )
                total_claims = int(
                    conn.execute(
                        """
                        SELECT COUNT(*) AS c FROM referral_claims
                        WHERE campaign_id = ? AND status NOT IN ('cancelled', 'rejected')
                        """,
                        (int(camp["id"]),),
                    ).fetchone()["c"]
                )
                max_per_user = int(camp.get("max_claims_per_user") or 1)
                if not camp.get("repeatable"):
                    max_per_user = 1

                max_total = camp.get("max_total_claims")
                within_limits = (user_claims < max_per_user) and (max_total is None or total_claims < int(max_total))
                budget_limit = camp.get("budget_limit")
                within_budget = budget_limit is None or float(camp.get("budget_spent") or 0.0) < float(budget_limit)
                eligible = valid_count >= req and within_limits and within_budget

                out.append(
                    {
                        "campaign": camp,
                        "current_referrals": valid_count,
                        "required_referrals": req,
                        "remaining_referrals": remaining,
                        "user_claims": user_claims,
                        "max_claims_per_user": max_per_user,
                        "eligible": eligible,
                    }
                )
        return out

    def _validate_target_product(self, product_key: str, package_id: str) -> Tuple[bool, str, str, str]:
        store = self.get_store_data_fn() or {}
        prod = store.get(product_key)
        if not prod or not prod.get("available", True):
            return False, "", "", "المنتج المحدد غير متوفر حالياً."
        if package_id:
            pkg = next((p for p in prod.get("packages", []) if p.get("id") == package_id), None)
            if not pkg or not pkg.get("available", True):
                return False, prod.get("name", product_key), "", "الباقة المحددة غير متوفرة حالياً."
            return True, prod.get("name", product_key), pkg.get("label", package_id), ""
        return True, prod.get("name", product_key), "", ""

    def claim_reward(
        self,
        user_id: int,
        campaign_id: int,
        *,
        now_dt: Optional[datetime.datetime] = None,
        manual_delivery: bool = False,
    ) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
        """Atomically validate eligibility and create/process a referral reward claim."""
        now = now_dt or datetime.datetime.now(datetime.timezone.utc)
        now_iso = now.astimezone(datetime.timezone.utc).isoformat(timespec="seconds")

        with self.storage.immediate_transaction() as conn:
            camp_row = conn.execute("SELECT * FROM referral_campaigns WHERE id = ?", (int(campaign_id),)).fetchone()
            if not camp_row:
                return False, "الحملة غير موجودة.", None
            camp = dict(camp_row)
            if not camp["enabled"]:
                return False, "هذه الحملة معطلة حالياً.", None

            starts = self._parse_iso_dt(camp.get("starts_at") or "")
            expires = self._parse_iso_dt(camp.get("expires_at") or "")
            if starts and now < starts:
                return False, "لم تبدأ هذه الحملة بعد.", None
            if expires and now > expires:
                return False, "انتهت صلاحية هذه الحملة.", None

            max_total = camp.get("max_total_claims")
            total_claims = int(
                conn.execute(
                    "SELECT COUNT(*) AS c FROM referral_claims WHERE campaign_id = ? AND status NOT IN ('cancelled', 'rejected')",
                    (int(campaign_id),),
                ).fetchone()["c"]
            )
            if max_total is not None and total_claims >= int(max_total):
                return False, "تم الوصول للحد الأقصى الإجمالي لمطالبات هذه الحملة.", None

            user_claims = int(
                conn.execute(
                    "SELECT COUNT(*) AS c FROM referral_claims WHERE user_id = ? AND campaign_id = ? AND status NOT IN ('cancelled', 'rejected')",
                    (int(user_id), int(campaign_id)),
                ).fetchone()["c"]
            )
            max_per_user = int(camp.get("max_claims_per_user") or 1) if camp.get("repeatable") else 1
            if user_claims >= max_per_user:
                return False, "لقد وصلت للحد الأقصى للمطالبة بمكافأة هذه الحملة.", None

            eligible_refs = self._count_eligible_referrals_in_conn(conn, int(user_id), camp)
            req = int(camp["required_referrals"])
            if eligible_refs < req:
                return False, f"عدد الإحالات المؤهلة ({eligible_refs}) أقل من المطلوب ({req}).", None

            budget_limit = camp.get("budget_limit")
            budget_spent = float(camp.get("budget_spent") or 0.0)
            if budget_limit is not None and budget_spent >= float(budget_limit):
                return False, "انتهت الميزانية المخصصة لهذه الحملة.", None

            rtype = camp["reward_type"]
            prod_key = camp.get("target_product_key") or ""
            pkg_id = camp.get("target_package_id") or ""
            prod_name, pkg_name = prod_key, pkg_id
            if rtype in ("free_product", "free_subscription", "product_activation", "fixed_discount", "percentage_discount"):
                ok_prod, prod_name, pkg_name, err_prod = self._validate_target_product(prod_key, pkg_id)
                if not ok_prod:
                    return False, err_prod, None

            manual_claim = manual_delivery and rtype in ("free_product", "free_subscription", "product_activation")
            initial_status = "pending_admin_approval" if manual_claim else "pending"
            claim_ref = f"CLM-{secrets.token_hex(4).upper()}"
            referrals_used = req if camp.get("consume_referrals") else 0

            cur = conn.execute(
                """
                INSERT INTO referral_claims (
                    claim_ref, campaign_id, user_id, referrals_used, reward_type,
                    target_product_key, target_package_id, status, entitlement_preserved,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                """,
                (
                    claim_ref,
                    int(campaign_id),
                    int(user_id),
                    referrals_used,
                    rtype,
                    prod_key,
                    pkg_id,
                    initial_status,
                    now_iso,
                    now_iso,
                ),
            )
            claim_id = int(cur.lastrowid)

            if rtype in ("fixed_discount", "percentage_discount"):
                disc_type = "fixed" if rtype == "fixed_discount" else "percentage"
                conn.execute(
                    """
                    INSERT INTO referral_discount_usages (
                        claim_id, campaign_id, user_id, target_product_key, target_package_id,
                        discount_type, fixed_amount, percentage_amount, max_discount,
                        allow_stacking, expires_at, status, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'available', ?)
                    """,
                    (
                        claim_id,
                        int(campaign_id),
                        int(user_id),
                        prod_key,
                        pkg_id,
                        disc_type,
                        float(camp.get("fixed_discount") or 0.0),
                        float(camp.get("percentage_discount") or 0.0),
                        camp.get("max_discount"),
                        int(camp.get("allow_stacking") or 0),
                        camp.get("expires_at") or "",
                        now_iso,
                    ),
                )
                conn.execute(
                    "UPDATE referral_claims SET status = 'completed', notes = 'تم إصدار قسيمة الخصم بنجاح.', updated_at = ? WHERE id = ?",
                    (now_iso, claim_id),
                )
                return True, f"🎉 تم تفعيل مكافأة الخصم ({camp['name']}) بنجاح! يمكنك استخدامها عند شراء المنتج المؤهل.", {
                    "claim_id": claim_id,
                    "claim_ref": claim_ref,
                    "status": "completed",
                }

            if rtype == "wallet_credit":
                credit_amt = float(camp.get("wallet_credit_amount") or 0.0)
                if credit_amt <= 0 or not self.wallet_credit_fn:
                    conn.execute(
                        "UPDATE referral_claims SET status = 'pending_admin_approval', updated_at = ? WHERE id = ?",
                        (now_iso, claim_id),
                    )
                    return True, "تم تسجيل مطالبتك بالمكافأة وهي قيد المراجعة الإدارية.", {
                        "claim_id": claim_id,
                        "claim_ref": claim_ref,
                        "status": "pending_admin_approval",
                    }
                if budget_limit is not None and (budget_spent + credit_amt) > float(budget_limit):
                    conn.execute("UPDATE referral_claims SET status = 'cancelled', updated_at = ? WHERE id = ?", (now_iso, claim_id))
                    return False, "الميزانية المتبقية للحملة لا تكفي قيمة الرصيد.", None
                conn.execute(
                    "UPDATE referral_campaigns SET budget_spent = budget_spent + ?, updated_at = ? WHERE id = ?",
                    (credit_amt, now_iso, int(campaign_id)),
                )
                conn.execute(
                    "UPDATE referral_claims SET status = 'completed', notes = 'تم إضافة الرصيد للمحفظة.', updated_at = ? WHERE id = ?",
                    (now_iso, claim_id),
                )

        if rtype == "wallet_credit" and self.wallet_credit_fn:
            credit_amt = float(camp.get("wallet_credit_amount") or 0.0)
            try:
                self.wallet_credit_fn(int(user_id), credit_amt, f"مكافأة إحالة: {camp['name']}", claim_ref)
            except Exception as exc:
                with self.storage.connection() as conn:
                    conn.execute(
                        "UPDATE referral_claims SET status = 'failed_preserved', entitlement_preserved = 1, notes = ?, updated_at = ? WHERE id = ?",
                        (f"فشل إضافة الرصيد: {exc}"[:250], utc_now_iso(), claim_id),
                    )
                    conn.execute(
                        "UPDATE referral_campaigns SET budget_spent = MAX(0.0, budget_spent - ?), updated_at = ? WHERE id = ?",
                        (credit_amt, utc_now_iso(), int(campaign_id)),
                    )
                self._notify_admins(f"⚠️ تعذر إضافة مكافأة الرصيد #{claim_ref} لمحفظة {user_id}: {exc}")
                return False, "تعذر إضافة الرصيد للمحفظة حالياً، وتم حفظ حقك لمراجعة الإدارة.", {
                    "claim_id": claim_id,
                    "claim_ref": claim_ref,
                    "status": "failed_preserved",
                }
            return True, f"🎉 تم إضافة مكافأة الرصيد ({camp['wallet_credit_amount']}ج) إلى محفظتك بنجاح!", {
                "claim_id": claim_id,
                "claim_ref": claim_ref,
                "status": "completed",
            }

        # Product / Subscription / Activation rewards
        if not manual_claim:
            is_supplier_linked = self.fulfillment.has_active_mappings(prod_key, pkg_id)
            allow_auto = bool(camp.get("auto_fulfill"))
            allow_paid_supplier = bool(camp.get("allow_paid_supplier_auto_fulfill"))
            if not allow_auto or (is_supplier_linked and not allow_paid_supplier):
                with self.storage.connection() as conn:
                    conn.execute(
                        "UPDATE referral_claims SET status = 'pending_admin_approval', notes = 'بانتظار موافقة وتسليم الإدارة.', updated_at = ? WHERE id = ?",
                        (utc_now_iso(), claim_id),
                    )
                manual_claim = True

        if manual_claim:
            campaign_name = html.escape(camp["name"])
            self._notify_admins(
                f"🎁 <b>مطالبة مكافأة إحالة جديدة بانتظار الاعتماد/التسليم:</b>\n"
                f"🔖 المرجع: <code>{claim_ref}</code>\n"
                f"👤 المستخدم: <code>{user_id}</code>\n"
                f"🏆 الحملة: <b>{campaign_name}</b>\n"
                f"📦 المنتج: {html.escape(prod_name)} / {html.escape(pkg_name)}\n"
                f"👥 الإحالات المؤهلة: {eligible_refs} | وقت المطالبة: {now_iso}\n"
                "افتح إدارة الإحالات ← المطالبات المعلقة للاعتماد والتسليم اليدوي."
            )
            response = self.render_campaign_message(
                campaign_id, "claim_received", "ref_requested",
                f"✅ تم تسجيل استحقاقك لمكافأة <b>{campaign_name}</b> بنجاح!\n"
                f"🔢 المرجع: <code>{claim_ref}</code>\n"
                "⏳ الطلب بانتظار موافقة وتسليم الإدارة، وحقك محفوظ بالكامل.",
                reward_name=camp["name"], referral_count=eligible_refs,
                required_referrals=req, remaining_referrals=0,
            )
            return True, response, {"claim_id": claim_id, "claim_ref": claim_ref, "status": "pending_admin_approval"}

        # Auto-fulfill enabled (check budget if supplier-linked)
        if is_supplier_linked and budget_limit is not None:
            mappings = self.fulfillment.list_mappings(local_product_key=prod_key, local_package_id=pkg_id, only_enabled=True)
            est_cost = min((float(m.get("supplier_cost") or 0.0) for m in mappings), default=0.0)
            if (budget_spent + est_cost) > float(budget_limit):
                with self.storage.connection() as conn:
                    conn.execute(
                        "UPDATE referral_claims SET status = 'failed_preserved', entitlement_preserved = 1, notes = 'تجاوزت التكلفة ميزانية الحملة؛ الحق محفوظ.', updated_at = ? WHERE id = ?",
                        (utc_now_iso(), claim_id),
                    )
                self._notify_admins(f"⚠️ تعذر تنفيذ مكافأة {claim_ref} تلقائياً لتجاوز ميزانية الحملة؛ تم حفظ حق العميل.")
                return False, "تعذر التنفيذ التلقائي بسبب ميزانية الحملة، وتم حفظ استحقاقك لإشعار الإدارة.", {
                    "claim_id": claim_id,
                    "claim_ref": claim_ref,
                    "status": "failed_preserved",
                }

        order_id = self.fulfillment.create_order_record(
            order_ref=claim_ref,
            source="telegram",
            local_product_key=prod_key,
            local_package_id=pkg_id,
            product_name=prod_name,
            package_name=pkg_name,
            quantity=1,
            selling_price=0.0,
            payment_status="payment_confirmed",
            customer_user_id=int(user_id),
        )
        res = self.fulfillment.fulfill_order(order_id)
        final_order = self.fulfillment.get_order(order_id) or {}
        if res.get("ok") and res.get("status") in ("completed", "processing"):
            cost_used = float(final_order.get("supplier_cost") or 0.0)
            claim_status = "completed" if res["status"] == "completed" else "processing"
            with self.storage.connection() as conn:
                conn.execute(
                    "UPDATE referral_campaigns SET budget_spent = budget_spent + ?, updated_at = ? WHERE id = ?",
                    (cost_used, utc_now_iso(), int(campaign_id)),
                )
                conn.execute(
                    "UPDATE referral_claims SET status = ?, fulfillment_order_id = ?, updated_at = ? WHERE id = ?",
                    (claim_status, order_id, utc_now_iso(), claim_id),
                )
            return True, f"🎉 تم تنفيذ وتسليم مكافأة <b>{camp['name']}</b> بنجاح! (مرجع: <code>{claim_ref}</code>)", {
                "claim_id": claim_id,
                "claim_ref": claim_ref,
                "status": claim_status,
                "order_id": order_id,
            }

        # Failed or uncertain fulfillment: preserve user entitlement!
        with self.storage.connection() as conn:
            conn.execute(
                """
                UPDATE referral_claims
                SET status = 'failed_preserved', fulfillment_order_id = ?,
                    entitlement_preserved = 1, notes = ?, updated_at = ?
                WHERE id = ?
                """,
                (order_id, str(res.get("message") or "تعذر التنفيذ التلقائي؛ الحق محفوظ.")[:250], utc_now_iso(), claim_id),
            )
        self._notify_admins(
            f"⚠️ <b>فشل التنفيذ التلقائي لمكافأة الإحالة #{claim_ref} (تم حفظ حق العميل)</b>\n"
            f"👤 المستخدم: <code>{user_id}</code>\n"
            f"📝 السبب: {res.get('message', '')}"
        )
        return False, (
            "⚠️ تعذر تسليم المكافأة تلقائياً حالياً.\n"
            "✅ تم حفظ استحقاقك بالكامل وإشعار الإدارة للمعالجة دون ضياع حقك."
        ), {"claim_id": claim_id, "claim_ref": claim_ref, "status": "failed_preserved", "order_id": order_id}

    def admin_decide_claim(self, claim_id: int, admin_id: int, *, approve: bool) -> Tuple[bool, str]:
        status = "approved" if approve else "rejected"
        with self.storage.immediate_transaction() as conn:
            claim = conn.execute(
                """SELECT rc.*, c.name AS campaign_name FROM referral_claims rc
                   JOIN referral_campaigns c ON c.id = rc.campaign_id WHERE rc.id = ?""", (claim_id,),
            ).fetchone()
            if not claim or claim["status"] != "pending_admin_approval":
                return False, "لا توجد مطالبة معلقة قابلة للقبول أو الرفض."
            conn.execute("UPDATE referral_claims SET status = ?, updated_at = ? WHERE id = ?",
                         (status, utc_now_iso(), claim_id))
        self.storage.add_audit_log("admin", admin_id, f"referral_claim_{status}", "claim", claim_id)
        label = "تم قبول المطالبة وهي بانتظار التسليم." if approve else "تم رفض المطالبة."
        if self.send_message_fn:
            custom_key, template_key = ("claim_approved", "ref_approved") if approve else ("claim_rejected", "ref_rejected")
            message = self.render_campaign_message(
                claim["campaign_id"], custom_key, template_key, label, reward_name=claim["campaign_name"],
            )
            try:
                self.send_message_fn(claim["user_id"], message)
            except Exception:
                pass
        return True, label

    def admin_confirm_claim_delivery(self, claim_id: int, admin_id: int) -> bool:
        with self.storage.immediate_transaction() as conn:
            confirmed = conn.execute(
                """
                UPDATE referral_claims SET status = 'completed', notes = ?, updated_at = ?
                WHERE id = ? AND status = 'delivery_uncertain'
                """,
                ("تحققت الإدارة من وصول المكافأة.", utc_now_iso(), claim_id),
            ).rowcount
        if confirmed:
            self.storage.add_audit_log("admin", admin_id, "referral_claim_delivery_verified", "claim", claim_id)
        return bool(confirmed)

    def admin_approve_claim(self, claim_id: int, admin_id: Any, delivery_note: str = "", *, delivery_html=None) -> Tuple[bool, str]:
        if delivery_note and not self.fulfillment._delivery_text(delivery_note):
            return False, "أرسل بيانات تسليم صالحة وآمنة."
        with self.storage.immediate_transaction() as conn:
            claim = conn.execute("SELECT * FROM referral_claims WHERE id = ?", (int(claim_id),)).fetchone()
            if not claim:
                return False, "المطالبة غير موجودة."
            if claim["status"] == "completed":
                return False, "تم تنفيذ هذه المطالبة مسبقاً."
            if claim["status"] not in ("pending_admin_approval", "failed_preserved", "approved"):
                return False, "حالة المطالبة الحالية لا تسمح بإرسال تسليم جديد."
            conn.execute(
                "UPDATE referral_claims SET status = 'delivering', updated_at = ? WHERE id = ?",
                (utc_now_iso(), int(claim_id)),
            )
        result = None
        try:
            campaign = self.get_campaign(claim["campaign_id"])
            message = self.render_campaign_message(
                claim["campaign_id"], "claim_delivered", "ref_delivered",
                f"🎉 <b>تم اعتماد وتسليم مكافأة الإحالة الخاصة بك!</b>\n"
                f"🔖 المرجع: <code>{claim['claim_ref']}</code>\n"
                + (f"📦 <b>التفاصيل:</b>\n<code>{html.escape(delivery_note)}</code>" if delivery_note else ""),
                reward_name=campaign["name"], delivery_data=delivery_note,
            )
            if delivery_html and delivery_note:
                escaped = html.escape(delivery_note)
                message = message.replace(f"<code>{escaped}</code>", delivery_html, 1)
            if self.delivery_send_fn:
                result = self.delivery_send_fn(int(claim["user_id"]), message)
        except Exception:
            pass
        status = "completed" if result is True else ("approved" if result is False else "delivery_uncertain")
        with self.storage.connection() as conn:
            conn.execute(
                "UPDATE referral_claims SET status = ?, notes = ?, updated_at = ? WHERE id = ? AND status = 'delivering'",
                (status, "تم إرسال الإشعار عبر Telegram." if result is True else "لم يتأكد إرسال إشعار التسليم.",
                 utc_now_iso(), int(claim_id)),
            )
        self.storage.add_audit_log("admin", admin_id, "referral_claim_delivery", "claim", claim_id, status=status)
        if result is False:
            return False, "رفض Telegram الرسالة. أعد التسليم من المطالبات المقبولة."
        if result is not True:
            return False, "نتيجة الإرسال غير مؤكدة. راجع المحادثة قبل أي إعادة إرسال."
        return True, "تم اعتماد وتسليم المكافأة بنجاح."

    # ------------------------------------------------------------------
    # Checkout Discount Voucher Integration (Non-Destructive)
    # ------------------------------------------------------------------
    def get_available_discounts_for_order(
        self,
        user_id: int,
        product_key: str,
        package_id: str,
        *,
        has_coupon: bool = False,
        now_dt: Optional[datetime.datetime] = None,
    ) -> List[Dict[str, Any]]:
        now = now_dt or datetime.datetime.now(datetime.timezone.utc)
        with self.storage.connection() as conn:
            rows = conn.execute(
                """
                SELECT d.*, c.name AS campaign_name
                FROM referral_discount_usages d
                JOIN referral_campaigns c ON c.id = d.campaign_id
                WHERE d.user_id = ?
                  AND d.status = 'available'
                  AND d.target_product_key = ?
                  AND (d.target_package_id = '' OR d.target_package_id = ?)
                ORDER BY d.id ASC
                """,
                (int(user_id), product_key, package_id),
            ).fetchall()

        valid: List[Dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            if has_coupon and not d.get("allow_stacking"):
                continue
            exp = self._parse_iso_dt(d.get("expires_at") or "")
            if exp and now > exp:
                continue
            valid.append(d)
        return valid

    @staticmethod
    def calculate_discount_amount(discount_row: Dict[str, Any], subtotal: float) -> float:
        if subtotal <= 0:
            return 0.0
        if discount_row["discount_type"] == "fixed":
            raw_disc = float(discount_row.get("fixed_amount") or 0.0)
        else:
            pct = max(0.0, min(100.0, float(discount_row.get("percentage_amount") or 0.0)))
            raw_disc = round((subtotal * pct) / 100.0, 2)
            max_disc = discount_row.get("max_discount")
            if max_disc is not None:
                raw_disc = min(raw_disc, float(max_disc))
        return round(min(subtotal, max(0.0, raw_disc)), 2)

    def reserve_discount_for_request(
        self,
        discount_id: int,
        user_id: int,
        request_id: int,
        subtotal: float,
        *,
        has_coupon: bool = False,
    ) -> Tuple[bool, float, str]:
        with self.storage.immediate_transaction() as conn:
            row = conn.execute(
                "SELECT * FROM referral_discount_usages WHERE id = ? AND user_id = ? AND status = 'available'",
                (int(discount_id), int(user_id)),
            ).fetchone()
            if not row:
                return False, 0.0, "مكافأة الخصم غير متاحة أو مستخدمة بالفعل."
            d = dict(row)
            if has_coupon and not d.get("allow_stacking"):
                return False, 0.0, "لا يمكن دمج هذا الخصم مع كود كوبون في نفس الطلب."
            exp = self._parse_iso_dt(d.get("expires_at") or "")
            if exp and datetime.datetime.now(datetime.timezone.utc) > exp:
                return False, 0.0, "انتهت صلاحية مكافأة الخصم."
            disc_amt = self.calculate_discount_amount(d, subtotal)
            conn.execute(
                """
                UPDATE referral_discount_usages
                SET status = 'reserved', reserved_request_id = ?, discount_applied = ?
                WHERE id = ?
                """,
                (int(request_id), disc_amt, int(discount_id)),
            )
            return True, disc_amt, "تم تطبيق خصم الإحالة على الطلب."

    def release_reserved_discount(self, request_id: int) -> None:
        with self.storage.connection() as conn:
            conn.execute(
                """
                UPDATE referral_discount_usages
                SET status = 'available', reserved_request_id = NULL, discount_applied = 0.0
                WHERE reserved_request_id = ? AND status = 'reserved'
                """,
                (int(request_id),),
            )

    def consume_reserved_discount(self, request_id: int, order_ref: str) -> None:
        with self.storage.connection() as conn:
            conn.execute(
                """
                UPDATE referral_discount_usages
                SET status = 'used', used_order_ref = ?, used_at = ?
                WHERE reserved_request_id = ? AND status = 'reserved'
                """,
                (order_ref, utc_now_iso(), int(request_id)),
            )
