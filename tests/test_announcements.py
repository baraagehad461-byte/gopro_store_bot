# -*- coding: utf-8 -*-
import datetime
import os
import tempfile
import unittest
from types import SimpleNamespace

from gopro_ext.announcements import AnnouncementManager


class FakeBot:
    def __init__(self):
        self.messages = []

    def get_me(self):
        return SimpleNamespace(username="gopro_test_bot")

    def send_message(self, chat_id, text, **kwargs):
        self.messages.append((chat_id, text, kwargs))
        return SimpleNamespace(message_id=len(self.messages))


class AnnouncementManagerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.bot = FakeBot()
        self.store = {
            "chatgpt": {
                "name": "ChatGPT Plus",
                "description": "مساعد ذكي للكتابة والتلخيص وتحليل المعلومات.",
                "features": ["إنشاء المحتوى", "تلخيص الملفات", "المساعدة في البحث"],
                "available": True,
                "packages": [{
                    "id": "plus",
                    "label": "Plus",
                    "retail_price": "250 ج",
                    "desc": "اشتراك ChatGPT Plus لمدة شهر.",
                    "features": ["استخدام نماذج متقدمة", "سرعة وأولوية أعلى"],
                    "duration": "شهر",
                    "warranty": "ضمان شهر",
                    "available": True,
                }],
            },
            "capcut": {
                "name": "CapCut",
                "available": False,
                "packages": [{"id": "year", "retail_price": "300 ج", "available": True}],
            },
        }
        self.manager = AnnouncementManager(
            bot=self.bot,
            get_store_data_fn=lambda: self.store,
            group_chat_id="@gopro_store_group",
            channel_chat_id="@gopro_store_channel",
            settings_path=os.path.join(self.temp.name, "announcements.json"),
        )

    def tearDown(self):
        self.temp.cleanup()

    def test_rich_descriptions_survive_all_announcement_paths(self):
        product = self.store["chatgpt"]
        product["description_html"] = '<blockquote><i>تلخيص الملفات</i></blockquote>'
        product["packages"][0]["description_html"] = '<s>قديم</s> <a href="https://example.com/?a=1&amp;b=2">اضغط هنا</a> <u>جديد</u>'
        for text in (
            self.manager.preview("product_available")[0],
            self.manager.preview_product_details("chatgpt")[0],
            self.manager.preview_package("chatgpt", "plus")[0],
            self.manager.preview("purchase_success")[0],
        ):
            self.assertIn("<blockquote><i>تلخيص الملفات</i></blockquote>", text)
            self.assertIn("<s>قديم</s>", text)
            self.assertIn('<a href="https://example.com/?a=1&amp;b=2">اضغط هنا</a>', text)
            self.assertIn("<u>جديد</u>", text)

    def test_long_rich_description_closes_tags_and_escapes_plain_text(self):
        product = self.store["chatgpt"]
        product["description_html"] = "<blockquote>" + "😀" * 2000 + "</blockquote>"
        product["packages"][0]["desc"] = "A < B & C"
        text, _ = self.manager.preview_product_details("chatgpt")
        self.assertIn("</blockquote>", text)
        self.assertIn("A &lt; B &amp; C", text)

    def test_invalid_link_scheme_not_published(self):
        self.store["chatgpt"]["description_html"] = '<a href="javascript:alert(1)">click</a>'
        text, _ = self.manager.preview_product_details("chatgpt")
        self.assertNotIn("javascript:", text)
        self.assertIn("click", text)

    def test_product_announcement_targets_both_and_uses_deep_link(self):
        results = self.manager.announce_product("chatgpt")
        self.assertEqual([item["target"] for item in results], ["group", "channel"])
        self.assertEqual(len(self.bot.messages), 2)
        self.assertIn("ChatGPT Plus", self.bot.messages[0][1])
        self.assertIn("250 ج", self.bot.messages[0][1])
        self.assertEqual(
            self.bot.messages[0][2]["reply_markup"].keyboard[0][0].url,
            "https://t.me/gopro_test_bot?start=shop_chatgpt",
        )

    def test_purchase_announcement_contains_no_customer_identity(self):
        results = self.manager.announce_purchase({
            "product_key": "chatgpt",
            "package_key": "plus",
            "package_name": "اسم عام غير دقيق",
            "quantity": 3,
            "total_amount": "750 ج",
            "user_id": 123456,
            "customer_first_name": "Private Name",
            "customer_username": "private_user",
        })
        self.assertEqual(len(results), 2)
        text = self.bot.messages[0][1]
        self.assertIn("Plus", text)
        self.assertNotIn("اسم عام غير دقيق", text)
        self.assertIn("تلخيص الملفات", text)
        self.assertIn("استخدام نماذج متقدمة", text)
        self.assertIn("مدة الاشتراك", text)
        self.assertIn("ضمان شهر", text)
        self.assertIn("3", text)
        self.assertIn("750 ج", text)
        self.assertNotIn("Private Name", text)
        self.assertNotIn("private_user", text)
        self.assertNotIn("123456", text)
        self.assertNotIn("إجمالي المبيعات", text)
        self.assertIn("عملية شراء جديدة تمت بنجاح", text)
        self.assertIn("تم الشراء بنجاح", text)

    def test_detailed_product_ad_includes_live_description_and_package_prices(self):
        self.store["chatgpt"]["description"] = "وصف محدث للمنتج"
        self.store["chatgpt"]["packages"][0]["desc"] = "تفاصيل الباقة والضمان"
        self.store["chatgpt"]["packages"][0]["retail_price"] = "275 جنيه"
        results = self.manager.announce_product_details("chatgpt")
        self.assertEqual([item["target"] for item in results], ["group", "channel"])
        text = self.bot.messages[0][1]
        self.assertIn("وصف محدث للمنتج", text)
        self.assertIn("275 جنيه", text)
        self.assertIn("الباقات والأسعار والتفاصيل", text)
        self.assertIn("تفاصيل الباقة والضمان", text)

    def test_package_ad_includes_selected_package_details_and_current_price(self):
        self.store["chatgpt"]["packages"][0]["desc"] = "ضمان شهر وتفعيل فوري"
        self.store["chatgpt"]["packages"][0]["retail_price"] = "275 جنيه"
        results = self.manager.announce_package("chatgpt", "plus")
        self.assertEqual(len(results), 2)
        text = self.bot.messages[0][1]
        self.assertIn("Plus", text)
        self.assertIn("ضمان شهر وتفعيل فوري", text)
        self.assertIn("275 جنيه", text)
        self.assertNotIn("275ج", text)

    def test_unavailable_package_cannot_be_advertised(self):
        self.store["chatgpt"]["packages"][0]["available"] = False
        with self.assertRaises(ValueError):
            self.manager.announce_package("chatgpt", "plus")

    def test_automatic_product_ad_uses_description_and_package_summary(self):
        self.manager.announce_product("chatgpt")
        text = self.bot.messages[0][1]
        self.assertIn("تفاصيل ومميزات المنتج", text)
        self.assertIn("إنشاء المحتوى", text)
        self.assertIn("Plus", text)
        self.assertIn("استخدام نماذج متقدمة", text)
        self.assertIn("ضمان شهر", text)
        self.assertIn("250 ج", text)

    def test_legacy_product_template_still_appends_product_and_package_features(self):
        self.manager.set_template("product_available", "📣 {product_name} — {price} — {availability}")
        self.manager.announce_product("chatgpt")
        text = self.bot.messages[0][1]
        self.assertIn("تلخيص الملفات", text)
        self.assertIn("استخدام نماذج متقدمة", text)
        self.assertIn("ضمان شهر", text)

    def test_legacy_purchase_template_still_shows_exact_package_and_details(self):
        self.manager.set_template("purchase_success", "تم شراء {product_name} بنجاح.")
        self.manager.announce_purchase({
            "product_key": "chatgpt",
            "package_key": "plus",
            "package_name": "",
            "quantity": 1,
            "total_amount": "250 ج",
        })
        text = self.bot.messages[0][1]
        self.assertIn("Plus", text)
        self.assertIn("الكمية:", text)
        self.assertIn("1", text)
        self.assertIn("اشتراك ChatGPT Plus لمدة شهر", text)
        self.assertIn("استخدام نماذج متقدمة", text)
        self.assertIn("250 ج", text)

    def test_topup_announcement_contains_only_amount_and_currency(self):
        results = self.manager.announce_topup({
            "amount": 500,
            "currency": "EGP",
            "telegram_user_id": 123456,
            "client_name": "Private Name",
        })
        self.assertEqual(len(results), 2)
        text = self.bot.messages[0][1]
        self.assertIn("500", text)
        self.assertIn("EGP", text)
        self.assertNotIn("Private Name", text)
        self.assertNotIn("123456", text)

    def test_target_and_product_selection_controls(self):
        self.manager.cycle_target("purchase_success")
        self.assertEqual(self.manager.get_settings()["types"]["purchase_success"]["target"], "group")
        self.manager.set_product_selection("chatgpt", False)
        settings = self.manager.get_settings()
        self.assertEqual(settings["product_selection_mode"], "selected")
        self.assertEqual(settings["selected_product_keys"], ["capcut"])
        self.manager.select_all_products()
        self.assertEqual(self.manager.get_settings()["product_selection_mode"], "all")

    def test_scheduler_waits_for_interval_and_rotates_available_products(self):
        settings = self.manager.get_settings()
        settings["last_product_announcement_at"] = "2026-12-06T10:00:00+00:00"
        settings["product_interval_minutes"] = 60
        self.manager._save(settings)
        first = self.manager.run_scheduler_once(
            now=datetime.datetime.fromisoformat("2026-12-06T10:30:00+00:00")
        )
        self.assertEqual(first, [])
        second = self.manager.run_scheduler_once(
            now=datetime.datetime.fromisoformat("2026-12-06T11:01:00+00:00")
        )
        self.assertEqual([item["target"] for item in second], ["group", "channel"])
        self.assertEqual(len(self.bot.messages), 2)

    def test_failed_delivery_is_logged(self):
        class BrokenBot(FakeBot):
            def send_message(self, chat_id, text, **kwargs):
                raise RuntimeError("permission denied")

        broken = BrokenBot()
        manager = AnnouncementManager(
            bot=broken,
            get_store_data_fn=lambda: self.store,
            group_chat_id="@gopro_store_group",
            channel_chat_id="@gopro_store_channel",
            settings_path=os.path.join(self.temp.name, "broken.json"),
        )
        results = manager.announce_topup({"amount": 100, "currency": "EGP"})
        self.assertEqual([item["status"] for item in results], ["failed", "failed"])
        self.assertIn("فشل الإرسال", manager.delivery_log_text())


if __name__ == "__main__":
    unittest.main()
