"""Unit and HTTP tests for store inventory summary, export precision, and roles."""

from __future__ import annotations

import json
import threading
import unittest
from decimal import Decimal
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from app.inventory import InventoryStore
from app.server import create_server


class TestInventoryDomain(unittest.TestCase):
    def test_add_summary_and_export_decimal_precision(self) -> None:
        store = InventoryStore()
        store.add_item(sku="SKU-100", name="鲜牛奶", store_code="ST-01", quantity=1, unit_price=Decimal("19.95"))
        store.add_item(sku="SKU-101", name="全麦吐司", store_code="ST-01", quantity=2, unit_price="8.50")

        summary = store.summarize_by_store()
        self.assertEqual(summary["ST-01"]["item_count"], 2)
        self.assertEqual(summary["ST-01"]["total_quantity"], 3)
        self.assertEqual(summary["ST-01"]["total_amount"], "36.95")

        exported_json = json.loads(store.export_json(role="manager"))
        self.assertEqual(exported_json["grand_total"], "36.95")
        self.assertEqual(exported_json["items"][0]["unit_price"], "19.95")

        exported_csv = store.export_csv(role="manager")
        self.assertIn("SKU-100,鲜牛奶,ST-01,1,19.95,19.95", exported_csv)

    def test_missing_store_code_is_rejected(self) -> None:
        store = InventoryStore()
        with self.assertRaisesRegex(ValueError, "store_code"):
            store.add_item(sku="SKU-200", name="矿泉水", store_code="", quantity=5, unit_price="2.00")

    def test_role_permissions_enforce_export_guard(self) -> None:
        store = InventoryStore()
        store.add_item(sku="SKU-300", name="鸡蛋", store_code="ST-02", quantity=1, unit_price="12.50", role="clerk")
        with self.assertRaises(PermissionError):
            store.export_csv(role="clerk")
        with self.assertRaises(PermissionError):
            store.add_item(sku="SKU-301", name="纸巾", store_code="ST-02", quantity=1, unit_price="5.00", role="guest")


class TestInventoryHttpServer(unittest.TestCase):
    def setUp(self) -> None:
        self.store = InventoryStore()
        self.server = create_server("127.0.0.1", 0, store=self.store)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def _url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    def test_http_crud_summary_export_and_ui(self) -> None:
        payload = json.dumps(
            {"sku": "SKU-900", "name": "橙汁", "store_code": "ST-09", "quantity": 1, "unit_price": "19.95"}
        ).encode("utf-8")
        req = Request(
            self._url("/api/inventory/items"),
            data=payload,
            headers={"Content-Type": "application/json", "X-User-Role": "clerk"},
            method="POST",
        )
        with urlopen(req, timeout=5) as resp:
            self.assertEqual(resp.status, 201)
            created = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(created["line_total"], "19.95")

        with urlopen(self._url("/api/inventory/summary"), timeout=5) as resp:
            summary = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(summary["stores"]["ST-09"]["total_amount"], "19.95")

        req_clerk = Request(self._url("/api/inventory/export?format=json"), headers={"X-User-Role": "clerk"})
        with self.assertRaises(HTTPError) as exc_ctx:
            urlopen(req_clerk, timeout=5)
        self.assertEqual(exc_ctx.exception.code, 403)

        req_mgr = Request(self._url("/api/inventory/export?format=json"), headers={"X-User-Role": "manager"})
        with urlopen(req_mgr, timeout=5) as resp:
            exported = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(exported["grand_total"], "19.95")

        with urlopen(self._url("/ui/index.html"), timeout=5) as resp:
            html = resp.read().decode("utf-8")
        self.assertIn("门店盘点微应用", html)


if __name__ == "__main__":
    unittest.main()
