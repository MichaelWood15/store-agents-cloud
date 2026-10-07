"""End-to-end tests: MCP client -> MCP server -> HTTP -> fake Medusa.

Run from the server folder:  python3 -m unittest -v
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mcp import Client, StdioServerParameters  # noqa: E402

from medusa_mcp.http import MedusaClient, NotAllowedError, _encode_query  # noqa: E402
from medusa_mcp.safety import AuditLog  # noqa: E402
from medusa_mcp.server import build_server  # noqa: E402
from tests.fake_medusa import VALID_KEY, FakeMedusa  # noqa: E402

WRITE_TOOLS = {"refund_payment", "cancel_order", "create_fulfillment", "create_shipment", "adjust_stock", "create_return"}


def payload(result) -> dict:
    """Decode a tool result's JSON text content."""
    return json.loads(result.content[0].text)


def error_text(result) -> str:
    assert result.is_error, f"expected an error, got {result.content[0].text[:200]}"
    return result.content[0].text


class Base(unittest.IsolatedAsyncioTestCase):
    mode = "write"

    def setUp(self) -> None:
        self.fake = FakeMedusa().__enter__()
        self.tmp = tempfile.TemporaryDirectory()
        self.audit_path = Path(self.tmp.name) / "audit.jsonl"
        self.client = MedusaClient(self.fake.url, VALID_KEY, read_only=self.mode == "read")
        self.server = build_server(self.client, mode=self.mode, audit=AuditLog(self.audit_path))

    def tearDown(self) -> None:
        self.fake.__exit__()
        self.tmp.cleanup()

    def _callTestMethod(self, method):
        # The MCP client's task group must be entered and exited in the same task,
        # so open it around each test body rather than in asyncSetUp/asyncTearDown.
        async def run_with_client():
            async with Client(self.server) as self.mcp:
                await method()

        self._callAsync(run_with_client)

    async def call(self, name: str, **args):
        return await self.mcp.call_tool(name, args)


# ---------------------------------------------------------------------- #
class TestReadMode(Base):
    mode = "read"

    async def test_only_read_tools_are_exposed(self):
        names = {t.name for t in (await self.mcp.list_tools()).tools}
        self.assertEqual(len(names), 12)
        self.assertFalse(names & WRITE_TOOLS)

    async def test_read_tools_are_annotated_read_only(self):
        for t in (await self.mcp.list_tools()).tools:
            self.assertTrue(t.annotations.read_only_hint, t.name)

    async def test_client_refuses_writes_in_read_mode(self):
        with self.assertRaises(NotAllowedError):
            self.client.post("/admin/payments/pay_1/refund", {"amount": 1})
        self.assertEqual(self.fake.posts(), [])


class TestClientSafety(unittest.TestCase):
    def test_rejects_non_secret_key(self):
        with self.assertRaises(ValueError):
            MedusaClient("http://x", "pk_publishable")

    def test_allowlist_blocks_unlisted_paths(self):
        c = MedusaClient("http://127.0.0.1:9", VALID_KEY, read_only=False)
        with self.assertRaises(NotAllowedError):
            c.get("/admin/users")
        with self.assertRaises(NotAllowedError):
            c.post("/admin/api-keys", {})
        with self.assertRaises(NotAllowedError):
            c.get("/admin/orders/../users")

    def test_query_encoding_matches_medusa_operator_format(self):
        q = _encode_query({"created_at": {"$gte": "2026-09-01", "$lt": None}, "status": ["pending", "completed"], "x": None})
        self.assertEqual(q, "created_at[$gte]=2026-09-01&status=pending&status=completed")


# ---------------------------------------------------------------------- #
class TestReads(Base):
    async def test_bad_api_key_surfaces_401(self):
        bad = MedusaClient(self.fake.url, "sk_wrong", read_only=True)
        async with Client(build_server(bad)) as c:
            r = await c.call_tool("list_orders", {})
            self.assertIn("401", error_text(r))

    async def test_list_orders_filters_and_sorting(self):
        r = payload(await self.call("list_orders", created_after="2026-09-01", created_before="2026-09-30"))
        self.assertEqual(r["count"], 3)
        self.assertEqual([o["display_id"] for o in r["orders"]], [1003, 1002, 1001])
        q = self.fake.requests[-1]["query"]
        self.assertEqual(q["created_at[$gte]"], ["2026-09-01"])
        self.assertIn("currency_code", q["fields"][0])

        r = payload(await self.call("list_orders", status="pending"))
        self.assertEqual([o["id"] for o in r["orders"]], ["order_1"])

    async def test_list_orders_rejects_bad_status(self):
        self.assertTrue((await self.call("list_orders", status="shipped")).is_error)

    async def test_get_order_detail(self):
        r = payload(await self.call("get_order", order_id="order_1"))
        self.assertEqual(r["items"][0]["sku"], "LASH-01")
        self.assertEqual(r["payments"][0]["refunded_total"], 20.0)
        self.assertEqual(r["fulfillments"][0]["id"], "ful_1")
        self.assertNotIn("address_1", r["ship_to"])  # street address is trimmed

    async def test_get_order_falls_back_when_fields_rejected(self):
        self.fake.reject_fields = True
        r = payload(await self.call("get_order", order_id="order_1"))
        self.assertEqual(r["id"], "order_1")

    async def test_unknown_order_is_a_tool_error(self):
        self.assertIn("404", error_text(await self.call("get_order", order_id="order_missing")))

    async def test_customer_with_recent_orders(self):
        r = payload(await self.call("get_customer", customer_id="cus_1"))
        self.assertEqual(r["order_count"], 2)
        self.assertEqual(r["recent_orders"][0]["id"], "order_3")

    async def test_list_customers_by_email(self):
        r = payload(await self.call("list_customers", email="ben@example.com"))
        self.assertEqual(r["customers"][0]["id"], "cus_2")

    async def test_inventory_location_filter(self):
        r = payload(await self.call("list_inventory", sku="SKU-005", location_id="sloc_east"))
        self.assertEqual(len(r["inventory_items"][0]["levels"]), 1)
        self.assertEqual(r["inventory_items"][0]["levels"][0]["available_quantity"], 3)

    async def test_low_stock_paginates_and_sorts(self):
        r = payload(await self.call("get_low_stock", threshold=5, location_id="sloc_east"))
        self.assertEqual(r["items_scanned"], 150)
        self.assertFalse(r["scan_truncated"])
        avail = [x["available_quantity"] for x in r["low_stock"]]
        self.assertEqual(avail, sorted(avail))
        self.assertTrue(all(a < 5 for a in avail))
        self.assertTrue(all(x["location_id"] == "sloc_east" for x in r["low_stock"]))
        self.assertGreater(len([x for x in self.fake.requests if x["path"] == "/admin/inventory-items"]), 1)

    async def test_low_stock_reports_truncation(self):
        r = payload(await self.call("get_low_stock", threshold=5, max_items=120))
        self.assertEqual(r["items_scanned"], 120)
        self.assertTrue(r["scan_truncated"])

    async def test_sales_summary_excludes_canceled(self):
        r = payload(await self.call("sales_summary", created_after="2026-09-01", created_before="2026-10-01"))
        self.assertEqual(r["orders_scanned"], 3)
        self.assertEqual(r["revenue_by_currency"], {"USD": 175.5})
        self.assertEqual(r["orders_by_status"]["canceled"], 1)

    async def test_reference_lists(self):
        self.assertEqual(payload(await self.call("list_stock_locations"))["stock_locations"][0]["id"], "sloc_east")
        self.assertEqual(payload(await self.call("list_refund_reasons"))["refund_reasons"][0]["id"], "refr_damaged")
        self.assertEqual(payload(await self.call("list_return_reasons"))["return_reasons"][0]["id"], "rr_size")
        self.assertEqual(payload(await self.call("list_returns", order_id="order_2"))["count"], 1)

    async def test_returns_include_item_detail(self):
        r = payload(await self.call("list_returns", order_id="order_2"))["returns"][0]
        self.assertEqual(r["items"], [{
            "id": "retitem_0", "item_id": "item_2_0", "quantity": 1, "received_quantity": 1,
            "reason_id": "rr_size", "title": "Hoodie", "variant_title": "M", "unit_price": 40,
            "sku": "HOOD-M", "reason": "Wrong size",
        }])

    async def test_returns_fall_back_when_fields_rejected(self):
        self.fake.reject_fields = True
        r = payload(await self.call("list_returns", order_id="order_2"))["returns"][0]
        self.assertEqual(r["id"], "ret_0")
        self.assertNotIn("items", r)


# ---------------------------------------------------------------------- #
class TestWrites(Base):
    async def test_write_tools_present_and_annotated(self):
        tools = {t.name: t for t in (await self.mcp.list_tools()).tools}
        self.assertTrue(WRITE_TOOLS <= set(tools))
        self.assertTrue(tools["refund_payment"].annotations.destructive_hint)
        self.assertFalse(tools["refund_payment"].annotations.read_only_hint)

    async def test_refund_requires_confirmation(self):
        prev = payload(await self.call("refund_payment", payment_id="pay_1", amount=30, refund_reason_id="refr_damaged"))
        self.assertEqual(prev["status"], "confirmation_required")
        self.assertEqual(prev["preview"]["refundable"], 100.0)
        self.assertEqual(self.fake.posts(), [])  # nothing sent yet

        done = payload(await self.call("refund_payment", payment_id="pay_1", amount=30,
                                       refund_reason_id="refr_damaged", confirmation_token=prev["confirmation_token"]))
        self.assertEqual(done["status"], "done")
        self.assertEqual(done["payment"]["refunded_total"], 50.0)
        self.assertEqual(self.fake.posts(), ["POST /admin/payments/pay_1/refund"])
        self.assertEqual(self.fake.requests[-1]["body"], {"amount": 30, "refund_reason_id": "refr_damaged"})

        # Token is single use.
        again = await self.call("refund_payment", payment_id="pay_1", amount=30,
                                refund_reason_id="refr_damaged", confirmation_token=prev["confirmation_token"])
        self.assertIn("already used", error_text(again))
        self.assertEqual(len(self.fake.posts()), 1)

    async def test_token_cannot_be_reused_for_different_arguments(self):
        prev = payload(await self.call("refund_payment", payment_id="pay_1", amount=5))
        r = await self.call("refund_payment", payment_id="pay_1", amount=90, confirmation_token=prev["confirmation_token"])
        self.assertIn("differ", error_text(r))
        self.assertEqual(self.fake.posts(), [])

    async def test_token_cannot_cross_tools(self):
        prev = payload(await self.call("cancel_order", order_id="order_1"))
        r = await self.call("refund_payment", payment_id="pay_1", confirmation_token=prev["confirmation_token"])
        self.assertTrue(r.is_error)
        self.assertEqual(self.fake.posts(), [])

    async def test_full_refund_sends_explicit_amount(self):
        prev = payload(await self.call("refund_payment", payment_id="pay_1"))
        self.assertEqual(prev["preview"]["refund_amount"], 100.0)
        await self.call("refund_payment", payment_id="pay_1", confirmation_token=prev["confirmation_token"])
        self.assertEqual(self.fake.requests[-1]["body"], {"amount": 100.0})

    async def test_refund_over_refundable_is_rejected(self):
        self.assertIn("more than the refundable", error_text(await self.call("refund_payment", payment_id="pay_1", amount=500)))

    async def test_refund_nothing_captured(self):
        self.assertIn("nothing refundable", error_text(await self.call("refund_payment", payment_id="pay_2")))

    async def test_cancel_order(self):
        prev = payload(await self.call("cancel_order", order_id="order_1"))
        self.assertIn("#1001", prev["preview"]["summary"])
        done = payload(await self.call("cancel_order", order_id="order_1", confirmation_token=prev["confirmation_token"]))
        self.assertEqual(done["order"]["status"], "canceled")
        self.assertIn("already canceled", error_text(await self.call("cancel_order", order_id="order_1")))

    async def test_fulfillment_validates_and_executes(self):
        bad = await self.call("create_fulfillment", order_id="order_1", items=[{"id": "item_1", "quantity": 5}])
        self.assertIn("exceeds ordered", error_text(bad))
        bad = await self.call("create_fulfillment", order_id="order_1", items=[{"id": "nope", "quantity": 1}])
        self.assertIn("not on order", error_text(bad))

        args = {"order_id": "order_1", "items": [{"id": "item_1", "quantity": 2}], "location_id": "sloc_east", "notify_customer": False}
        prev = payload(await self.call("create_fulfillment", **args))
        self.assertEqual(prev["preview"]["lines"][0]["sku"], "LASH-01")
        payload(await self.call("create_fulfillment", **args, confirmation_token=prev["confirmation_token"]))
        self.assertEqual(self.fake.requests[-1]["body"],
                         {"items": [{"id": "item_1", "quantity": 2}], "no_notification": True, "location_id": "sloc_east"})

    async def test_shipment_requires_all_tracking_fields(self):
        r = await self.call("create_shipment", order_id="order_1", fulfillment_id="ful_1",
                            items=[{"id": "item_1", "quantity": 2}], tracking_number="1Z999")
        self.assertIn("all of tracking_number", error_text(r))

        args = {"order_id": "order_1", "fulfillment_id": "ful_1", "items": [{"id": "item_1", "quantity": 2}],
                "tracking_number": "1Z999", "tracking_url": "https://track.example/1Z999", "label_url": "https://labels.example/1.pdf"}
        prev = payload(await self.call("create_shipment", **args))
        payload(await self.call("create_shipment", **args, confirmation_token=prev["confirmation_token"]))
        self.assertEqual(self.fake.requests[-1]["body"]["labels"][0]["tracking_number"], "1Z999")

    async def test_adjust_stock(self):
        r = await self.call("adjust_stock", inventory_item_id="iitem_5", location_id="sloc_east", stocked_quantity=1)
        self.assertIn("below the 2 unit(s) reserved", error_text(r))
        self.assertTrue((await self.call("adjust_stock", inventory_item_id="iitem_5", location_id="sloc_east")).is_error)

        args = {"inventory_item_id": "iitem_5", "location_id": "sloc_east", "stocked_quantity": 40}
        prev = payload(await self.call("adjust_stock", **args))
        self.assertEqual(prev["preview"]["current"]["stocked_quantity"], 5)
        done = payload(await self.call("adjust_stock", **args, confirmation_token=prev["confirmation_token"]))
        self.assertEqual(done["level"]["available_quantity"], 38)

    async def test_create_return_runs_steps_in_order(self):
        args = {"order_id": "order_1", "items": [{"id": "item_1", "quantity": 1, "reason_id": "rr_size"}],
                "return_shipping_option_id": "so_return", "note": "Customer emailed"}
        prev = payload(await self.call("create_return", **args))
        self.assertEqual(prev["preview"]["lines"][0]["reason_id"], "rr_size")
        done = payload(await self.call("create_return", **args, confirmation_token=prev["confirmation_token"]))
        self.assertEqual(done["return"]["status"], "requested")
        rid = done["return"]["id"]
        self.assertEqual(self.fake.posts(), [
            "POST /admin/returns",
            f"POST /admin/returns/{rid}/request-items",
            f"POST /admin/returns/{rid}/shipping-method",
            f"POST /admin/returns/{rid}/request",
        ])

    async def test_create_return_rolls_back_on_failure(self):
        self.fake.fail_paths.add(r"/admin/returns/[^/]+/request-items")
        args = {"order_id": "order_1", "items": [{"id": "item_1", "quantity": 1}]}
        prev = payload(await self.call("create_return", **args))
        r = await self.call("create_return", **args, confirmation_token=prev["confirmation_token"])
        self.assertIn("it was canceled", error_text(r))
        self.assertTrue(self.fake.posts()[-1].endswith("/cancel"))

    async def test_audit_log_records_calls(self):
        prev = payload(await self.call("refund_payment", payment_id="pay_1", amount=1))
        await self.call("refund_payment", payment_id="pay_1", amount=1, confirmation_token=prev["confirmation_token"])
        await self.call("get_order", order_id="order_missing")
        lines = [json.loads(l) for l in self.audit_path.read_text().splitlines()]
        self.assertEqual([(l["tool"], l["outcome"]) for l in lines], [
            ("refund_payment", "confirmation_required"), ("refund_payment", "done"), ("get_order", "error")])


# ---------------------------------------------------------------------- #
class TestStdioLaunch(unittest.IsolatedAsyncioTestCase):
    """Starts the real entry point as a subprocess, as Claude Desktop would."""

    async def test_read_server_over_stdio(self):
        with FakeMedusa() as fake, tempfile.TemporaryDirectory() as tmp:
            params = StdioServerParameters(
                command=sys.executable,
                args=["-m", "medusa_mcp", "--mode", "read"],
                cwd=str(Path(__file__).resolve().parents[1]),
                env={**os.environ, "MEDUSA_BASE_URL": fake.url, "MEDUSA_API_KEY": VALID_KEY,
                     "MEDUSA_MCP_AUDIT_LOG": str(Path(tmp) / "a.jsonl")},
            )
            async with Client(params) as c:
                names = {t.name for t in (await c.list_tools()).tools}
                self.assertNotIn("refund_payment", names)
                r = payload(await c.call_tool("list_orders", {"limit": 2}))
                self.assertEqual(r["count"], 4)
                self.assertEqual(len(r["orders"]), 2)


if __name__ == "__main__":
    unittest.main()
