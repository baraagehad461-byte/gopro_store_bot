# -*- coding: utf-8 -*-
"""Configurable public announcements for the GoPro Store Telegram bot."""

from __future__ import annotations

import copy
import datetime as dt
import html
import json
import os
import re
import threading
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

from telebot import types


ANNOUNCEMENT_TYPES = ("product_available", "purchase_success", "balance_topup")
TARGETS = ("both", "group", "channel")

DEFAULT_SETTINGS: Dict[str, Any] = {
    "enabled": True,
    "types": {
        "product_available": {"enabled": True, "target": "both"},
        "purchase_success": {"enabled": True, "target": "both"},
        "balance_topup": {"enabled": True, "target": "both"},
    },
    "product_interval_minutes": 60,
    "product_selection_mode": "all",
    "selected_product_keys": [],
    "last_product_announcement_at": None,
    "last_product_key": None,
    "templates": {
        "product_available": (
            "✨ <b>منتج متاح الآن في GoPro Store</b> ✨\n\n"
            "🛍️ <b>{product_name}</b>\n\n"
            "📝 <b>عن المنتج:</b>\n{product_description}\n\n"
            "📦 <b>الباقات المتاحة:</b>\n{packages_summary}\n\n"
            "⚡️ اطلب الآن واستمتع بالتفعيل والتسليم السريع 💚"
        ),
        "purchase_success": (
            "🎉 <b>عملية شراء جديدة تمت بنجاح!</b> 🎉\n\n"
            "🛍️ المنتج: <b>{product_name}</b>\n"
            "🎁 الباقة: <b>{package_name}</b>\n"
            "📦 الكمية: <b>{quantity}</b>\n"
            "💰 قيمة الطلب: <b>{amount}</b>\n"
            "✅ الحالة: <b>تم الشراء بنجاح</b>\n\n"
            "❤️ شكراً لثقتكم في GoPro Store"
        ),
        "balance_topup": (
            "🎊 <b>تم شحن رصيد API بنجاح!</b>\n\n"
            "💳 المبلغ المضاف: <b>{amount} {currency}</b>\n"
            "🚀 رصيدك جاهز لاستخدام خدمات GoPro Store"
        ),
    },
    "buttons": {
        "product_available": "🛒 اشترِ الآن",
        "purchase_success": "🔁 اشترِ نفس المنتج",
        "balance_topup": "💳 اشحن رصيدك",
    },
    "delivery_log": [],
}


class AnnouncementManager:
    """Persists announcement settings, posts to configured destinations and logs delivery."""

    def __init__(
        self,
        *,
        bot: Any,
        get_store_data_fn: Any,
        group_chat_id: Any,
        channel_chat_id: Any,
        settings_path: str,
    ) -> None:
        self.bot = bot
        self.get_store_data_fn = get_store_data_fn
        self.group_chat_id = group_chat_id
        self.channel_chat_id = channel_chat_id
        self.settings_path = settings_path
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._username: Optional[str] = None
        self._load_settings()

    def _load_settings(self) -> Dict[str, Any]:
        with self._lock:
            settings = copy.deepcopy(DEFAULT_SETTINGS)
            try:
                with open(self.settings_path, "r", encoding="utf-8") as handle:
                    stored = json.load(handle)
                if isinstance(stored, dict):
                    for key, value in stored.items():
                        if key in ("types", "templates", "buttons") and isinstance(value, dict):
                            settings[key].update(value)
                        else:
                            settings[key] = value
            except (OSError, json.JSONDecodeError, TypeError):
                pass
            for kind in ANNOUNCEMENT_TYPES:
                settings["types"].setdefault(kind, copy.deepcopy(DEFAULT_SETTINGS["types"][kind]))
                settings["types"][kind].setdefault("enabled", True)
                settings["types"][kind].setdefault("target", "both")
                settings["templates"].setdefault(kind, DEFAULT_SETTINGS["templates"][kind])
                settings["buttons"].setdefault(kind, DEFAULT_SETTINGS["buttons"][kind])
            if settings.get("product_selection_mode") not in ("all", "selected"):
                settings["product_selection_mode"] = "all"
            if not isinstance(settings.get("selected_product_keys"), list):
                settings["selected_product_keys"] = []
            if not isinstance(settings.get("delivery_log"), list):
                settings["delivery_log"] = []
            return settings

    def get_settings(self) -> Dict[str, Any]:
        return self._load_settings()

    def _save(self, settings: Dict[str, Any]) -> None:
        with self._lock:
            folder = os.path.dirname(self.settings_path)
            if folder:
                os.makedirs(folder, exist_ok=True)
            temp_path = self.settings_path + ".tmp"
            with open(temp_path, "w", encoding="utf-8") as handle:
                json.dump(settings, handle, ensure_ascii=False, indent=2)
            os.replace(temp_path, self.settings_path)

    def _change(self, callback: Any) -> Dict[str, Any]:
        with self._lock:
            settings = self._load_settings()
            callback(settings)
            self._save(settings)
            return copy.deepcopy(settings)

    def toggle_master(self) -> Dict[str, Any]:
        return self._change(lambda s: s.__setitem__("enabled", not bool(s.get("enabled", True))))

    def toggle_type(self, kind: str) -> Dict[str, Any]:
        self._validate_kind(kind)
        def change(settings: Dict[str, Any]) -> None:
            settings["types"][kind]["enabled"] = not bool(settings["types"][kind].get("enabled", True))
        return self._change(change)

    def cycle_target(self, kind: str) -> Dict[str, Any]:
        self._validate_kind(kind)
        def change(settings: Dict[str, Any]) -> None:
            current = settings["types"][kind].get("target", "both")
            settings["types"][kind]["target"] = TARGETS[(TARGETS.index(current) + 1) % len(TARGETS)] if current in TARGETS else "both"
        return self._change(change)

    def set_interval(self, minutes: int) -> Dict[str, Any]:
        if not 5 <= int(minutes) <= 10080:
            raise ValueError("يجب أن تكون الفترة بين 5 دقائق و7 أيام.")
        return self._change(lambda s: s.__setitem__("product_interval_minutes", int(minutes)))

    def set_product_selection(self, product_key: str, selected: bool) -> Dict[str, Any]:
        def change(settings: Dict[str, Any]) -> None:
            keys = list(settings.get("selected_product_keys") or [])
            if settings.get("product_selection_mode") != "selected":
                store = self.get_store_data_fn() or {}
                keys = list(store.keys())
                settings["product_selection_mode"] = "selected"
            if selected and product_key not in keys:
                keys.append(product_key)
            elif not selected and product_key in keys:
                keys.remove(product_key)
            settings["selected_product_keys"] = keys
        return self._change(change)

    def select_all_products(self) -> Dict[str, Any]:
        def change(settings: Dict[str, Any]) -> None:
            settings["product_selection_mode"] = "all"
            settings["selected_product_keys"] = []
        return self._change(change)

    def set_template(self, kind: str, template: str) -> Dict[str, Any]:
        self._validate_kind(kind)
        if not template or len(template) > 3500:
            raise ValueError("نص الإعلان يجب أن يكون بين حرف واحد و3500 حرف.")
        return self._change(lambda s: s["templates"].__setitem__(kind, template))

    def set_button_text(self, kind: str, label: str) -> Dict[str, Any]:
        self._validate_kind(kind)
        label = str(label).strip()
        if not label or len(label) > 60:
            raise ValueError("نص الزر يجب أن يكون بين حرف واحد و60 حرفاً.")
        return self._change(lambda s: s["buttons"].__setitem__(kind, label))

    @staticmethod
    def _validate_kind(kind: str) -> None:
        if kind not in ANNOUNCEMENT_TYPES:
            raise ValueError("نوع إعلان غير معروف.")

    def _bot_username(self) -> str:
        if self._username:
            return self._username
        username = getattr(self.bot.get_me(), "username", None)
        if not username:
            raise RuntimeError("تعذر معرفة اسم المستخدم الخاص بالبوت.")
        self._username = str(username)
        return self._username

    def _shop_url(self, product_key: str) -> str:
        return f"https://t.me/{self._bot_username()}?start=shop_{quote(str(product_key), safe='')}"

    def _api_url(self) -> str:
        return f"https://t.me/{self._bot_username()}?start=api"

    @staticmethod
    def _format(template: str, values: Dict[str, Any]) -> str:
        safe_values = {key: html.escape("" if value is None else str(value)) for key, value in values.items()}
        return re.sub(
            r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}",
            lambda match: safe_values.get(match.group(1), match.group(0)),
            str(template),
        )

    def _targets_for(self, kind: str) -> List[Tuple[str, Any]]:
        settings = self.get_settings()
        if not settings.get("enabled", True) or not settings["types"][kind].get("enabled", True):
            return []
        return self._configured_targets(kind)

    def _configured_targets(self, kind: str) -> List[Tuple[str, Any]]:
        settings = self.get_settings()
        target = settings["types"][kind].get("target", "both")
        result: List[Tuple[str, Any]] = []
        if target in ("both", "group") and self.group_chat_id:
            result.append(("group", self.group_chat_id))
        if target in ("both", "channel") and self.channel_chat_id:
            result.append(("channel", self.channel_chat_id))
        return result

    def _record(self, kind: str, target: str, status: str, detail: str = "") -> None:
        entry = {
            "at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
            "type": kind,
            "target": target,
            "status": status,
            "detail": str(detail)[:180],
        }
        def append(settings: Dict[str, Any]) -> None:
            log = list(settings.get("delivery_log") or [])
            log.append(entry)
            settings["delivery_log"] = log[-50:]
        self._change(append)

    def _send(
        self,
        kind: str,
        text: str,
        markup: Any,
        *,
        force: bool = False,
        test: bool = False,
    ) -> List[Dict[str, str]]:
        targets = self._targets_for(kind) if not force else self._configured_targets(kind)
        if not targets:
            return []
        if test:
            text = "🧪 <b>رسالة اختبار</b>\n\n" + text
        results: List[Dict[str, str]] = []
        for target_name, chat_id in targets:
            try:
                self.bot.send_message(
                    chat_id,
                    text,
                    parse_mode="HTML",
                    reply_markup=markup,
                    disable_web_page_preview=True,
                )
                status = "delivered"
                detail = ""
            except Exception as exc:
                status = "failed"
                detail = str(exc)
            self._record(kind, target_name, status, detail)
            results.append({"target": target_name, "status": status})
        return results

    @staticmethod
    def _available_packages(product: Dict[str, Any]) -> List[Dict[str, Any]]:
        return [
            package for package in (product.get("packages") or [])
            if isinstance(package, dict) and package.get("available", True)
        ]

    def _product_data(self, product_key: str) -> Optional[Dict[str, Any]]:
        store = self.get_store_data_fn() or {}
        product = store.get(product_key)
        if not isinstance(product, dict) or not product.get("available", True):
            return None
        packages = self._available_packages(product)
        if product.get("packages") and not packages:
            return None
        price = ""
        if packages:
            price = packages[0].get("retail_price") or packages[0].get("price") or ""
        price = price or product.get("retail_price") or product.get("price") or "يُحدد عند الطلب"
        package_lines = []
        for package in packages[:8]:
            label = str(package.get("label") or package.get("name") or "باقة")
            package_price = package.get("retail_price") or package.get("price") or "يُحدد عند الطلب"
            package_lines.append(f"• {label} — {package_price}")
        return {
            "product_name": product.get("name") or product_key,
            "product_description": product.get("description") or "تواصل معنا لمعرفة تفاصيل المنتج ومميزاته.",
            "packages_summary": "\n".join(package_lines) if package_lines else "تواصل معنا لمعرفة الباقات المتاحة.",
            "price": price,
            "availability": "متوفر الآن",
        }

    def _product_markup(self, product_key: str) -> Any:
        settings = self.get_settings()
        markup = types.InlineKeyboardMarkup()
        markup.add(types.InlineKeyboardButton(
            str(settings["buttons"]["product_available"])[:60],
            url=self._shop_url(product_key),
        ))
        return markup

    def _product_details_text(self, product_key: str) -> str:
        store = self.get_store_data_fn() or {}
        product = store.get(product_key) if isinstance(store, dict) else None
        if not isinstance(product, dict):
            raise ValueError("المنتج غير موجود في المتجر.")
        if not product.get("available", True):
            raise ValueError("هذا المنتج غير متاح حالياً ولا يمكن نشر إعلان شراء له.")
        description = str(product.get("description") or "تواصل معنا لمعرفة تفاصيل المنتج ومميزاته.").strip()
        packages = self._available_packages(product)
        lines = [
            "🌟 <b>اكتشف منتجاً مميزاً في GoPro Store</b> 🌟",
            "",
            f"🛍️ <b>{html.escape(str(product.get('name') or product_key))}</b>",
            "",
            "📝 <b>تفاصيل ومميزات المنتج:</b>",
            html.escape(description[:1100]),
            "",
            "📦 <b>الباقات والأسعار والتفاصيل:</b>",
        ]
        if packages:
            for package in packages[:8]:
                label = html.escape(str(package.get("label") or package.get("name") or "باقة"))
                price = html.escape(str(package.get("retail_price") or package.get("price") or "يُحدد عند الطلب"))
                lines.append(f"🔹 <b>{label}</b> — <b>{price}</b>")
                package_description = str(package.get("desc") or package.get("description") or "").strip()
                if package_description:
                    lines.append(f"   {html.escape(package_description[:180])}")
                warranty = package.get("warranty") or package.get("guarantee")
                if warranty:
                    lines.append(f"   🛡️ الضمان: {html.escape(str(warranty))}")
        else:
            price = product.get("retail_price") or product.get("price")
            lines.append(f"🔹 السعر: <b>{html.escape(str(price or 'يُحدد عند الطلب'))}</b>")
        lines.extend(["", "⚡️ اطلب الآن من متجرنا واستمتع بخدمة سريعة ودعم مستمر 💚"])
        return "\n".join(lines)[:3900]

    def _package_details_text(self, product_key: str, package_id: str) -> str:
        store = self.get_store_data_fn() or {}
        product = store.get(product_key) if isinstance(store, dict) else None
        if not isinstance(product, dict):
            raise ValueError("المنتج غير موجود في المتجر.")
        package = next(
            (item for item in (product.get("packages") or [])
             if isinstance(item, dict) and str(item.get("id")) == str(package_id)),
            None,
        )
        if not package:
            raise ValueError("الباقة المطلوبة غير موجودة.")
        if not product.get("available", True) or not package.get("available", True):
            raise ValueError("هذه الباقة غير متاحة حالياً ولا يمكن نشر إعلان شراء لها.")
        product_name = html.escape(str(product.get("name") or product_key))
        package_name = html.escape(str(package.get("label") or package.get("name") or "الباقة"))
        product_description = str(product.get("description") or "").strip()
        package_description = str(package.get("desc") or package.get("description") or "").strip()
        price = package.get("retail_price") or package.get("price") or "يُحدد عند الطلب"
        duration = package.get("duration") or package.get("period") or package.get("validity")
        warranty = package.get("warranty") or package.get("guarantee")
        lines = [
            "🔥 <b>عرض مميز متاح الآن في GoPro Store</b> 🔥",
            "",
            f"🛍️ <b>{product_name}</b>",
            f"🎁 <b>{package_name}</b>",
        ]
        if product_description:
            lines.extend(["", "✨ <b>عن المنتج:</b>", html.escape(product_description[:900])])
        if package_description:
            lines.extend(["", "📋 <b>تفاصيل الباقة ومميزاتها:</b>", html.escape(package_description[:1500])])
        if duration:
            lines.append(f"⏳ <b>مدة الاشتراك:</b> {html.escape(str(duration))}")
        if warranty:
            lines.append(f"🛡️ <b>الضمان:</b> {html.escape(str(warranty))}")
        lines.extend([
            "",
            f"💰 <b>السعر: {html.escape(str(price))}</b>",
            "📦 <b>الحالة: متوفر الآن</b>",
            "⚡️ اطلب باقتك الآن من GoPro Store 💚",
        ])
        return "\n".join(lines)[:3900]

    def announce_product_details(self, product_key: str, *, force: bool = False, test: bool = False) -> List[Dict[str, str]]:
        self._validate_kind("product_available")
        text = self._product_details_text(product_key)
        return self._send("product_available", text, self._product_markup(product_key), force=force, test=test)

    def announce_package(self, product_key: str, package_id: str, *, force: bool = False, test: bool = False) -> List[Dict[str, str]]:
        self._validate_kind("product_available")
        text = self._package_details_text(product_key, package_id)
        return self._send("product_available", text, self._product_markup(product_key), force=force, test=test)

    def preview_product_details(self, product_key: str) -> Tuple[str, Any]:
        return self._product_details_text(product_key), self._product_markup(product_key)

    def preview_package(self, product_key: str, package_id: str) -> Tuple[str, Any]:
        return self._package_details_text(product_key, package_id), self._product_markup(product_key)

    def announce_product(self, product_key: str, *, force: bool = False, test: bool = False) -> List[Dict[str, str]]:
        self._validate_kind("product_available")
        values = self._product_data(product_key)
        if not values:
            return []
        settings = self.get_settings()
        text = self._format(settings["templates"]["product_available"], values)
        return self._send("product_available", text, self._product_markup(product_key), force=force, test=test)

    def announce_purchase(self, order: Dict[str, Any], *, force: bool = False, test: bool = False) -> List[Dict[str, str]]:
        self._validate_kind("purchase_success")
        store = self.get_store_data_fn() or {}
        product_key = str(order.get("product_key") or "")
        product = store.get(product_key, {}) if isinstance(store, dict) else {}
        values = {
            "product_name": product.get("name") or product_key or "منتج",
            "package_name": order.get("package_name") or "",
            "quantity": order.get("quantity") or 1,
            "amount": order.get("total_amount") or order.get("amount") or "",
        }
        settings = self.get_settings()
        text = self._format(settings["templates"]["purchase_success"], values)
        markup = types.InlineKeyboardMarkup()
        if product_key:
            markup.add(types.InlineKeyboardButton(
                str(settings["buttons"]["purchase_success"])[:60],
                url=self._shop_url(product_key),
            ))
        return self._send("purchase_success", text, markup, force=force, test=test)

    def announce_topup(self, topup: Dict[str, Any], *, force: bool = False, test: bool = False) -> List[Dict[str, str]]:
        self._validate_kind("balance_topup")
        values = {"amount": topup.get("amount") or "", "currency": topup.get("currency") or "EGP"}
        settings = self.get_settings()
        text = self._format(settings["templates"]["balance_topup"], values)
        markup = types.InlineKeyboardMarkup()
        markup.add(types.InlineKeyboardButton(
            str(settings["buttons"]["balance_topup"])[:60],
            url=self._api_url(),
        ))
        return self._send("balance_topup", text, markup, force=force, test=test)

    def preview(self, kind: str) -> Tuple[str, Any]:
        self._validate_kind(kind)
        settings = self.get_settings()
        if kind == "product_available":
            store = self.get_store_data_fn() or {}
            keys = self._eligible_product_keys(store, settings)
            if not keys:
                raise ValueError("لا يوجد منتج متاح للمعاينة.")
            key = keys[0]
            values = self._product_data(key) or {}
            return self._format(settings["templates"][kind], values), self._product_markup(key)
        if kind == "purchase_success":
            store = self.get_store_data_fn() or {}
            product_key = next(iter(store.keys()), "")
            product = store.get(product_key, {}) if product_key else {}
            values = {
                "product_name": product.get("name") or "اسم المنتج",
                "package_name": "باقة تجريبية",
                "quantity": 2,
                "amount": "500 جنيه",
            }
            markup = types.InlineKeyboardMarkup()
            if product_key:
                markup.add(types.InlineKeyboardButton(
                    str(settings["buttons"][kind])[:60],
                    url=self._shop_url(product_key),
                ))
            return self._format(settings["templates"][kind], values), markup
        values = {"amount": "500", "currency": "EGP"}
        markup = types.InlineKeyboardMarkup()
        markup.add(types.InlineKeyboardButton(str(settings["buttons"][kind])[:60], url=self._api_url()))
        return self._format(settings["templates"][kind], values), markup

    def test_announcement(self, kind: str) -> List[Dict[str, str]]:
        text, markup = self.preview(kind)
        return self._send(kind, text, markup, force=True, test=True)

    def _eligible_product_keys(self, store: Dict[str, Any], settings: Dict[str, Any]) -> List[str]:
        selected = settings.get("selected_product_keys") or []
        keys = [key for key in selected if key in store] if settings.get("product_selection_mode") == "selected" else list(store.keys())
        return [key for key in keys if self._product_data(key) is not None]

    def run_scheduler_once(self, now: Optional[dt.datetime] = None) -> List[Dict[str, str]]:
        settings = self.get_settings()
        if not settings.get("enabled", True) or not settings["types"]["product_available"].get("enabled", True):
            return []
        now = now or dt.datetime.now(dt.timezone.utc)
        last_value = settings.get("last_product_announcement_at")
        if not last_value:
            self._change(lambda s: s.__setitem__("last_product_announcement_at", now.isoformat()))
            return []
        try:
            last = dt.datetime.fromisoformat(last_value)
            if last.tzinfo is None:
                last = last.replace(tzinfo=dt.timezone.utc)
        except (TypeError, ValueError):
            last = now - dt.timedelta(minutes=int(settings.get("product_interval_minutes", 60)))
        interval = max(5, min(10080, int(settings.get("product_interval_minutes", 60))))
        if (now - last).total_seconds() < interval * 60:
            return []
        store = self.get_store_data_fn() or {}
        keys = self._eligible_product_keys(store, settings)
        if not keys:
            self._change(lambda s: s.__setitem__("last_product_announcement_at", now.isoformat()))
            return []
        previous = settings.get("last_product_key")
        next_key = keys[(keys.index(previous) + 1) % len(keys)] if previous in keys else keys[0]
        def update(settings_to_update: Dict[str, Any]) -> None:
            settings_to_update["last_product_announcement_at"] = now.isoformat()
            settings_to_update["last_product_key"] = next_key
        self._change(update)
        return self.announce_product(next_key)

    def start_scheduler(self, poll_seconds: int = 30) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        def loop() -> None:
            while not self._stop_event.wait(max(5, poll_seconds)):
                try:
                    self.run_scheduler_once()
                except Exception:
                    pass
        self._thread = threading.Thread(target=loop, name="gopro-announcements", daemon=True)
        self._thread.start()

    def stop_scheduler(self) -> None:
        self._stop_event.set()

    def delivery_log_text(self, limit: int = 10) -> str:
        entries = list(self.get_settings().get("delivery_log") or [])[-max(1, min(20, limit)):]
        if not entries:
            return "📭 لا توجد عمليات إرسال مسجلة حتى الآن."
        lines = ["📋 <b>سجل إرسال الإعلانات</b>", "━━━━━━━━━━━━━━━━━━━"]
        for item in reversed(entries):
            kind = item.get("type", "")
            target = {"group": "الجروب", "channel": "القناة"}.get(item.get("target"), item.get("target", ""))
            status = "✅ تم الإرسال" if item.get("status") == "delivered" else "❌ فشل الإرسال"
            at = str(item.get("at", ""))[:16].replace("T", " ")
            detail = html.escape(str(item.get("detail", ""))[:100])
            lines.append(f"• {at} | {kind} | {target} | {status}" + (f"\n  <i>{detail}</i>" if detail else ""))
        return "\n".join(lines)
