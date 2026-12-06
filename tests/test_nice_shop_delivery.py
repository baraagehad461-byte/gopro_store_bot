"""Regression tests for supplier-agnostic Telegram delivery extraction."""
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

    def test_generic_supplier_uses_common_delivery_extractor(self):
        payload = self.payload()
        adapter = self.adapter("omar-store.example")
        self.assertEqual(adapter._delivery_result(payload, None, True, creation=False)[0],
                         "Test delivery\nSecond delivery")
        self.assertIsNone(adapter._delivery_result(payload, None, False, creation=False)[0])

    def test_existing_delivery_mapping_preserved(self):
        adapter = self.adapter()
        payload = {**self.payload(), "custom_delivery": "Configured value"}
        self.assertEqual(adapter._delivery_result(
            payload, "custom_delivery", True, creation=False
        ), ("Configured value", ""))


class GenericSupplierDeliveryTests(unittest.TestCase):
    def adapter(self, with_status=True):
        endpoints = {"create_order": {"path": "/orders"}}
        if with_status:
            endpoints["order_status"] = {"path": "/orders/{order_id}"}
        return ConfigurableRestAdapter({
            "base_url": "https://omar-store.example",
            "endpoints_json": endpoints,
        })

    def test_nested_credentials_and_order_status_need_no_delivery_path(self):
        adapter = self.adapter()
        payload = {"data": {"order": {"id": "OM-100", "status": "success",
                                     "credentials": {"activation_code": "ABCD-1234"}}}}
        with patch.object(adapter, "_request", return_value=(200, payload)):
            result = adapter.create_order({"telegram_delivery": True})
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["external_order_id"], "OM-100")
        self.assertEqual(result["delivery"], {"activation_code": "ABCD-1234"})

    def test_immediate_delivery_does_not_require_get_order_endpoint(self):
        adapter = self.adapter(with_status=False)
        payload = {"data": {"id": "OM-200", "status": "completed", "delivery": "KEY-200"}}
        with patch.object(adapter, "_request", return_value=(200, payload)):
            result = adapter.create_order({"telegram_delivery": True})
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["delivery"], "KEY-200")


    def test_nested_order_status_overrides_wrapper_success(self):
        adapter = self.adapter()
        payload = {"status": "success", "data": {"order": {
            "status": "processing", "delivery_data": "NOT-YET-READY"}}}
        with patch.object(adapter, "_request", return_value=(200, payload)):
            result = adapter.create_order({"telegram_delivery": True})
        self.assertEqual(result["status"], "processing")
        self.assertEqual(result["raw_status"], "processing")

    def test_detects_nested_delivered_keys(self):
        adapter = self.adapter()
        payload = {"success": True, "response": {"result": {"order": {
            "status": "delivered", "delivered_keys": ["KEY-1", "KEY-2"]}}}}
        self.assertEqual(adapter._delivery_result(payload, None, True, creation=True)[0],
                         "KEY-1\nKEY-2")

    def test_configured_envelope_path_falls_back_to_named_artifact(self):
        adapter = self.adapter()
        payload = {"data": {"order": {"id": 12, "status": "completed", "license_key": "LIC-123"}}}
        self.assertEqual(adapter._delivery_result(payload, "data.order", True, creation=True)[0],
                         "LIC-123")

    def test_explicit_scalar_delivery_path_has_priority(self):
        adapter = self.adapter()
        payload = {"data": {"license_key": "AUTO-1"},
                   "custom": {"secret_value": "CUSTOM-2"}}
        self.assertEqual(adapter._delivery_result(
            payload, "custom.secret_value", True, creation=True
        )[0], "CUSTOM-2")

    def test_does_not_forward_an_order_envelope_without_delivery_fields(self):
        adapter = self.adapter()
        payload = {"data": {"order": {"id": 12, "status": "completed", "cost": 10}}}
        delivery, issue = adapter._delivery_result(payload, None, True, creation=True)
        self.assertIsNone(delivery)
        self.assertIn("لم يعثر", issue)

    def test_generic_status_lookup_detects_nested_completed_and_delivery(self):
        adapter = self.adapter()
        payload = {"data": {"order": {"id": "OM-100", "status": "successful",
                                      "delivery_data": "CODE-100"}}}
        with patch.object(adapter, "_read_supplier_state", return_value=(200, payload)):
            result = adapter.get_order_status("OM-100", {"telegram_delivery": True})
        self.assertTrue(result["supported"])
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["delivery"], "CODE-100")

    def test_telegram_sanitizer_is_supplier_agnostic(self):
        from gopro_ext.fulfillment import FulfillmentEngine
        text, issue = FulfillmentEngine._supplier_delivery_text({
            "activation_code": "SAFE-1234", "api_key": "DO-NOT-SEND", "status": "completed"
        })
        self.assertIn("SAFE-1234", text)
        self.assertNotIn("DO-NOT-SEND", text)
        self.assertEqual(issue, "")


if __name__ == "__main__":
    unittest.main()
