# -*- coding: utf-8 -*-
"""Validated, plain-text Telegram message overrides stored in the extension database."""

from html import escape
from sqlite3 import Error as SQLiteError
from string import Formatter

ORDER_FIELDS = frozenset(("customer_name", "product_name", "package_name", "order_ref", "price"))
REFERRAL_FIELDS = frozenset(("customer_name", "referral_count", "required_referrals", "remaining_referrals", "reward_name", "referral_link"))
SAMPLE = {
    "customer_name": "عميل تجريبي", "product_name": "منتج تجريبي", "package_name": "شهر واحد",
    "order_ref": "ORD-DEMO", "price": "150 ج", "delivery_data": "https://example.invalid/demo",
    "referral_count": 5, "required_referrals": 5, "remaining_referrals": 0,
    "reward_name": "مكافأة تجريبية", "referral_link": "https://t.me/example_bot?start=ref_DEMO",
}
TEMPLATES = {
    "welcome": ("الترحيب", "أهلاً بك يا {customer_name} في GoPro Store!", frozenset(("customer_name",))),
    "received": ("استلام الطلب", "تم استلام طلبك بنجاح، وجاري مراجعة الدفع.", ORDER_FIELDS),
    "review": ("انتظار مراجعة الدفع", "تم استلام طلبك وإشعار الإدارة فوراً!", ORDER_FIELDS),
    "payment": ("تأكيد الدفع", "تم تأكيد الدفع بنجاح، وجاري تجهيز طلبك تلقائيًا.", ORDER_FIELDS),
    "processing": ("جاري التنفيذ التلقائي", "جاري تجهيز طلبك تلقائيًا.", ORDER_FIELDS),
    "delivered": ("نجاح التسليم", "مبروك! تم تجهيز طلبك بنجاح.\nالطلب #{order_ref}\n{product_name} / {package_name}\n{delivery_data}", ORDER_FIELDS | {"delivery_data"}),
    "supplier_delay": ("تأخير المورد", "المورد أنهى تجهيز طلبك، وجاري انتظار بيانات التسليم.", ORDER_FIELDS),
    "supplier_failure": ("فشل التنفيذ", "تم تأكيد دفع طلبك. يحتاج تجهيز الطلب إلى مراجعة الإدارة.", ORDER_FIELDS),
    "manual": ("التسليم اليدوي", "سيتم تسليمك تفاصيل الحساب أو إرسال الدعوة لبريدك حالاً.", ORDER_FIELDS),
    "ref_done": ("اكتمال الإحالات", "مبروك! أكملت الدعوات المطلوبة للحصول على {reward_name}.", REFERRAL_FIELDS),
    "ref_requested": ("المطالبة بالمكافأة", "تم تسجيل المطالبة بمكافأة {reward_name}.", REFERRAL_FIELDS),
    "ref_approved": ("قبول المكافأة", "تم اعتماد مكافأتك {reward_name}.", REFERRAL_FIELDS),
    "ref_rejected": ("رفض المطالبة", "تم رفض المطالبة بمكافأة {reward_name}.", REFERRAL_FIELDS),
    "ref_delivered": ("تسليم المكافأة", "تم تسليم مكافأتك {reward_name}.\n{delivery_data}", REFERRAL_FIELDS | {"delivery_data"}),
    "thanks": ("شكر المتجر", "شكراً لتعاملك مع GoPro Store!", frozenset()),
}


def render_plain(template, allowed, values, required=frozenset(), *, max_length=1200):
    if not template.strip() or len(template) > max_length:
        raise ValueError("أرسل نصاً غير فارغ ضمن الحد المسموح.")
    pieces = []
    visible_length = 0
    seen = set()
    for literal, name, spec, conversion in Formatter().parse(template):
        pieces.append(escape(literal))
        visible_length += len(literal)
        if name is not None:
            if name not in allowed or spec or conversion:
                raise ValueError("استخدم المتغيرات المعروضة فقط، دون تنسيق إضافي.")
            seen.add(name)
            value = str(values.get(name, ""))
            visible_length += len(value)
            pieces.append(escape(value))
    if required - seen:
        raise ValueError("يجب تضمين {delivery_data} في قالب التسليم.")
    if visible_length > 3950:
        raise ValueError("النص الناتج طويل جداً للإرسال.")
    return "".join(pieces)


class BotMessages:
    def __init__(self, storage):
        self.storage = storage

    @staticmethod
    def metadata_key(key):
        if key not in TEMPLATES:
            raise ValueError("قالب غير معروف.")
        return f"bot.message.{key}"

    def current(self, key):
        return self.storage.get_meta(self.metadata_key(key)) or TEMPLATES[key][1]

    def preview(self, key, template):
        required = {"delivery_data"} if key in ("delivered", "ref_delivered") else frozenset()
        return render_plain(template, TEMPLATES[key][2], SAMPLE, required)

    def save(self, key, template):
        self.preview(key, template)
        self.storage.set_meta(self.metadata_key(key), template)

    def reset(self, key):
        self.storage.set_meta(self.metadata_key(key), "")

    def render(self, key, default, **values):
        try:
            template = self.storage.get_meta(self.metadata_key(key))
            if template:
                required = {"delivery_data"} if key in ("delivered", "ref_delivered") else frozenset()
                return render_plain(template, TEMPLATES[key][2], values, required)
        except (SQLiteError, ValueError):
            pass
        return default
