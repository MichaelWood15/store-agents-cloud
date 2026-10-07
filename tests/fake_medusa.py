"""A small in-memory imitation of the Medusa v2 Admin API, for tests only.

It mimics the response shapes found in the Medusa repo
(packages/core/types/src/http/*/admin/responses.ts): single resources under a
singular key, lists under a plural key with count/offset/limit. It is NOT a
substitute for testing against a real Medusa instance.
"""

from __future__ import annotations

import base64
import copy
import json
import re
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

VALID_KEY = "sk_test_demo"


def seed() -> dict[str, Any]:
    customers = [
        {"id": "cus_1", "email": "ana@example.com", "first_name": "Ana", "last_name": "Diaz", "created_at": "2026-01-05T10:00:00Z"},
        {"id": "cus_2", "email": "ben@example.com", "first_name": "Ben", "last_name": "Okoro", "created_at": "2026-02-11T10:00:00Z"},
    ]
    orders = [
        {
            "id": "order_1", "display_id": 1001, "status": "pending", "total": 120.0, "currency_code": "usd",
            "email": "ana@example.com", "customer_id": "cus_1", "created_at": "2026-09-10T12:00:00Z",
            "subtotal": 110.0, "tax_total": 10.0, "shipping_total": 0.0, "discount_total": 0.0,
            "items": [
                {"id": "item_1", "title": "Lash Serum", "quantity": 2, "unit_price": 40.0, "total": 80.0, "variant": {"sku": "LASH-01"}},
                {"id": "item_2", "title": "Brow Gel", "quantity": 1, "unit_price": 30.0, "total": 30.0, "variant": {"sku": "BROW-01"}},
            ],
            "shipping_address": {"first_name": "Ana", "last_name": "Diaz", "address_1": "1 Main St", "city": "Austin", "country_code": "us"},
            "payment_collections": [{"payments": [{
                "id": "pay_1", "amount": 120.0, "currency_code": "usd", "captured_at": "2026-09-10T12:05:00Z",
                "captures": [{"id": "capt_1", "amount": 120.0}], "refunds": [{"id": "ref_0", "amount": 20.0, "note": "late"}],
            }]}],
            "fulfillments": [{"id": "ful_1", "location_id": "sloc_east", "created_at": "2026-09-11T09:00:00Z"}],
        },
        {
            "id": "order_2", "display_id": 1002, "status": "completed", "total": 55.5, "currency_code": "usd",
            "email": "ben@example.com", "customer_id": "cus_2", "created_at": "2026-09-20T12:00:00Z",
            "items": [{"id": "item_3", "title": "Lash Serum", "quantity": 1, "unit_price": 40.0, "total": 40.0, "variant": {"sku": "LASH-01"}}],
            "payment_collections": [{"payments": [{"id": "pay_2", "amount": 55.5, "currency_code": "usd", "captures": [], "refunds": []}]}],
        },
        {
            "id": "order_3", "display_id": 1003, "status": "canceled", "total": 999.0, "currency_code": "usd",
            "email": "ana@example.com", "customer_id": "cus_1", "created_at": "2026-09-25T12:00:00Z", "items": [],
        },
        {
            "id": "order_4", "display_id": 1004, "status": "completed", "total": 80.0, "currency_code": "eur",
            "email": "ben@example.com", "customer_id": "cus_2", "created_at": "2026-08-01T12:00:00Z", "items": [],
        },
    ]
    inventory = []
    for n in range(150):
        stocked = n % 40
        inventory.append({
            "id": f"iitem_{n}", "sku": f"SKU-{n:03d}", "title": f"Product {n}",
            "location_levels": [
                {"id": f"ilev_{n}_e", "inventory_item_id": f"iitem_{n}", "location_id": "sloc_east",
                 "stocked_quantity": stocked, "reserved_quantity": 2 if stocked >= 2 else 0,
                 "incoming_quantity": 0, "available_quantity": stocked - (2 if stocked >= 2 else 0)},
                {"id": f"ilev_{n}_w", "inventory_item_id": f"iitem_{n}", "location_id": "sloc_west",
                 "stocked_quantity": 50, "reserved_quantity": 0, "incoming_quantity": 5, "available_quantity": 50},
            ],
        })
    return {
        "customers": customers,
        "orders": orders,
        "inventory": inventory,
        "stock_locations": [{"id": "sloc_east", "name": "East Warehouse"}, {"id": "sloc_west", "name": "West Warehouse"}],
        "returns": [{
            "id": "ret_0", "order_id": "order_2", "status": "received", "created_at": "2026-09-22T12:00:00Z",
            "items": [{
                "id": "retitem_0", "item_id": "item_2_0", "quantity": 1, "received_quantity": 1,
                "reason_id": "rr_size", "note": None,
                "item": {"id": "item_2_0", "title": "Hoodie", "variant_title": "M", "variant_sku": "HOOD-M", "unit_price": 40},
                "reason": {"id": "rr_size", "label": "Wrong size", "value": "wrong_size"},
            }],
        }],
        "refund_reasons": [{"id": "refr_damaged", "label": "Damaged", "code": "damaged"}],
        "return_reasons": [{"id": "rr_size", "label": "Wrong size", "value": "wrong_size"}],
    }


class FakeMedusa:
    def __init__(self) -> None:
        self.db = seed()
        self.requests: list[dict[str, Any]] = []
        self.fail_paths: set[str] = set()  # POST paths (regex) that should return 500
        self.reject_fields = False  # simulate a 400 for unknown `fields`
        self._next = 0
        handler = self._make_handler()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self) -> "FakeMedusa":
        self.thread.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()

    def new_id(self, prefix: str) -> str:
        self._next += 1
        return f"{prefix}_{self._next}"

    def posts(self) -> list[str]:
        return [f"{r['method']} {r['path']}" for r in self.requests if r["method"] == "POST"]

    # ------------------------------------------------------------------ #
    def _make_handler(self):
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:  # silence
                pass

            def _send(self, status: int, payload: dict[str, Any]) -> None:
                raw = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _authorized(self) -> bool:
                header = self.headers.get("Authorization", "")
                kind, _, token = header.partition(" ")
                if kind.lower() != "basic":
                    return False
                if not token.startswith("sk_"):
                    token = base64.b64decode(token).decode()
                return token.rstrip(":") == VALID_KEY

            def _handle(self, method: str) -> None:
                parsed = urllib.parse.urlparse(self.path)
                query = urllib.parse.parse_qs(parsed.query)
                body = None
                if method == "POST":
                    length = int(self.headers.get("Content-Length") or 0)
                    body = json.loads(self.rfile.read(length) or b"{}")
                fake.requests.append({"method": method, "path": parsed.path, "query": query, "body": body})
                if not self._authorized():
                    return self._send(401, {"message": "Unauthorized"})
                if method == "POST" and any(re.fullmatch(p, parsed.path) for p in fake.fail_paths):
                    return self._send(500, {"message": "Simulated failure"})
                try:
                    status, payload = fake.route(method, parsed.path, query, body)
                except KeyError as e:
                    status, payload = 404, {"message": f"Not found: {e}"}
                self._send(status, payload)

            def do_GET(self) -> None:
                self._handle("GET")

            def do_POST(self) -> None:
                self._handle("POST")

        return Handler

    # ------------------------------------------------------------------ #
    def _page(self, key: str, rows: list[dict[str, Any]], q: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        limit = int(q.get("limit", ["20"])[0])
        offset = int(q.get("offset", ["0"])[0])
        return 200, {key: copy.deepcopy(rows[offset:offset + limit]), "count": len(rows), "offset": offset, "limit": limit}

    def _order(self, oid: str) -> dict[str, Any]:
        for o in self.db["orders"]:
            if o["id"] == oid:
                return o
        raise KeyError(oid)

    def _payment(self, pid: str) -> dict[str, Any]:
        for o in self.db["orders"]:
            for pc in o.get("payment_collections", []):
                for p in pc["payments"]:
                    if p["id"] == pid:
                        return p
        raise KeyError(pid)

    def _item(self, iid: str) -> dict[str, Any]:
        for it in self.db["inventory"]:
            if it["id"] == iid:
                return it
        raise KeyError(iid)

    def route(self, method: str, path: str, q: dict[str, list[str]], body: Any) -> tuple[int, dict[str, Any]]:
        first = lambda k: q.get(k, [None])[0]  # noqa: E731
        m = lambda pattern: re.fullmatch(pattern, path)  # noqa: E731

        if method == "GET":
            if path == "/admin/orders":
                rows = self.db["orders"]
                if first("status"):
                    rows = [o for o in rows if o["status"] in q["status"]]
                if first("customer_id"):
                    rows = [o for o in rows if o["customer_id"] == first("customer_id")]
                if first("q"):
                    term = first("q").lower()
                    rows = [o for o in rows if term in o["email"] or term == str(o["display_id"])]
                if first("created_at[$gte]"):
                    rows = [o for o in rows if o["created_at"] >= first("created_at[$gte]")]
                if first("created_at[$lt]"):
                    rows = [o for o in rows if o["created_at"] < first("created_at[$lt]")]
                if first("order") == "-created_at":
                    rows = sorted(rows, key=lambda o: o["created_at"], reverse=True)
                return self._page("orders", rows, q)
            if r := m(r"/admin/orders/([^/]+)"):
                if self.reject_fields and first("fields"):
                    return 400, {"message": "Invalid fields"}
                return 200, {"order": copy.deepcopy(self._order(r.group(1)))}
            if path == "/admin/customers":
                rows = self.db["customers"]
                if first("email"):
                    rows = [c for c in rows if c["email"] == first("email")]
                if first("q"):
                    rows = [c for c in rows if first("q").lower() in json.dumps(c).lower()]
                return self._page("customers", rows, q)
            if r := m(r"/admin/customers/([^/]+)"):
                return 200, {"customer": next(c for c in self.db["customers"] if c["id"] == r.group(1))}
            if path == "/admin/inventory-items":
                rows = self.db["inventory"]
                if first("sku"):
                    rows = [i for i in rows if i["sku"] == first("sku")]
                return self._page("inventory_items", rows, q)
            if r := m(r"/admin/inventory-items/([^/]+)/location-levels"):
                levels = self._item(r.group(1))["location_levels"]
                if first("location_id"):
                    levels = [l for l in levels if l["location_id"] == first("location_id")]
                return self._page("inventory_levels", levels, q)
            if path == "/admin/stock-locations":
                return self._page("stock_locations", self.db["stock_locations"], q)
            if path == "/admin/returns":
                if self.reject_fields and first("fields"):
                    return 400, {"message": "Invalid fields"}
                rows = self.db["returns"]
                if not first("fields"):  # without fields, Medusa omits items
                    rows = [{k: v for k, v in x.items() if k != "items"} for x in rows]
                if first("order_id"):
                    rows = [x for x in rows if x["order_id"] == first("order_id")]
                return self._page("returns", rows, q)
            if r := m(r"/admin/payments/([^/]+)"):
                return 200, {"payment": copy.deepcopy(self._payment(r.group(1)))}
            if path == "/admin/refund-reasons":
                return self._page("refund_reasons", self.db["refund_reasons"], q)
            if path == "/admin/return-reasons":
                return self._page("return_reasons", self.db["return_reasons"], q)

        if method == "POST":
            if r := m(r"/admin/payments/([^/]+)/refund"):
                extra = set(body) - {"amount", "refund_reason_id", "note"}
                if extra:  # Medusa's validator is .strict()
                    return 400, {"message": f"Unrecognized keys: {sorted(extra)}"}
                p = self._payment(r.group(1))
                captured = sum(c["amount"] for c in p["captures"])
                refunded = sum(x["amount"] for x in p["refunds"])
                amount = body.get("amount", captured - refunded)
                p["refunds"].append({"id": self.new_id("ref"), "amount": amount, "note": body.get("note")})
                return 200, {"payment": copy.deepcopy(p)}
            if r := m(r"/admin/orders/([^/]+)/cancel"):
                o = self._order(r.group(1))
                o["status"] = "canceled"
                return 200, {"order": copy.deepcopy(o)}
            if r := m(r"/admin/orders/([^/]+)/fulfillments/([^/]+)/shipments"):
                o = self._order(r.group(1))
                for f in o.get("fulfillments", []):
                    if f["id"] == r.group(2):
                        f["shipped_at"] = "2026-10-02T12:00:00Z"
                return 200, {"order": copy.deepcopy(o)}
            if r := m(r"/admin/orders/([^/]+)/fulfillments"):
                if not body.get("items"):
                    return 400, {"message": "items required"}
                o = self._order(r.group(1))
                o.setdefault("fulfillments", []).append({"id": self.new_id("ful"), "location_id": body.get("location_id")})
                return 200, {"order": copy.deepcopy(o)}
            if r := m(r"/admin/inventory-items/([^/]+)/location-levels/([^/]+)"):
                it = self._item(r.group(1))
                for lvl in it["location_levels"]:
                    if lvl["location_id"] == r.group(2):
                        lvl.update(body)
                        lvl["available_quantity"] = lvl["stocked_quantity"] - lvl["reserved_quantity"]
                return 200, {"inventory_item": copy.deepcopy(it)}
            if path == "/admin/returns":
                ret = {"id": self.new_id("ret"), "order_id": body["order_id"], "status": "open"}
                self.db["returns"].append(ret)
                return 200, {"return": copy.deepcopy(ret)}
            if r := m(r"/admin/returns/([^/]+)/(request-items|shipping-method|request|cancel)"):
                ret = next(x for x in self.db["returns"] if x["id"] == r.group(1))
                if r.group(2) == "request":
                    ret["status"] = "requested"
                elif r.group(2) == "cancel":
                    ret["status"] = "canceled"
                return 200, {"return": copy.deepcopy(ret)}

        return 404, {"message": f"No fake route for {method} {path}"}
