# -*- coding: utf-8 -*-
"""Telegram inline keyboards, callbacks, and text wizards for GoPro Store Bot extensions."""

from __future__ import annotations

import html
import json
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import quote_plus

from telebot import types

from .analytics import AnalyticsService
from .exported_api import ExportedAPIService
from .fulfillment import FulfillmentEngine
from .referrals import ELIGIBILITY_MODE_LABELS, REWARD_TYPE_LABELS, ReferralService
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
    "supplier_outcome_unknown": "❓ نتيجة المورد غير مؤكدة",
    "completed": "✅ مكتمل",
    "failed": "❌ فشل",
    "cancelled": "🚫 ملغي",
    "refund_pending": "💸 بانتظار الاسترداد",
    "refunded": "↩️ مسترد",
    "requires_admin_attention": "🚨 يتطلب تدخل الإدارة",
}


class ExtensionTelegramUI:
    """Registers all new Admin and Customer Telegram handlers cleanly."""

    def __init__(
        self,
        *,
        bot: Any,
        storage: ExtensionsStorage,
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
    ) -> None:
        self.bot = bot
        self.storage = storage
        self.fulfillment = fulfillment
        self.exported_api = exported_api
        self.analytics = analytics
        self.referrals = referrals
        self.is_admin_fn = is_admin_fn
        self.get_store_data_fn = get_store_data_fn
        self.get_user_roles_fn = get_user_roles_fn
        self.admin_states = admin_action_states
        self.safe_callback = safe_callback_decorator
        self.safe_edit = safe_edit_fn
        self.proceed_to_wallet_fn = proceed_to_wallet_fn
        self.user_states = user_states
        self.save_user_state = save_user_state_fn
        self.format_currency = format_currency_fn
        self._bot_username_cache: Optional[str] = None

    def get_bot_username(self) -> str:
        if self._bot_username_cache:
            return self._bot_username_cache
        try:
            me = self.bot.get_me()
            if me and getattr(me, "username", None):
                self._bot_username_cache = str(me.username)
                return self._bot_username_cache
        except Exception:
            pass
        return "GoProStoreBot"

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
    def show_customer_referrals(self, chat_id: int, user_id: int, call: Any = None) -> None:
        uname = self.get_bot_username()
        link = self.referrals.build_referral_link(user_id, uname)
        stats = self.referrals.get_user_referral_stats(user_id)
        progress_list = self.referrals.get_customer_campaign_progress(user_id)

        prog_lines: List[str] = []
        for item in progress_list[:5]:
            c = item["campaign"]
            status_ico = "✅ مؤهل" if item["eligible"] else f"⏳ متبقي {item['remaining_referrals']}"
            prog_lines.append(
                f"• <b>{self._esc(c['name'])}</b>: {item['current_referrals']}/{item['required_referrals']} ({status_ico})"
            )
        prog_text = "\n".join(prog_lines) if prog_lines else "لا توجد حملات مكافآت نشطة حالياً."

        text = (
            "🎁 <b>الإحالات والدعوات | GoPro Referrals</b>\n"
            "━━━━━━━━━━━━━━━━━━━\n"
            "🔗 <b>رابط الدعوة الخاص بك:</b>\n"
            f"<code>{self._esc(link)}</code>\n"
            "<i>(شارك الرابط مع أصدقائك؛ يُحتسب الصديق عند بدء البوت لأول مرة عبر رابطك)</i>\n\n"
            f"👥 <b>إجمالي الدعوات المسجلة:</b> {stats['total_invitations']}\n"
            f"✅ <b>الإحالات الصالحة:</b> {stats['valid_referrals']}\n"
            f"⏳ <b>إحالات قيد التحقق:</b> {stats['pending_referrals']}\n\n"
            f"🏆 <b>التقدم في الحملات الحالية:</b>\n{prog_text}\n"
            "━━━━━━━━━━━━━━━━━━━"
        )
        share_txt = quote_plus("جرب بوت متجر GoPro Store للاشتراكات والذكاء الاصطناعي من خلال رابطي:")
        share_url = f"https://t.me/share/url?url={quote_plus(link)}&text={share_txt}"

        markup = types.InlineKeyboardMarkup(row_width=1)
        markup.add(
            types.InlineKeyboardButton("📤 مشاركة رابط الدعوة", url=share_url),
            types.InlineKeyboardButton("🏆 المكافآت والتفعيل بالدعوات", callback_data="cust_rewards"),
            types.InlineKeyboardButton("🔄 تحديث الإحصائيات", callback_data="cust_referrals"),
        )
        if call:
            self.safe_edit(call, text, reply_markup=markup)
        else:
            self.bot.send_message(chat_id, text, reply_markup=markup, disable_web_page_preview=True)

    def show_customer_rewards(self, chat_id: int, user_id: int, call: Any = None) -> None:
        progress_list = self.referrals.get_customer_campaign_progress(user_id)
        stats = self.referrals.get_user_referral_stats(user_id)

        lines: List[str] = [
            "🏆 <b>مركز المكافآت والتفعيل بالدعوات</b>",
            "━━━━━━━━━━━━━━━━━━━",
        ]
        markup = types.InlineKeyboardMarkup(row_width=1)

        if not progress_list:
            lines.append("لا توجد حملات مكافآت متاحة حالياً.")
        else:
            for item in progress_list:
                c = item["campaign"]
                r_label = REWARD_TYPE_LABELS.get(c["reward_type"], c["reward_type"])
                elig_label = ELIGIBILITY_MODE_LABELS.get(c.get("eligibility_mode", "start"), "بدء البوت")
                reward_detail = r_label
                if c["reward_type"] == "fixed_discount":
                    reward_detail += f" ({c['fixed_discount']}ج)"
                elif c["reward_type"] == "percentage_discount":
                    reward_detail += f" ({c['percentage_discount']}%)"
                elif c["reward_type"] == "wallet_credit":
                    reward_detail += f" ({c['wallet_credit_amount']}ج)"
                if c.get("target_product_key"):
                    reward_detail += f" — {c['target_product_key']}"
                    if c.get("target_package_id"):
                        reward_detail += f" ({c['target_package_id']})"

                lines.append(
                    f"🎯 <b>{self._esc(c['name'])}</b>\n"
                    f"🎁 المكافأة: <b>{self._esc(reward_detail)}</b>\n"
                    f"📌 الشرط: {self._esc(elig_label)}\n"
                    f"📊 التقدم: <b>{item['current_referrals']} / {item['required_referrals']}</b> | المتبقي: <b>{item['remaining_referrals']}</b>\n"
                    f"🔁 المطالبات: {item['user_claims']} / {item['max_claims_per_user']}"
                )
                if c.get("description"):
                    lines.append(f"📝 {self._esc(c['description'])}")
                lines.append("───────────────")
                if item["eligible"]:
                    markup.add(
                        types.InlineKeyboardButton(
                            f"🎁 المطالبة بمكافأة: {c['name'][:28]}",
                            callback_data=f"cust_claim_{c['id']}",
                        )
                    )

        if stats["claims"]:
            lines.append("\n📜 <b>آخر المكافآت المطالب بها:</b>")
            status_map = {
                "completed": "✅ مكتمل",
                "processing": "⚙️ قيد التنفيذ",
                "pending_admin_approval": "⏳ بانتظار تسليم الإدارة",
                "failed_preserved": "🛡 محفوظ الحق للمراجعة",
                "cancelled": "🚫 ملغي",
            }
            for cl in stats["claims"][:5]:
                st = status_map.get(cl["status"], cl["status"])
                lines.append(f"• <code>{cl['claim_ref']}</code> — {self._esc(cl['campaign_name'])} ({st})")

        markup.add(
            types.InlineKeyboardButton("🔗 رابط الدعوة والإحالات", callback_data="cust_referrals"),
            types.InlineKeyboardButton("🔄 تحديث", callback_data="cust_rewards"),
        )
        text = "\n".join(lines)
        if call:
            self.safe_edit(call, text, reply_markup=markup)
        else:
            self.bot.send_message(chat_id, text, reply_markup=markup)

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
            "تحكم كامل في الموردين الخارجيين، ربط المنتجات الفردية، الأرصدة، API العملاء، ومراقبة الطلبات."
            f"{warn}"
        )
        markup = types.InlineKeyboardMarkup(row_width=2)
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
            types.InlineKeyboardButton("🎁 إدارة الإحالات والمكافآت", callback_data="ext_adm_referrals"),
        )
        markup.add(types.InlineKeyboardButton("🔙 رجوع للوحة الإدارة", callback_data="adm_back_to_main"))
        if call:
            self.safe_edit(call, text, reply_markup=markup)
        elif chat_id:
            self.bot.send_message(chat_id, text, reply_markup=markup)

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
            f"🔌 <b>الحالة:</b> {'🟢 مفعل' if (c['enabled'] and not c.get('revoked_at')) else '🔴 معطل/ملغي'}\n"
            f"💳 <b>سياسة الدفع:</b> {self._esc(c['payment_policy'])}\n"
            f"💰 <b>الرصيد:</b> <b>{c['balance']} {self._esc(c['currency'])}</b> (حد آجل: {c['credit_limit']})\n"
            f"🚦 <b>الحد الأقصى للطلبات:</b> {c['rate_limit_per_min']}/دقيقة\n"
            f"📦 <b>المنتجات المصرح بها:</b> {'الكل' if c['allow_all_products'] else f'{len(perms)} صلاحية مخصصة'}\n"
            + (f"🔔 <b>Webhook:</b> <code>{self._esc(c['webhook_url'])}</code>\n" if c.get("webhook_url") else "")
        )
        markup = types.InlineKeyboardMarkup(row_width=2)
        markup.add(
            types.InlineKeyboardButton("💰 شحن/تعديل رصيد", callback_data=f"ext_adm_cli_bal_{client_id}"),
            types.InlineKeyboardButton("📦 صلاحيات المنتجات والأسعار", callback_data=f"ext_adm_cli_perms_{client_id}"),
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
        if o["order_status"] in ("processing", "supplier_outcome_unknown"):
            markup.add(types.InlineKeyboardButton("🔄 تسوية وفحص مع المورد", callback_data=f"ext_adm_ord_rec_{order_id}"))
        if o["order_status"] in ("requires_admin_attention", "payment_confirmed", "failed"):
            markup.add(types.InlineKeyboardButton("🔁 إعادة محاولة التنفيذ", callback_data=f"ext_adm_ord_retry_{order_id}"))
        if o["order_status"] != "completed":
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
                WHERE rc.status IN ('pending_admin_approval', 'failed_preserved')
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

    # ------------------------------------------------------------------
    # Register Callback & Text Handlers
    # ------------------------------------------------------------------
    def register_handlers(self) -> None:
        bot = self.bot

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

        @bot.callback_query_handler(func=lambda c: c.data.startswith("cust_claim_"))
        @self.safe_callback
        def _cust_claim_cb(call):
            cid_str = call.data.replace("cust_claim_", "")
            if not cid_str.isdigit():
                bot.answer_callback_query(call.id, "معرف حملة غير صالح.", show_alert=True)
                return
            ok, msg_txt, _ = self.referrals.claim_reward(call.from_user.id, int(cid_str))
            bot.answer_callback_query(call.id, "تمت معالجة الطلب!" if ok else "تنبيه!", show_alert=False)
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
            res = self.fulfillment.test_supplier_connection(sid)
            bot.answer_callback_query(call.id, "✅ نجح الاتصال" if res.get("ok") else "❌ تعذر الاتصال", show_alert=False)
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
            res = self.fulfillment.reconcile_order(oid)
            bot.answer_callback_query(call.id, res.get("message", "")[:180], show_alert=True)
            self.show_order_detail(call, oid)

        @bot.callback_query_handler(func=lambda c: c.data.startswith("ext_adm_ord_retry_"))
        @self.safe_callback
        def _adm_ord_retry(call):
            if self._deny_non_admin(call):
                return
            oid = int(call.data.replace("ext_adm_ord_retry_", ""))
            res = self.fulfillment.fulfill_order(oid)
            bot.answer_callback_query(call.id, res.get("message", res.get("status", ""))[:180], show_alert=True)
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
                f"💰 الميزانية المنفقة: {c['budget_spent']} / {c['budget_limit'] or 'غير محددة'}"
            )
            markup = types.InlineKeyboardMarkup(row_width=2)
            markup.add(
                types.InlineKeyboardButton("🔴 تعطيل" if c["enabled"] else "🟢 تفعيل", callback_data=f"ext_adm_camp_tog_{cid}"),
                types.InlineKeyboardButton("🤖 تفعيل/إيقاف التنفيذ التلقائي", callback_data=f"ext_adm_camp_auto_{cid}"),
            )
            markup.add(
                types.InlineKeyboardButton("💳 تفعيل/إيقاف المورد المدفوع", callback_data=f"ext_adm_camp_supauto_{cid}"),
                types.InlineKeyboardButton("🔙 رجوع", callback_data="ext_adm_referrals"),
            )
            self.safe_edit(call, text, reply_markup=markup)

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
                    WHERE rc.status IN ('pending_admin_approval', 'failed_preserved')
                    ORDER BY rc.id DESC LIMIT 10
                    """
                ).fetchall()
            markup = types.InlineKeyboardMarkup(row_width=1)
            lines = ["⏳ <b>مطالبات مكافآت الإحالة المعلقة/المحفوظة:</b>"]
            if not rows:
                lines.append("لا توجد مطالبات معلقة حالياً.")
            for r in rows:
                lines.append(f"• <code>{r['claim_ref']}</code> | مستخدم {r['user_id']} | {self._esc(r['campaign_name'])} | {r['status']}")
                markup.add(
                    types.InlineKeyboardButton(
                        f"✅ اعتماد وتسليم {r['claim_ref']}",
                        callback_data=f"ext_adm_ref_clm_app_{r['id']}",
                    )
                )
            markup.add(types.InlineKeyboardButton("🔙 رجوع", callback_data="ext_adm_referrals"))
            self.safe_edit(call, "\n".join(lines), reply_markup=markup)

        @bot.callback_query_handler(func=lambda c: c.data.startswith("ext_adm_ref_clm_app_"))
        @self.safe_callback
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
                min_profit = None if (len(parts) < 4 or parts[3].lower() == "none") else float(parts[3])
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
            res = self.fulfillment.admin_resolve_manual_delivery(oid, admin_id, text)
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
            self.admin_states.pop(admin_id, None)
            note = "" if text.lower() == "/skip" else text
            ok, msg_txt = self.referrals.admin_approve_claim(clm_id, admin_id, delivery_note=note)
            self.bot.reply_to(message, f"{'✅' if ok else '❌'} {msg_txt}")
            return True

        return False
