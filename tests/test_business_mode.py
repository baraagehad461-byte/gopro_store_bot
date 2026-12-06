# -*- coding: utf-8 -*-
import json
import os
import tempfile
import unittest
from types import SimpleNamespace

from gopro_ext.business_mode import BusinessAutoReplyManager


class FakeBot:
    def __init__(self):
        self.messages = []
        self.connection_handler = None
        self.message_handler = None
        self.message_handler_kwargs = None

    def register_business_connection_handler(self, callback):
        self.connection_handler = callback

    def register_business_message_handler(self, callback, **kwargs):
        self.message_handler = callback
        self.message_handler_kwargs = kwargs

    def get_me(self):
        return SimpleNamespace(username="gopro_store_bot")

    def send_message(self, **kwargs):
        self.messages.append(kwargs)
        return SimpleNamespace(message_id=len(self.messages))


def make_connection(connection_id="business-connection-1", owner_id=5152178321,
                    enabled=True, can_reply=True):
    return SimpleNamespace(
        id=connection_id,
        user=SimpleNamespace(id=owner_id),
        is_enabled=enabled,
        rights=SimpleNamespace(can_reply=can_reply),
    )


def make_message(text, chat_id=7001, connection_id="business-connection-1",
                 sender_id=7001, chat_type="private", is_bot=False,
                 sender_business_bot=False, first_name="Customer",
                 username="test_customer"):
    return SimpleNamespace(
        text=text,
        chat=SimpleNamespace(id=chat_id, type=chat_type),
        from_user=SimpleNamespace(
            id=sender_id, is_bot=is_bot, first_name=first_name, username=username
        ),
        business_connection_id=connection_id,
        sender_business_bot=sender_business_bot,
    )


class BusinessAutoReplyManagerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.bot = FakeBot()
        self.store = {
            "canva": {
                "name": "🎨 كانفا (Canva)",
                "available": True,
                "description": "قوالب تصميم ومكتبة وسائط احترافية وإزالة الخلفيات.",
                "packages": [
                    {
                        "id": "canva_pro",
                        "label": "Canva Pro سنتين",
                        "retail_price": "60ج",
                        "reseller_price": "15ج",
                        "friend_price": "10ج",
                        "available": True,
                        "desc": "تفعيل رسمي على بريدك الشخصي بدعوة فريق.",
                    },
                    {
                        "id": "canva_panel",
                        "label": "Canva Panel 500",
                        "retail_price": "900ج",
                        "reseller_price": "600ج",
                        "available": True,
                        "desc": "لوحة تحكم 500 عضو لمدة 3 سنوات.",
                    },
                ],
            },
            "gemini": {
                "name": "♊️ جيميناي (Google Gemini)",
                "available": True,
                "description": "خدمات الذكاء الاصطناعي من جوجل.",
                "packages": [
                    {
                        "id": "gemini_18m",
                        "label": "Gemini 18M",
                        "retail_price": "250ج",
                        "available": True,
                        "desc": "1000 Flow Credits وموديلات Nano Banana Pro.",
                    }
                ],
            },
            "hidden": {"name": "منتج مخفي", "available": False, "packages": []},
        }
        self.manager = BusinessAutoReplyManager(
            bot=self.bot,
            get_store_data_fn=lambda: self.store,
            settings_path=os.path.join(self.temp.name, "business_connection.json"),
            allowed_owner_id=5152178321,
            reply_cooldown_seconds=0,
        )
        self.manager.register_handlers()
        self.manager.handle_business_connection(make_connection())

    def tearDown(self):
        self.temp.cleanup()

    def test_registers_business_connection_and_text_message_handlers(self):
        self.assertIsNotNone(self.bot.connection_handler)
        self.assertIsNotNone(self.bot.message_handler)
        self.assertEqual(self.bot.message_handler_kwargs, {"content_types": ["text"]})

    def test_canva_question_shows_product_and_only_customer_prices(self):
        self.manager.handle_business_message(make_message("عندكم كانفا؟"))
        self.assertEqual(len(self.bot.messages), 1)
        sent = self.bot.messages[0]
        self.assertEqual(sent["business_connection_id"], "business-connection-1")
        self.assertEqual(sent["chat_id"], 7001)
        self.assertIn("كانفا", sent["text"])
        self.assertIn("قوالب تصميم", sent["text"])
        self.assertIn("Canva Pro سنتين", sent["text"])
        self.assertIn("60ج", sent["text"])
        self.assertIn("900ج", sent["text"])
        self.assertNotIn("15ج", sent["text"])
        self.assertNotIn("600ج", sent["text"])
        self.assertIn("business_connection_id", sent)
        self.assertIsNotNone(sent["reply_markup"])
        self.assertIn("start=shop_canva", sent["reply_markup"].keyboard[0][0].url)

    def test_gemini_arabic_alias_shows_exact_package_features(self):
        self.manager.handle_business_message(make_message("بكام جيميناي"))
        text = self.bot.messages[0]["text"]
        self.assertIn("Google Gemini", text)
        self.assertIn("Gemini 18M", text)
        self.assertIn("250ج", text)
        self.assertIn("1000 Flow Credits", text)

    def test_catalog_does_not_show_unavailable_products(self):
        reply, _ = self.manager.build_reply("اعرض المنتجات")
        self.assertIn("كانفا", reply)
        self.assertIn("جيميناي", reply)
        self.assertNotIn("منتج مخفي", reply)

    def test_unknown_question_does_not_create_an_order(self):
        reply, markup = self.manager.build_reply("هل عندكم هاتف جديد؟")
        self.assertIn("اكتب اسم المنتج", reply)
        self.assertIsNone(markup)
        self.assertEqual(self.bot.messages, [])

    def test_greeting_and_human_handoff_have_safe_responses(self):
        greeting, _ = self.manager.build_reply("السلام عليكم")
        human, _ = self.manager.build_reply("عايز أكلم موظف")
        self.assertIn("GoPro Store", greeting)
        self.assertIn("فريق GoPro Store", human)

    def test_disabled_connection_does_not_reply(self):
        self.manager.handle_business_connection(make_connection(enabled=False))
        self.manager.handle_business_message(make_message("Canva"))
        self.assertEqual(self.bot.messages, [])

    def test_connection_without_can_reply_permission_does_not_reply(self):
        self.manager.handle_business_connection(make_connection(can_reply=False))
        self.manager.handle_business_message(make_message("Canva"))
        self.assertEqual(self.bot.messages, [])

    def test_message_from_another_connection_does_not_reply(self):
        self.manager.handle_business_message(make_message("Canva", connection_id="other-connection"))
        self.assertEqual(self.bot.messages, [])

    def test_connection_from_another_owner_is_rejected(self):
        self.manager.handle_business_connection(
            make_connection(connection_id="foreign-connection", owner_id=999999)
        )
        self.manager.handle_business_message(
            make_message("Canva", connection_id="foreign-connection")
        )
        self.assertEqual(self.bot.messages, [])

    def test_group_messages_are_ignored(self):
        self.manager.handle_business_message(make_message("Canva", chat_type="group"))
        self.assertEqual(self.bot.messages, [])

    def test_bot_and_business_sent_messages_are_ignored(self):
        self.manager.handle_business_message(make_message("Canva", is_bot=True))
        self.manager.handle_business_message(make_message("Canva", sender_business_bot=True))
        self.manager.handle_business_message(make_message("Canva", sender_id=5152178321))
        self.assertEqual(self.bot.messages, [])

    def test_slash_commands_are_not_intercepted(self):
        self.manager.handle_business_message(make_message("/start"))
        self.assertEqual(self.bot.messages, [])

    def test_human_request_notifies_admin_and_replies_in_business_chat(self):
        notices = []
        manager = BusinessAutoReplyManager(
            bot=self.bot,
            get_store_data_fn=lambda: self.store,
            settings_path=os.path.join(self.temp.name, "handoff_connection.json"),
            allowed_owner_id=5152178321,
            reply_cooldown_seconds=0,
            notify_admin_fn=notices.append,
        )
        manager.handle_business_connection(make_connection())
        manager.handle_business_message(make_message("عايز أكلم موظف", chat_id=7010))
        self.assertEqual(len(notices), 1)
        self.assertIn("طلب تدخل بشري", notices[0])
        self.assertIn("@test_customer", notices[0])
        self.assertIn("عايز أكلم موظف", notices[0])
        self.assertEqual(len(self.bot.messages), 1)
        self.assertIn("فريق GoPro Store", self.bot.messages[0]["text"])
        self.assertEqual(self.bot.messages[0]["business_connection_id"], "business-connection-1")

    def test_auto_reply_can_be_disabled_by_environment_configuration(self):
        manager = BusinessAutoReplyManager(
            bot=self.bot,
            get_store_data_fn=lambda: self.store,
            settings_path=os.path.join(self.temp.name, "disabled_connection.json"),
            allowed_owner_id=5152178321,
            enabled=False,
            reply_cooldown_seconds=0,
        )
        manager.handle_business_connection(make_connection())
        manager.handle_business_message(make_message("Canva", chat_id=7011))
        self.assertEqual(self.bot.messages, [])

    def test_connection_state_persists_and_is_scoped_to_owner(self):
        with open(self.manager.settings_path, "r", encoding="utf-8") as handle:
            state = json.load(handle)
        self.assertEqual(state["owner_id"], 5152178321)
        self.assertTrue(state["is_enabled"])
        self.assertTrue(state["can_reply"])
        restored = BusinessAutoReplyManager(
            bot=self.bot,
            get_store_data_fn=lambda: self.store,
            settings_path=self.manager.settings_path,
            allowed_owner_id=5152178321,
            reply_cooldown_seconds=0,
        )
        restored.handle_business_message(make_message("Canva", chat_id=7002))
        self.assertEqual(len(self.bot.messages), 1)

    def test_persisted_connection_for_another_owner_is_not_loaded(self):
        with open(self.manager.settings_path, "w", encoding="utf-8") as handle:
            json.dump({
                "connection_id": "foreign",
                "owner_id": 999999,
                "is_enabled": True,
                "can_reply": True,
            }, handle)
        restored = BusinessAutoReplyManager(
            bot=self.bot,
            get_store_data_fn=lambda: self.store,
            settings_path=self.manager.settings_path,
            allowed_owner_id=5152178321,
            reply_cooldown_seconds=0,
        )
        restored.handle_business_message(make_message("Canva", chat_id=7003))
        self.assertEqual(self.bot.messages, [])


if __name__ == "__main__":
    unittest.main()
