# -*- coding: utf-8 -*-
"""Telegram Business auto-replies for GoPro Store.

This module only answers incoming private text messages from the explicitly
authorized Business connection. It reads public retail product data and never
creates orders, changes prices, or accesses customer/order records.
"""

from __future__ import annotations

import html
import json
import os
import re
import threading
import time
import unicodedata
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

from telebot import types


_PRODUCT_ALIASES = {
    "chatgpt": ("chatgpt", "chat gpt", "شات جي بي تي", "شات جيبتي"),
    "capcut": ("capcut", "cap cut", "كاب كات", "كابكات"),
    "canva": ("canva", "كانفا"),
    "gemini": ("gemini", "جيميناي", "جميناي", "جيمناي", "جيميني"),
    "adobe": ("adobe", "ادوبي", "أدوبي"),
    "claude": ("claude", "كلود"),
    "elevenlabs": ("elevenlabs", "eleven labs", "إليفن لابس", "اليفن لابس"),
    "sora": ("sora", "سورا"),
}

_GREETING_WORDS = (
    "السلام عليكم", "سلام عليكم", "السلام", "مرحبا", "مرحباً",
    "اهلا", "أهلا", "ازيك", "ازيكم", "صباح الخير", "مساء الخير",
)
_HUMAN_WORDS = ("موظف", "الدعم", "خدمة العملاء", "اكلم حد", "اكلم شخص", "بشري")
_CATALOG_WORDS = ("المنتجات", "كل المنتجات", "الاسعار", "الأسعار", "الكتالوج", "عندكم ايه", "عندكم اي")


def _field(value: Any, name: str, default: Any = None) -> Any:
    if isinstance(value, dict):
        return value.get(name, default)
    return getattr(value, name, default)


def _normalize(value: Any) -> str:
    text = unicodedata.normalize("NFKC", str(value or "")).casefold()
    text = re.sub(r"[\u064B-\u065F\u0670]", "", text)
    text = text.translate(str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ى": "ي"}))
    text = re.sub(r"[^a-z0-9\u0600-\u06ff]+", " ", text)
    return " ".join(text.split())


def _detail_lines(value: Any) -> List[str]:
    if value is None:
        return []
    if isinstance(value, dict):
        values = [str(item).strip() for item in value.values() if item is not None and str(item).strip()]
        return values
    if isinstance(value, (list, tuple, set)):
        return [str(item).strip() for item in value if item is not None and str(item).strip()]
    text = str(value).strip()
    return [text] if text else []


class BusinessAutoReplyManager:
    """Small, safe first version of GoPro Store's Telegram Business assistant."""

    def __init__(
        self,
        *,
        bot: Any,
        get_store_data_fn: Any,
        settings_path: str,
        allowed_owner_id: int,
        enabled: bool = True,
        reply_cooldown_seconds: float = 1.5,
        notify_admin_fn: Any = None,
    ) -> None:
        self.bot = bot
        self.get_store_data_fn = get_store_data_fn
        self.settings_path = settings_path
        self.allowed_owner_id = int(allowed_owner_id)
        self.enabled = bool(enabled)
        self.reply_cooldown_seconds = max(0.0, float(reply_cooldown_seconds))
        self.notify_admin_fn = notify_admin_fn
        self._lock = threading.RLock()
        self._registered = False
        self._last_reply_at: Dict[int, float] = {}
        self._connection = self._load_connection()

    def _load_connection(self) -> Dict[str, Any]:
        try:
            with open(self.settings_path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
            if not isinstance(data, dict):
                return {}
            if int(data.get("owner_id") or 0) != self.allowed_owner_id:
                return {}
            if not data.get("connection_id"):
                return {}
            return {
                "connection_id": str(data["connection_id"]),
                "owner_id": self.allowed_owner_id,
                "is_enabled": bool(data.get("is_enabled")),
                "can_reply": bool(data.get("can_reply")),
            }
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            return {}

    def _save_connection(self) -> None:
        folder = os.path.dirname(self.settings_path)
        if folder:
            os.makedirs(folder, exist_ok=True)
        temp_path = self.settings_path + ".tmp"
        with open(temp_path, "w", encoding="utf-8") as handle:
            json.dump(self._connection, handle, ensure_ascii=False, indent=2)
        os.replace(temp_path, self.settings_path)

    def register_handlers(self) -> None:
        if self._registered:
            return
        connection_registrar = getattr(self.bot, "register_business_connection_handler", None)
        message_registrar = getattr(self.bot, "register_business_message_handler", None)
        if not callable(connection_registrar) or not callable(message_registrar):
            raise RuntimeError(
                "Installed pyTelegramBotAPI does not expose Telegram Business handlers; upgrade it."
            )
        connection_registrar(self.handle_business_connection)
        message_registrar(self.handle_business_message, content_types=["text"])
        self._registered = True

    def handle_business_connection(self, connection: Any) -> None:
        owner = _field(_field(connection, "user"), "id")
        connection_id = _field(connection, "id")
        if not connection_id or owner is None or int(owner) != self.allowed_owner_id:
            # Do not accept connections created by anyone other than the store owner.
            return

        rights = _field(connection, "rights", {}) or {}
        can_reply = bool(_field(rights, "can_reply", False))
        is_enabled = bool(_field(connection, "is_enabled", False))

        with self._lock:
            self._connection = {
                "connection_id": str(connection_id),
                "owner_id": self.allowed_owner_id,
                "is_enabled": is_enabled,
                "can_reply": can_reply,
            }
            self._save_connection()

        status = "active" if is_enabled and can_reply else "connected but reply permission is unavailable"
        print(f"[Business] Authorized GoPro Store Business connection updated: {status}", flush=True)

    def _authorized_connection(self, message: Any) -> Optional[str]:
        if not self.enabled:
            return None
        if _field(_field(message, "chat"), "type") != "private":
            return None
        if bool(_field(message, "sender_business_bot", False)):
            return None

        sender = _field(message, "from_user")
        if sender is None:
            return None
        sender_id = _field(sender, "id")
        if sender_id is None or bool(_field(sender, "is_bot", False)):
            return None
        if int(sender_id) == self.allowed_owner_id:
            return None

        message_connection_id = _field(message, "business_connection_id")
        with self._lock:
            state = dict(self._connection)
        if (
            not message_connection_id
            or str(message_connection_id) != state.get("connection_id")
            or state.get("owner_id") != self.allowed_owner_id
            or not state.get("is_enabled")
            or not state.get("can_reply")
        ):
            return None
        return str(message_connection_id)

    def handle_business_message(self, message: Any) -> None:
        connection_id = self._authorized_connection(message)
        if not connection_id:
            return

        chat_id = _field(_field(message, "chat"), "id")
        text = str(_field(message, "text", "") or "").strip()
        if not chat_id or not text or text.startswith("/"):
            return

        now = time.monotonic()
        with self._lock:
            previous = self._last_reply_at.get(int(chat_id), 0.0)
            if now - previous < self.reply_cooldown_seconds:
                return
            self._last_reply_at[int(chat_id)] = now

        reply_text, markup = self.build_reply(text)
        if not reply_text:
            return
        if self._is_human_request(text):
            self._notify_admin(message, text)
        try:
            self.bot.send_message(
                chat_id=chat_id,
                text=reply_text,
                parse_mode="HTML",
                reply_markup=markup,
                business_connection_id=connection_id,
                disable_web_page_preview=True,
            )
        except Exception as exc:
            # Never log message contents, customer data, or the connection identifier.
            print(f"[Business] Could not send an automatic reply ({type(exc).__name__}).", flush=True)

    def _products(self) -> Dict[str, Dict[str, Any]]:
        data = self.get_store_data_fn() or {}
        if not isinstance(data, dict):
            return {}
        return {str(key): value for key, value in data.items() if isinstance(value, dict)}

    def _available_products(self) -> Dict[str, Dict[str, Any]]:
        return {
            key: product for key, product in self._products().items()
            if product.get("available", True)
        }

    def _match_product(self, query: str) -> Optional[Tuple[str, Dict[str, Any]]]:
        normalized_query = _normalize(query)
        if not normalized_query:
            return None
        matches: List[Tuple[int, str, Dict[str, Any]]] = []
        for key, product in self._available_products().items():
            aliases = [key, product.get("name", "")]
            aliases.extend(product.get("aliases") or [])
            aliases.extend(_PRODUCT_ALIASES.get(key.casefold(), ()))
            best_score = 0
            for alias in aliases:
                normalized_alias = _normalize(alias)
                if not normalized_alias:
                    continue
                if normalized_alias in normalized_query:
                    best_score = max(best_score, 100 + len(normalized_alias))
                else:
                    alias_tokens = normalized_alias.split()
                    query_tokens = set(normalized_query.split())
                    if len(alias_tokens) > 1 and all(token in query_tokens for token in alias_tokens):
                        best_score = max(best_score, 80 + len(normalized_alias))
            if best_score:
                matches.append((best_score, key, product))
        if not matches:
            return None
        matches.sort(key=lambda item: item[0], reverse=True)
        if len(matches) > 1 and matches[0][0] == matches[1][0]:
            return None
        return matches[0][1], matches[0][2]

    @staticmethod
    def _product_description(product: Dict[str, Any]) -> str:
        lines = _detail_lines(product.get("description"))
        features = _detail_lines(product.get("features") or product.get("benefits"))
        for item in features:
            if item not in lines:
                lines.append(item)
        return "\n".join(lines)

    @staticmethod
    def _package_description(package: Dict[str, Any]) -> str:
        lines = _detail_lines(package.get("desc") or package.get("description"))
        features = _detail_lines(package.get("features") or package.get("benefits"))
        for item in features:
            if item not in lines:
                lines.append(item)
        return "\n".join(lines)

    def _product_message(self, key: str, product: Dict[str, Any]) -> Tuple[str, Any]:
        name = html.escape(str(product.get("name") or key))
        description = self._product_description(product)
        lines = [
            f"🛍️ <b>{name}</b>",
            "",
            "📝 <b>تفاصيل المنتج ومميزاته:</b>",
            html.escape(description[:1200]) if description else "التفاصيل الإضافية غير متاحة حاليًا.",
            "",
            "📦 <b>الباقات المتاحة:</b>",
        ]
        packages = product.get("packages") or []
        available_packages = [
            package for package in packages
            if isinstance(package, dict) and package.get("available", True)
        ]
        if available_packages:
            for package in available_packages[:8]:
                label = html.escape(str(package.get("label") or package.get("name") or "باقة"))
                price = package.get("retail_price") or package.get("price")
                lines.append(f"🔹 <b>{label}</b>")
                lines.append(f"💰 السعر: <b>{html.escape(str(price))}</b>" if price not in (None, "") else "💰 السعر: يُحدد عند التواصل")
                package_description = self._package_description(package)
                if package_description:
                    lines.append(f"✨ {html.escape(package_description[:650])}")
                duration = package.get("duration") or package.get("period") or package.get("validity")
                warranty = package.get("warranty") or package.get("guarantee")
                if duration:
                    lines.append(f"⏳ المدة: {html.escape(str(duration))}")
                if warranty:
                    lines.append(f"🛡️ الضمان: {html.escape(str(warranty))}")
                lines.append("")
        else:
            price = product.get("retail_price") or product.get("price")
            if price not in (None, ""):
                lines.append(f"💰 السعر: <b>{html.escape(str(price))}</b>")
            else:
                lines.append("لا توجد باقات متاحة حاليًا. تواصل معنا لمعرفة التفاصيل.")

        lines.extend([
            "💚 لو حابب تشتري، افتح صفحة المنتج من البوت واختار الباقة المناسبة.",
        ])
        markup = None
        try:
            username = getattr(self.bot.get_me(), "username", None)
            if username:
                markup = types.InlineKeyboardMarkup()
                markup.add(types.InlineKeyboardButton(
                    "🛒 عرض الباقات والشراء",
                    url=f"https://t.me/{username}?start=shop_{quote(str(key), safe='')}",
                ))
        except Exception:
            markup = None
        return "\n".join(lines)[:3900], markup

    @staticmethod
    def _is_human_request(text: str) -> bool:
        normalized = _normalize(text)
        return any(_normalize(word) in normalized for word in _HUMAN_WORDS)

    def _notify_admin(self, message: Any, customer_text: str) -> None:
        if not callable(self.notify_admin_fn):
            return
        sender = _field(message, "from_user")
        first_name = html.escape(str(_field(sender, "first_name", "") or "عميل"))
        username = str(_field(sender, "username", "") or "").strip()
        chat_id = _field(_field(message, "chat"), "id")
        username_line = f"\\n👤 الحساب: @{html.escape(username)}" if username else ""
        notice = (
            "🆘 <b>طلب تدخل بشري — GoPro Store</b>\\n\\n"
            f"👤 العميل: <b>{first_name}</b>{username_line}\\n"
            f"🆔 معرف المحادثة: <code>{html.escape(str(chat_id))}</code>\\n"
            f"💬 الرسالة: {html.escape(str(customer_text)[:500])}\\n\\n"
            "افتح محادثة Telegram Business مع العميل للمتابعة."
        )
        try:
            self.notify_admin_fn(notice)
        except Exception as exc:
            print(f"[Business] Could not notify the store admin ({type(exc).__name__}).", flush=True)

    def build_reply(self, text: str) -> Tuple[str, Any]:
        normalized = _normalize(text)
        if any(_normalize(word) in normalized for word in _GREETING_WORDS):
            return (
                "أهلاً وسهلاً بيك في <b>GoPro Store</b> 💚\n"
                "ابعت اسم المنتج اللي بتدور عليه، وهعرض لك تفاصيله ومميزاته والباقات المتاحة وأسعارها.",
                None,
            )

        if any(_normalize(word) in normalized for word in _HUMAN_WORDS):
            return (
                "أكيد 💚 تم استلام طلبك للتواصل مع فريق GoPro Store.\n"
                "تقدر تكتب استفسارك هنا، وسيقوم أحد أفراد الفريق بمتابعته من نفس المحادثة.",
                None,
            )

        match = self._match_product(text)
        if match:
            key, product = match
            return self._product_message(key, product)

        if any(_normalize(word) in normalized for word in _CATALOG_WORDS):
            products = self._available_products()
            if not products:
                return "قائمة المنتجات غير متاحة حاليًا. تواصل مع فريق الدعم 💚", None
            lines = ["🛍️ <b>المنتجات المتاحة في GoPro Store:</b>", ""]
            for key, product in products.items():
                lines.append(f"• {html.escape(str(product.get('name') or key))}")
            lines.extend(["", "ابعت اسم المنتج اللي مهتم بيه علشان أعرض لك الباقات والأسعار."])
            return "\n".join(lines)[:3900], None

        products = self._available_products()
        names = [str(product.get("name") or key) for key, product in list(products.items())[:5]]
        suffix = "\n".join(f"• {html.escape(name)}" for name in names)
        return (
            "أقدر أساعدك في معرفة تفاصيل المنتجات والباقات والأسعار في GoPro Store 💚\n"
            "اكتب اسم المنتج، أو اختار من المنتجات المتاحة:\n" + suffix,
            None,
        )
