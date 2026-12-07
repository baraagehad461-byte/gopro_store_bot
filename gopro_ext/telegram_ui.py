# -*- coding: utf-8 -*-
"""Telegram inline keyboards, callbacks, and text wizards for GoPro Store Bot extensions."""

from __future__ import annotations

import html
import json
import logging
from functools import wraps
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import quote_plus

from telebot import types

from button_styles import inline_button, delivery_copy_markup
from rich_text import capture

from .analytics import AnalyticsService
from .central_wallet import FUNDING_MODE_LABELS, CentralWalletService
from .exported_api import ExportedAPIService
from .fulfillment import DEFAULT_MAPPING_MIN_PROFIT, FulfillmentEngine
from .messages import BotMessages, REFERRAL_FIELDS, TEMPLATES, render_plain
from .referrals import (
    CAMPAIGN_COPY_FIELDS, CAMPAIGN_SETTINGS_FIELDS, ELIGIBILITY_MODE_LABELS,
    REWARD_TYPE_LABELS, ReferralService,
)
from .security import is_encryption_key_configured, redact_secrets
from .storage import ExtensionsStorage

SELECTOR_TYPES = [
    ("product_id", "Product ID"),
    ("service_id", "Service ID"),
    ("product_code", "Product Code"),
    ("sku", "SKU"),
    ("product_name", "Product Name"),
    ("product_url", "Product URL"),
    ("custom_params", "Custom Params"),
    ("custom_selector", "Custom Selector"),
]

STRATEGIES = [
    ("priority", "الأولوية (Priority)"),
    ("lowest_cost", "أقل تكلفة"),
    ("available_balance", "الرصيد المتاح"),
    ("availability", "توفر المنتج"),
    ("manual", "اختيار يدوي للإدارة"),
]

ORDER_STATUS_AR = {
    "awaiting_payment": "⏳ بانتظار الدفع",
    "payment_confirmed": "✅ تم تأكيد الدفع",
    "fulfillment_pending": "🕒 بانتظار التنفيذ",
    "processing": "⚙️ قيد التنفيذ",
    "supplier_dispatching": "🕒 تحضير الإرسال للمورد؛ افحص يدوياً إذا طال الانتظار",
    "awaiting_delivery": "⏳ اكتمل التنفيذ لدى المورد، بانتظار بيانات التسليم",
    "delivery_ready": "📦 بيانات التسليم جاهزة للإرسال",
    "delivery_sending": "🕒 بدأ إرسال التسليم، راجع المحادثة إذا استمر",
    "delivery_failed": "❌ تعذّر إرسال التسليم",
    "delivery_uncertain": "⚠️ نتيجة إرسال التسليم غير مؤكدة",
    "supplier_outcome_unknown": "❓ نتيجة المورد غير مؤكدة",
    "completed": "✅ مكتمل",
    "failed": "❌ فشل",
    "cancelled": "🚫 ملغي",
    "refund_pending": "💸 بانتظار الاسترداد",
    "refunded": "↩️ مسترد",
    "requires_admin_attention": "🚨 يتطلب تدخل الإدارة",
}


def _report_referral_view_errors(view: Callable[..., None]) -> Callable[..., None]:
    @wraps(view)
    def wrapped(self: ExtensionTelegramUI, chat_id: int, user_id: int, call: Any = None) -> None:
        try:
            view(self, chat_id, user_id, call)
        except Exception:
            logging.getLogger(__name__).exception("Referral view failed: %s", view.__name__)
            self._send_referral_error(chat_id)

    return wrapped


class ExtensionTelegramUI:
    """Registers all new Admin and Customer Telegram handlers cleanly."""

    def __init__(
        self,
        *,
        bot: Any,
        storage: ExtensionsStorage,
        central_wallet: CentralWalletService,
        fulfillment: FulfillmentEngine,
        exported_api: ExportedAPIService,
        analytics: AnalyticsService,
        referrals: ReferralService,
        is_admin_fn: Callable[[int], bool],
        get_store_data_fn: Callable[[], Dict[str, Any]],
        get_user_roles_fn: Callable[[], Dict[str, Any]],
        admin_action_states: Dict[int, Dict[str, Any]],
        safe_callback_decorator: Callable[[Callable[..., Any]], Callable[..., Any]],
        safe_edit_fn: Callable[..., Any],
        proceed_to_wallet_fn: Callable[..., Any],
        user_states: Dict[int, Dict[str, Any]],
        save_user_state_fn: Callable[[int, Dict[str, Any]], None],
        format_currency_fn: Callable[[Any], str],
        has_core_message_templates: bool = True,
        announce_topup_fn: Optional[Callable[[Dict[str, Any]], Any]] = None,
    ) -> None:
        self.bot = bot
        self.storage = storage
        self.messages = BotMessages(storage)
        self.editable_message_templates = (
            TEMPLATES if has_core_message_templates else {
                key: spec for key, spec in TEMPLATES.items()
                if key in {"delivered", "thanks"} or key.startswith("ref_")
            }
        )
        self.central_wallet = central_wallet
        self.fulfillment = fulfillment
        self.exported_api = exported_api
        self.analytics = analytics
        self.referrals = referrals
        self.is_admin_fn = is_admin_fn
        self.get_store_data_fn = get_store_data_fn
        self.get_user_roles_fn = get_user_roles_fn
        self.admin_states = admin_action_states
        self.customer_api_states: Dict[int, Dict[str, Any]] = {}
        self.safe_callback = safe_callback_decorator
        self.safe_edit = safe_edit_fn
        self.proceed_to_wallet_fn = proceed_to_wallet_fn
        self.user_states = user_states
        self.save_user_state = save_user_state_fn
        self.format_currency = format_currency_fn
        self.announce_topup_fn = announce_topup_fn
        self._bot_username_cache: Optional[str] = None

    def get_bot_username(self) -> str:
        if self._bot_username_cache:
            return self._bot_username_cache
        username = getattr(self.bot.get_me(), "username", None)
        if not username:
            raise RuntimeError("Telegram did not return the bot username.")
        self._bot_username_cache = username
        return username

    @staticmethod
    def _esc(val: Any) -> str:
        return html.escape("" if val is None else str(val))

    def _deny_non_admin(self, call: Any) -> bool:
        if not self.is_admin_fn(call.from_user.id):
            try:
                self.bot.answer_callback_query(call.id, "⛔ غير مصرح لك بهذا الإجراء.", show_alert=True)
            except Exception:
                pass
            return True
        return False

    # ------------------------------------------------------------------
    # Customer Interfaces: Referrals & Reward Center
    # ------------------------------------------------------------------
    @_report_referral_view_errors
    def show_customer_referrals(self, chat_id: int, user_id: int, call: Any = None) -> None:
        self._show_free_activation(chat_id, user_id, call)

    @_report_referral_view_errors
    def show_customer_rewards(self, chat_id: int, user_id: int, call: Any = None) -> None:
        self._show_free_activation(chat_id, user_id, call)

    def _show_free_activation(self, chat_id: int, user_id: int, call: Any = None) -> None:
        link = self.referrals.build_referral_link(user_id, self.get_bot_username())
        stats = self.referrals.get_user_referral_stats(user_id)
        progress = self.referrals.get_customer_campaign_progress(user_id)
        lines = [
            "🎉 <b>ادعُ أصدقاءك واحصل على تفعيل مجاني!</b>",
            "✨ كل صديق جديد مؤهل = دعوة صالحة جديدة",
            "",
        ]
        markup = types.InlineKeyboardMarkup(row_width=2)
        share_text = quote_plus("انضم إلى GoPro Store من خلال رابط دعوتي:")
        share = inline_button("🚀 مشاركة", "primary",
                              url=f"https://t.me/share/url?url={quote_plus(link)}&text={share_text}")
        copy_button = None
        try:
            copy_type = getattr(types, "CopyTextButton", None)
            if copy_type is not None and len(link) <= 256:
                candidate = inline_button("📋 نسخ الرابط", "success", copy_text=copy_type(text=link))
                if candidate.to_dict().get("copy_text"):
                    copy_button = candidate
        except (TypeError, AttributeError, ValueError):
            pass
        if copy_button is not None:
            markup.add(copy_button, share)
        else:
            markup.add(share)

        if progress:
            summary = ["🎁 <b>المكافآت المتاحة</b>"]
            for item in progress[:12]:
                c = item["campaign"]
                current = int(item["current_referrals"])
                required = int(item["required_referrals"])
                filled = max(0, min(10, current * 10 // max(1, required)))
                bar = "🟩" * filled + "⬜" * (10 - filled)
                name = self._esc(str(c["name"])[:80])
                summary.append(f"<b>{name}</b> — {required} دعوة\n{bar}  <b>{current}/{required}</b>")
            if len(progress) > 12:
                summary.append(f"و{len(progress) - 12} حملات أخرى في الأزرار بالأسفل.")
            lines.append("<blockquote>" + "\n\n".join(summary) + "</blockquote>")
        else:
            lines.append("لا توجد حملات مكافآت نشطة حالياً.")
        lines.extend([
            "",
            "🔗 <b>رابط دعوتك الشخصي:</b>",
            f"<code>{self._esc(link)}</code>",
            "اضغط على الرابط لنسخه.",
            "",
            f"🎯 إجمالي: <b>{stats['total_invitations']}</b>  •  ✅ صالحة: <b>{stats['valid_referrals']}</b>  •  ⏳ معلقة: <b>{stats['pending_referrals']}</b>",
            "👥 الدعوات للأعضاء الجدد فقط، دون تكرار. لكل حملة شروطها الخاصة.",
        ])
        for item in progress:
            c = item["campaign"]
            current, required = item["current_referrals"], item["required_referrals"]
            label = f"🎁 {str(c['name'])[:45]} ({current}/{required})"
            if item["eligible"]:
                markup.add(inline_button(label, "success", callback_data=f"cust_campaign_{c['id']}"))
            else:
                markup.add(types.InlineKeyboardButton(label, callback_data=f"cust_campaign_{c['id']}"))
        if stats["claims"]:
            status_map = {
                "completed": "✅ مكتمل", "processing": "⚙️ قيد التنفيذ",
                "pending_admin_approval": "⏳ بانتظار الإدارة",
                "approved": "✅ مقبول وبانتظار التسليم",
                "delivering": "🕒 جارٍ التسليم", "delivery_uncertain": "⚠️ يحتاج مراجعة",
                "rejected": "❌ مرفوض", "failed_preserved": "🛡 محفوظ للمراجعة",
                "cancelled": "🚫 ملغي",
            }
            lines.append("\n📜 <b>آخر مطالباتك:</b>")
            for cl in stats["claims"][:5]:
                state = status_map.get(cl["status"], cl["status"])
                lines.append(f"• <code>{self._esc(cl['claim_ref'])}</code> — {self._esc(str(cl['campaign_name'])[:70])} ({self._esc(state)})")
        markup.add(types.InlineKeyboardButton("🔄 تحديث", callback_data="cust_rewards"))
        markup.add(types.InlineKeyboardButton("🏠 القائمة الرئيسية", callback_data="cust_free_main"))
        text = "\n".join(lines)
        if call:
            self.safe_edit(call, text, reply_markup=markup)
        else:
            self.bot.send_message(chat_id, text, reply_markup=markup, disable_web_page_preview=True)

    # ------------------------------------------------------------------
    # Checkout Referral Discount Integration
    # ------------------------------------------------------------------
    def offer_referral_discount_or_proceed(
        self,
        user_id: int,
        state: Dict[str, Any],
        chat_id: int,
        message_id: Optional[int] = None,
    ) -> None:
        has_coupon = bool(state.get("coupon_code"))
        available = self.referrals.get_available_discounts_for_order(
            user_id,
            state.get("product_key", ""),
            state.get("package_id") or state.get("package_key", ""),
            has_coupon=has_coupon,
        )
        if not available or float(state.get("total_amount", 0)) <= 0:
            self.proceed_to_wallet_fn(user_id, state, chat_id, message_id)
            return

        state["step"] = "awaiting_referral_discount"
        self.save_user_state(user_id, state)

        subtotal = float(state.get("total_amount", 0))
        markup = types.InlineKeyboardMarkup(row_width=1)
        for disc in available[:5]:
            amt = self.referrals.calculate_discount_amount(disc, subtotal)
            markup.add(
                types.InlineKeyboardButton(
                    f"🎁 تطبيق خصم {disc['campaign_name']} (-{amt}ج)",
                    callback_data=f"ext_ref_disc_{state['request_id']}_{disc['id']}",
                )
            )
        markup.add(
            types.InlineKeyboardButton("⏩ متابعة بدون خصم الإحالة", callback_data=f"ext_ref_skip_{state['request_id']}")
        )
        text = (
            "🎁 <b>لديك مكافأة خصم من نظام الإحالات متاحة لهذا المنتج!</b>\n\n"
            f"💵 المجموع الحالي: <b>{self.format_currency(subtotal)}</b>\n"
            "اختر المكافأة لتطبيقها على هذا الطلب أو تابع:"
        )
        if message_id:
            try:
                self.bot.edit_message_text(text, chat_id=chat_id, message_id=message_id, reply_markup=markup)
                return
            except Exception:
                pass
        self.bot.send_message(chat_id, text, reply_markup=markup)

    # ------------------------------------------------------------------
    # Customer Self-Service API Menu ("🔑 إدارة API")
    # ------------------------------------------------------------------
    def show_customer_api_menu(self, chat_id: int, user_id: int, call: Any = None) -> None:
        controls = self.exported_api.get_api_controls()
        client = self.exported_api.get_client_by_telegram_user(user_id)
        status_note = ""
        if not controls["self_service_api_enabled"] and not client:
            status_note = "\n⚠️ <i>التسجيل الذاتي معطل مؤقتاً من الإدارة.</i>\n"

        if client:
            st_map = {"approved": "🟢 معتمد", "pending": "⏳ بانتظار الموافقة", "suspended": "⛔ موقوف"}
            st_txt = st_map.get(client.get("approval_status", "approved"), client.get("approval_status"))
            key_state = "🟢 نشط" if (client["enabled"] and not client.get("revoked_at")) else "🔴 ملغي/معطل"
            info_block = (
                f"🆔 <b>حساب API:</b> <code>#{client['id']}</code> | {st_txt}\n"
                f"🔑 <b>حالة المفتاح:</b> {key_state} (<code>{self._esc(client['key_prefix'])}...</code>)\n"
                f"💰 <b>رصيد API:</b> <b>{client['balance']} {self._esc(client['currency'])}</b>\n"
                f"🚦 <b>الحد اليومي:</b> {client.get('daily_order_limit') or 'غير مقيد'} | "
                f"<b>الخصم الخاص:</b> {client.get('discount_percent') or 0}%\n"
            )
        else:
            info_block = (
                "لم تقم بإنشاء مفتاح API بعد.\n"
                "اضغط <b>🆕 إنشاء مفتاح API</b> للبدء والربط مع موقعك أو بوتك أو تطبيقك.\n"
            )

        text = (
            "🔑 <b>إدارة API | بوابة المطورين والعملاء</b>\n"
            "━━━━━━━━━━━━━━━━━━━\n"
            f"{info_block}{status_note}"
            "━━━━━━━━━━━━━━━━━━━\n"
            "اختر من الخيارات التالية:"
        )
        markup = types.InlineKeyboardMarkup(row_width=2)
        if not client:
            markup.add(types.InlineKeyboardButton("🆕 إنشاء مفتاح API", callback_data="cust_api_create"))
        else:
            if client.get("approval_status") == "approved":
                markup.add(
                    types.InlineKeyboardButton("🔄 تغيير مفتاح API", callback_data="cust_api_rotate"),
                    types.InlineKeyboardButton("🚫 إلغاء مفتاح API", callback_data="cust_api_revoke"),
                )
            elif not client.get("enabled") and client.get("approval_status") == "approved":
                markup.add(types.InlineKeyboardButton("🆕 إنشاء مفتاح API", callback_data="cust_api_create"))
        markup.add(
            types.InlineKeyboardButton("📦 المنتجات المتاحة للربط", callback_data="cust_api_products"),
            types.InlineKeyboardButton("💰 رصيد حسابي", callback_data="cust_api_balance"),
        )
        markup.add(
            types.InlineKeyboardButton("💳 شحن الرصيد", callback_data="cust_api_topup"),
            types.InlineKeyboardButton("📜 طلبات API", callback_data="cust_api_orders"),
        )
        markup.add(
            types.InlineKeyboardButton("🧾 سجل المعاملات", callback_data="cust_api_txs"),
            types.InlineKeyboardButton("📖 شرح طريقة الربط", callback_data="cust_api_docs"),
        )
        markup.add(types.InlineKeyboardButton("🔄 تحديث", callback_data="cust_api_menu"))
        if call:
            self.safe_edit(call, text, reply_markup=markup)
        else:
            self.bot.send_message(chat_id, text, reply_markup=markup)

    # ------------------------------------------------------------------
    # Admin Hub & Sub-Panels
    # ------------------------------------------------------------------
    def show_admin_api_hub(self, call: Any = None, chat_id: Optional[int] = None) -> None:
        warn = ""
        if not is_encryption_key_configured():
            warn = (
                "\n🔒 <b>تنبيه أمني:</b> متغير <code>GOPRO_ENCRYPTION_KEY</code> غير مضبوط أو ضعيف.\n"
                "تم تعطيل الميزات المعتمدة على الأسرار المشفرة (ربط الموردين بأسرار وتوقيع Webhooks) بأمان "
                "حتى ضبطه في بيئة الاستضافة، بينما يعمل باقي البوت والمبيعات بشكل طبيعي.\n"
            )
        text = (
            "🔌 <b>إدارة الموردين والـ API | المركز الموحد</b>\n"
            "━━━━━━━━━━━━━━━━━━━\n"
            "تحكم كامل في المحفظة المركزية، الموردين الخارجيين، ربط المنتجات الفردية، API العملاء، ومراقبة الطلبات."
            f"{warn}"
        )
        markup = types.InlineKeyboardMarkup(row_width=2)
        markup.add(
            inline_button("🏦 المحفظة المركزية للموردين", "success", callback_data="ext_adm_cw_menu"),
            types.InlineKeyboardButton("⚙️ إعدادات API العملاء", callback_data="ext_adm_api_ctrl"),
        )
        markup.add(
            types.InlineKeyboardButton("🏢 إدارة الموردين", callback_data="ext_adm_suppliers_0"),
            types.InlineKeyboardButton("🔗 ربط المنتجات بالموردين", callback_data="ext_adm_mappings_0"),
        )
        markup.add(
            types.InlineKeyboardButton("💳 أرصدة الموردين", callback_data="ext_adm_sup_balances"),
            types.InlineKeyboardButton("🔑 API العملاء والتجار", callback_data="ext_adm_clients_0"),
        )
        markup.add(
            types.InlineKeyboardButton("📦 طلبات الـ API", callback_data="ext_adm_orders_all_0"),
            types.InlineKeyboardButton("📜 سجلات العمليات", callback_data="ext_adm_audit_0"),
        )
        markup.add(
            types.InlineKeyboardButton("📈 إحصائيات البوت", callback_data="ext_adm_analytics"),
            inline_button("🎁 إدارة الإحالات والمكافآت", "success", callback_data="ext_adm_referrals"),
        )
        markup.add(types.InlineKeyboardButton("إدارة رسائل البوت", callback_data="ext_msg_menu"))
        markup.add(types.InlineKeyboardButton("🔙 رجوع للوحة الإدارة", callback_data="adm_back_to_main"))
        if call:
            self.safe_edit(call, text, reply_markup=markup)
        elif chat_id:
            self.bot.send_message(chat_id, text, reply_markup=markup)

    def show_central_wallet_menu(self, call: Any) -> None:
        w = self.central_wallet.get_wallet()
        profits = self.central_wallet.get_profit_summary()
        today_spend = self.central_wallet.get_today_spend()
        auto_lbl = "🟢 مفعل" if w["auto_funding_enabled"] else "🔴 معطل (افتراضي)"
        text = (
            "🏦 <b>المحفظة المركزية للموردين | Central Supplier Wallet</b>\n"
            "━━━━━━━━━━━━━━━━━━━\n"
            f"📒 <b>الرصيد المحاسبي الداخلي:</b> <b>{w['accounting_balance']:.2f} {self._esc(w['currency'])}</b>\n"
            f"💵 <b>الأموال الفعلية المتاحة للدفع:</b> <b>{w['actual_available_funds']:.2f} {self._esc(w['currency'])}</b>\n"
            f"🤖 <b>التمويل التلقائي العام:</b> {auto_lbl}\n"
            f"📉 <b>إنفاق اليوم / الحد اليومي:</b> {today_spend:.2f} / {w['daily_spend_limit'] or 'غير مقيد'}\n"
            f"🔝 <b>أقصى شحن تلقائي:</b> {w['max_auto_topup_amount'] or 'غير مقيد'} | <b>أقل هامش ربح:</b> {w['min_profit_margin']}\n"
            "━━━━━━━━━━━━━━━━━━━\n"
            f"📊 <b>الأرباح ({profits['completed_count']} طلب مكتمل):</b>\n"
            f"• المبيعات: {profits['total_selling']} | تكلفة الموردين: {profits['total_supplier_cost']}\n"
            f"• الرسوم: {profits['total_fees']} | <b>صافي الربح: {profits['total_net_profit']} {self._esc(w['currency'])}</b>"
        )
        markup = types.InlineKeyboardMarkup(row_width=2)
        markup.add(
            types.InlineKeyboardButton("💰 تعديل الرصيد (محاسبي/فعلي)", callback_data="ext_adm_cw_adj"),
            types.InlineKeyboardButton("⚙️ ضبط الحدود والربح", callback_data="ext_adm_cw_limits"),
        )
        markup.add(
            types.InlineKeyboardButton("🤖 تبديل التمويل التلقائي", callback_data="ext_adm_cw_tog_auto"),
            types.InlineKeyboardButton("🏢 سياسات تمويل الموردين", callback_data="ext_adm_cw_sups"),
        )
        markup.add(
            types.InlineKeyboardButton("🧾 سجل المعاملات", callback_data="ext_adm_cw_txs_0"),
            types.InlineKeyboardButton("💳 أرصدة الموردين", callback_data="ext_adm_sup_balances"),
        )
        markup.add(types.InlineKeyboardButton("🔙 رجوع لمركز الـ API", callback_data="ext_adm_api_hub"))
        self.safe_edit(call, text, reply_markup=markup)

    def show_central_wallet_suppliers(self, call: Any) -> None:
        suppliers = self.fulfillment.list_suppliers(mask_secrets=True)
        lines = ["🏢 <b>سياسات تمويل الموردين</b>", "━━━━━━━━━━━━━━━━━━━"]
        markup = types.InlineKeyboardMarkup(row_width=1)
        if not suppliers:
            lines.append("لا يوجد موردون مضافون حالياً.")
        for s in suppliers:
            mode_ar = FUNDING_MODE_LABELS.get(s.get("funding_mode", "prepaid_balance"), s.get("funding_mode", ""))
            auto_ok = "🟢 مسموح" if s.get("auto_funding_allowed") else "🔴 معطل"
            lines.append(
                f"• <b>#{s['id']} {self._esc(s['name'])}</b>: {mode_ar} | التلقائي: {auto_ok} "
                f"| حد يومي: {s.get('daily_spend_limit', 0)} | أقصى شحن: {s.get('max_auto_topup', 0)}"
            )
            markup.add(
                types.InlineKeyboardButton(
                    f"⚙️ ضبط تمويل: {s['name']}",
                    callback_data=f"ext_adm_cw_sup_{s['id']}",
                )
            )
        markup.add(types.InlineKeyboardButton("🔙 رجوع للمحفظة المركزية", callback_data="ext_adm_cw_menu"))
        self.safe_edit(call, "\n".join(lines), reply_markup=markup)

    def show_admin_api_controls(self, call: Any) -> None:
        ctrl = self.exported_api.get_api_controls()
        pending_cli = self.exported_api.list_pending_clients()
        pending_topups = self.exported_api.list_pending_topups()
        self_lbl = "🟢 مفعل" if ctrl["self_service_api_enabled"] else "🔴 معطل"
        mode_lbl = "⚡ تلقائية (Auto)" if ctrl["self_service_api_approval_mode"] == "auto" else "🛡 يدوية (Manual)"
        text = (
            "⚙️ <b>إعدادات وضوابط API العملاء والتجار</b>\n"
            "━━━━━━━━━━━━━━━━━━━\n"
            f"🔓 <b>التسجيل الذاتي للعملاء:</b> {self_lbl}\n"
            f"📝 <b>سياسة الموافقة على التسجيل:</b> {mode_lbl}\n"
            f"⏳ <b>طلبات تفعيل API معلقة:</b> <b>{len(pending_cli)}</b>\n"
            f"💳 <b>طلبات شحن رصيد API معلقة:</b> <b>{len(pending_topups)}</b>\n"
        )
        markup = types.InlineKeyboardMarkup(row_width=1)
        markup.add(
            types.InlineKeyboardButton("🔄 تفعيل/إيقاف التسجيل الذاتي", callback_data="ext_adm_ctrl_tog_self"),
            types.InlineKeyboardButton("🔀 تبديل الموافقة (تلقائية / يدوية)", callback_data="ext_adm_ctrl_tog_mode"),
            types.InlineKeyboardButton(f"⏳ مراجعة طلبات التفعيل ({len(pending_cli)})", callback_data="ext_adm_ctrl_pend_cli"),
            types.InlineKeyboardButton(f"💳 مراجعة طلبات الشحن ({len(pending_topups)})", callback_data="ext_adm_ctrl_pend_top"),
            types.InlineKeyboardButton("🔙 رجوع لمركز الـ API", callback_data="ext_adm_api_hub"),
        )
        self.safe_edit(call, text, reply_markup=markup)

    def show_suppliers_list(self, call: Any, page: int = 0) -> None:
        suppliers = self.fulfillment.list_suppliers(mask_secrets=True)
        per_page = 6
        slice_items = suppliers[page * per_page : (page + 1) * per_page]

        lines = ["🏢 <b>إدارة الموردين الخارجيين (Import API)</b>", "━━━━━━━━━━━━━━━━━━━"]
        if not suppliers:
            lines.append("لا يوجد موردون مضافون حالياً.")
        markup = types.InlineKeyboardMarkup(row_width=1)
        for s in slice_items:
            ico = "🟢" if s["enabled"] else "🔴"
            markup.add(
                types.InlineKeyboardButton(
                    f"{ico} #{s['id']} {s['name']} [{s['status']}]",
                    callback_data=f"ext_adm_sup_view_{s['id']}",
                )
            )
        nav = []
        if page > 0:
            nav.append(types.InlineKeyboardButton("⬅️ السابق", callback_data=f"ext_adm_suppliers_{page - 1}"))
        if (page + 1) * per_page < len(suppliers):
            nav.append(types.InlineKeyboardButton("➡️ التالي", callback_data=f"ext_adm_suppliers_{page + 1}"))
        if nav:
            markup.row(*nav)
        markup.add(
            types.InlineKeyboardButton("➕ إضافة مورد جديد", callback_data="ext_adm_sup_add"),
            types.InlineKeyboardButton("🔙 رجوع لمركز الـ API", callback_data="ext_adm_api_hub"),
        )
        self.safe_edit(call, "\n".join(lines), reply_markup=markup)

    def show_supplier_detail(self, call: Any, supplier_id: int) -> None:
        s = self.fulfillment.get_supplier(supplier_id, mask_secrets=True)
        if not s:
            self.bot.answer_callback_query(call.id, "المورد غير موجود.", show_alert=True)
            return
        caps = json.loads(s.get("capabilities_json") or "{}")
        cap_str = ", ".join(k for k, v in caps.items() if v) or "لم يُختبر بعد"
        text = (
            f"🏢 <b>تفاصيل المورد #{s['id']}: {self._esc(s['name'])}</b>\n"
            "━━━━━━━━━━━━━━━━━━━\n"
            f"🔌 <b>الحالة:</b> {'🟢 مفعل' if s['enabled'] else '🔴 معطل'} | الاتصال: <b>{self._esc(s['status'])}</b>\n"
            f"🌐 <b>الرابط:</b> <code>{self._esc(s['base_url'])}</code>\n"
            f"🔐 <b>المصادقة:</b> {self._esc(s['auth_type'])} | المفتاح: <code>{self._esc(s.get('masked_secret', ''))}</code>\n"
            f"💳 <b>نموذج الدفع:</b> {self._esc(s['payment_model'])} ({self._esc(s['currency'])})\n"
            f"⚙️ <b>القدرات:</b> {self._esc(cap_str)}\n"
            f"⏱ <b>المهلة/المحاولات:</b> {s['timeout_seconds']}ث / {s['max_retries']}\n"
            + (f"⚠️ <b>آخر خطأ:</b> <code>{self._esc(s['last_error'])}</code>\n" if s.get("last_error") else "")
        )
        markup = types.InlineKeyboardMarkup(row_width=2)
        toggle_lbl = "🔴 تعطيل المورد" if s["enabled"] else "🟢 تفعيل المورد"
        markup.add(
            types.InlineKeyboardButton("🧪 اختبار الاتصال", callback_data=f"ext_adm_sup_test_{supplier_id}"),
            types.InlineKeyboardButton(toggle_lbl, callback_data=f"ext_adm_sup_tog_{supplier_id}"),
        )
        markup.add(
            types.InlineKeyboardButton("🔍 تصفح منتجات المورد", callback_data=f"ext_adm_sup_prods_{supplier_id}"),
            types.InlineKeyboardButton("✏️ تعديل الإعدادات", callback_data=f"ext_adm_sup_edit_{supplier_id}"),
        )
        markup.add(
            types.InlineKeyboardButton("📦 سجل طلبات المورد", callback_data=f"ext_adm_sup_hist_{supplier_id}"),
            types.InlineKeyboardButton("⚠️ سجل أخطاء المورد", callback_data=f"ext_adm_sup_errs_{supplier_id}"),
        )
        markup.add(
            types.InlineKeyboardButton("🗑 حذف المورد بأمان", callback_data=f"ext_adm_sup_del_conf_{supplier_id}"),
            types.InlineKeyboardButton("🔙 رجوع", callback_data="ext_adm_suppliers_0"),
        )
        self.safe_edit(call, text, reply_markup=markup)

    def show_mappings_list(self, call: Any, page: int = 0) -> None:
        mappings = self.fulfillment.list_mappings()
        per_page = 6
        items = mappings[page * per_page : (page + 1) * per_page]
        lines = [
            "🔗 <b>ربط المنتجات الفردية بالموردين</b>",
            "━━━━━━━━━━━━━━━━━━━",
            "<i>يتم ربط منتج/باقة محددة فقط دون استيراد كتالوج المورد بالكامل.</i>",
        ]
        if not mappings:
            lines.append("\nلا توجد روابط منتجات حالياً.")
        markup = types.InlineKeyboardMarkup(row_width=1)
        for m in items:
            ico = "🟢" if (m["enabled"] and m["supplier_enabled"]) else "🔴"
            markup.add(
                types.InlineKeyboardButton(
                    f"{ico} {m['local_product_key']}/{m['local_package_id']} ⬅️ {m['supplier_name']} (أولوية {m['priority']})",
                    callback_data=f"ext_adm_map_view_{m['id']}",
                )
            )
        nav = []
        if page > 0:
            nav.append(types.InlineKeyboardButton("⬅️ السابق", callback_data=f"ext_adm_mappings_{page - 1}"))
        if (page + 1) * per_page < len(mappings):
            nav.append(types.InlineKeyboardButton("➡️ التالي", callback_data=f"ext_adm_mappings_{page + 1}"))
        if nav:
            markup.row(*nav)
        markup.add(
            types.InlineKeyboardButton("➕ ربط منتج فردي جديد", callback_data="ext_adm_map_add"),
            types.InlineKeyboardButton("🔙 رجوع لمركز الـ API", callback_data="ext_adm_api_hub"),
        )
        self.safe_edit(call, "\n".join(lines), reply_markup=markup)

    def show_mapping_detail(self, call: Any, mapping_id: int) -> None:
        m = self.fulfillment.get_mapping(mapping_id)
        if not m:
            self.bot.answer_callback_query(call.id, "الربط غير موجود.", show_alert=True)
            return
        local_price = self.fulfillment._get_local_retail_price(m["local_product_key"], m["local_package_id"])
        margin = (local_price - float(m["supplier_cost"] or 0.0)) if local_price is not None else None
        text = (
            f"🔗 <b>تفاصيل ربط المنتج #{m['id']}</b>\n"
            "━━━━━━━━━━━━━━━━━━━\n"
            f"🛍 <b>المنتج المحلي:</b> <code>{self._esc(m['local_product_key'])}</code> / <code>{self._esc(m['local_package_id'])}</code>\n"
            f"🏢 <b>المورد:</b> {self._esc(m['supplier_name'])}\n"
            f"🎯 <b>المعرف الخارجي:</b> {self._esc(m['selector_type'])} = <code>{self._esc(m['external_selector_value'])}</code>\n"
            f"💵 <b>سعر البيع المحلي:</b> {local_price if local_price is not None else 'غير محدد'}ج\n"
            f"💸 <b>تكلفة المورد:</b> {m['supplier_cost']} {self._esc(m['supplier_currency'])}\n"
            f"📊 <b>هامش الربح المتوقع:</b> {f'{margin:.2f}ج' if margin is not None else 'غير محدد'}\n"
            f"🛡 <b>الحدود:</b> أقصى تكلفة={m['max_acceptable_cost']} | أقل ربح={m['min_profit']}\n"
            f"⚡ <b>الاستراتيجية:</b> {self._esc(m['selection_strategy'])} | الأولوية: {m['priority']}\n"
            f"🔌 <b>الحالة:</b> {'🟢 مفعل' if m['enabled'] else '🔴 معطل'} | التوفر: {self._esc(m['availability_status'])}"
        )
        markup = types.InlineKeyboardMarkup(row_width=2)
        markup.add(
            types.InlineKeyboardButton("🧪 معاينة واختبار بدون شراء", callback_data=f"ext_adm_map_prev_{mapping_id}"),
            types.InlineKeyboardButton("🔴 تعطيل" if m["enabled"] else "🟢 تفعيل", callback_data=f"ext_adm_map_tog_{mapping_id}"),
        )
        markup.add(
            types.InlineKeyboardButton("✏️ تعديل التكلفة والحدود", callback_data=f"ext_adm_map_cost_{mapping_id}"),
            types.InlineKeyboardButton("⚡ تغيير الاستراتيجية", callback_data=f"ext_adm_map_strat_{mapping_id}"),
        )
        markup.add(types.InlineKeyboardButton(f"🔢 تعديل الأولوية ({m['priority']})", callback_data=f"ext_adm_map_rank_{mapping_id}"))
        markup.add(
            types.InlineKeyboardButton("🔌 فصل المورد بأمان", callback_data=f"ext_adm_map_del_{mapping_id}"),
            types.InlineKeyboardButton("🔙 رجوع", callback_data="ext_adm_mappings_0"),
        )
        self.safe_edit(call, text, reply_markup=markup)

    def show_supplier_balances(self, call: Any) -> None:
        suppliers = self.fulfillment.list_suppliers(mask_secrets=True)
        lines = ["💳 <b>أرصدة الموردين (Supplier Balances)</b>", "━━━━━━━━━━━━━━━━━━━"]
        markup = types.InlineKeyboardMarkup(row_width=1)
        if not suppliers:
            lines.append("لا يوجد موردون مضافون حالياً.")
        for s in suppliers:
            summary = self.fulfillment.get_supplier_balance_summary(s["id"])
            snap = summary.get("latest_snapshot")
            if snap and snap.get("supported") and snap.get("balance") is not None:
                bal_txt = f"<b>{snap['balance']} {self._esc(snap['currency'])}</b> (تحديث: {snap['fetched_at'][:16].replace('T', ' ')})"
            elif snap and snap.get("status") == "unsupported":
                bal_txt = "<i>غير مدعوم من المورد (غير معروف)</i>"
            else:
                bal_txt = "<i>غير متاح / لم يتم التحديث</i>"
            lines.append(
                f"🏢 <b>{self._esc(s['name'])}</b> ({self._esc(s['payment_model'])})\n"
                f"   💰 الرصيد: {bal_txt}\n"
                f"   📊 المشتريات: {summary['total_purchases']:.2f} | ✅ {summary['completed_orders']} | ⏳ {summary['pending_orders']} | ❌ {summary['failed_orders']}\n"
                f"   🔔 حد التنبيه: {s['low_balance_threshold']} {self._esc(s['currency'])}"
            )
            markup.add(
                types.InlineKeyboardButton(
                    f"🔄 تحديث / إدارة رصيد: {s['name']}",
                    callback_data=f"ext_adm_sup_bal_{s['id']}",
                )
            )
        markup.add(types.InlineKeyboardButton("🔙 رجوع لمركز الـ API", callback_data="ext_adm_api_hub"))
        self.safe_edit(call, "\n".join(lines), reply_markup=markup)

    def show_clients_list(self, call: Any, page: int = 0) -> None:
        clients = self.exported_api.list_clients()
        per_page = 6
        items = clients[page * per_page : (page + 1) * per_page]
        lines = ["🔑 <b>إدارة API العملاء والتجار (Export API)</b>", "━━━━━━━━━━━━━━━━━━━"]
        if not clients:
            lines.append("لا يوجد عملاء API حالياً.")
        markup = types.InlineKeyboardMarkup(row_width=1)
        for c in items:
            ico = "🟢" if (c["enabled"] and not c.get("revoked_at")) else "🔴"
            markup.add(
                types.InlineKeyboardButton(
                    f"{ico} #{c['id']} {c['client_name']} ({c['key_prefix']}...) | رصيد: {c['balance']}",
                    callback_data=f"ext_adm_cli_view_{c['id']}",
                )
            )
        nav = []
        if page > 0:
            nav.append(types.InlineKeyboardButton("⬅️ السابق", callback_data=f"ext_adm_clients_{page - 1}"))
        if (page + 1) * per_page < len(clients):
            nav.append(types.InlineKeyboardButton("➡️ التالي", callback_data=f"ext_adm_clients_{page + 1}"))
        if nav:
            markup.row(*nav)
        markup.add(
            types.InlineKeyboardButton("➕ إنشاء مفتاح API جديد", callback_data="ext_adm_cli_add"),
            types.InlineKeyboardButton("⚠️ محاولات الدخول الفاشلة", callback_data="ext_adm_cli_authfail"),
            types.InlineKeyboardButton("🔙 رجوع لمركز الـ API", callback_data="ext_adm_api_hub"),
        )
        self.safe_edit(call, "\n".join(lines), reply_markup=markup)

    def show_client_detail(self, call: Any, client_id: int) -> None:
        c = self.exported_api.get_client(client_id)
        if not c:
            self.bot.answer_callback_query(call.id, "العميل غير موجود.", show_alert=True)
            return
        perms = self.exported_api.list_client_permissions(client_id)
        text = (
            f"🔑 <b>عميل API #{c['id']}: {self._esc(c['client_name'])}</b>\n"
            "━━━━━━━━━━━━━━━━━━━\n"
            f"🆔 <b>بادئة المفتاح:</b> <code>{self._esc(c['key_prefix'])}...</code>\n"
            f"🔌 <b>الحالة:</b> {'🟢 مفعل' if (c['enabled'] and not c.get('revoked_at')) else '🔴 معطل/ملغي'} "
            f"({self._esc(c.get('approval_status', 'approved'))})\n"
            f"💳 <b>سياسة الدفع:</b> {self._esc(c['payment_policy'])}\n"
            f"💰 <b>الرصيد:</b> <b>{c['balance']} {self._esc(c['currency'])}</b> (أدنى رصيد: {c.get('min_balance_required', 0)})\n"
            f"🚦 <b>الحدود:</b> {c['rate_limit_per_min']}/دقيقة | حد يومي: {c.get('daily_order_limit', 0) or 'غير مقيد'} | خصم: {c.get('discount_percent', 0)}%\n"
            f"📦 <b>المنتجات المصرح بها:</b> {'الكل' if c['allow_all_products'] else f'{len(perms)} صلاحية مخصصة'}\n"
            + (f"🔔 <b>Webhook:</b> <code>{self._esc(c['webhook_url'])}</code>\n" if c.get("webhook_url") else "")
        )
        markup = types.InlineKeyboardMarkup(row_width=2)
        markup.add(
            types.InlineKeyboardButton("💰 شحن/تعديل رصيد", callback_data=f"ext_adm_cli_bal_{client_id}"),
            types.InlineKeyboardButton("📦 صلاحيات المنتجات والأسعار", callback_data=f"ext_adm_cli_perms_{client_id}"),
        )
        markup.add(
            types.InlineKeyboardButton("⚙️ ضبط الحدود والخصم", callback_data=f"ext_adm_cli_lim_{client_id}"),
            types.InlineKeyboardButton("⏸ تعليق/إلغاء تعليق", callback_data=f"ext_adm_cli_susp_{client_id}"),
        )
        markup.add(
            types.InlineKeyboardButton("🔄 تدوير المفتاح (Rotate)", callback_data=f"ext_adm_cli_rot_{client_id}"),
            types.InlineKeyboardButton("🔴 تعطيل/إلغاء" if c["enabled"] else "🟢 تفعيل", callback_data=f"ext_adm_cli_tog_{client_id}"),
        )
        markup.add(
            types.InlineKeyboardButton("📜 طلبات العميل", callback_data=f"ext_adm_cli_ords_{client_id}"),
            types.InlineKeyboardButton("🔙 رجوع", callback_data="ext_adm_clients_0"),
        )
        self.safe_edit(call, text, reply_markup=markup)

    def show_orders_list(self, call: Any, status_filter: str = "all", page: int = 0) -> None:
        sf = None if status_filter == "all" else status_filter
        orders = self.fulfillment.list_orders(status_filter=sf, limit=6, offset=page * 6)
        lines = [f"📦 <b>طلبات الـ API والتنفيذ الآلي ({status_filter})</b>", "━━━━━━━━━━━━━━━━━━━"]
        if not orders:
            lines.append("لا توجد طلبات مطابقة حالياً.")
        markup = types.InlineKeyboardMarkup(row_width=1)
        for o in orders:
            st = ORDER_STATUS_AR.get(o["order_status"], o["order_status"])
            markup.add(
                types.InlineKeyboardButton(
                    f"#{o['order_ref']} | {o['local_product_key']} | {st}",
                    callback_data=f"ext_adm_ord_view_{o['id']}",
                )
            )
        markup.row(
            types.InlineKeyboardButton("الكل", callback_data="ext_adm_orders_all_0"),
            types.InlineKeyboardButton("❓ غير مؤكدة", callback_data="ext_adm_orders_supplier_outcome_unknown_0"),
            types.InlineKeyboardButton("🚨 تحتاج تدخل", callback_data="ext_adm_orders_requires_admin_attention_0"),
        )
        nav = []
        if page > 0:
            nav.append(types.InlineKeyboardButton("⬅️ السابق", callback_data=f"ext_adm_orders_{status_filter}_{page - 1}"))
        if len(orders) == 6:
            nav.append(types.InlineKeyboardButton("➡️ التالي", callback_data=f"ext_adm_orders_{status_filter}_{page + 1}"))
        if nav:
            markup.row(*nav)
        markup.add(types.InlineKeyboardButton("🔙 رجوع لمركز الـ API", callback_data="ext_adm_api_hub"))
        self.safe_edit(call, "\n".join(lines), reply_markup=markup)

    def show_order_detail(self, call: Any, order_id: int) -> None:
        o = self.fulfillment.get_order(order_id)
        if not o:
            self.bot.answer_callback_query(call.id, "الطلب غير موجود.", show_alert=True)
            return
        st = ORDER_STATUS_AR.get(o["order_status"], o["order_status"])
        text = (
            f"📦 <b>تفاصيل طلب #{o['order_ref']}</b>\n"
            "━━━━━━━━━━━━━━━━━━━\n"
            f"🧭 <b>المصدر:</b> {self._esc(o['source'])}\n"
            f"🛍 <b>المنتج:</b> <code>{self._esc(o['local_product_key'])}</code> / <code>{self._esc(o['local_package_id'])}</code> (×{o['quantity']})\n"
            f"💰 <b>سعر البيع:</b> {o['selling_price']} {self._esc(o['currency'])}\n"
            f"💸 <b>تكلفة المورد:</b> {o['supplier_cost']} {self._esc(o['currency'])} | <b>الربح:</b> {o['gross_margin']:.2f}\n"
            f"💳 <b>حالة الدفع:</b> {self._esc(o['payment_status'])}\n"
            f"⚙️ <b>حالة الطلب:</b> <b>{st}</b>\n"
            + (f"🆔 <b>مرجع المورد الخارجي:</b> <code>{self._esc(o['external_order_id'])}</code>\n" if o.get("external_order_id") else "")
            + (f"⚠️ <b>ملاحظة/خطأ:</b> <code>{self._esc(o['sanitized_error'])}</code>\n" if o.get("sanitized_error") else "")
        )
        markup = types.InlineKeyboardMarkup(row_width=2)
        if o["order_status"] in ("processing", "supplier_outcome_unknown", "awaiting_delivery"):
            markup.add(types.InlineKeyboardButton("🔄 تسوية وفحص مع المورد", callback_data=f"ext_adm_ord_rec_{order_id}"))
        if (o["order_status"] in ("requires_admin_attention", "payment_confirmed", "failed")
                and o["fulfillment_status"] != "supplier_outcome_unknown"):
            markup.add(types.InlineKeyboardButton("🔁 إعادة محاولة التنفيذ", callback_data=f"ext_adm_ord_retry_{order_id}"))
        if o["order_status"] in ("delivery_ready", "delivery_failed"):
            markup.add(types.InlineKeyboardButton("📤 إرسال بيانات التسليم", callback_data=f"ext_adm_ord_send_{order_id}"))
        if o["order_status"] not in (
            "completed", "cancelled", "refunded", "delivery_sending", "delivery_uncertain",
            "supplier_dispatching", "processing", "supplier_outcome_unknown",
        ):
            markup.add(types.InlineKeyboardButton("✍️ تسليم يدوي للعميل", callback_data=f"ext_adm_ord_manual_{order_id}"))
        if o["order_status"] not in ("completed", "refunded"):
            markup.add(types.InlineKeyboardButton("↩️ تعليم كمسترد (Refund)", callback_data=f"ext_adm_ord_ref_{order_id}"))
        markup.add(types.InlineKeyboardButton("🔙 رجوع للطلبات", callback_data="ext_adm_orders_all_0"))
        self.safe_edit(call, text, reply_markup=markup)

    def show_analytics_dashboard(self, call: Any = None, chat_id: Optional[int] = None) -> None:
        m = self.analytics.get_metrics()
        hist_note = (
            "تتوفر سجلات تاريخية جزئية مدمجة بأمان (قراءة فقط)."
            if m["legacy_users_table_exists"]
            else "تم بدء تتبع النشاط التفصيلي من تاريخ الترقية بدون اختلاق أرقام سابقة."
        )
        text = (
            "📈 <b>إحصائيات البوت والنشاط الحقيقي</b>\n"
            "━━━━━━━━━━━━━━━━━━━\n"
            f"🕒 <b>المنطقة الزمنية:</b> <code>{self._esc(m['timezone'])}</code> ({m['date_local']})\n"
            f"📅 <b>تاريخ بدء التتبع:</b> <code>{self._esc(m['tracking_started_at'][:16].replace('T', ' '))}</code>\n"
            f"ℹ️ <i>{hist_note}</i>\n\n"
            f"👥 <b>إجمالي المستخدمين الفريدين المعروفين:</b> <b>{m['total_unique_users']}</b>\n"
            f"🆕 <b>مستخدمون جدد اليوم:</b> <b>{m['new_users_today']}</b>\n"
            f"🗓 <b>مستخدمون جدد هذا الشهر ({m['month_local']}):</b> <b>{m['new_users_this_month']}</b>\n"
            f"⚡ <b>النشطون اليوم (DAU):</b> <b>{m['daily_active_users']}</b>\n"
            f"📆 <b>النشطون خلال آخر 30 يوماً:</b> <b>{m['active_last_30_days']}</b>\n"
            f"📅 <b>النشطون خلال الشهر الحالي (MAU):</b> <b>{m['monthly_active_users']}</b>\n\n"
            f"🔗 <b>المكتسبون عبر الإحالات:</b> <b>{m['referral_acquired_users']}</b>\n"
            f"🛒 <b>المستخدمون الذين أتموا شراء:</b> <b>{m['purchasing_users']}</b>\n"
            f"📦 <b>إجمالي الطلبات:</b> {m['total_orders']} (مكتمل: {m['completed_orders']} | معلق: {m['pending_orders']})\n"
            f"🌐 <b>طلبات الـ Export API:</b> {m['api_orders']}\n"
            f"🎁 <b>مطالبات مكافآت الإحالة:</b> {m['referral_reward_claims']}"
        )
        markup = types.InlineKeyboardMarkup(row_width=2)
        markup.add(
            types.InlineKeyboardButton("🔄 تحديث الإحصائيات", callback_data="ext_adm_analytics"),
            types.InlineKeyboardButton("🔙 رجوع للوحة الإدارة", callback_data="adm_back_to_main"),
        )
        if call:
            self.safe_edit(call, text, reply_markup=markup)
        elif chat_id:
            self.bot.send_message(chat_id, text, reply_markup=markup)

    def show_referrals_admin_panel(self, call: Any = None, chat_id: Optional[int] = None) -> None:
        camps = self.referrals.list_campaigns()
        with self.storage.connection() as conn:
            pending_claims = conn.execute(
                """
                SELECT rc.*, c.name AS campaign_name
                FROM referral_claims rc
                JOIN referral_campaigns c ON c.id = rc.campaign_id
                WHERE rc.status IN ('pending_admin_approval', 'failed_preserved', 'approved', 'delivering', 'delivery_uncertain')
                ORDER BY rc.id DESC LIMIT 10
                """
            ).fetchall()

        lines = [
            "🎁 <b>إدارة الإحالات والمكافآت والحملات</b>",
            "━━━━━━━━━━━━━━━━━━━",
            f"📋 <b>الحملات المنشأة:</b> {len(camps)} | ⏳ <b>مطالبات تحتاج اعتماد/تسليم:</b> {len(pending_claims)}",
        ]
        markup = types.InlineKeyboardMarkup(row_width=1)
        for c in camps[:8]:
            ico = "🟢" if c["enabled"] else "🔴"
            markup.add(
                types.InlineKeyboardButton(
                    f"{ico} {c['name']} ({c['required_referrals']} إحالة — {REWARD_TYPE_LABELS.get(c['reward_type'], c['reward_type'])})",
                    callback_data=f"ext_adm_camp_view_{c['id']}",
                )
            )
        markup.add(
            types.InlineKeyboardButton("➕ إنشاء حملة إحالات جديدة", callback_data="ext_adm_camp_add"),
            types.InlineKeyboardButton(f"⏳ مراجعة المطالبات المعلقة ({len(pending_claims)})", callback_data="ext_adm_ref_claims"),
            types.InlineKeyboardButton("🕵️ مراجعة ومراقبة الإحالات", callback_data="ext_adm_ref_audit"),
            types.InlineKeyboardButton("🔙 رجوع للوحة الإدارة", callback_data="adm_back_to_main"),
        )
        text = "\n".join(lines)
        if call:
            self.safe_edit(call, text, reply_markup=markup)
        elif chat_id:
            self.bot.send_message(chat_id, text, reply_markup=markup)

    def _send_referral_error(self, chat_id: int) -> None:
        self.bot.send_message(
            chat_id, "⚠️ تعذّر عرض الإحالات أو إتمام الإجراء. حدّث مركز المكافآت للتحقق من حالة طلبك.",
        )

    def _report_referral_callback_errors(self, handler: Callable[..., Any]) -> Callable[..., Any]:
        @wraps(handler)
        def wrapped(call: Any) -> None:
            try:
                handler(call)
            except Exception:
                logging.getLogger(__name__).exception("Referral callback failed: %s", handler.__name__)
                self._send_referral_error(call.message.chat.id)

        return wrapped

    # ------------------------------------------------------------------
    # Register Callback & Text Handlers
    # ------------------------------------------------------------------
    def send_campaign_details(self, chat_id: int, item: Dict[str, Any], *, preview: bool = False) -> None:
        campaign = item["campaign"]
        copy = self.referrals.campaign_copy(campaign["id"])
        current, required = item["current_referrals"], item["required_referrals"]
        blocks = min(10, current * 10 // max(1, required))
        values = {"referral_count": current, "required_referrals": required,
                  "remaining_referrals": item["remaining_referrals"], "reward_name": campaign["name"]}
        lines = [
            f"<b>{self._esc(campaign['name'])}</b>",
            self._esc(campaign.get("description", "")),
            f"التقدم: <b>{current}/{required}</b> | المتبقي: {item['remaining_referrals']}",
            "█" * blocks + "░" * (10 - blocks),
            self._esc(ELIGIBILITY_MODE_LABELS.get(campaign["eligibility_mode"], "")),
        ]
        key = "completed_message" if item["eligible"] else "encouragement"
        for name in ("reward_description", "benefits", "terms", key):
            if copy.get(name):
                lines.append(render_plain(copy[name], REFERRAL_FIELDS, values, max_length=700))
        text = "\n".join(line for line in lines if line)
        markup = types.InlineKeyboardMarkup(row_width=2)
        if not preview:
            if item["eligible"]:
                markup.add(inline_button(
                    copy.get("claim_button") or "🎁 المطالبة بالمكافأة", "success", callback_data=f"cust_claim_{campaign['id']}",
                ))
            markup.add(inline_button("🎁 رجوع للتفعيل المجاني", "success", callback_data="cust_rewards"))
        banner = copy.get("banner_file_id")
        if banner:
            try:
                self.bot.send_photo(chat_id, banner)
            except Exception:
                if preview:
                    self.bot.send_message(chat_id, "⚠️ تعذّر عرض بانر الحملة. تحقق من معرّف الصورة.")
        self.bot.send_message(chat_id, text, reply_markup=markup if not preview else None)

    def show_bot_messages(self, call: Any) -> None:
        markup = types.InlineKeyboardMarkup(row_width=2)
        markup.add(*(types.InlineKeyboardButton(label, callback_data=f"ext_msg_view_{key}")
                     for key, (label, _, _) in self.editable_message_templates.items()))
        markup.add(types.InlineKeyboardButton("🔙 رجوع للوحة الإدارة", callback_data="adm_back_to_main"))
        self.safe_edit(call, "<b>إدارة رسائل البوت</b>", reply_markup=markup)

    def show_bot_message(self, call: Any, key: str) -> None:
        label, _, variables = TEMPLATES[key]
        current = self.messages.current(key)
        markup = types.InlineKeyboardMarkup(row_width=2).add(
            types.InlineKeyboardButton("✏️ تعديل", callback_data=f"ext_msg_edit_{key}"),
            types.InlineKeyboardButton("↩️ استعادة الافتراضي", callback_data=f"ext_msg_reset_{key}"),
            types.InlineKeyboardButton("🔙 رجوع", callback_data="ext_msg_menu"),
        )
        allowed = ", ".join("{" + name + "}" for name in sorted(variables))
        self.safe_edit(call, f"<b>{label}</b>\n\n{self._esc(current)}\n\nالمتغيرات: <code>{allowed or 'لا توجد'}</code>",
                       reply_markup=markup)

    def register_handlers(self) -> None:
        bot = self.bot

        @bot.callback_query_handler(func=lambda c: c.data == "ext_msg_menu")
        @self.safe_callback
        def _messages_menu(call):
            if not self._deny_non_admin(call):
                self.admin_states.pop(call.from_user.id, None)
                bot.answer_callback_query(call.id)
                self.show_bot_messages(call)

        @bot.callback_query_handler(func=lambda c: c.data.startswith("ext_msg_"))
        @self.safe_callback
        def _message_action(call):
            if self._deny_non_admin(call):
                return
            action, _, key = call.data.removeprefix("ext_msg_").partition("_")
            if key not in self.editable_message_templates:
                bot.answer_callback_query(call.id, "القالب غير متاح في الإصدار الحالي.", show_alert=True)
                return
            admin_id = call.from_user.id
            state = self.admin_states.get(admin_id, {})
            if action == "edit":
                self.admin_states[admin_id] = {"action": "ext_message_edit", "key": key}
                bot.answer_callback_query(call.id)
                bot.send_message(call.message.chat.id, "أرسل نص القالب الجديد، أو /cancel للإلغاء.")
                return
            if action == "save":
                if state.get("action") != "ext_message_preview" or state.get("key") != key:
                    bot.answer_callback_query(call.id, "انتهت المعاينة. افتح القالب مجدداً.", show_alert=True)
                    return
                self.messages.save(key, state["template"])
            elif action == "reset":
                self.messages.reset(key)
            self.admin_states.pop(admin_id, None)
            bot.answer_callback_query(call.id, "تم الحفظ." if action in ("save", "reset") else "")
            self.show_bot_message(call, key)

        # Customer buttons & callbacks
        @bot.message_handler(func=lambda m: m.text in ("🎁 الإحالات والدعوات", "الإحالات والدعوات", "/referrals"))
        def _cust_ref_msg(message):
            self.show_customer_referrals(message.chat.id, message.from_user.id)

        @bot.message_handler(func=lambda m: m.text in ("🏆 المكافآت والتفعيل بالدعوات", "المكافآت والتفعيل بالدعوات", "/rewards"))
        def _cust_rew_msg(message):
            self.show_customer_rewards(message.chat.id, message.from_user.id)

        @bot.callback_query_handler(func=lambda c: c.data == "cust_referrals")
        @self.safe_callback
        def _cust_ref_cb(call):
            bot.answer_callback_query(call.id)
            self.show_customer_referrals(call.message.chat.id, call.from_user.id, call=call)

        @bot.callback_query_handler(func=lambda c: c.data == "cust_rewards")
        @self.safe_callback
        def _cust_rew_cb(call):
            bot.answer_callback_query(call.id)
            self.show_customer_rewards(call.message.chat.id, call.from_user.id, call=call)

        @bot.callback_query_handler(func=lambda c: c.data.startswith("cust_campaign_"))
        @self.safe_callback
        @self._report_referral_callback_errors
        def _customer_campaign(call):
            cid = int(call.data.removeprefix("cust_campaign_"))
            item = next((x for x in self.referrals.get_customer_campaign_progress(call.from_user.id)
                         if x["campaign"]["id"] == cid), None)
            if item is None:
                bot.answer_callback_query(call.id, "الحملة غير متاحة.", show_alert=True)
                return
            bot.answer_callback_query(call.id)
            self.send_campaign_details(call.message.chat.id, item)

        @bot.callback_query_handler(func=lambda c: c.data.startswith("cust_claim_"))
        @self.safe_callback
        @self._report_referral_callback_errors
        def _cust_claim_cb(call):
            cid_str = call.data.replace("cust_claim_", "")
            if not cid_str.isdigit():
                bot.answer_callback_query(call.id, "معرف حملة غير صالح.", show_alert=True)
                return
            bot.answer_callback_query(call.id)
            _, msg_txt, _ = self.referrals.claim_reward(
                call.from_user.id, int(cid_str), manual_delivery=True,
            )
            bot.send_message(call.message.chat.id, msg_txt)
            self.show_customer_rewards(call.message.chat.id, call.from_user.id)

        # Checkout referral discount callbacks
        @bot.callback_query_handler(func=lambda c: c.data.startswith("ext_ref_disc_"))
        @self.safe_callback
        def _apply_ref_disc_cb(call):
            parts = call.data.replace("ext_ref_disc_", "").split("_")
            if len(parts) != 2 or not parts[0].isdigit() or not parts[1].isdigit():
                bot.answer_callback_query(call.id, "بيانات غير صالحة.", show_alert=True)
                return
            req_id, disc_id = int(parts[0]), int(parts[1])
            uid = call.from_user.id
            state = self.user_states.get(uid)
            if not state or state.get("request_id") != req_id:
                bot.answer_callback_query(call.id, "انتهت الجلسة.", show_alert=True)
                return
            subtotal = float(state.get("total_amount", 0))
            ok, disc_amt, msg_txt = self.referrals.reserve_discount_for_request(
                disc_id, uid, req_id, subtotal, has_coupon=bool(state.get("coupon_code"))
            )
            if not ok:
                bot.answer_callback_query(call.id, msg_txt, show_alert=True)
                return
            new_total = max(0.0, round(subtotal - disc_amt, 2))
            state["referral_discount_id"] = disc_id
            state["referral_discount_amount"] = disc_amt
            state["total_amount"] = new_total
            state["discount_amount"] = float(state.get("discount_amount", 0)) + disc_amt
            self.save_user_state(uid, state)
            bot.answer_callback_query(call.id, f"تم خصم {disc_amt}ج!")
            bot.send_message(
                call.message.chat.id,
                f"🎁 <b>تم تطبيق خصم مكافأة الإحالة بنجاح! (-{self.format_currency(disc_amt)})</b>\n"
                f"💵 الإجمالي بعد الخصم: <b>{self.format_currency(new_total)}</b>",
            )
            self.proceed_to_wallet_fn(uid, state, call.message.chat.id)

        @bot.callback_query_handler(func=lambda c: c.data.startswith("ext_ref_skip_"))
        @self.safe_callback
        def _skip_ref_disc_cb(call):
            req_id = int(call.data.replace("ext_ref_skip_", ""))
            uid = call.from_user.id
            state = self.user_states.get(uid)
            if not state or state.get("request_id") != req_id:
                bot.answer_callback_query(call.id, "انتهت الجلسة.", show_alert=True)
                return
            bot.answer_callback_query(call.id)
            self.proceed_to_wallet_fn(uid, state, call.message.chat.id, call.message.message_id)

        # Admin Hub & Analytics & Referrals
        @bot.callback_query_handler(func=lambda c: c.data == "ext_adm_api_hub")
        @self.safe_callback
        def _adm_hub(call):
            if self._deny_non_admin(call):
                return
            bot.answer_callback_query(call.id)
            self.show_admin_api_hub(call=call)

        @bot.callback_query_handler(func=lambda c: c.data == "ext_adm_analytics")
        @self.safe_callback
        def _adm_analytics(call):
            if self._deny_non_admin(call):
                return
            bot.answer_callback_query(call.id)
            self.show_analytics_dashboard(call=call)

        @bot.callback_query_handler(func=lambda c: c.data == "ext_adm_referrals")
        @self.safe_callback
        @self._report_referral_callback_errors
        def _adm_referrals(call):
            if self._deny_non_admin(call):
                return
            bot.answer_callback_query(call.id)
            self.show_referrals_admin_panel(call=call)

        # Suppliers callbacks
        @bot.callback_query_handler(func=lambda c: c.data.startswith("ext_adm_suppliers_"))
        @self.safe_callback
        def _adm_sup_list(call):
            if self._deny_non_admin(call):
                return
            page = int(call.data.replace("ext_adm_suppliers_", ""))
            bot.answer_callback_query(call.id)
            self.show_suppliers_list(call, page=page)

        @bot.callback_query_handler(func=lambda c: c.data == "ext_adm_sup_add")
        @self.safe_callback
        def _adm_sup_add(call):
            if self._deny_non_admin(call):
                return
            bot.answer_callback_query(call.id)
            self.admin_states[call.from_user.id] = {"action": "ext_sup_add_name"}
            bot.send_message(
                call.message.chat.id,
                "➕ <b>إضافة مورد خارجي جديد</b>\n\n"
                "أرسل <b>اسم المورد</b> (أو /cancel للإلغاء):",
            )

        @bot.callback_query_handler(func=lambda c: c.data.startswith("ext_adm_sup_view_"))
        @self.safe_callback
        def _adm_sup_view(call):
            if self._deny_non_admin(call):
                return
            sid = int(call.data.replace("ext_adm_sup_view_", ""))
            bot.answer_callback_query(call.id)
            self.show_supplier_detail(call, sid)

        @bot.callback_query_handler(func=lambda c: c.data.startswith("ext_adm_sup_test_"))
        @self.safe_callback
        def _adm_sup_test(call):
            if self._deny_non_admin(call):
                return
            sid = int(call.data.replace("ext_adm_sup_test_", ""))
            bot.answer_callback_query(call.id, "⏳ جارٍ التنفيذ، ستظهر النتيجة هنا.")
            res = self.fulfillment.test_supplier_connection(sid)
            # Connection result is reported in the message below.
            bot.send_message(call.message.chat.id, f"🧪 <b>نتيجة اختبار المورد #{sid}:</b>\n{self._esc(res.get('message', ''))}")
            self.show_supplier_detail(call, sid)

        @bot.callback_query_handler(func=lambda c: c.data.startswith("ext_adm_sup_tog_"))
        @self.safe_callback
        def _adm_sup_tog(call):
            if self._deny_non_admin(call):
                return
            sid = int(call.data.replace("ext_adm_sup_tog_", ""))
            s = self.fulfillment.get_supplier(sid)
            if s:
                self.fulfillment.toggle_supplier(sid, not bool(s["enabled"]), actor_id=call.from_user.id)
            bot.answer_callback_query(call.id, "تم تحديث حالة المورد.")
            self.show_supplier_detail(call, sid)

        @bot.callback_query_handler(func=lambda c: c.data.startswith("ext_adm_sup_prods_"))
        @self.safe_callback
        def _adm_sup_prods(call):
            if self._deny_non_admin(call):
                return
            sid = int(call.data.replace("ext_adm_sup_prods_", ""))
            bot.answer_callback_query(call.id)
            res = self.fulfillment.discover_supplier_products(sid)
            if not res.get("ok"):
                bot.send_message(call.message.chat.id, f"⚠️ {self._esc(res.get('message'))}")
                return
            items = res.get("items", [])[:20]
            lines = [f"🔍 <b>عينة منتجات المورد #{sid} ({len(res['items'])} متاح):</b>"]
            for it in items:
                lines.append(f"• <code>{self._esc(it['id'])}</code> | {self._esc(it['name'])} | {it.get('price')} {self._esc(it.get('currency', ''))}")
            lines.append("\n💡 لربط منتج واحد فقط اذهب لقسم <b>ربط المنتجات بالموردين</b>.")
            bot.send_message(call.message.chat.id, "\n".join(lines))

        @bot.callback_query_handler(func=lambda c: c.data.startswith("ext_adm_sup_edit_"))
        @self.safe_callback
        def _adm_sup_edit(call):
            if self._deny_non_admin(call):
                return
            sid = int(call.data.replace("ext_adm_sup_edit_", ""))
            bot.answer_callback_query(call.id)
            self.admin_states[call.from_user.id] = {"action": "ext_sup_edit_json", "supplier_id": sid}
            bot.send_message(
                call.message.chat.id,
                f"✏️ <b>تعديل إعدادات المورد #{sid}</b>\n"
                "أرسل كائن JSON بالحقول المراد تحديثها (مثل <code>base_url</code>, <code>auth_type</code>, <code>api_secret</code>, "
                "<code>endpoints</code>, <code>request_mapping</code>, <code>response_mapping</code>, <code>timeout_seconds</code>, <code>low_balance_threshold</code>):\n"
                "أو /cancel للإلغاء.",
            )

        @bot.callback_query_handler(func=lambda c: c.data.startswith("ext_adm_sup_hist_"))
        @self.safe_callback
        def _adm_sup_hist(call):
            if self._deny_non_admin(call):
                return
            sid = int(call.data.replace("ext_adm_sup_hist_", ""))
            bot.answer_callback_query(call.id)
            orders = self.fulfillment.get_supplier_order_history(sid, limit=15)
            lines = [f"📦 <b>سجل طلبات المورد #{sid}:</b>"]
            if not orders:
                lines.append("لا توجد طلبات مسجلة لهذا المورد.")
            for o in orders:
                lines.append(f"• #{o['order_ref']} | {o['local_product_key']} | {ORDER_STATUS_AR.get(o['order_status'], o['order_status'])} | تكلفة: {o['supplier_cost']}")
            bot.send_message(call.message.chat.id, "\n".join(lines))

        @bot.callback_query_handler(func=lambda c: c.data.startswith("ext_adm_sup_errs_"))
        @self.safe_callback
        def _adm_sup_errs(call):
            if self._deny_non_admin(call):
                return
            sid = int(call.data.replace("ext_adm_sup_errs_", ""))
            bot.answer_callback_query(call.id)
            errs = self.fulfillment.get_supplier_errors(sid, limit=15)
            lines = [f"⚠️ <b>أخطاء ومحاولات المورد #{sid} الفاشلة:</b>"]
            if not errs:
                lines.append("لا توجد أخطاء مسجلة.")
            for e in errs:
                lines.append(f"• [{e['created_at'][:16]}] {e['status']}: <code>{self._esc(e['sanitized_error'])}</code>")
            bot.send_message(call.message.chat.id, "\n".join(lines))

        @bot.callback_query_handler(func=lambda c: c.data.startswith("ext_adm_sup_del_conf_"))
        @self.safe_callback
        def _adm_sup_del_conf(call):
            if self._deny_non_admin(call):
                return
            sid = int(call.data.replace("ext_adm_sup_del_conf_", ""))
            bot.answer_callback_query(call.id)
            markup = types.InlineKeyboardMarkup(row_width=2)
            markup.add(
                types.InlineKeyboardButton("✅ تأكيد الحذف", callback_data=f"ext_adm_sup_del_exec_{sid}"),
                types.InlineKeyboardButton("❌ إلغاء", callback_data=f"ext_adm_sup_view_{sid}"),
            )
            self.safe_edit(
                call,
                f"⚠️ هل أنت متأكد من حذف المورد #{sid}؟\n<i>لن تتأثر المنتجات المحلية أو سجل الطلبات التاريخي.</i>",
                reply_markup=markup,
            )

        @bot.callback_query_handler(func=lambda c: c.data.startswith("ext_adm_sup_del_exec_"))
        @self.safe_callback
        def _adm_sup_del_exec(call):
            if self._deny_non_admin(call):
                return
            sid = int(call.data.replace("ext_adm_sup_del_exec_", ""))
            self.fulfillment.delete_supplier(sid, actor_id=call.from_user.id)
            bot.answer_callback_query(call.id, "تم حذف المورد بأمان.")
            self.show_suppliers_list(call, page=0)

        # Supplier Balance callbacks
        @bot.callback_query_handler(func=lambda c: c.data == "ext_adm_sup_balances")
        @self.safe_callback
        def _adm_sup_balances(call):
            if self._deny_non_admin(call):
                return
            bot.answer_callback_query(call.id)
            self.show_supplier_balances(call)

        @bot.callback_query_handler(func=lambda c: c.data.startswith("ext_adm_sup_bal_"))
        @self.safe_callback
        def _adm_sup_bal_detail(call):
            if self._deny_non_admin(call):
                return
            sid = int(call.data.replace("ext_adm_sup_bal_", ""))
            bot.answer_callback_query(call.id)
            res = self.fulfillment.refresh_supplier_balance(sid)
            s = self.fulfillment.get_supplier(sid, mask_secrets=True)
            markup = types.InlineKeyboardMarkup(row_width=2)
            markup.add(
                types.InlineKeyboardButton("🔔 تعديل حد التنبيه", callback_data=f"ext_adm_sup_thresh_{sid}"),
                types.InlineKeyboardButton("💵 شحن الرصيد (API)", callback_data=f"ext_adm_sup_topup_{sid}"),
            )
            markup.add(types.InlineKeyboardButton("🔙 رجوع للأرصدة", callback_data="ext_adm_sup_balances"))
            bal_disp = f"{res.get('balance')} {res.get('currency')}" if res.get("supported") and res.get("balance") is not None else "غير مدعوم / غير متاح"
            self.safe_edit(
                call,
                f"💳 <b>إدارة رصيد المورد: {self._esc(s['name'] if s else sid)}</b>\n\n"
                f"💰 <b>الرصيد الحالي:</b> {bal_disp}\n"
                f"📝 {self._esc(res.get('message', ''))}",
                reply_markup=markup,
            )

        @bot.callback_query_handler(func=lambda c: c.data.startswith("ext_adm_sup_thresh_"))
        @self.safe_callback
        def _adm_sup_thresh(call):
            if self._deny_non_admin(call):
                return
            sid = int(call.data.replace("ext_adm_sup_thresh_", ""))
            bot.answer_callback_query(call.id)
            self.admin_states[call.from_user.id] = {"action": "ext_sup_thresh", "supplier_id": sid}
            bot.send_message(call.message.chat.id, "أرسل الحد الأدنى للتنبيه بانخفاض الرصيد بالأرقام (أو /cancel):")

        @bot.callback_query_handler(func=lambda c: c.data.startswith("ext_adm_sup_topup_"))
        @self.safe_callback
        def _adm_sup_topup(call):
            if self._deny_non_admin(call):
                return
            sid = int(call.data.replace("ext_adm_sup_topup_", ""))
            bot.answer_callback_query(call.id)
            self.admin_states[call.from_user.id] = {"action": "ext_sup_topup_amt", "supplier_id": sid}
            bot.send_message(call.message.chat.id, "💵 أرسل مبلغ الشحن المطلوب (يتطلب تأكيداً إضافياً قبل الإرسال) أو /cancel:")

        @bot.callback_query_handler(func=lambda c: c.data.startswith("ext_adm_sup_topup_exec_"))
        @self.safe_callback
        def _adm_sup_topup_exec(call):
            if self._deny_non_admin(call):
                return
            parts = call.data.replace("ext_adm_sup_topup_exec_", "").split("_", 1)
            sid, amt = int(parts[0]), float(parts[1])
            res = self.fulfillment.topup_supplier_balance(sid, amt, call.from_user.id, authorized=True)
            bot.answer_callback_query(call.id, "تم التنفيذ" if res.get("ok") else "فشل الشحن", show_alert=True)
            bot.send_message(call.message.chat.id, self._esc(res.get("message", "")))

        # Product Mappings callbacks
        @bot.callback_query_handler(func=lambda c: c.data.startswith("ext_adm_mappings_"))
        @self.safe_callback
        def _adm_map_list(call):
            if self._deny_non_admin(call):
                return
            page = int(call.data.replace("ext_adm_mappings_", ""))
            bot.answer_callback_query(call.id)
            self.show_mappings_list(call, page=page)

        @bot.callback_query_handler(func=lambda c: c.data == "ext_adm_map_add")
        @self.safe_callback
        def _adm_map_add(call):
            if self._deny_non_admin(call):
                return
            bot.answer_callback_query(call.id)
            suppliers = self.fulfillment.list_suppliers(only_enabled=False)
            if not suppliers:
                bot.send_message(call.message.chat.id, "⚠️ أضف مورداً أولاً قبل ربط المنتجات.")
                return
            markup = types.InlineKeyboardMarkup(row_width=1)
            for s in suppliers:
                markup.add(types.InlineKeyboardButton(f"🏢 {s['name']}", callback_data=f"ext_adm_map_add_s_{s['id']}"))
            markup.add(types.InlineKeyboardButton("🔙 رجوع", callback_data="ext_adm_mappings_0"))
            self.safe_edit(call, "🔗 <b>خطوة 1: اختر المورد المطلوب ربط منتج منه:</b>", reply_markup=markup)

        @bot.callback_query_handler(func=lambda c: c.data.startswith("ext_adm_map_add_s_"))
        @self.safe_callback
        def _adm_map_add_sup(call):
            if self._deny_non_admin(call):
                return
            sid = int(call.data.replace("ext_adm_map_add_s_", ""))
            bot.answer_callback_query(call.id)
            self.admin_states[call.from_user.id] = {"action": "ext_map_add_ext", "supplier_id": sid}
            bot.send_message(
                call.message.chat.id,
                "🔗 <b>خطوة 2: تحديد المنتج الخارجي لدى المورد</b>\n\n"
                "أرسل بصيغة:\n<code>نوع_المعرف | القيمة | تكلفة_المورد</code>\n"
                "الأنواع المدعومة: <code>product_id, service_id, product_code, sku, product_name, product_url, custom_params, custom_selector</code>\n\n"
                "مثال:\n<code>product_id | canva_pro_1y | 400</code>\n"
                "أو أرسل <code>search:كلمة</code> للبحث في كتالوج المورد إن كان يدعم الاستكشاف، أو /cancel للإلغاء.",
            )

        @bot.callback_query_handler(func=lambda c: c.data.startswith("ext_adm_map_view_"))
        @self.safe_callback
        def _adm_map_view(call):
            if self._deny_non_admin(call):
                return
            mid = int(call.data.replace("ext_adm_map_view_", ""))
            bot.answer_callback_query(call.id)
            self.show_mapping_detail(call, mid)

        @bot.callback_query_handler(func=lambda c: c.data.startswith("ext_adm_map_prev_"))
        @self.safe_callback
        def _adm_map_prev(call):
            if self._deny_non_admin(call):
                return
            mid = int(call.data.replace("ext_adm_map_prev_", ""))
            res = self.fulfillment.preview_mapping(mid)
            bot.answer_callback_query(call.id, "✅ نجاح" if res.get("ok") else "⚠️ تنبيه")
            bot.send_message(
                call.message.chat.id,
                f"🧪 <b>معاينة الربط #{mid} (بدون شراء):</b>\n"
                f"الحالة: {self._esc(res.get('message', ''))}\n"
                f"السعر المحلي: {res.get('local_price')}ج | تكلفة المورد: {res.get('supplier_cost')}\n"
                f"الهامش: {res.get('margin')} | التوفر: {res.get('available')}",
            )

        @bot.callback_query_handler(func=lambda c: c.data.startswith("ext_adm_map_tog_"))
        @self.safe_callback
        def _adm_map_tog(call):
            if self._deny_non_admin(call):
                return
            mid = int(call.data.replace("ext_adm_map_tog_", ""))
            m = self.fulfillment.get_mapping(mid)
            if m:
                self.fulfillment.update_mapping(mid, {"enabled": 0 if m["enabled"] else 1}, actor_id=call.from_user.id)
            bot.answer_callback_query(call.id, "تم التحديث.")
            self.show_mapping_detail(call, mid)

        @bot.callback_query_handler(func=lambda c: c.data.startswith("ext_adm_map_cost_"))
        @self.safe_callback
        def _adm_map_cost(call):
            if self._deny_non_admin(call):
                return
            mid = int(call.data.replace("ext_adm_map_cost_", ""))
            bot.answer_callback_query(call.id)
            self.admin_states[call.from_user.id] = {"action": "ext_map_edit_cost", "mapping_id": mid}
            bot.send_message(
                call.message.chat.id,
                "✏️ أرسل: <code>التكلفة | أقصى_تكلفة_مقبولة | أقل_ربح | الأولوية</code>\n"
                "مثال: <code>400 | 450 | 80 | 1</code> (يمكن كتابة none للحدود غير المقيدة) أو /cancel:",
            )

        @bot.callback_query_handler(func=lambda c: c.data.startswith("ext_adm_map_strat_"))
        @self.safe_callback
        def _adm_map_strat(call):
            if self._deny_non_admin(call):
                return
            mid = int(call.data.replace("ext_adm_map_strat_", ""))
            bot.answer_callback_query(call.id)
            markup = types.InlineKeyboardMarkup(row_width=1)
            for code, lbl in STRATEGIES:
                markup.add(types.InlineKeyboardButton(lbl, callback_data=f"ext_adm_map_setst_{mid}_{code}"))
            markup.add(types.InlineKeyboardButton("🔙 رجوع", callback_data=f"ext_adm_map_view_{mid}"))
            self.safe_edit(call, "⚡ <b>اختر استراتيجية اختيار المورد لهذا المنتج:</b>", reply_markup=markup)

        @bot.callback_query_handler(func=lambda c: c.data.startswith("ext_adm_map_rank_"))
        @self.safe_callback
        def _adm_map_rank(call):
            if self._deny_non_admin(call):
                return
            mid = int(call.data.split("_")[-2] if call.data.startswith("ext_adm_map_setst_") else call.data.split("_")[-1])
            m = self.fulfillment.get_mapping(mid)
            if not m:
                bot.answer_callback_query(call.id, "الربط غير موجود.", show_alert=True)
                return
            siblings = self.fulfillment.list_mappings(local_product_key=m["local_product_key"], local_package_id=m["local_package_id"])
            ranks = "\n".join(f"• {self._esc(row['supplier_name'])}: {row['priority']}" for row in siblings)
            self.admin_states[call.from_user.id] = {"action": "ext_map_edit_priority", "mapping_id": mid}
            bot.answer_callback_query(call.id)
            bot.send_message(call.message.chat.id, f"🔢 <b>تعديل الأولوية</b>\n\n{ranks}\n\nأرسل رقم الأولوية الجديد (1 هو الأعلى). إذا كان الرقم مستخدماً سيتم تبديل الأولويتين تلقائياً. /cancel للإلغاء.")

        @bot.callback_query_handler(func=lambda c: c.data.startswith("ext_adm_map_setst_"))
        @self.safe_callback
        def _adm_map_setst(call):
            if self._deny_non_admin(call):
                return
            rest = call.data.replace("ext_adm_map_setst_", "")
            mid_str, strat = rest.split("_", 1)
            mid = int(mid_str)
            m = self.fulfillment.get_mapping(mid)
            if m:
                # Apply strategy uniformly across sibling mappings of same local product+package
                for sib in self.fulfillment.list_mappings(local_product_key=m["local_product_key"], local_package_id=m["local_package_id"]):
                    self.fulfillment.update_mapping(sib["id"], {"selection_strategy": strat}, actor_id=call.from_user.id)
            if m and strat == "priority":
                _adm_map_rank(call)
                return
            bot.answer_callback_query(call.id, "تم تحديث الاستراتيجية.")
            self.show_mapping_detail(call, mid)

        @bot.callback_query_handler(func=lambda c: c.data.startswith("ext_adm_map_del_"))
        @self.safe_callback
        def _adm_map_del(call):
            if self._deny_non_admin(call):
                return
            mid = int(call.data.replace("ext_adm_map_del_", ""))
            self.fulfillment.delete_mapping(mid, actor_id=call.from_user.id)
            bot.answer_callback_query(call.id, "تم فصل المورد عن المنتج دون المساس بالمنتج المحلي.")
            self.show_mappings_list(call, page=0)

        # Exported API clients callbacks
        @bot.callback_query_handler(func=lambda c: c.data.startswith("ext_adm_clients_"))
        @self.safe_callback
        def _adm_cli_list(call):
            if self._deny_non_admin(call):
                return
            page = int(call.data.replace("ext_adm_clients_", ""))
            bot.answer_callback_query(call.id)
            self.show_clients_list(call, page=page)

        @bot.callback_query_handler(func=lambda c: c.data == "ext_adm_cli_add")
        @self.safe_callback
        def _adm_cli_add(call):
            if self._deny_non_admin(call):
                return
            bot.answer_callback_query(call.id)
            self.admin_states[call.from_user.id] = {"action": "ext_cli_add"}
            bot.send_message(
                call.message.chat.id,
                "🔑 <b>إنشاء مفتاح API لعميل أو تاجر</b>\n\n"
                "أرسل بصيغة:\n<code>اسم_العميل | معرف_التاجر_أو_none | السياسة(prepaid/postpaid/manual) | الرصيد_الابتدائي | حد_الطلبات_بالدقيقة</code>\n\n"
                "مثال: <code>متجر شريك | none | prepaid | 1000 | 60</code>\n"
                "أو /cancel للإلغاء.",
            )

        @bot.callback_query_handler(func=lambda c: c.data == "ext_adm_cli_authfail")
        @self.safe_callback
        def _adm_cli_authfail(call):
            if self._deny_non_admin(call):
                return
            bot.answer_callback_query(call.id)
            fails = self.storage.get_auth_failures(limit=15)
            lines = ["⚠️ <b>آخر محاولات المصادقة الفاشلة (API):</b>"]
            if not fails:
                lines.append("لا توجد محاولات فاشلة مسجلة.")
            for f in fails:
                lines.append(f"• [{f['created_at'][:16]}] {self._esc(f['endpoint'])} | {self._esc(f['reason'])}")
            bot.send_message(call.message.chat.id, "\n".join(lines))

        @bot.callback_query_handler(func=lambda c: c.data.startswith("ext_adm_cli_view_"))
        @self.safe_callback
        def _adm_cli_view(call):
            if self._deny_non_admin(call):
                return
            cid = int(call.data.replace("ext_adm_cli_view_", ""))
            bot.answer_callback_query(call.id)
            self.show_client_detail(call, cid)

        @bot.callback_query_handler(func=lambda c: c.data.startswith("ext_adm_cli_bal_"))
        @self.safe_callback
        def _adm_cli_bal(call):
            if self._deny_non_admin(call):
                return
            cid = int(call.data.replace("ext_adm_cli_bal_", ""))
            bot.answer_callback_query(call.id)
            self.admin_states[call.from_user.id] = {"action": "ext_cli_bal", "client_id": cid}
            bot.send_message(call.message.chat.id, "💰 أرسل المبلغ المراد إضافته (أو بالسالب للخصم) أو /cancel:")

        @bot.callback_query_handler(func=lambda c: c.data.startswith("ext_adm_cli_perms_"))
        @self.safe_callback
        def _adm_cli_perms(call):
            if self._deny_non_admin(call):
                return
            cid = int(call.data.replace("ext_adm_cli_perms_", ""))
            bot.answer_callback_query(call.id)
            self.admin_states[call.from_user.id] = {"action": "ext_cli_perm", "client_id": cid}
            bot.send_message(
                call.message.chat.id,
                "📦 <b>إضافة صلاحية منتج لعميل API</b>\n\n"
                "أرسل: <code>مفتاح_المنتج | معرف_الباقة_أو_* | سعر_خاص_أو_none</code>\n"
                "أو أرسل <code>ALL:ON</code> / <code>ALL:OFF</code> لتفعيل/تعطيل كل المنتجات، أو /cancel:",
            )

        @bot.callback_query_handler(func=lambda c: c.data.startswith("ext_adm_cli_rot_"))
        @self.safe_callback
        def _adm_cli_rot(call):
            if self._deny_non_admin(call):
                return
            cid = int(call.data.replace("ext_adm_cli_rot_", ""))
            res = self.exported_api.rotate_client_key(cid, actor_id=call.from_user.id)
            bot.answer_callback_query(call.id, "تم تدوير المفتاح.")
            if res:
                bot.send_message(
                    call.message.chat.id,
                    f"🔑 <b>تم إصدار مفتاح API جديد للعميل #{cid} (يظهر مرة واحدة فقط):</b>\n"
                    f"<code>{self._esc(res['api_key'])}</code>\n"
                    "⚠️ احفظه في مكان آمن الآن؛ تم إلغاء المفتاح السابق فوراً.",
                )
            self.show_client_detail(call, cid)

        @bot.callback_query_handler(func=lambda c: c.data.startswith("ext_adm_cli_tog_"))
        @self.safe_callback
        def _adm_cli_tog(call):
            if self._deny_non_admin(call):
                return
            cid = int(call.data.replace("ext_adm_cli_tog_", ""))
            c = self.exported_api.get_client(cid)
            if c:
                self.exported_api.toggle_client(cid, not bool(c["enabled"]), actor_id=call.from_user.id)
            bot.answer_callback_query(call.id, "تم تحديث الحالة.")
            self.show_client_detail(call, cid)

        @bot.callback_query_handler(func=lambda c: c.data.startswith("ext_adm_cli_ords_"))
        @self.safe_callback
        def _adm_cli_ords(call):
            if self._deny_non_admin(call):
                return
            cid = int(call.data.replace("ext_adm_cli_ords_", ""))
            bot.answer_callback_query(call.id)
            orders = self.exported_api.get_client_orders(cid, limit=15)
            lines = [f"📜 <b>طلبات عميل API #{cid}:</b>"]
            if not orders:
                lines.append("لا توجد طلبات مسجلة.")
            for o in orders:
                lines.append(f"• #{o['order_ref']} | {o['local_product_key']} | {o['selling_price']} | {ORDER_STATUS_AR.get(o['order_status'], o['order_status'])}")
            bot.send_message(call.message.chat.id, "\n".join(lines))

        # Orders monitoring callbacks
        @bot.callback_query_handler(func=lambda c: c.data.startswith("ext_adm_orders_"))
        @self.safe_callback
        def _adm_orders_list(call):
            if self._deny_non_admin(call):
                return
            rest = call.data.replace("ext_adm_orders_", "")
            sf, page_str = rest.rsplit("_", 1)
            bot.answer_callback_query(call.id)
            self.show_orders_list(call, status_filter=sf, page=int(page_str))

        @bot.callback_query_handler(func=lambda c: c.data.startswith("ext_adm_ord_view_"))
        @self.safe_callback
        def _adm_ord_view(call):
            if self._deny_non_admin(call):
                return
            oid = int(call.data.replace("ext_adm_ord_view_", ""))
            bot.answer_callback_query(call.id)
            self.show_order_detail(call, oid)

        @bot.callback_query_handler(func=lambda c: c.data.startswith("ext_adm_ord_rec_"))
        @self.safe_callback
        def _adm_ord_rec(call):
            if self._deny_non_admin(call):
                return
            oid = int(call.data.replace("ext_adm_ord_rec_", ""))
            bot.answer_callback_query(call.id, "⏳ جارٍ التنفيذ، ستظهر النتيجة هنا.")
            res = self.fulfillment.reconcile_order(oid)
            bot.send_message(call.message.chat.id, self._esc(res.get("message") or "تم فحص حالة الطلب."))
            self.show_order_detail(call, oid)

        @bot.callback_query_handler(func=lambda c: c.data.startswith("ext_adm_ord_retry_"))
        @self.safe_callback
        def _adm_ord_retry(call):
            if self._deny_non_admin(call):
                return
            oid = int(call.data.replace("ext_adm_ord_retry_", ""))
            bot.answer_callback_query(call.id, "⏳ جارٍ التنفيذ، ستظهر النتيجة هنا.")
            res = self.fulfillment.fulfill_order(oid)
            bot.send_message(call.message.chat.id, self._esc(res.get("message") or res.get("status") or "راجع حالة الطلب."))
            self.show_order_detail(call, oid)

        @bot.callback_query_handler(func=lambda c: c.data.startswith("ext_adm_ord_send_"))
        @self.safe_callback
        def _adm_ord_send(call):
            if self._deny_non_admin(call):
                return
            oid = int(call.data.removeprefix("ext_adm_ord_send_"))
            bot.answer_callback_query(call.id, "⏳ جارٍ التنفيذ، ستظهر النتيجة هنا.")
            result = self.fulfillment.send_customer_delivery(oid, allow_retry=True)
            bot.send_message(call.message.chat.id, self._esc(result.get("message") or "راجع حالة التسليم."))
            self.show_order_detail(call, oid)

        @bot.callback_query_handler(func=lambda c: c.data.startswith("ext_adm_ord_manual_"))
        @self.safe_callback
        def _adm_ord_manual(call):
            if self._deny_non_admin(call):
                return
            oid = int(call.data.replace("ext_adm_ord_manual_", ""))
            bot.answer_callback_query(call.id)
            self.admin_states[call.from_user.id] = {"action": "ext_ord_manual", "order_id": oid}
            bot.send_message(call.message.chat.id, "✍️ أرسل بيانات التفعيل/التسليم للعميل (أو /cancel):")

        @bot.callback_query_handler(func=lambda c: c.data.startswith("ext_adm_ord_ref_"))
        @self.safe_callback
        def _adm_ord_ref(call):
            if self._deny_non_admin(call):
                return
            oid = int(call.data.replace("ext_adm_ord_ref_", ""))
            res = self.fulfillment.admin_mark_refunded(oid, call.from_user.id, "استرداد يدوي من الإدارة")
            bot.answer_callback_query(call.id, res.get("message", "")[:180], show_alert=True)
            self.show_order_detail(call, oid)

        # Audit logs
        @bot.callback_query_handler(func=lambda c: c.data.startswith("ext_adm_audit_"))
        @self.safe_callback
        def _adm_audit(call):
            if self._deny_non_admin(call):
                return
            page = int(call.data.replace("ext_adm_audit_", ""))
            bot.answer_callback_query(call.id)
            logs = self.storage.get_recent_audit_logs(limit=10, offset=page * 10)
            lines = ["📜 <b>سجل العمليات الأمني والتشغيلي</b>", "━━━━━━━━━━━━━━━━━━━"]
            if not logs:
                lines.append("لا توجد سجلات بعد.")
            for lg in logs:
                lines.append(f"• [{lg['created_at'][:16]}] <b>{self._esc(lg['action'])}</b> ({self._esc(lg['actor_type'])}:{self._esc(lg['actor_id'])}) -> {self._esc(lg['status'])}")
            markup = types.InlineKeyboardMarkup(row_width=2)
            nav = []
            if page > 0:
                nav.append(types.InlineKeyboardButton("⬅️ السابق", callback_data=f"ext_adm_audit_{page - 1}"))
            if len(logs) == 10:
                nav.append(types.InlineKeyboardButton("➡️ التالي", callback_data=f"ext_adm_audit_{page + 1}"))
            if nav:
                markup.row(*nav)
            markup.add(types.InlineKeyboardButton("🔙 رجوع لمركز الـ API", callback_data="ext_adm_api_hub"))
            self.safe_edit(call, "\n".join(lines), reply_markup=markup)

        # Referral Admin callbacks
        @bot.callback_query_handler(func=lambda c: c.data == "ext_adm_camp_add")
        @self.safe_callback
        def _adm_camp_add(call):
            if self._deny_non_admin(call):
                return
            bot.answer_callback_query(call.id)
            self.admin_states[call.from_user.id] = {"action": "ext_camp_add"}
            bot.send_message(
                call.message.chat.id,
                "➕ <b>إنشاء حملة إحالات ومكافآت جديدة</b>\n\n"
                "أرسل بيانات الحملة بسطر واحد:\n"
                "<code>الاسم | عدد_الإحالات | نوع_المكافأة | المنتج_أو_none | الباقة_أو_none | قيمة_الخصم_أو_الرصيد | شرط_الأهلية(start/verified_group/qualifying_purchase/activity/manual_review)</code>\n\n"
                "الأنواع: <code>free_product, free_subscription, product_activation, fixed_discount, percentage_discount, wallet_credit</code>\n"
                "مثال:\n<code>خصم كانفا | 5 | fixed_discount | canva | canva_1y | 50 | start</code>\n"
                "أو /cancel للإلغاء.",
            )

        @bot.callback_query_handler(func=lambda c: c.data.startswith("ext_adm_camp_view_"))
        @self.safe_callback
        def _adm_camp_view(call):
            if self._deny_non_admin(call):
                return
            cid = int(call.data.replace("ext_adm_camp_view_", ""))
            c = self.referrals.get_campaign(cid)
            if not c:
                bot.answer_callback_query(call.id, "الحملة غير موجودة.", show_alert=True)
                return
            bot.answer_callback_query(call.id)
            text = (
                f"🎁 <b>حملة #{c['id']}: {self._esc(c['name'])}</b>\n"
                "━━━━━━━━━━━━━━━━━━━\n"
                f"🔌 الحالة: {'🟢 مفعلة' if c['enabled'] else '🔴 معطلة'}\n"
                f"👥 الإحالات المطلوبة: <b>{c['required_referrals']}</b>\n"
                f"🏆 نوع المكافأة: {REWARD_TYPE_LABELS.get(c['reward_type'], c['reward_type'])}\n"
                f"📦 الهدف: {self._esc(c['target_product_key'] or 'عام')} / {self._esc(c['target_package_id'] or '-')}\n"
                f"📌 شرط الأهلية: {ELIGIBILITY_MODE_LABELS.get(c['eligibility_mode'], c['eligibility_mode'])}\n"
                f"⚙️ تنفيذ تلقائي: {'نعم' if c['auto_fulfill'] else 'لا'} | السماح بمورد مدفوع تلقائياً: {'نعم' if c['allow_paid_supplier_auto_fulfill'] else 'لا'}\n"
                f"💰 الميزانية المنفقة: {c['budget_spent']} / {c['budget_limit'] or 'غير محددة'}\n"
                "مطالبات عملاء تيليجرام تمر بالتسليم اليدوي."
            )
            markup = types.InlineKeyboardMarkup(row_width=2)
            markup.add(
                types.InlineKeyboardButton("✏️ تعديل تفاصيل الحملة", callback_data=f"ext_adm_campaign_edit_{cid}"),
                types.InlineKeyboardButton("👁️ معاينة الحملة", callback_data=f"ext_adm_campaign_preview_{cid}"),
            )
            markup.add(
                types.InlineKeyboardButton("🔴 تعطيل" if c["enabled"] else "🟢 تفعيل", callback_data=f"ext_adm_camp_tog_{cid}"),
                types.InlineKeyboardButton("🤖 تفعيل/إيقاف التنفيذ التلقائي", callback_data=f"ext_adm_camp_auto_{cid}"),
            )
            markup.add(
                types.InlineKeyboardButton("💳 تفعيل/إيقاف المورد المدفوع", callback_data=f"ext_adm_camp_supauto_{cid}"),
                types.InlineKeyboardButton("🔙 رجوع", callback_data="ext_adm_referrals"),
            )
            self.safe_edit(call, text, reply_markup=markup)

        @bot.callback_query_handler(func=lambda c: c.data.startswith("ext_adm_campaign_"))
        @self.safe_callback
        @self._report_referral_callback_errors
        def _campaign_settings(call):
            if self._deny_non_admin(call):
                return
            action, _, raw_id = call.data.removeprefix("ext_adm_campaign_").partition("_")
            cid = int(raw_id)
            campaign = self.referrals.get_campaign(cid)
            if not campaign:
                bot.answer_callback_query(call.id, "الحملة غير موجودة.", show_alert=True)
                return
            uid = call.from_user.id
            chat = call.message.chat.id
            if action == "preview":
                required = campaign["required_referrals"]
                bot.answer_callback_query(call.id)
                self.send_campaign_details(chat, {"campaign": campaign, "current_referrals": max(0, required - 1),
                                                  "required_referrals": required, "remaining_referrals": 1,
                                                  "eligible": False}, preview=True)
            elif action == "edit":
                self.admin_states[uid] = {"action": "ext_campaign_field", "campaign_id": cid}
                bot.answer_callback_query(call.id)
                fields = ", ".join(sorted(CAMPAIGN_COPY_FIELDS | CAMPAIGN_SETTINGS_FIELDS))
                bot.send_message(chat, "أرسل الحقل والقيمة، مثلاً <code>description | اكتب وصف الحملة</code>. "
                                 "للأرقام استخدم القيمة مباشرة، وللتفعيل استخدم true أو false.\n"
                                 f"<code>{fields}</code>\n/cancel للإلغاء.")
            elif action == "save":
                state = self.admin_states.get(uid, {})
                if state.get("action") != "ext_campaign_confirm" or state.get("campaign_id") != cid:
                    bot.answer_callback_query(call.id, "انتهت المعاينة.", show_alert=True)
                    return
                self.referrals.save_campaign_edit(cid, state["field"], state["value"], uid)
                self.admin_states.pop(uid, None)
                bot.answer_callback_query(call.id, "تم تحديث الحملة.")
                bot.send_message(chat, "تم حفظ الحقل المحدد في الحملة الحالية.")
            elif action == "cancel":
                self.admin_states.pop(uid, None)
                bot.answer_callback_query(call.id, "تم الإلغاء.")

        @bot.callback_query_handler(func=lambda c: c.data.startswith("ext_adm_camp_tog_"))
        @self.safe_callback
        def _adm_camp_tog(call):
            if self._deny_non_admin(call):
                return
            cid = int(call.data.replace("ext_adm_camp_tog_", ""))
            c = self.referrals.get_campaign(cid)
            if c:
                self.referrals.update_campaign(cid, {"enabled": 0 if c["enabled"] else 1}, actor_id=call.from_user.id)
            bot.answer_callback_query(call.id, "تم التحديث.")
            call.data = f"ext_adm_camp_view_{cid}"
            _adm_camp_view(call)

        @bot.callback_query_handler(func=lambda c: c.data.startswith("ext_adm_camp_auto_"))
        @self.safe_callback
        def _adm_camp_auto(call):
            if self._deny_non_admin(call):
                return
            cid = int(call.data.replace("ext_adm_camp_auto_", ""))
            c = self.referrals.get_campaign(cid)
            if c:
                self.referrals.update_campaign(cid, {"auto_fulfill": 0 if c["auto_fulfill"] else 1}, actor_id=call.from_user.id)
            bot.answer_callback_query(call.id, "تم التحديث.")
            call.data = f"ext_adm_camp_view_{cid}"
            _adm_camp_view(call)

        @bot.callback_query_handler(func=lambda c: c.data.startswith("ext_adm_camp_supauto_"))
        @self.safe_callback
        def _adm_camp_supauto(call):
            if self._deny_non_admin(call):
                return
            cid = int(call.data.replace("ext_adm_camp_supauto_", ""))
            c = self.referrals.get_campaign(cid)
            if c:
                self.referrals.update_campaign(
                    cid,
                    {"allow_paid_supplier_auto_fulfill": 0 if c["allow_paid_supplier_auto_fulfill"] else 1},
                    actor_id=call.from_user.id,
                )
            bot.answer_callback_query(call.id, "تم تحديث سياسة المورد المدفوع.")
            call.data = f"ext_adm_camp_view_{cid}"
            _adm_camp_view(call)

        @bot.callback_query_handler(func=lambda c: c.data == "ext_adm_ref_claims")
        @self.safe_callback
        @self._report_referral_callback_errors
        def _adm_ref_claims(call):
            if self._deny_non_admin(call):
                return
            bot.answer_callback_query(call.id)
            with self.storage.connection() as conn:
                rows = conn.execute(
                    """
                    SELECT rc.*, c.name AS campaign_name
                    FROM referral_claims rc
                    JOIN referral_campaigns c ON c.id = rc.campaign_id
                    WHERE rc.status IN ('pending_admin_approval', 'failed_preserved', 'approved', 'delivering', 'delivery_uncertain')
                    ORDER BY rc.id DESC LIMIT 10
                    """
                ).fetchall()
            markup = types.InlineKeyboardMarkup(row_width=1)
            lines = ["⏳ <b>مطالبات مكافآت الإحالة المعلقة/المحفوظة:</b>"]
            if not rows:
                lines.append("لا توجد مطالبات معلقة حالياً.")
            for r in rows:
                lines.append(f"• <code>{r['claim_ref']}</code> | مستخدم {r['user_id']} | {self._esc(r['campaign_name'])} | {r['status']} | {r['created_at']}")
                if r["status"] == "pending_admin_approval":
                    markup.row(
                        types.InlineKeyboardButton("✅ قبول", callback_data=f"ext_adm_clm_ok_{r['id']}"),
                        types.InlineKeyboardButton("❌ رفض", callback_data=f"ext_adm_clm_no_{r['id']}"),
                    )
                if r["status"] in ("pending_admin_approval", "failed_preserved", "approved"):
                    markup.row(
                        types.InlineKeyboardButton(f"📦 تسليم {r['claim_ref']}", callback_data=f"ext_adm_ref_clm_app_{r['id']}"),
                        types.InlineKeyboardButton("التواصل مع العميل", url=f"tg://user?id={r['user_id']}"),
                    )
                else:
                    markup.add(types.InlineKeyboardButton("التواصل مع العميل", url=f"tg://user?id={r['user_id']}"))
                    if r["status"] == "delivery_uncertain":
                        markup.add(types.InlineKeyboardButton(
                            "تأكيد وصول المكافأة بعد التحقق", callback_data=f"ext_adm_clm_verify_{r['id']}",
                        ))
            markup.add(types.InlineKeyboardButton("🔙 رجوع", callback_data="ext_adm_referrals"))
            self.safe_edit(call, "\n".join(lines), reply_markup=markup)

        @bot.callback_query_handler(func=lambda c: c.data.startswith("ext_adm_clm_"))
        @self.safe_callback
        @self._report_referral_callback_errors
        def _claim_decision(call):
            if self._deny_non_admin(call):
                return
            action, _, raw_id = call.data.removeprefix("ext_adm_clm_").partition("_")
            if action == "verify":
                ok = self.referrals.admin_confirm_claim_delivery(int(raw_id), call.from_user.id)
                message = "تم تسجيل التحقق من التسليم." if ok else "المطالبة ليست في حالة إرسال غير مؤكد."
            elif action in ("ok", "no"):
                _, message = self.referrals.admin_decide_claim(int(raw_id), call.from_user.id, approve=action == "ok")
            else:
                return
            bot.answer_callback_query(call.id, message, show_alert=True)

        @bot.callback_query_handler(func=lambda c: c.data.startswith("ext_adm_ref_clm_app_"))
        @self.safe_callback
        @self._report_referral_callback_errors
        def _adm_ref_clm_app(call):
            if self._deny_non_admin(call):
                return
            clm_id = int(call.data.replace("ext_adm_ref_clm_app_", ""))
            bot.answer_callback_query(call.id)
            self.admin_states[call.from_user.id] = {"action": "ext_ref_claim_deliver", "claim_id": clm_id}
            bot.send_message(call.message.chat.id, "✍️ أرسل بيانات التفعيل/التسليم لإغلاق المطالبة وإشعار العميل (أو /skip للاعتماد بدون نص):")

        @bot.callback_query_handler(func=lambda c: c.data == "ext_adm_ref_audit")
        @self.safe_callback
        def _adm_ref_audit(call):
            if self._deny_non_admin(call):
                return
            bot.answer_callback_query(call.id)
            refs = self.referrals.list_referrals(limit=15)
            lines = ["🕵️ <b>أحدث الإحالات المسجلة:</b>"]
            markup = types.InlineKeyboardMarkup(row_width=2)
            for r in refs:
                flag = "🚩" if r["suspicious_flag"] else "✅"
                lines.append(f"{flag} #{r['id']} الداعي:{r['referrer_user_id']} ⬅️ المدعو:{r['referred_user_id']} ({r['status']})")
                markup.add(
                    types.InlineKeyboardButton(f"🚩 تعليق #{r['id']}", callback_data=f"ext_adm_ref_flag_{r['id']}"),
                    types.InlineKeyboardButton(f"✅ اعتماد #{r['id']}", callback_data=f"ext_adm_ref_ok_{r['id']}"),
                )
            markup.add(types.InlineKeyboardButton("🔙 رجوع", callback_data="ext_adm_referrals"))
            self.safe_edit(call, "\n".join(lines), reply_markup=markup)

        @bot.callback_query_handler(func=lambda c: c.data.startswith("ext_adm_ref_flag_"))
        @self.safe_callback
        def _adm_ref_flag(call):
            if self._deny_non_admin(call):
                return
            rid = int(call.data.replace("ext_adm_ref_flag_", ""))
            self.referrals.flag_referral(rid, True, "مراجعة يدوية", actor_id=call.from_user.id)
            bot.answer_callback_query(call.id, "تم تعليق الإحالة كمشتبه بها.")
            call.data = "ext_adm_ref_audit"
            _adm_ref_audit(call)

        @bot.callback_query_handler(func=lambda c: c.data.startswith("ext_adm_ref_ok_"))
        @self.safe_callback
        def _adm_ref_ok(call):
            if self._deny_non_admin(call):
                return
            rid = int(call.data.replace("ext_adm_ref_ok_", ""))
            self.referrals.approve_referral_manual(rid, actor_id=call.from_user.id)
            bot.answer_callback_query(call.id, "تم اعتماد الإحالة.")
            call.data = "ext_adm_ref_audit"
            _adm_ref_audit(call)

        # ---- Customer Self-Service API Callbacks ----
        @bot.callback_query_handler(func=lambda c: c.data == "cust_api_menu")
        @self.safe_callback
        def _cust_api_menu(call):
            bot.answer_callback_query(call.id)
            self.show_customer_api_menu(call.message.chat.id, call.from_user.id, call=call)

        @bot.callback_query_handler(func=lambda c: c.data == "cust_api_create")
        @self.safe_callback
        def _cust_api_create(call):
            uid = call.from_user.id
            name = call.from_user.first_name or f"User-{uid}"
            ok, msg_txt, data = self.exported_api.register_self_service_client(uid, name)
            bot.answer_callback_query(call.id, "تم التنفيذ" if ok else "تنبيه", show_alert=False)
            if ok and data and data.get("api_key"):
                bot.send_message(
                    call.message.chat.id,
                    f"🎉 <b>{self._esc(msg_txt)}</b>\n\n"
                    f"🔑 <b>مفتاح الـ API الخاص بك (يظهر مرة واحدة فقط في هذه المحادثة الخاصة):</b>\n"
                    f"<code>{self._esc(data['api_key'])}</code>\n\n"
                    "⚠️ انسخه واحفظه في مكان آمن الآن. يمكنك تغييره أو إلغاؤه في أي وقت.",
                )
            else:
                bot.send_message(call.message.chat.id, self._esc(msg_txt))
            self.show_customer_api_menu(call.message.chat.id, uid)

        @bot.callback_query_handler(func=lambda c: c.data == "cust_api_rotate")
        @self.safe_callback
        def _cust_api_rotate(call):
            markup = types.InlineKeyboardMarkup(row_width=2)
            markup.add(
                types.InlineKeyboardButton("✅ تأكيد تغيير المفتاح", callback_data="cust_api_rotate_exec"),
                types.InlineKeyboardButton("❌ إلغاء", callback_data="cust_api_menu"),
            )
            bot.answer_callback_query(call.id)
            self.safe_edit(
                call,
                "⚠️ <b>تأكيد تغيير مفتاح API</b>\n\n"
                "سيتم إبطال المفتاح السابق فوراً وإصدار مفتاح جديد، مع الحفاظ الكامل على رصيدك وطلباتك وبياناتك.",
                reply_markup=markup,
            )

        @bot.callback_query_handler(func=lambda c: c.data == "cust_api_rotate_exec")
        @self.safe_callback
        def _cust_api_rotate_exec(call):
            uid = call.from_user.id
            ok, msg_txt, data = self.exported_api.customer_rotate_key(uid)
            bot.answer_callback_query(call.id, "تم التغيير" if ok else "تعذر")
            if ok and data and data.get("api_key"):
                bot.send_message(
                    call.message.chat.id,
                    f"🔄 <b>{self._esc(msg_txt)}</b>\n\n"
                    f"🔑 <b>المفتاح الجديد (يظهر مرة واحدة فقط):</b>\n"
                    f"<code>{self._esc(data['api_key'])}</code>",
                )
            else:
                bot.send_message(call.message.chat.id, self._esc(msg_txt))
            self.show_customer_api_menu(call.message.chat.id, uid)

        @bot.callback_query_handler(func=lambda c: c.data == "cust_api_revoke")
        @self.safe_callback
        def _cust_api_revoke(call):
            markup = types.InlineKeyboardMarkup(row_width=2)
            markup.add(
                types.InlineKeyboardButton("🚫 نعم، إلغاء المفتاح", callback_data="cust_api_revoke_exec"),
                types.InlineKeyboardButton("❌ تراجع", callback_data="cust_api_menu"),
            )
            bot.answer_callback_query(call.id)
            self.safe_edit(
                call,
                "⚠️ <b>تأكيد إلغاء مفتاح API</b>\n\nسيتم إيقاف المفتاح الحالي فوراً ولن تتأثر بياناتك أو رصيدك.",
                reply_markup=markup,
            )

        @bot.callback_query_handler(func=lambda c: c.data == "cust_api_revoke_exec")
        @self.safe_callback
        def _cust_api_revoke_exec(call):
            uid = call.from_user.id
            ok, msg_txt = self.exported_api.customer_revoke_key(uid)
            bot.answer_callback_query(call.id, "تم الإلغاء" if ok else "تنبيه")
            bot.send_message(call.message.chat.id, self._esc(msg_txt))
            self.show_customer_api_menu(call.message.chat.id, uid)

        @bot.callback_query_handler(func=lambda c: c.data == "cust_api_products")
        @self.safe_callback
        def _cust_api_products(call):
            uid = call.from_user.id
            bot.answer_callback_query(call.id)
            client = self.exported_api.get_client_by_telegram_user(uid)
            if not client:
                bot.send_message(call.message.chat.id, "⚠️ أنشئ مفتاح API أولاً لعرض المنتجات المصرح لك بها.")
                return
            catalog = self.exported_api.get_authorized_catalog(client)
            lines = ["📦 <b>المنتجات والباقات المتاحة للربط عبر API:</b>", "━━━━━━━━━━━━━━━━━━━"]
            if not catalog:
                lines.append("لا توجد منتجات مخصصة لحسابك حالياً.")
            for prod in catalog[:15]:
                lines.append(f"\n🔹 <b>{self._esc(prod['name'])}</b> (<code>product_id: {self._esc(prod['product_id'])}</code>)")
                for v in prod.get("variants", [])[:8]:
                    email_req = " | 📧 يتطلب إيميل" if v.get("requires_email") else ""
                    lines.append(
                        f"   • {self._esc(v['label'])} | <code>package_id: {self._esc(v['package_id'])}</code> "
                        f"| السعر: <b>{v['price']} {self._esc(v['currency'])}</b>{email_req}"
                    )
            bot.send_message(call.message.chat.id, "\n".join(lines))

        @bot.callback_query_handler(func=lambda c: c.data == "cust_api_balance")
        @self.safe_callback
        def _cust_api_balance(call):
            uid = call.from_user.id
            bot.answer_callback_query(call.id)
            client = self.exported_api.get_client_by_telegram_user(uid)
            if not client:
                bot.send_message(call.message.chat.id, "⚠️ لا يوجد لديك حساب API مسجل بعد.")
                return
            bot.send_message(
                call.message.chat.id,
                f"💰 <b>رصيد حساب API الخاص بك</b>\n"
                "━━━━━━━━━━━━━━━━━━━\n"
                f"💵 <b>الرصيد المتاح:</b> <b>{client['balance']} {self._esc(client['currency'])}</b>\n"
                f"🛡 <b>الحد الأدنى المطلوب للطلب:</b> {client.get('min_balance_required', 0)} {self._esc(client['currency'])}\n"
                f"🚦 <b>الحد اليومي للطلبات:</b> {client.get('daily_order_limit') or 'غير مقيد'}\n"
                f"🏷 <b>نسبة الخصم الخاصة:</b> {client.get('discount_percent') or 0}%",
            )

        @bot.callback_query_handler(func=lambda c: c.data == "cust_api_topup")
        @self.safe_callback
        def _cust_api_topup(call):
            uid = call.from_user.id
            bot.answer_callback_query(call.id)
            client = self.exported_api.get_client_by_telegram_user(uid)
            if not client:
                bot.send_message(call.message.chat.id, "⚠️ أنشئ حساب API أولاً قبل طلب شحن الرصيد.")
                return
            self.customer_api_states[uid] = {"action": "cust_api_topup_amount"}
            bot.send_message(
                call.message.chat.id,
                "💳 <b>شحن رصيد حساب API</b>\n\n"
                "أرسل <b>المبلغ المطلوب شحنه</b> بالأرقام (مثال: <code>500</code>)، أو /cancel للإلغاء:",
            )

        @bot.callback_query_handler(func=lambda c: c.data == "cust_api_orders")
        @self.safe_callback
        def _cust_api_orders(call):
            uid = call.from_user.id
            if call.message.chat.type != "private":
                bot.answer_callback_query(call.id, "افتح المحادثة الخاصة.", show_alert=True)
                return
            bot.answer_callback_query(call.id)
            client = self.exported_api.get_client_by_telegram_user(uid)
            if not client:
                bot.send_message(call.message.chat.id, "⚠️ لا يوجد لديك حساب API مسجل.")
                return
            orders = self.exported_api.get_client_orders(int(client["id"]), limit=12)
            markup = types.InlineKeyboardMarkup(row_width=1)
            lines = ["📜 <b>آخر طلبات API الخاصة بك:</b>", "━━━━━━━━━━━━━━━━━━━"]
            if not orders:
                lines.append("لا توجد طلبات مسجلة بعد.")
            for o in orders:
                st = ORDER_STATUS_AR.get(o["order_status"], o["order_status"])
                lines.append(f"• <code>#{o['order_ref']}</code> | {self._esc(o['local_product_key'])}/{self._esc(o['local_package_id'])} | {o['selling_price']} {self._esc(o['currency'])} | {st}")
                markup.add(types.InlineKeyboardButton(f"📦 {o['order_ref']}", callback_data=f"cust_api_detail_{o['id']}"))
            bot.send_message(call.message.chat.id, "\n".join(lines), reply_markup=markup)

        @bot.callback_query_handler(func=lambda c: c.data.startswith("cust_api_detail_"))
        @self.safe_callback
        def _cust_api_order_detail(call):
            if call.message.chat.type != "private":
                bot.answer_callback_query(call.id, "افتح المحادثة الخاصة.", show_alert=True)
                return
            client = self.exported_api.get_client_by_telegram_user(call.from_user.id)
            oid = call.data.removeprefix("cust_api_detail_")
            order = self.fulfillment.get_order(int(oid)) if oid.isdigit() else None
            if not client or not order or order.get("api_client_id") != client["id"]:
                bot.answer_callback_query(call.id, "الطلب غير متاح.", show_alert=True)
                return
            bot.answer_callback_query(call.id)
            public = self.exported_api.serialize_order_for_client(order)
            text = f"📦 <b>طلب {self._esc(public['order_id'])}</b>\nالحالة: {self._esc(public['status'])}"
            payload = public.get("delivery")
            if isinstance(payload, dict) and set(payload) == {"result"}:
                payload = payload["result"]
            delivery = self.fulfillment._delivery_text(payload)
            if delivery:
                rich = self.storage.get_meta(f"manual_delivery_html.{order['id']}")
                text += "\n\n📋 <b>بيانات التسليم:</b>\n" + (rich or f"<code>{self._esc(delivery)}</code>")
            markup = delivery_copy_markup(delivery) if delivery else None
            if markup is None:
                markup = types.InlineKeyboardMarkup()
            markup.add(types.InlineKeyboardButton("🔙 طلباتي", callback_data="cust_api_orders"))
            bot.send_message(call.message.chat.id, text, reply_markup=markup, protect_content=True)

        @bot.callback_query_handler(func=lambda c: c.data == "cust_api_txs")
        @self.safe_callback
        def _cust_api_txs(call):
            uid = call.from_user.id
            bot.answer_callback_query(call.id)
            client = self.exported_api.get_client_by_telegram_user(uid)
            if not client:
                bot.send_message(call.message.chat.id, "⚠️ لا يوجد لديك حساب API مسجل.")
                return
            txs = self.exported_api.get_client_transactions(int(client["id"]), limit=15)
            lines = ["🧾 <b>سجل معاملات رصيد API:</b>", "━━━━━━━━━━━━━━━━━━━"]
            if not txs:
                lines.append("لا توجد معاملات مسجلة بعد.")
            for t in txs:
                sign = f"+{t['amount']}" if float(t["amount"]) >= 0 else f"{t['amount']}"
                lines.append(f"• [{t['created_at'][:16]}] <b>{sign}</b> | {self._esc(t['description'])} (الرصيد: {t['balance_after']})")
            bot.send_message(call.message.chat.id, "\n".join(lines))

        @bot.callback_query_handler(func=lambda c: c.data == "cust_api_docs")
        @self.safe_callback
        def _cust_api_docs(call):
            bot.answer_callback_query(call.id)
            bot.send_message(
                call.message.chat.id,
                "📖 <b>شرح طريقة الربط عبر Export API (/api/v1)</b>\n"
                "━━━━━━━━━━━━━━━━━━━\n"
                "1️⃣ أرسل مفتاحك في الترويسة:\n"
                "<code>Authorization: Bearer YOUR_API_KEY</code>\n\n"
                "2️⃣ نقاط النهاية المتاحة:\n"
                "• <code>GET /api/v1/products</code> — عرض المنتجات المصرح بها\n"
                "• <code>GET /api/v1/products/{product_id}</code> — تفاصيل منتج\n"
                "• <code>GET /api/v1/balance</code> — رصيد حسابك\n"
                "• <code>POST /api/v1/orders</code> — تنفيذ طلب (مع ترويسة <code>Idempotency-Key</code>)\n"
                "• <code>GET /api/v1/orders/{order_id}</code> — حالة وبيانات تسليم الطلب\n\n"
                "3️⃣ مثال جسم طلب الشراء (JSON):\n"
                "<code>{\"product_id\":\"canva\",\"package_id\":\"canva_1y\",\"quantity\":1,\"customer_email\":\"user@example.com\"}</code>\n\n"
                "💡 يعمل الـ API مع أي بوت تيليجرام أو موقع ويب أو تطبيق برمجي بخصم ذري آمن من رصيدك.",
            )

        # ---- Admin Central Supplier Wallet Callbacks ----
        @bot.callback_query_handler(func=lambda c: c.data == "ext_adm_cw_menu")
        @self.safe_callback
        def _adm_cw_menu(call):
            if self._deny_non_admin(call):
                return
            bot.answer_callback_query(call.id)
            self.show_central_wallet_menu(call)

        @bot.callback_query_handler(func=lambda c: c.data == "ext_adm_cw_tog_auto")
        @self.safe_callback
        def _adm_cw_tog_auto(call):
            if self._deny_non_admin(call):
                return
            w = self.central_wallet.get_wallet()
            self.central_wallet.update_settings({"auto_funding_enabled": 0 if w["auto_funding_enabled"] else 1}, actor_id=call.from_user.id)
            bot.answer_callback_query(call.id, "تم تحديث وضع التمويل التلقائي.")
            self.show_central_wallet_menu(call)

        @bot.callback_query_handler(func=lambda c: c.data == "ext_adm_cw_adj")
        @self.safe_callback
        def _adm_cw_adj(call):
            if self._deny_non_admin(call):
                return
            bot.answer_callback_query(call.id)
            self.admin_states[call.from_user.id] = {"action": "ext_cw_adj"}
            bot.send_message(
                call.message.chat.id,
                "💰 <b>تعديل رصيد المحفظة المركزية</b>\n\n"
                "أرسل: <code>المبلغ | النوع(accounting/actual/both) | الوصف</code>\n"
                "مثال إيداع فعلي ومحاسبي: <code>5000 | both | إيداع رأس مال الموردين</code>\n"
                "أو بالسالب للخصم، أو /cancel للإلغاء:",
            )

        @bot.callback_query_handler(func=lambda c: c.data == "ext_adm_cw_limits")
        @self.safe_callback
        def _adm_cw_limits(call):
            if self._deny_non_admin(call):
                return
            bot.answer_callback_query(call.id)
            self.admin_states[call.from_user.id] = {"action": "ext_cw_limits"}
            bot.send_message(
                call.message.chat.id,
                "⚙️ <b>ضبط حدود الإنفاق والربح للمحفظة المركزية</b>\n\n"
                "أرسل: <code>الحد_اليومي_للإنفاق | أقصى_شحن_تلقائي | أقل_هامش_ربح</code>\n"
                "مثال: <code>10000 | 2000 | 30</code> (0 = غير مقيد) أو /cancel:",
            )

        @bot.callback_query_handler(func=lambda c: c.data == "ext_adm_cw_sups")
        @self.safe_callback
        def _adm_cw_sups(call):
            if self._deny_non_admin(call):
                return
            bot.answer_callback_query(call.id)
            self.show_central_wallet_suppliers(call)

        @bot.callback_query_handler(func=lambda c: c.data.startswith("ext_adm_cw_sup_"))
        @self.safe_callback
        def _adm_cw_sup_cfg(call):
            if self._deny_non_admin(call):
                return
            sid = int(call.data.replace("ext_adm_cw_sup_", ""))
            bot.answer_callback_query(call.id)
            self.admin_states[call.from_user.id] = {"action": "ext_cw_sup_cfg", "supplier_id": sid}
            bot.send_message(
                call.message.chat.id,
                f"⚙️ <b>ضبط سياسة تمويل المورد #{sid}</b>\n\n"
                "أرسل: <code>الطريقة(prepaid_balance/auto_per_order/auto_topup/manual) | السماح_بالتلقائي(0/1) | أقصى_شحن_تلقائي | الحد_اليومي</code>\n"
                "مثال: <code>prepaid_balance | 0 | 1000 | 5000</code>",
            )

        @bot.callback_query_handler(func=lambda c: c.data.startswith("ext_adm_cw_txs_"))
        @self.safe_callback
        def _adm_cw_txs(call):
            if self._deny_non_admin(call):
                return
            page = int(call.data.replace("ext_adm_cw_txs_", ""))
            bot.answer_callback_query(call.id)
            txs = self.central_wallet.get_transactions(limit=10, offset=page * 10)
            lines = ["🧾 <b>سجل معاملات المحفظة المركزية</b>", "━━━━━━━━━━━━━━━━━━━"]
            if not txs:
                lines.append("لا توجد معاملات بعد.")
            for t in txs:
                lines.append(
                    f"• [{t['created_at'][:16]}] <b>{t['amount']}</b> ({t['balance_bucket']}) "
                    f"| {self._esc(t['description'])} | فعلي:{t['actual_after']}"
                )
            markup = types.InlineKeyboardMarkup(row_width=2)
            nav = []
            if page > 0:
                nav.append(types.InlineKeyboardButton("⬅️ السابق", callback_data=f"ext_adm_cw_txs_{page - 1}"))
            if len(txs) == 10:
                nav.append(types.InlineKeyboardButton("➡️ التالي", callback_data=f"ext_adm_cw_txs_{page + 1}"))
            if nav:
                markup.row(*nav)
            markup.add(types.InlineKeyboardButton("🔙 رجوع للمحفظة المركزية", callback_data="ext_adm_cw_menu"))
            self.safe_edit(call, "\n".join(lines), reply_markup=markup)

        # ---- Admin API Controls & Topup / Registration Approvals ----
        @bot.callback_query_handler(func=lambda c: c.data == "ext_adm_api_ctrl")
        @self.safe_callback
        def _adm_api_ctrl(call):
            if self._deny_non_admin(call):
                return
            bot.answer_callback_query(call.id)
            self.show_admin_api_controls(call)

        @bot.callback_query_handler(func=lambda c: c.data == "ext_adm_ctrl_tog_self")
        @self.safe_callback
        def _adm_ctrl_tog_self(call):
            if self._deny_non_admin(call):
                return
            ctrl = self.exported_api.get_api_controls()
            self.exported_api.update_api_controls(self_service_api_enabled=not ctrl["self_service_api_enabled"], actor_id=call.from_user.id)
            bot.answer_callback_query(call.id, "تم التحديث.")
            self.show_admin_api_controls(call)

        @bot.callback_query_handler(func=lambda c: c.data == "ext_adm_ctrl_tog_mode")
        @self.safe_callback
        def _adm_ctrl_tog_mode(call):
            if self._deny_non_admin(call):
                return
            ctrl = self.exported_api.get_api_controls()
            new_mode = "manual" if ctrl["self_service_api_approval_mode"] == "auto" else "auto"
            self.exported_api.update_api_controls(approval_mode=new_mode, actor_id=call.from_user.id)
            bot.answer_callback_query(call.id, "تم تبديل وضع الموافقة.")
            self.show_admin_api_controls(call)

        @bot.callback_query_handler(func=lambda c: c.data == "ext_adm_ctrl_pend_cli")
        @self.safe_callback
        def _adm_ctrl_pend_cli(call):
            if self._deny_non_admin(call):
                return
            bot.answer_callback_query(call.id)
            pending = self.exported_api.list_pending_clients()
            lines = ["⏳ <b>طلبات التسجيل الذاتي المعلقة:</b>"]
            markup = types.InlineKeyboardMarkup(row_width=2)
            if not pending:
                lines.append("لا توجد طلبات معلقة.")
            for p in pending[:10]:
                lines.append(f"• #{p['id']} {self._esc(p['client_name'])} (TG: <code>{p.get('telegram_user_id')}</code>)")
                markup.add(
                    types.InlineKeyboardButton(f"✅ موافقة #{p['id']}", callback_data=f"ext_adm_ctrl_appcli_{p['id']}"),
                    types.InlineKeyboardButton(f"⛔ رفض/تعليق #{p['id']}", callback_data=f"ext_adm_ctrl_suspcli_{p['id']}"),
                )
            markup.add(types.InlineKeyboardButton("🔙 رجوع", callback_data="ext_adm_api_ctrl"))
            self.safe_edit(call, "\n".join(lines), reply_markup=markup)

        @bot.callback_query_handler(func=lambda c: c.data.startswith("ext_adm_ctrl_appcli_"))
        @self.safe_callback
        def _adm_ctrl_appcli(call):
            if self._deny_non_admin(call):
                return
            cid = int(call.data.replace("ext_adm_ctrl_appcli_", ""))
            self.exported_api.approve_client(cid, actor_id=call.from_user.id)
            bot.answer_callback_query(call.id, "تمت الموافقة وإرسال المفتاح للعميل.")
            _adm_ctrl_pend_cli(call)

        @bot.callback_query_handler(func=lambda c: c.data.startswith("ext_adm_ctrl_suspcli_"))
        @self.safe_callback
        def _adm_ctrl_suspcli(call):
            if self._deny_non_admin(call):
                return
            cid = int(call.data.replace("ext_adm_ctrl_suspcli_", ""))
            self.exported_api.suspend_client(cid, actor_id=call.from_user.id)
            bot.answer_callback_query(call.id, "تم رفض/تعليق الحساب.")
            _adm_ctrl_pend_cli(call)

        @bot.callback_query_handler(func=lambda c: c.data == "ext_adm_ctrl_pend_top")
        @self.safe_callback
        def _adm_ctrl_pend_top(call):
            if self._deny_non_admin(call):
                return
            bot.answer_callback_query(call.id)
            pending = self.exported_api.list_pending_topups()
            lines = ["💳 <b>طلبات شحن رصيد API المعلقة:</b>"]
            markup = types.InlineKeyboardMarkup(row_width=2)
            if not pending:
                lines.append("لا توجد طلبات شحن معلقة.")
            for p in pending[:10]:
                lines.append(f"• <code>{p['request_ref']}</code> | {self._esc(p['client_name'])} | {p['amount']} {p['currency']}")
                markup.add(
                    types.InlineKeyboardButton(f"✅ اعتماد {p['request_ref']}", callback_data=f"ext_adm_top_app_{p['id']}"),
                    types.InlineKeyboardButton(f"❌ رفض {p['request_ref']}", callback_data=f"ext_adm_top_rej_{p['id']}"),
                )
            markup.add(types.InlineKeyboardButton("🔙 رجوع", callback_data="ext_adm_api_ctrl"))
            self.safe_edit(call, "\n".join(lines), reply_markup=markup)

        @bot.callback_query_handler(func=lambda c: c.data.startswith("ext_adm_top_app_"))
        @self.safe_callback
        def _adm_top_app(call):
            if self._deny_non_admin(call):
                return
            tid = int(call.data.replace("ext_adm_top_app_", ""))
            ok, msg_txt, updated = self.exported_api.approve_topup_request(tid, call.from_user.id)
            if ok and updated and self.announce_topup_fn:
                try:
                    self.announce_topup_fn(updated)
                except Exception:
                    logging.getLogger(__name__).exception("Public top-up announcement failed safely.")
            bot.answer_callback_query(call.id, msg_txt[:180], show_alert=True)

        @bot.callback_query_handler(func=lambda c: c.data.startswith("ext_adm_top_rej_"))
        @self.safe_callback
        def _adm_top_rej(call):
            if self._deny_non_admin(call):
                return
            tid = int(call.data.replace("ext_adm_top_rej_", ""))
            ok, msg_txt = self.exported_api.reject_topup_request(tid, call.from_user.id)
            bot.answer_callback_query(call.id, msg_txt[:180], show_alert=True)

        @bot.callback_query_handler(func=lambda c: c.data.startswith("ext_adm_cli_lim_"))
        @self.safe_callback
        def _adm_cli_lim(call):
            if self._deny_non_admin(call):
                return
            cid = int(call.data.replace("ext_adm_cli_lim_", ""))
            bot.answer_callback_query(call.id)
            self.admin_states[call.from_user.id] = {"action": "ext_cli_limits", "client_id": cid}
            bot.send_message(
                call.message.chat.id,
                f"⚙️ <b>ضبط حدود وخصم عميل API #{cid}</b>\n\n"
                "أرسل: <code>أدنى_رصيد_مطلوب | حد_الطلبات_اليومي | نسبة_الخصم_% | حد_الدقيقة</code>\n"
                "مثال: <code>50 | 100 | 10 | 60</code> (0 = غير مقيد) أو /cancel:",
            )

        @bot.callback_query_handler(func=lambda c: c.data.startswith("ext_adm_cli_susp_"))
        @self.safe_callback
        def _adm_cli_susp(call):
            if self._deny_non_admin(call):
                return
            cid = int(call.data.replace("ext_adm_cli_susp_", ""))
            c = self.exported_api.get_client(cid)
            if c:
                if c.get("approval_status") == "suspended":
                    self.exported_api.unsuspend_client(cid, actor_id=call.from_user.id)
                    bot.answer_callback_query(call.id, "تم إلغاء تعليق العميل.")
                else:
                    self.exported_api.suspend_client(cid, actor_id=call.from_user.id)
                    bot.answer_callback_query(call.id, "تم تعليق العميل.")
            self.show_client_detail(call, cid)

    # ------------------------------------------------------------------
    # Admin Multi-Step Text Input Handler (delegated from main.py)
    # ------------------------------------------------------------------
    def handle_admin_text_state(self, message: Any) -> bool:
        admin_id = message.from_user.id
        if not self.is_admin_fn(admin_id):
            return False
        state = self.admin_states.get(admin_id)
        if not state or not str(state.get("action", "")).startswith("ext_"):
            return False

        action = state["action"]
        text = (message.text or "").strip()

        if action in ("ext_message_edit", "ext_message_preview"):
            key = state["key"]
            try:
                preview = self.messages.preview(key, text)
            except ValueError:
                self.bot.reply_to(message, "صيغة القالب غير صالحة. راجع المتغيرات وطول النص ثم أعد المحاولة.")
                return True
            self.admin_states[admin_id] = {"action": "ext_message_preview", "key": key, "template": text}
            markup = types.InlineKeyboardMarkup().add(
                types.InlineKeyboardButton("✅ حفظ", callback_data=f"ext_msg_save_{key}"),
                types.InlineKeyboardButton("إلغاء", callback_data=f"ext_msg_view_{key}"),
            )
            self.bot.reply_to(message, "<b>معاينة ببيانات وهمية</b>\n\n" + preview, reply_markup=markup)
            return True

        if action in ("ext_campaign_field", "ext_campaign_confirm"):
            field, sep, candidate = text.partition("|")
            field, candidate = field.strip(), candidate.strip()
            cid = state["campaign_id"]
            campaign = self.referrals.get_campaign(cid)
            if not sep or campaign is None:
                self.bot.reply_to(message, "أرسل الحقل ثم | ثم القيمة.")
                return True
            try:
                typed = field in {"required_referrals", "max_total_claims", "max_claims_per_user", "repeatable", "enabled"}
                value = json.loads(candidate) if typed else candidate
                value = self.referrals.validate_campaign_edit(campaign, field, value)
            except ValueError as exc:
                self.bot.reply_to(message, self._esc(str(exc)))
                return True
            current = (self.referrals.campaign_copy(cid) if field in CAMPAIGN_COPY_FIELDS else campaign).get(field)
            state.update(action="ext_campaign_confirm", field=field, value=value)
            warning = "\n⚠️ هذا الإعداد قد يغيّر أهلية المطالبات المقبلة." if field in CAMPAIGN_SETTINGS_FIELDS - {"name", "description"} else ""
            markup = types.InlineKeyboardMarkup().add(
                types.InlineKeyboardButton("✅ حفظ", callback_data=f"ext_adm_campaign_save_{cid}"),
                types.InlineKeyboardButton("إلغاء", callback_data=f"ext_adm_campaign_cancel_{cid}"),
            )
            self.bot.reply_to(
                message, f"<b>{self._esc(field)}</b>\nالحالي: {self._esc(current)}\nالمقترح: {self._esc(value)}{warning}",
                reply_markup=markup,
            )
            return True

        if action == "ext_sup_add_name":
            self.admin_states[admin_id] = {"action": "ext_sup_add_config", "name": text}
            self.bot.reply_to(
                message,
                "أرسل الآن إعدادات المورد بصيغة JSON أو سطر واحد:\n"
                "<code>base_url | auth_type(bearer/header_key/query_key/basic/none) | api_secret | payment_model(prepaid_wallet/pay_per_order/postpaid) | create_order_path | balance_path_or_none</code>\n\n"
                "مثال:\n<code>https://api.supplier.example | bearer | secret_token | prepaid_wallet | /v1/orders | /v1/balance</code>",
            )
            return True

        if action == "ext_sup_add_config":
            name = state.get("name", "مورد")
            self.admin_states.pop(admin_id, None)
            try:
                if text.startswith("{"):
                    cfg = json.loads(text)
                    sid = self.fulfillment.create_supplier(name=name, actor_id=admin_id, **cfg)
                else:
                    parts = [p.strip() for p in text.split("|")]
                    if len(parts) < 5:
                        raise ValueError("يرجى إرسال 5 حقول على الأقل مفصولة بـ | أو إرسال JSON صحيح.")
                    base_url, auth_type, api_secret, pay_model, order_path = parts[:5]
                    bal_path = parts[5] if len(parts) > 5 and parts[5].lower() != "none" else ""
                    endpoints: Dict[str, Any] = {"create_order": {"method": "POST", "path": order_path}}
                    if bal_path:
                        endpoints["balance"] = {"method": "GET", "path": bal_path}
                    sid = self.fulfillment.create_supplier(
                        name=name,
                        base_url=base_url,
                        auth_type=auth_type,
                        api_secret=api_secret,
                        payment_model=pay_model,
                        endpoints=endpoints,
                        actor_id=admin_id,
                    )
                self.bot.reply_to(message, f"✅ تم إضافة المورد <b>{self._esc(name)}</b> بنجاح (رقم #{sid}). يمكنك الآن اختباره من قائمة الموردين.")
            except Exception as exc:
                self.bot.reply_to(message, f"❌ تعذر إضافة المورد: {self._esc(redact_secrets(str(exc)))}")
            return True

        if action == "ext_sup_edit_json":
            sid = state["supplier_id"]
            self.admin_states.pop(admin_id, None)
            try:
                fields = json.loads(text)
                if not isinstance(fields, dict):
                    raise ValueError("يجب إرسال JSON Object.")
                self.fulfillment.update_supplier(sid, fields, actor_id=admin_id)
                self.bot.reply_to(message, f"✅ تم تحديث إعدادات المورد #{sid} بنجاح.")
            except Exception as exc:
                self.bot.reply_to(message, f"❌ خطأ في التحديث: {self._esc(redact_secrets(str(exc)))}")
            return True

        if action == "ext_sup_thresh":
            sid = state["supplier_id"]
            self.admin_states.pop(admin_id, None)
            try:
                val = float(text)
                self.fulfillment.update_supplier(sid, {"low_balance_threshold": val}, actor_id=admin_id)
                self.bot.reply_to(message, f"✅ تم ضبط حد التنبيه للمورد #{sid} إلى {val}.")
            except ValueError:
                self.bot.reply_to(message, "⚠️ أدخل رقماً صحيحاً.")
            return True

        if action == "ext_sup_topup_amt":
            sid = state["supplier_id"]
            self.admin_states.pop(admin_id, None)
            try:
                amt = float(text)
                if amt <= 0:
                    raise ValueError()
                markup = types.InlineKeyboardMarkup(row_width=2)
                markup.add(
                    types.InlineKeyboardButton(f"✅ تأكيد شحن {amt}", callback_data=f"ext_adm_sup_topup_exec_{sid}_{amt}"),
                    types.InlineKeyboardButton("❌ إلغاء", callback_data=f"ext_adm_sup_bal_{sid}"),
                )
                self.bot.reply_to(message, f"⚠️ هل تؤكد إرسال طلب شحن بمبلغ <b>{amt}</b> للمورد #{sid}؟", reply_markup=markup)
            except ValueError:
                self.bot.reply_to(message, "⚠️ أدخل مبلغاً موجباً صحيحاً.")
            return True

        if action == "ext_map_add_ext":
            sid = state["supplier_id"]
            if text.lower().startswith("search:"):
                q = text.split(":", 1)[1].strip()
                res = self.fulfillment.discover_supplier_products(sid, search=q)
                if not res.get("ok"):
                    self.bot.reply_to(message, f"⚠️ {self._esc(res.get('message'))}")
                    return True
                lines = [f"🔍 <b>نتائج البحث ({len(res['items'])}):</b>"]
                for it in res["items"][:15]:
                    lines.append(f"• <code>{self._esc(it['id'])}</code> — {self._esc(it['name'])} ({it.get('price')})")
                lines.append("\nأرسل الآن: <code>نوع_المعرف | القيمة | التكلفة</code>")
                self.bot.reply_to(message, "\n".join(lines))
                return True

            parts = [p.strip() for p in text.split("|")]
            if len(parts) < 3:
                self.bot.reply_to(message, "⚠️ التنسيق: <code>نوع_المعرف | القيمة | التكلفة</code>")
                return True
            sel_type, sel_val, cost_str = parts[:3]
            try:
                sup_cost = float(cost_str)
            except ValueError:
                self.bot.reply_to(message, "⚠️ التكلفة يجب أن تكون رقماً.")
                return True

            self.admin_states[admin_id] = {
                "action": "ext_map_add_local",
                "supplier_id": sid,
                "selector_type": sel_type,
                "selector_value": sel_val,
                "supplier_cost": sup_cost,
            }
            store = self.get_store_data_fn() or {}
            sample_keys = "\n".join(f"• <code>{k}</code>: {', '.join(p['id'] for p in v.get('packages', [])[:5])}" for k, v in list(store.items())[:12])
            self.bot.reply_to(
                message,
                "🔗 <b>خطوة 3: تحديد المنتج والباقة المحلية</b>\n\n"
                f"{sample_keys}\n\n"
                "أرسل: <code>مفتاح_المنتج_المحلي | معرف_الباقة | أقصى_تكلفة_أو_none | أقل_ربح_أو_none | الأولوية</code>\n"
                "أقل ربح افتراضي للربط الجديد: 50 ج.\n"
                "مثال: <code>canva | canva_1y | 450 | 80 | 1</code>",
            )
            return True

        if action == "ext_map_add_local":
            self.admin_states.pop(admin_id, None)
            parts = [p.strip() for p in text.split("|")]
            if len(parts) < 2:
                self.bot.reply_to(message, "⚠️ أرسل على الأقل: <code>مفتاح_المنتج | معرف_الباقة</code>")
                return True
            prod_key, pkg_id = parts[0], parts[1]
            try:
                max_cost = None if (len(parts) < 3 or parts[2].lower() == "none") else float(parts[2])
                min_profit = DEFAULT_MAPPING_MIN_PROFIT
                if len(parts) >= 4 and parts[3]:
                    min_profit = None if parts[3].lower() == "none" else float(parts[3])
            except ValueError:
                self.bot.reply_to(message, "⚠️ قيم التكلفة والربح يجب أن تكون أرقاماً صحيحة أو none.")
                return True
            prio = int(parts[4]) if len(parts) >= 5 and parts[4].isdigit() else 10
            store = self.get_store_data_fn() or {}
            prod = store.get(prod_key)
            if not prod or not any(p.get("id") == pkg_id for p in prod.get("packages", [])):
                self.bot.reply_to(message, "⚠️ المنتج أو الباقة المحلية غير موجودة في store_data.json.")
                return True
            mid = self.fulfillment.create_mapping(
                supplier_id=state["supplier_id"],
                local_product_key=prod_key,
                local_package_id=pkg_id,
                selector_type=state["selector_type"],
                external_selector_value=state["selector_value"],
                supplier_cost=state["supplier_cost"],
                max_acceptable_cost=max_cost,
                min_profit=min_profit,
                priority=prio,
                actor_id=admin_id,
            )
            self.bot.reply_to(message, f"✅ تم ربط المنتج المحلي بنجاح (ربط #{mid}) دون تعديل أي بيانات محلية.")
            return True

        if action == "ext_map_edit_priority":
            mid = state["mapping_id"]
            try:
                rank = self.fulfillment._validated_priority(text)
                if not self.fulfillment.update_mapping(mid, {"priority": rank}, actor_id=admin_id):
                    self.admin_states.pop(admin_id, None)
                    self.bot.reply_to(message, "الربط غير موجود.")
                    return True
            except ValueError as exc:
                self.bot.reply_to(message, self._esc(str(exc)))
                return True
            self.admin_states.pop(admin_id, None)
            m = self.fulfillment.get_mapping(mid)
            siblings = self.fulfillment.list_mappings(local_product_key=m["local_product_key"], local_package_id=m["local_package_id"]) if m else []
            ranks = "\n".join(f"• {self._esc(row['supplier_name'])}: {row['priority']}" for row in siblings)
            markup = types.InlineKeyboardMarkup().add(types.InlineKeyboardButton("🔙 تفاصيل الربط", callback_data=f"ext_adm_map_view_{mid}"))
            self.bot.reply_to(message, f"✅ تم حفظ الأولوية: <b>{rank}</b>\n\nالترتيب الحالي:\n{ranks}", reply_markup=markup)
            return True

        if action == "ext_map_edit_cost":
            mid = state["mapping_id"]
            self.admin_states.pop(admin_id, None)
            parts = [p.strip() for p in text.split("|")]
            if len(parts) < 4:
                self.bot.reply_to(message, "⚠️ الصيغة المطلوبة: <code>التكلفة | أقصى_تكلفة | أقل_ربح | الأولوية</code>")
                return True
            try:
                updates = {
                    "supplier_cost": float(parts[0]),
                    "max_acceptable_cost": None if parts[1].lower() == "none" else float(parts[1]),
                    "min_profit": None if parts[2].lower() == "none" else float(parts[2]),
                    "priority": int(parts[3]),
                }
                self.fulfillment.update_mapping(mid, updates, actor_id=admin_id)
                self.bot.reply_to(message, f"✅ تم تحديث حدود وتكلفة الربط #{mid} بنجاح.")
            except ValueError:
                self.bot.reply_to(message, "⚠️ قيم رقمية غير صالحة.")
            return True

        if action == "ext_cli_add":
            self.admin_states.pop(admin_id, None)
            parts = [p.strip() for p in text.split("|")]
            if len(parts) < 4:
                self.bot.reply_to(message, "⚠️ الصيغة: <code>الاسم | معرف_التاجر_أو_none | السياسة | الرصيد | الحد_بالدقيقة</code>")
                return True
            try:
                cname = parts[0]
                reseller_uid = int(parts[1]) if parts[1].lower() != "none" and parts[1].isdigit() else None
                policy = parts[2]
                bal = float(parts[3])
                rate = int(parts[4]) if len(parts) >= 5 and parts[4].isdigit() else 60
                created = self.exported_api.create_client(
                    client_name=cname,
                    reseller_user_id=reseller_uid,
                    payment_policy=policy,
                    initial_balance=bal,
                    rate_limit_per_min=rate,
                    actor_id=admin_id,
                )
                self.bot.reply_to(
                    message,
                    f"✅ <b>تم إنشاء عميل API جديد (#{created['client_id']})</b>\n\n"
                    f"🔑 <b>مفتاح الـ API (يظهر مرة واحدة فقط الآن):</b>\n"
                    f"<code>{self._esc(created['api_key'])}</code>\n\n"
                    "⚠️ انسخه واحفظه في مكان آمن. لا تنسَ ضبط صلاحيات المنتجات المسموحة للعميل.",
                )
            except Exception as exc:
                self.bot.reply_to(message, f"❌ تعذر الإنشاء: {self._esc(str(exc))}")
            return True

        if action == "ext_cli_bal":
            cid = state["client_id"]
            self.admin_states.pop(admin_id, None)
            try:
                amt = float(text)
                ok, new_bal, msg_txt = self.exported_api.adjust_client_balance(
                    cid, amt, "admin_adjust", f"تعديل إداري بواسطة {admin_id}", actor_id=admin_id
                )
                self.bot.reply_to(message, f"{'✅' if ok else '❌'} {msg_txt} (الرصيد الجديد: {new_bal})")
            except ValueError:
                self.bot.reply_to(message, "⚠️ أدخل رقماً صحيحاً.")
            return True

        if action == "ext_cli_perm":
            cid = state["client_id"]
            self.admin_states.pop(admin_id, None)
            if text.upper() == "ALL:ON":
                self.exported_api.update_client_settings(cid, {"allow_all_products": 1}, actor_id=admin_id)
                self.bot.reply_to(message, "✅ تم تفعيل صلاحية الوصول لجميع المنتجات.")
                return True
            if text.upper() == "ALL:OFF":
                self.exported_api.update_client_settings(cid, {"allow_all_products": 0}, actor_id=admin_id)
                self.bot.reply_to(message, "✅ تم تقييد الوصول بالمنتجات المحددة فقط.")
                return True
            parts = [p.strip() for p in text.split("|")]
            if len(parts) < 2:
                self.bot.reply_to(message, "⚠️ الصيغة: <code>المنتج | الباقة_أو_* | السعر_الخاص_أو_none</code>")
                return True
            try:
                custom_p = None if (len(parts) < 3 or parts[2].lower() == "none") else float(parts[2])
            except ValueError:
                self.bot.reply_to(message, "⚠️ السعر الخاص يجب أن يكون رقماً أو none.")
                return True
            self.exported_api.set_product_permission(
                client_id=cid,
                local_product_key=parts[0],
                local_package_id=parts[1],
                custom_price=custom_p,
                enabled=True,
                actor_id=admin_id,
            )
            self.bot.reply_to(message, "✅ تم حفظ صلاحية المنتج للعميل بنجاح.")
            return True

        if action == "ext_ord_manual":
            oid = state["order_id"]
            self.admin_states.pop(admin_id, None)
            res = self.fulfillment.admin_resolve_manual_delivery(oid, admin_id, text, delivery_html=capture(message))
            self.bot.reply_to(message, f"✅ {res.get('message', '')}")
            return True

        if action == "ext_camp_add":
            self.admin_states.pop(admin_id, None)
            parts = [p.strip() for p in text.split("|")]
            if len(parts) < 6:
                self.bot.reply_to(message, "⚠️ يرجى إرسال الحقول المفصولة بـ | حسب الصيغة الموضحة.")
                return True
            try:
                name = parts[0]
                req_refs = int(parts[1])
                rtype = parts[2]
                prod_key = "" if parts[3].lower() == "none" else parts[3]
                pkg_id = "" if parts[4].lower() == "none" else parts[4]
                val = float(parts[5])
                elig = parts[6] if len(parts) >= 7 else "start"
                cid = self.referrals.create_campaign(
                    name=name,
                    required_referrals=req_refs,
                    reward_type=rtype,
                    target_product_key=prod_key,
                    target_package_id=pkg_id,
                    fixed_discount=val if rtype == "fixed_discount" else 0.0,
                    percentage_discount=val if rtype == "percentage_discount" else 0.0,
                    wallet_credit_amount=val if rtype == "wallet_credit" else 0.0,
                    eligibility_mode=elig,
                    created_by=admin_id,
                )
                self.bot.reply_to(message, f"✅ تم إنشاء حملة الإحالات <b>{self._esc(name)}</b> بنجاح (رقم #{cid}).")
            except Exception as exc:
                self.bot.reply_to(message, f"❌ تعذر إنشاء الحملة: {self._esc(str(exc))}")
            return True

        if action == "ext_ref_claim_deliver":
            clm_id = state["claim_id"]
            note = "" if text.lower() == "/skip" else text
            try:
                ok, msg_txt = self.referrals.admin_approve_claim(clm_id, admin_id, delivery_note=note, delivery_html=capture(message) if note else None)
            except Exception:
                logging.getLogger(__name__).exception("Referral claim approval failed: %s", clm_id)
                self.bot.reply_to(message, "⚠️ تعذّر تأكيد نتيجة الاعتماد. راجع حالة المطالبة أو حاول مرة أخرى.")
                return True
            self.admin_states.pop(admin_id, None)
            self.bot.reply_to(message, f"{'✅' if ok else '❌'} {msg_txt}")
            return True

        if action == "ext_cw_adj":
            self.admin_states.pop(admin_id, None)
            parts = [p.strip() for p in text.split("|")]
            if len(parts) < 2:
                self.bot.reply_to(message, "⚠️ الصيغة: <code>المبلغ | النوع(accounting/actual/both) | الوصف</code>")
                return True
            try:
                amt = float(parts[0])
                bucket = parts[1].lower()
                desc = parts[2] if len(parts) >= 3 else "تعديل إداري للمحفظة المركزية"
                ok, w, msg_txt = self.central_wallet.adjust_balance(
                    amount=amt, bucket=bucket, trans_type="admin_adjustment", description=desc, actor_id=admin_id
                )
                self.bot.reply_to(
                    message,
                    f"{'✅' if ok else '❌'} {msg_txt}\n📒 المحاسبي: {w['accounting_balance']} | 💵 الفعلي: {w['actual_available_funds']}",
                )
            except ValueError:
                self.bot.reply_to(message, "⚠️ المبلغ يجب أن يكون رقماً.")
            return True

        if action == "ext_cw_limits":
            self.admin_states.pop(admin_id, None)
            parts = [p.strip() for p in text.split("|")]
            if len(parts) < 3:
                self.bot.reply_to(message, "⚠️ الصيغة: <code>الحد_اليومي | أقصى_شحن_تلقائي | أقل_هامش_ربح</code>")
                return True
            try:
                w = self.central_wallet.update_settings(
                    {
                        "daily_spend_limit": float(parts[0]),
                        "max_auto_topup_amount": float(parts[1]),
                        "min_profit_margin": float(parts[2]),
                    },
                    actor_id=admin_id,
                )
                self.bot.reply_to(
                    message,
                    f"✅ تم تحديث حدود المحفظة المركزية:\n"
                    f"📉 حد يومي: {w['daily_spend_limit']} | 🔝 أقصى شحن: {w['max_auto_topup_amount']} | 📊 أقل ربح: {w['min_profit_margin']}",
                )
            except ValueError:
                self.bot.reply_to(message, "⚠️ القيم يجب أن تكون أرقاماً.")
            return True

        if action == "ext_cw_sup_cfg":
            sid = state["supplier_id"]
            self.admin_states.pop(admin_id, None)
            parts = [p.strip() for p in text.split("|")]
            if len(parts) < 4:
                self.bot.reply_to(message, "⚠️ الصيغة: <code>الطريقة | السماح_بالتلقائي(0/1) | أقصى_شحن | الحد_اليومي</code>")
                return True
            try:
                self.fulfillment.update_supplier(
                    sid,
                    {
                        "funding_mode": parts[0],
                        "auto_funding_allowed": parts[1] == "1",
                        "max_auto_topup": float(parts[2]),
                        "daily_spend_limit": float(parts[3]),
                    },
                    actor_id=admin_id,
                )
                self.bot.reply_to(message, f"✅ تم تحديث سياسة تمويل المورد #{sid} بنجاح.")
            except ValueError:
                self.bot.reply_to(message, "⚠️ القيم الرقمية غير صالحة.")
            return True

        if action == "ext_cli_limits":
            cid = state["client_id"]
            self.admin_states.pop(admin_id, None)
            parts = [p.strip() for p in text.split("|")]
            if len(parts) < 4:
                self.bot.reply_to(message, "⚠️ الصيغة: <code>أدنى_رصيد | الحد_اليومي | نسبة_الخصم | حد_الدقيقة</code>")
                return True
            try:
                self.exported_api.update_client_settings(
                    cid,
                    {
                        "min_balance_required": float(parts[0]),
                        "daily_order_limit": int(parts[1]),
                        "discount_percent": float(parts[2]),
                        "rate_limit_per_min": max(1, int(parts[3])),
                    },
                    actor_id=admin_id,
                )
                self.bot.reply_to(message, f"✅ تم تحديث حدود وخصم عميل API #{cid} بنجاح.")
            except ValueError:
                self.bot.reply_to(message, "⚠️ القيم الرقمية غير صالحة.")
            return True

        return False

    # ------------------------------------------------------------------
    # Customer API Top-Up Text & Photo Handlers (delegated from main.py)
    # ------------------------------------------------------------------
    def handle_customer_text_state(self, message: Any, vodafone_cash: str = "") -> bool:
        uid = message.from_user.id
        st = self.customer_api_states.get(uid)
        if not st:
            return False
        text = (message.text or "").strip()
        if text.startswith("/cancel"):
            self.customer_api_states.pop(uid, None)
            self.bot.reply_to(message, "❌ تم إلغاء طلب شحن رصيد API.")
            return True
        if st.get("action") == "cust_api_topup_amount":
            try:
                amt = float(text.translate(str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")))
            except ValueError:
                self.bot.reply_to(message, "⚠️ أدخل مبلغاً رقمياً صحيحاً (أو /cancel للإلغاء):")
                return True
            ok, msg_txt, info = self.exported_api.create_topup_request(uid, amt)
            if not ok or not info:
                self.customer_api_states.pop(uid, None)
                self.bot.reply_to(message, f"❌ {self._esc(msg_txt)}")
                return True
            self.customer_api_states[uid] = {"action": "cust_api_topup_receipt", **info}
            self.bot.reply_to(
                message,
                f"💳 <b>طلب شحن API رقم: <code>#{info['request_ref']}</code></b>\n"
                f"💰 المبلغ: <b>{info['amount']} EGP</b>\n"
                + (f"📲 رقم التحويل: <code>{vodafone_cash}</code>\n\n" if vodafone_cash else "\n")
                + "📸 أرسل الآن <b>صورة إيصال التحويل (Screenshot)</b> هنا للمراجعة اليدوية من الإدارة:",
            )
            return True
        if st.get("action") == "cust_api_topup_receipt":
            self.bot.reply_to(message, "📸 يرجى إرسال <b>صورة الإيصال (Photo)</b> أو /cancel للإلغاء.")
            return True
        return False

    def handle_customer_photo_state(self, message: Any, admin_ids: List[int]) -> bool:
        uid = message.from_user.id
        st = self.customer_api_states.get(uid)
        if not st or st.get("action") != "cust_api_topup_receipt":
            return False
        self.customer_api_states.pop(uid, None)
        photo_id = message.photo[-1].file_id
        topup_id = int(st["topup_id"])
        req_row = self.exported_api.submit_topup_receipt(topup_id, photo_id)
        if not req_row:
            self.bot.reply_to(message, "⚠️ تعذر حفظ الإيصال.")
            return True
        self.bot.reply_to(
            message,
            f"✅ <b>تم استلام إيصال شحن رصيد API رقم <code>#{req_row['request_ref']}</code>!</b>\n"
            "⏳ تم إرسال الطلب للمراجعة اليدوية من الإدارة وسيضاف الرصيد فور الاعتماد.",
        )
        markup = types.InlineKeyboardMarkup(row_width=2)
        markup.add(
            types.InlineKeyboardButton("✅ اعتماد الشحن", callback_data=f"ext_adm_top_app_{topup_id}"),
            types.InlineKeyboardButton("❌ رفض الشحن", callback_data=f"ext_adm_top_rej_{topup_id}"),
        )
        caption = (
            f"💳 <b>طلب شحن رصيد API جديد!</b>\n"
            f"🔖 المرجع: <code>#{req_row['request_ref']}</code>\n"
            f"👤 المستخدم: <code>{uid}</code>\n"
            f"💰 المبلغ: <b>{req_row['amount']} {req_row['currency']}</b>"
        )
        for aid in admin_ids:
            try:
                self.bot.send_photo(aid, photo_id, caption=caption, reply_markup=markup, parse_mode="HTML")
            except Exception:
                pass
        return True
