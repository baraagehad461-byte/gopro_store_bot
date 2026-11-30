# -*- coding: utf-8 -*-
"""Persistent bot user analytics and activity tracking (default Africa/Cairo)."""

from __future__ import annotations

import datetime
import os
from typing import Any, Dict, Optional, Set

from .storage import ExtensionsStorage

try:
    from zoneinfo import ZoneInfo
except ImportError:
    ZoneInfo = None  # type: ignore


def get_reporting_timezone(tz_name: Optional[str] = None) -> datetime.tzinfo:
    """Return configured reporting tzinfo, defaulting to Africa/Cairo."""
    name = (tz_name or os.getenv("GOPRO_TIMEZONE") or "Africa/Cairo").strip()
    if ZoneInfo is not None:
        try:
            return ZoneInfo(name)
        except Exception:
            pass
    # Safe fallback when system tzdata is unavailable
    if name == "Africa/Cairo":
        return datetime.timezone(datetime.timedelta(hours=2), name="Africa/Cairo")
    return datetime.timezone.utc


class AnalyticsService:
    """Tracks real unique user activity persistently without fabricating history."""

    def __init__(self, storage: ExtensionsStorage, timezone_name: Optional[str] = None) -> None:
        self.storage = storage
        self.timezone_name = (timezone_name or os.getenv("GOPRO_TIMEZONE") or "Africa/Cairo").strip()
        self.tz = get_reporting_timezone(self.timezone_name)

    def _to_local(self, now_dt: Optional[datetime.datetime] = None) -> datetime.datetime:
        if now_dt is None:
            now_dt = datetime.datetime.now(datetime.timezone.utc)
        elif now_dt.tzinfo is None:
            now_dt = now_dt.replace(tzinfo=datetime.timezone.utc)
        return now_dt.astimezone(self.tz)

    def is_preexisting_user(self, user_id: int) -> bool:
        """Check read-only legacy DB and analytics DB to see if user was already known."""
        with self.storage.connection() as conn:
            row = conn.execute("SELECT 1 FROM analytics_users WHERE user_id = ?", (int(user_id),)).fetchone()
            if row:
                return True
        with self.storage.legacy_readonly_connection() as leg:
            if leg is not None:
                try:
                    row = leg.execute("SELECT 1 FROM users WHERE user_id = ? LIMIT 1", (int(user_id),)).fetchone()
                    if row:
                        return True
                except Exception:
                    pass
                try:
                    row = leg.execute("SELECT 1 FROM payment_requests WHERE user_id = ? LIMIT 1", (int(user_id),)).fetchone()
                    if row:
                        return True
                except Exception:
                    pass
        return False

    def record_user_event(
        self,
        user_id: int,
        *,
        username: Optional[str] = None,
        first_name: Optional[str] = None,
        last_name: Optional[str] = None,
        now_dt: Optional[datetime.datetime] = None,
    ) -> bool:
        """Record a user activity event; returns True if this is the user's first seen event in analytics."""
        if not user_id:
            return False
        local_dt = self._to_local(now_dt)
        utc_iso = local_dt.astimezone(datetime.timezone.utc).isoformat(timespec="seconds")
        local_date = local_dt.date().isoformat()
        clean_username = (username or "").lstrip("@").lower()

        with self.storage.connection() as conn:
            existing = conn.execute("SELECT user_id FROM analytics_users WHERE user_id = ?", (int(user_id),)).fetchone()
            is_new = existing is None
            conn.execute(
                """
                INSERT INTO analytics_users (
                    user_id, username, first_name, last_name,
                    first_seen_at, last_seen_at, first_seen_date_local
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    username = CASE WHEN excluded.username != '' THEN excluded.username ELSE analytics_users.username END,
                    first_name = CASE WHEN excluded.first_name != '' THEN excluded.first_name ELSE analytics_users.first_name END,
                    last_name = CASE WHEN excluded.last_name != '' THEN excluded.last_name ELSE analytics_users.last_name END,
                    last_seen_at = excluded.last_seen_at
                """,
                (
                    int(user_id),
                    clean_username,
                    first_name or "",
                    last_name or "",
                    utc_iso,
                    utc_iso,
                    local_date,
                ),
            )
            conn.execute(
                """
                INSERT INTO analytics_daily_activity (activity_date_local, user_id, events_count, last_event_at)
                VALUES (?, ?, 1, ?)
                ON CONFLICT(activity_date_local, user_id) DO UPDATE SET
                    events_count = analytics_daily_activity.events_count + 1,
                    last_event_at = excluded.last_event_at
                """,
                (local_date, int(user_id), utc_iso),
            )
        return is_new

    def get_user_activity_count(self, user_id: int) -> int:
        with self.storage.connection() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(events_count), 0) AS total FROM analytics_daily_activity WHERE user_id = ?",
                (int(user_id),),
            ).fetchone()
        return int(row["total"] or 0) if row else 0

    def get_metrics(self, now_dt: Optional[datetime.datetime] = None) -> Dict[str, Any]:
        local_dt = self._to_local(now_dt)
        today_date = local_dt.date()
        today_str = today_date.isoformat()
        month_prefix = today_date.strftime("%Y-%m")
        thirty_days_ago_str = (today_date - datetime.timedelta(days=29)).isoformat()

        tracked_user_ids: Set[int] = set()
        legacy_user_ids: Set[int] = set()
        buyer_ids: Set[int] = set()

        with self.storage.connection() as conn:
            for r in conn.execute("SELECT user_id FROM analytics_users").fetchall():
                tracked_user_ids.add(int(r["user_id"]))

            new_today = int(
                conn.execute(
                    "SELECT COUNT(*) AS c FROM analytics_users WHERE first_seen_date_local = ?",
                    (today_str,),
                ).fetchone()["c"]
            )
            new_this_month = int(
                conn.execute(
                    "SELECT COUNT(*) AS c FROM analytics_users WHERE substr(first_seen_date_local, 1, 7) = ?",
                    (month_prefix,),
                ).fetchone()["c"]
            )
            dau = int(
                conn.execute(
                    "SELECT COUNT(DISTINCT user_id) AS c FROM analytics_daily_activity WHERE activity_date_local = ?",
                    (today_str,),
                ).fetchone()["c"]
            )
            active_30d = int(
                conn.execute(
                    "SELECT COUNT(DISTINCT user_id) AS c FROM analytics_daily_activity WHERE activity_date_local >= ? AND activity_date_local <= ?",
                    (thirty_days_ago_str, today_str),
                ).fetchone()["c"]
            )
            mau = int(
                conn.execute(
                    "SELECT COUNT(DISTINCT user_id) AS c FROM analytics_daily_activity WHERE substr(activity_date_local, 1, 7) = ?",
                    (month_prefix,),
                ).fetchone()["c"]
            )
            acquired_via_ref = int(
                conn.execute(
                    "SELECT COUNT(*) AS c FROM referrals WHERE status = 'valid'"
                ).fetchone()["c"]
            )
            ref_claims_count = int(
                conn.execute(
                    "SELECT COUNT(*) AS c FROM referral_claims WHERE status != 'cancelled'"
                ).fetchone()["c"]
            )

            api_only_total = int(
                conn.execute("SELECT COUNT(*) AS c FROM api_orders WHERE legacy_request_id IS NULL").fetchone()["c"]
            )
            api_only_completed = int(
                conn.execute(
                    "SELECT COUNT(*) AS c FROM api_orders WHERE legacy_request_id IS NULL AND order_status = 'completed'"
                ).fetchone()["c"]
            )
            api_only_pending = int(
                conn.execute(
                    """
                    SELECT COUNT(*) AS c FROM api_orders
                    WHERE legacy_request_id IS NULL
                      AND order_status IN ('awaiting_payment', 'payment_confirmed', 'fulfillment_pending', 'processing', 'supplier_outcome_unknown', 'requires_admin_attention')
                    """
                ).fetchone()["c"]
            )
            exported_api_orders_count = int(
                conn.execute("SELECT COUNT(*) AS c FROM api_orders WHERE source = 'exported_api'").fetchone()["c"]
            )
            for r in conn.execute(
                "SELECT DISTINCT customer_user_id FROM api_orders WHERE customer_user_id IS NOT NULL AND payment_status = 'payment_confirmed'"
            ).fetchall():
                buyer_ids.add(int(r["customer_user_id"]))

        # Read-only legacy shop_bot.sqlite3 check
        legacy_total_orders = 0
        legacy_completed_orders = 0
        legacy_pending_orders = 0
        legacy_users_table_exists = False
        with self.storage.legacy_readonly_connection() as leg:
            if leg is not None:
                try:
                    for r in leg.execute("SELECT user_id FROM users").fetchall():
                        legacy_user_ids.add(int(r["user_id"]))
                    legacy_users_table_exists = True
                except Exception:
                    pass
                try:
                    for r in leg.execute("SELECT DISTINCT user_id FROM payment_requests").fetchall():
                        legacy_user_ids.add(int(r["user_id"]))
                    row_counts = leg.execute(
                        """
                        SELECT
                            SUM(CASE WHEN status IN ('awaiting_admin', 'accepted', 'rejected') THEN 1 ELSE 0 END) AS total_cnt,
                            SUM(CASE WHEN status = 'accepted' THEN 1 ELSE 0 END) AS comp_cnt,
                            SUM(CASE WHEN status = 'awaiting_admin' THEN 1 ELSE 0 END) AS pend_cnt
                        FROM payment_requests
                        """
                    ).fetchone()
                    if row_counts:
                        legacy_total_orders = int(row_counts["total_cnt"] or 0)
                        legacy_completed_orders = int(row_counts["comp_cnt"] or 0)
                        legacy_pending_orders = int(row_counts["pend_cnt"] or 0)
                    for r in leg.execute(
                        "SELECT DISTINCT user_id FROM payment_requests WHERE status = 'accepted'"
                    ).fetchall():
                        buyer_ids.add(int(r["user_id"]))
                except Exception:
                    pass

        all_unique_users = tracked_user_ids | legacy_user_ids
        tracking_started_at = self.storage.get_meta("analytics_tracking_started_at", "")

        return {
            "timezone": self.timezone_name,
            "date_local": today_str,
            "month_local": month_prefix,
            "tracking_started_at": tracking_started_at,
            "legacy_users_table_exists": legacy_users_table_exists,
            "total_unique_users": len(all_unique_users),
            "tracked_since_upgrade_users": len(tracked_user_ids),
            "legacy_known_users": len(legacy_user_ids),
            "new_users_today": new_today,
            "new_users_this_month": new_this_month,
            "daily_active_users": dau,
            "active_last_30_days": active_30d,
            "monthly_active_users": mau,
            "referral_acquired_users": acquired_via_ref,
            "purchasing_users": len(buyer_ids),
            "total_orders": legacy_total_orders + api_only_total,
            "completed_orders": legacy_completed_orders + api_only_completed,
            "pending_orders": legacy_pending_orders + api_only_pending,
            "api_orders": exported_api_orders_count,
            "referral_reward_claims": ref_claims_count,
        }
