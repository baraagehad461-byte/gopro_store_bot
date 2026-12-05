"""Regression tests for Nice Shop Telegram delivery response fields."""
import unittest
from unittest.mock import patch

from gopro_ext.supplier_adapters import ConfigurableRestAdapter, SupplierAPIError


class NiceShopDeliveryTests(unittest.TestCase):
    def adapter(self, host="my-server-4511db.subhub.tr"):
        return ConfigurableRestAdapter({
            "base_url": "https://" + host,
            "endpoints_json": {"order_status": {"path": "/v1/order/{order_id}"},
                               "create_order": {"path": "/v1/order"}},
        })

    def payload(self):
        order = {"order_id": 706, "public_id": "ORD-5CF146E8",
                 "status": "delivered", "delivered_key": "Test delivery",
                 "delivered_keys": ["Test delivery", "Second delivery"]}
        return {"success": True, **order, "order": dict(order)}

    def test_status_accepts_both_reference_types(self):
        adapter = self.adapter()
        for reference in ("706", "ORD-5CF146E8"):
            with self.subTest(reference=reference), patch.object(
                adapter, "_read_supplier_state", return_value=(200, self.payload())
            ):
                result = adapter.get_order_status(reference, {"telegram_delivery": True})
                self.assertEqual(result["status"], "completed")
                self.assertEqual(result["delivery"], "Test delivery\nSecond delivery")

    def test_wrong_reference_is_rejected(self):
        adapter = self.adapter()
        for reference in ("707", "ORD-WRONG"):
            with self.subTest(reference=reference), patch.object(
                adapter, "_read_supplier_state", return_value=(200, self.payload())
            ):
                with self.assertRaises(SupplierAPIError):
                    adapter.get_order_status(reference, {"telegram_delivery": True})

    def test_creation_uses_delivery_list(self):
        adapter = self.adapter()
        with patch.object(adapter, "_request", return_value=(200, self.payload())):
            result = adapter.create_order({"telegram_delivery": True})
        self.assertEqual(result["delivery"], "Test delivery\nSecond delivery")

    def test_nested_single_key(self):
        adapter = self.adapter()
        self.assertEqual(adapter._delivery_result(
            {"order": {"delivered_key": "Test delivery"}}, None, True, creation=False
        ), ("Test delivery", ""))

    def test_other_supplier_and_non_telegram_unchanged(self):
        payload = self.payload()
        for adapter, telegram in ((self.adapter("example.com"), True), (self.adapter(), False)):
            self.assertIsNone(adapter._delivery_result(payload, None, telegram, creation=False)[0])

    def test_existing_delivery_mapping_preserved(self):
        adapter = self.adapter()
        payload = {**self.payload(), "custom_delivery": "Configured value"}
        self.assertEqual(adapter._delivery_result(
            payload, "custom_delivery", True, creation=False
        ), ("Configured value", ""))


if __name__ == "__main__":
    unittest.main()
