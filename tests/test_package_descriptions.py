# -*- coding: utf-8 -*-
"""Isolated tests for independent per-package descriptions in main.py."""

from __future__ import annotations

import hashlib
import json
import os
import py_compile
import shutil
import tempfile
import types as py_types
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROTECTED_FILES = [
    "store_data.json",
    "admins.json",
    "resellers.json",
    "coupons.json",
    "user_roles.json",
    "shop_bot.sqlite3",
]


def _sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


class PackageDescriptionTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.baseline_hashes = {f: _sha256(os.path.join(REPO_ROOT, f)) for f in PROTECTED_FILES}
        cls.tmpdir = tempfile.TemporaryDirectory()
        for f in PROTECTED_FILES:
            shutil.copyfile(os.path.join(REPO_ROOT, f), os.path.join(cls.tmpdir.name, f))
        os.environ["SHOP_BOT_DB_PATH"] = os.path.join(cls.tmpdir.name, "shop_bot.sqlite3")
        os.environ["GOPRO_EXTENSIONS_DB_PATH"] = os.path.join(cls.tmpdir.name, "ext.sqlite3")
        os.environ.setdefault("GOPRO_ENCRYPTION_KEY", "test-only-encryption-key-not-for-prod")
        # main.py now requires a token from the environment; tests use a fake
        # value and never make Telegram network requests.
        os.environ.setdefault("BOT_TOKEN", "123456:TEST_ONLY_NOT_A_REAL_TOKEN")

        import main as bot_main
        cls.bot_main = bot_main
        cls.bot_main.STORE_DATA_PATH = os.path.join(cls.tmpdir.name, "store_data.json")
        cls.bot_main.ADMINS_PATH = os.path.join(cls.tmpdir.name, "admins.json")
        cls.bot_main.USER_ROLES_PATH = os.path.join(cls.tmpdir.name, "user_roles.json")
        cls.bot_main.RESELLERS_PATH = os.path.join(cls.tmpdir.name, "resellers.json")
        cls.bot_main.COUPONS_PATH = os.path.join(cls.tmpdir.name, "coupons.json")
        cls.bot_main.WAITLIST_PATH = os.path.join(cls.tmpdir.name, "waitlist.json")

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmpdir.cleanup()
        for f in PROTECTED_FILES:
            assert cls.baseline_hashes[f] == _sha256(os.path.join(REPO_ROOT, f)), f"Protected file {f} changed!"

    def tearDown(self) -> None:
        for f in PROTECTED_FILES:
            self.assertEqual(self.baseline_hashes[f], _sha256(os.path.join(REPO_ROOT, f)))

    def test_checkout_cache_and_live_payment_policy(self):
        from unittest.mock import patch
        m = self.bot_main
        user = 987654321
        m._membership_cache.pop(user, None)
        with patch.object(m, "is_admin", return_value=False), patch.object(
            m.bot, "get_chat_member", return_value=py_types.SimpleNamespace(status="member")
        ) as membership:
            self.assertTrue(m.is_user_subscribed(user, cached_navigation=True))
            self.assertTrue(m.is_user_subscribed(user, cached_navigation=True))
            self.assertEqual(membership.call_count, 2)
            self.assertTrue(m.is_user_subscribed(user))
            self.assertEqual(membership.call_count, 4)
            membership.return_value = py_types.SimpleNamespace(status="left")
            self.assertFalse(m.is_user_subscribed(user))
            self.assertNotIn(user, m._membership_cache)
        self.assertIn("handle_buy_click", m._CHECKOUT_NAVIGATION_CALLBACKS)
        self.assertIn("handle_use_coupon_click", m._CHECKOUT_NAVIGATION_CALLBACKS)
        self.assertNotIn("handle_wallet_yes", m._CHECKOUT_NAVIGATION_CALLBACKS)

    def test_wallet_read_optimization_matches_original_calculation(self):
        m = self.bot_main
        user = 987654322
        for request in (None, 123):
            expected = max(m.Decimal("0.0"), m.get_user_wallet_balance(user) -
                           m.get_user_pending_wallet_usage(user, exclude_request_id=request))
            self.assertEqual(m.get_user_available_wallet_balance(user, request), expected)

    def test_syntax_and_admin_menu_button(self):
        py_compile.compile(os.path.join(REPO_ROOT, "main.py"), doraise=True)
        kb = self.bot_main.build_admin_main_keyboard()
        labels = [btn.text for row in kb.keyboard for btn in row]
        self.assertIn("✏️ تعديل وصف الباقة", labels)

    def test_add_edit_remove_package_description_independently(self):
        store = self.bot_main.get_store_data()
        prod_key = next(iter(store.keys()))
        packages = store[prod_key]["packages"]
        self.assertGreaterEqual(len(packages), 2)
        target_pkg = packages[0]
        sibling_pkg = packages[1]
        orig_prod_desc = store[prod_key].get("description", "")
        orig_sibling_desc = self.bot_main.get_package_description(sibling_pkg)
        orig_retail_price = target_pkg.get("retail_price")

        # 1. Add multiline Arabic + English + emoji description
        multiline_desc = "🚀 تفعيل فوري لحسابك\n✅ Canva Pro 1 Year\n⚠️ ضمان 30 يوم & دعم كامل"
        ok, _, _, err = self.bot_main.set_package_description(prod_key, target_pkg["id"], multiline_desc)
        self.assertTrue(ok, err)

        # Reload from temp JSON to verify persistence across restarts
        reloaded = self.bot_main.get_store_data()
        reloaded_target = next(p for p in reloaded[prod_key]["packages"] if p["id"] == target_pkg["id"])
        reloaded_sibling = next(p for p in reloaded[prod_key]["packages"] if p["id"] == sibling_pkg["id"])
        self.assertEqual(self.bot_main.get_package_description(reloaded_target), multiline_desc)
        self.assertEqual(reloaded[prod_key].get("description", ""), orig_prod_desc)
        self.assertEqual(self.bot_main.get_package_description(reloaded_sibling), orig_sibling_desc)
        self.assertEqual(reloaded_target.get("retail_price"), orig_retail_price)

        # 2. Edit existing description
        updated_desc = "✨ وصف محدث للباقة فقط"
        ok2, _, _, _ = self.bot_main.set_package_description(prod_key, target_pkg["id"], updated_desc)
        self.assertTrue(ok2)
        self.assertEqual(
            self.bot_main.get_package_description(
                next(p for p in self.bot_main.get_store_data()[prod_key]["packages"] if p["id"] == target_pkg["id"])
            ),
            updated_desc,
        )

        # 3. Remove description cleanly; package without description still works
        ok3, _, _, _ = self.bot_main.set_package_description(prod_key, target_pkg["id"], "")
        self.assertTrue(ok3)
        cleared_pkg = next(p for p in self.bot_main.get_store_data()[prod_key]["packages"] if p["id"] == target_pkg["id"])
        self.assertEqual(self.bot_main.get_package_description(cleared_pkg), "")
        self.assertEqual(self.bot_main.get_package_description({"id": "legacy_no_desc", "label": "X"}), "")

    def test_admin_authorization_and_customer_package_rendering(self):
        store = self.bot_main.get_store_data()
        prod_key = next(iter(store.keys()))
        pkg_id = store[prod_key]["packages"][0]["id"]

        # Non-admin cannot set package description via text handler
        non_admin_id = 999888777
        self.assertFalse(self.bot_main.is_admin(non_admin_id))
        self.bot_main.admin_action_states[non_admin_id] = {
            "action": "edit_package_description",
            "prod_key": prod_key,
            "pkg_id": pkg_id,
        }
        fake_msg = py_types.SimpleNamespace(
            from_user=py_types.SimpleNamespace(id=non_admin_id),
            text="Hacked description",
            chat=py_types.SimpleNamespace(id=non_admin_id),
        )
        self.bot_main.handle_admin_text_inputs(fake_msg)
        self.assertNotIn(non_admin_id, self.bot_main.admin_action_states)

        # Customer view renders the package description when present & omits cleanly when removed
        captured = []
        orig_send_photo = self.bot_main.bot.send_photo
        orig_send_msg = self.bot_main.bot.send_message
        orig_answer = self.bot_main.bot.answer_callback_query
        orig_delete = self.bot_main.bot.delete_message
        orig_edit = self.bot_main.safe_edit_message_text
        orig_require_subscription = self.bot_main.require_subscription
        orig_track_user_activity = self.bot_main.track_user_activity

        self.bot_main.set_package_description(prod_key, pkg_id, "🎯 وصف خاص بالباقة <test>")
        try:
            # This test exercises package rendering, not the live Telegram
            # membership API. Keep the production subscription gate enabled.
            self.bot_main.require_subscription = lambda *a, **kw: True
            self.bot_main.track_user_activity = lambda *a, **kw: None
            self.bot_main.bot.answer_callback_query = lambda *a, **kw: None
            self.bot_main.bot.delete_message = lambda *a, **kw: None
            self.bot_main.bot.send_photo = lambda cid, photo, caption="", **kw: captured.append(caption)
            self.bot_main.bot.send_message = lambda cid, text, **kw: captured.append(text)
            self.bot_main.safe_edit_message_text = lambda call, text, **kw: captured.append(text)

            call = py_types.SimpleNamespace(
                id="cb1",
                data=f"pkg_{prod_key}_{pkg_id}",
                from_user=py_types.SimpleNamespace(id=1234567, username="cust", first_name="Ali", last_name=""),
                message=py_types.SimpleNamespace(chat=py_types.SimpleNamespace(id=1234567), message_id=1),
            )
            self.bot_main.handle_package_view(call)
            self.assertTrue(captured)
            self.assertIn("🎯 وصف خاص بالباقة &lt;test&gt;", captured[-1])
        finally:
            self.bot_main.bot.send_photo = orig_send_photo
            self.bot_main.bot.send_message = orig_send_msg
            self.bot_main.bot.answer_callback_query = orig_answer
            self.bot_main.bot.delete_message = orig_delete
            self.bot_main.safe_edit_message_text = orig_edit
            self.bot_main.require_subscription = orig_require_subscription
            self.bot_main.track_user_activity = orig_track_user_activity


if __name__ == "__main__":
    unittest.main()
