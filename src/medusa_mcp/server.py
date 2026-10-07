"""Medusa MCP demo server.

Two modes from one codebase:
  --mode read   only read tools are registered, and the HTTP client refuses
                anything that is not a GET (default)
  --mode write  read tools plus write tools; every write needs a preview and an
                explicit confirmation token before it runs

Configuration (environment variables):
  MEDUSA_BASE_URL       default http://localhost:9000
  MEDUSA_API_KEY        secret API key, starts with sk_ (required)
  MEDUSA_MCP_AUDIT_LOG  path for the JSON Lines audit log (default ./medusa-mcp-audit.jsonl,
                        set to an empty string to disable)
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Any, Callable, Literal, Optional

from pydantic import BaseModel, Field

try:  # MCP Python SDK 2.x
    from mcp.server.mcpserver import MCPServer
    from mcp.server.mcpserver.exceptions import ToolError
except ImportError:  # MCP Python SDK 1.x
    from mcp.server.fastmcp import FastMCP as MCPServer  # type: ignore
    from mcp.server.fastmcp.exceptions import ToolError  # type: ignore
from mcp.types import ToolAnnotations

from .http import MedusaAPIError, MedusaClient, NotAllowedError
from .safety import AuditLog, ConfirmationError, ConfirmationStore

Mode = Literal["read", "write"]

ORDER_LIST_FIELDS = "id,display_id,status,total,currency_code,email,customer_id,created_at"
# Return items with their order line item (product, SKU, price) and reason.
RETURN_LIST_FIELDS = "*items,*items.item,*items.reason"


# --------------------------------------------------------------------------- #
# Argument models
# --------------------------------------------------------------------------- #
class ItemQuantity(BaseModel):
    id: str = Field(description="Order line item ID (from get_order)")
    quantity: int = Field(gt=0, description="Quantity, at least 1")


class ReturnItem(ItemQuantity):
    reason_id: Optional[str] = Field(default=None, description="Return reason ID (from list_return_reasons)")
    note: Optional[str] = Field(default=None, description="Internal note for this item")


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def _pick(obj: dict[str, Any] | None, keys: list[str]) -> dict[str, Any]:
    if not obj:
        return {}
    return {k: obj[k] for k in keys if k in obj and obj[k] is not None}


def _slim_order_summary(o: dict[str, Any]) -> dict[str, Any]:
    return _pick(o, ["id", "display_id", "status", "payment_status", "fulfillment_status",
                     "total", "currency_code", "email", "customer_id", "created_at"])


def _slim_payment(p: dict[str, Any]) -> dict[str, Any]:
    out = _pick(p, ["id", "amount", "currency_code", "captured_at", "canceled_at"])
    if p.get("captures"):
        out["captured_total"] = sum(float(c.get("amount") or 0) for c in p["captures"])
    if p.get("refunds"):
        out["refunds"] = [_pick(r, ["id", "amount", "note"]) for r in p["refunds"]]
        out["refunded_total"] = sum(float(r.get("amount") or 0) for r in p["refunds"])
    return out


def _slim_order_detail(o: dict[str, Any]) -> dict[str, Any]:
    out = _slim_order_summary(o)
    out.update(_pick(o, ["subtotal", "tax_total", "shipping_total", "discount_total", "region_id"]))
    out["items"] = [
        {
            **_pick(i, ["id", "title", "quantity", "unit_price", "total"]),
            "sku": (i.get("variant") or {}).get("sku") or i.get("variant_sku"),
        }
        for i in o.get("items") or []
    ]
    addr = o.get("shipping_address") or {}
    if addr:
        out["ship_to"] = _pick(addr, ["first_name", "last_name", "city", "province", "country_code"])
    payments = []
    for pc in o.get("payment_collections") or []:
        payments.extend(_slim_payment(p) for p in pc.get("payments") or [])
    if payments:
        out["payments"] = payments
    if o.get("fulfillments"):
        out["fulfillments"] = [
            _pick(f, ["id", "location_id", "created_at", "shipped_at", "delivered_at", "canceled_at"])
            for f in o["fulfillments"]
        ]
    return out


def _slim_return(r: dict[str, Any]) -> dict[str, Any]:
    out = _pick(r, ["id", "order_id", "status", "refund_amount", "location_id",
                    "created_at", "received_at", "canceled_at"])
    if r.get("items") is not None:
        out["items"] = []
        for ri in r["items"]:
            line = ri.get("item") or {}
            reason = ri.get("reason") or {}
            out["items"].append({
                **_pick(ri, ["id", "item_id", "quantity", "received_quantity", "reason_id", "note"]),
                **_pick(line, ["title", "variant_title", "unit_price"]),
                "sku": line.get("variant_sku"),
                "reason": reason.get("label") or reason.get("value"),
            })
    return out


def _available(level: dict[str, Any]) -> float:
    if level.get("available_quantity") is not None:
        return float(level["available_quantity"])
    return float(level.get("stocked_quantity") or 0) - float(level.get("reserved_quantity") or 0)


def _date_range(after: str | None, before: str | None) -> dict[str, str] | None:
    rng: dict[str, str] = {}
    if after:
        rng["$gte"] = after
    if before:
        rng["$lt"] = before
    return rng or None


CONFIRM_INSTRUCTIONS = (
    "Nothing has changed yet. Show this preview to the user in plain language. "
    "Only if they explicitly approve, call this tool again with exactly the same "
    "arguments plus confirmation_token. The token expires in 5 minutes and works once."
)


# --------------------------------------------------------------------------- #
# Server factory
# --------------------------------------------------------------------------- #
def build_server(
    client: MedusaClient,
    mode: Mode = "read",
    audit: AuditLog | None = None,
    confirmations: ConfirmationStore | None = None,
) -> MCPServer:
    if mode == "write" and client.read_only:
        raise ValueError("Write mode needs a client created with read_only=False.")
    audit = audit or AuditLog(path=None)
    confirmations = confirmations or ConfirmationStore()

    server = MCPServer(
        name=f"medusa-{mode}",
        instructions=(
            "Tools for a Medusa e-commerce store's admin data: orders, customers, "
            "inventory by location, returns and payments. Prefer the narrowest tool "
            "and small limits. "
            + (
                "Write tools never act on the first call: they return a preview and a "
                "confirmation_token, and you must get the user's explicit approval "
                "before calling again with the token."
                if mode == "write"
                else "This server is read-only."
            )
        ),
    )

    def call(fn: Callable[[], Any]) -> Any:
        """Translate client errors into tool errors the model can read."""
        try:
            return fn()
        except (MedusaAPIError, NotAllowedError, ConfirmationError) as e:
            raise ToolError(str(e)) from None

    def register(name: str, fn: Callable[..., Any], *, read_only: bool, destructive: bool = False) -> None:
        annotations = ToolAnnotations(
            readOnlyHint=read_only,
            destructiveHint=destructive if not read_only else False,
            openWorldHint=False,
        )
        server.tool(name=name, annotations=annotations)(audit.wrap(name, fn))

    # ------------------------------------------------------------------ reads
    def list_orders(
        status: Optional[Literal["pending", "completed", "draft", "archived", "canceled", "requires_action"]] = None,
        customer_id: Optional[str] = None,
        search: Optional[str] = None,
        created_after: Optional[str] = None,
        created_before: Optional[str] = None,
        limit: int = Field(default=15, ge=1, le=100),
        offset: int = Field(default=0, ge=0),
    ) -> dict:
        """List orders, newest first. Filter by status, customer, free-text search
        (order number, email), or creation date (ISO dates like 2026-09-01,
        created_after inclusive, created_before exclusive). Returns a page plus the
        total count."""
        params = {
            "fields": ORDER_LIST_FIELDS,
            "order": "-created_at",
            "limit": limit,
            "offset": offset,
            "status": status,
            "customer_id": customer_id,
            "q": search,
            "created_at": _date_range(created_after, created_before),
        }
        data = call(lambda: client.get("/admin/orders", params))
        return {
            "count": data.get("count"),
            "offset": data.get("offset"),
            "limit": data.get("limit"),
            "orders": [_slim_order_summary(o) for o in data.get("orders", [])],
        }

    def get_order(order_id: str) -> dict:
        """Full detail for one order: line items with SKUs, totals, ship-to city and
        country, payments (with captures and refunds) and fulfillments. Use the
        payment IDs for refund_payment and line item IDs for fulfillments or returns."""
        extra = "+fulfillments.id,+fulfillments.location_id,+fulfillments.created_at,+fulfillments.shipped_at,+fulfillments.delivered_at,+fulfillments.canceled_at"
        try:
            data = client.get(f"/admin/orders/{order_id}", {"fields": extra})
        except MedusaAPIError as e:
            if e.status == 400:  # extra fields not accepted; fall back to defaults
                data = call(lambda: client.get(f"/admin/orders/{order_id}"))
            else:
                raise ToolError(str(e)) from None
        except NotAllowedError as e:
            raise ToolError(str(e)) from None
        return _slim_order_detail(data.get("order") or {})

    def list_customers(
        search: Optional[str] = None,
        email: Optional[str] = None,
        limit: int = Field(default=20, ge=1, le=100),
        offset: int = Field(default=0, ge=0),
    ) -> dict:
        """Find customers by free-text search (name, email, phone) or exact email."""
        data = call(lambda: client.get("/admin/customers", {
            "q": search, "email": email, "limit": limit, "offset": offset,
        }))
        keys = ["id", "email", "first_name", "last_name", "company_name", "phone", "created_at"]
        return {"count": data.get("count"), "customers": [_pick(c, keys) for c in data.get("customers", [])]}

    def get_customer(customer_id: str, recent_orders: int = Field(default=5, ge=0, le=50)) -> dict:
        """One customer's profile plus their most recent orders."""
        cust = call(lambda: client.get(f"/admin/customers/{customer_id}")).get("customer") or {}
        out = _pick(cust, ["id", "email", "first_name", "last_name", "company_name", "phone", "created_at"])
        if recent_orders:
            orders = call(lambda: client.get("/admin/orders", {
                "customer_id": customer_id, "fields": ORDER_LIST_FIELDS,
                "order": "-created_at", "limit": recent_orders,
            }))
            out["order_count"] = orders.get("count")
            out["recent_orders"] = [_slim_order_summary(o) for o in orders.get("orders", [])]
        return out

    def list_inventory(
        sku: Optional[str] = None,
        search: Optional[str] = None,
        location_id: Optional[str] = None,
        limit: int = Field(default=20, ge=1, le=100),
        offset: int = Field(default=0, ge=0),
    ) -> dict:
        """List inventory items with stock per location (stocked, reserved,
        incoming, available). Filter by exact SKU, free text, or stock location."""
        params: dict[str, Any] = {"sku": sku, "q": search, "limit": limit, "offset": offset}
        if location_id:
            params["location_levels[location_id]"] = location_id
        data = call(lambda: client.get("/admin/inventory-items", params))
        items = []
        for it in data.get("inventory_items", []):
            row = _pick(it, ["id", "sku", "title"])
            row["levels"] = [
                {**_pick(l, ["location_id", "stocked_quantity", "reserved_quantity", "incoming_quantity"]),
                 "available_quantity": _available(l)}
                for l in it.get("location_levels") or []
                if not location_id or l.get("location_id") == location_id
            ]
            items.append(row)
        return {"count": data.get("count"), "inventory_items": items}

    def get_low_stock(
        threshold: float = Field(default=10, ge=0),
        location_id: Optional[str] = None,
        max_items: int = Field(default=500, ge=1, le=5000),
    ) -> dict:
        """Find stock levels where available quantity is below a threshold, sorted
        lowest first. Optionally limit to one stock location. Scans up to max_items
        inventory items and says if the scan was cut short."""
        params: dict[str, Any] = {}
        if location_id:
            params["location_levels[location_id]"] = location_id
        items, truncated = call(lambda: client.paginate(
            "/admin/inventory-items", "inventory_items", params, max_items=max_items))
        low = []
        for it in items:
            for lvl in it.get("location_levels") or []:
                if location_id and lvl.get("location_id") != location_id:
                    continue
                avail = _available(lvl)
                if avail < threshold:
                    low.append({
                        "inventory_item_id": it.get("id"), "sku": it.get("sku"), "title": it.get("title"),
                        "location_id": lvl.get("location_id"), "available_quantity": avail,
                        "incoming_quantity": lvl.get("incoming_quantity"),
                    })
        low.sort(key=lambda r: r["available_quantity"])
        return {"threshold": threshold, "items_scanned": len(items), "scan_truncated": truncated,
                "low_stock": low}

    def list_stock_locations() -> dict:
        """List warehouses and other stock locations with their IDs."""
        data = call(lambda: client.get("/admin/stock-locations", {"limit": 100}))
        return {"stock_locations": [_pick(s, ["id", "name"]) for s in data.get("stock_locations", [])]}

    def list_returns(
        order_id: Optional[str] = None,
        status: Optional[Literal["open", "requested", "received", "partially_received", "canceled"]] = None,
        limit: int = Field(default=20, ge=1, le=100),
        offset: int = Field(default=0, ge=0),
    ) -> dict:
        """List returns, optionally for one order or with one status. Each return
        lists the items coming back: product, SKU, unit price, quantity requested
        and received, reason and note."""
        params = {"order_id": order_id, "status": status, "limit": limit, "offset": offset}
        try:
            data = client.get("/admin/returns", {**params, "fields": RETURN_LIST_FIELDS})
        except MedusaAPIError as e:
            if e.status == 400:  # item fields not accepted; fall back to defaults
                data = call(lambda: client.get("/admin/returns", params))
            else:
                raise ToolError(str(e)) from None
        except NotAllowedError as e:
            raise ToolError(str(e)) from None
        return {"count": data.get("count"), "returns": [_slim_return(r) for r in data.get("returns", [])]}

    def get_payment(payment_id: str) -> dict:
        """One payment with captured and refunded totals."""
        p = call(lambda: client.get(f"/admin/payments/{payment_id}")).get("payment") or {}
        return _slim_payment(p)

    def list_refund_reasons() -> dict:
        """Refund reason IDs and labels, for refund_payment."""
        data = call(lambda: client.get("/admin/refund-reasons", {"limit": 100}))
        return {"refund_reasons": [_pick(r, ["id", "label", "code"]) for r in data.get("refund_reasons", [])]}

    def list_return_reasons() -> dict:
        """Return reason IDs and labels, for create_return."""
        data = call(lambda: client.get("/admin/return-reasons", {"limit": 100}))
        return {"return_reasons": [_pick(r, ["id", "label", "value"]) for r in data.get("return_reasons", [])]}

    def sales_summary(
        created_after: str,
        created_before: Optional[str] = None,
        max_orders: int = Field(default=1000, ge=1, le=10000),
    ) -> dict:
        """Order count and revenue for a date range (ISO dates), split by currency and
        by status. Canceled and draft orders are excluded from revenue. Says if the
        scan hit max_orders."""
        orders, truncated = call(lambda: client.paginate(
            "/admin/orders", "orders",
            {"fields": "id,status,total,currency_code,created_at",
             "created_at": _date_range(created_after, created_before)},
            max_items=max_orders))
        by_status: dict[str, int] = {}
        revenue: dict[str, float] = {}
        counted = 0
        for o in orders:
            st = o.get("status") or "unknown"
            by_status[st] = by_status.get(st, 0) + 1
            if st in ("canceled", "draft"):
                continue
            cur = (o.get("currency_code") or "unknown").upper()
            revenue[cur] = round(revenue.get(cur, 0.0) + float(o.get("total") or 0), 2)
            counted += 1
        return {"orders_scanned": len(orders), "scan_truncated": truncated,
                "orders_in_revenue": counted, "revenue_by_currency": revenue,
                "orders_by_status": by_status,
                "average_order_value": {c: round(v / counted, 2) for c, v in revenue.items()} if counted else {}}

    for name, fn in [
        ("list_orders", list_orders), ("get_order", get_order),
        ("list_customers", list_customers), ("get_customer", get_customer),
        ("list_inventory", list_inventory), ("get_low_stock", get_low_stock),
        ("list_stock_locations", list_stock_locations), ("list_returns", list_returns),
        ("get_payment", get_payment), ("list_refund_reasons", list_refund_reasons),
        ("list_return_reasons", list_return_reasons), ("sales_summary", sales_summary),
    ]:
        register(name, fn, read_only=True)

    if mode == "read":
        return server

    # ----------------------------------------------------------------- writes
    def confirm_or_preview(action: str, params: dict[str, Any], token: Optional[str],
                           build_preview: Callable[[], dict], execute: Callable[[], dict]) -> dict:
        if not token:
            preview = build_preview()
            return {"status": "confirmation_required", "action": action, "preview": preview,
                    "confirmation_token": confirmations.issue(action, params),
                    "instructions": CONFIRM_INSTRUCTIONS}
        call(lambda: confirmations.consume(token, action, params))
        result = execute()
        return {"status": "done", "action": action, **result}

    def refund_payment(
        payment_id: str,
        amount: Optional[float] = Field(default=None, gt=0, description="Omit to refund the full refundable amount"),
        refund_reason_id: Optional[str] = None,
        note: Optional[str] = None,
        confirmation_token: Optional[str] = None,
    ) -> dict:
        """Refund money on a captured payment. First call returns a preview (captured,
        already refunded, refundable, the amount to refund) and a confirmation_token;
        nothing happens until you call again with the token after user approval."""
        params = {"payment_id": payment_id, "amount": amount, "refund_reason_id": refund_reason_id, "note": note}

        def preview() -> dict:
            p = _slim_payment(call(lambda: client.get(f"/admin/payments/{payment_id}")).get("payment") or {})
            captured = p.get("captured_total", 0.0)
            refunded = p.get("refunded_total", 0.0)
            refundable = round(captured - refunded, 2)
            if refundable <= 0:
                raise ToolError(f"Payment {payment_id} has nothing refundable (captured {captured}, refunded {refunded}).")
            if amount is not None and amount > refundable:
                raise ToolError(f"Amount {amount} is more than the refundable {refundable} on payment {payment_id}.")
            to_refund = amount if amount is not None else refundable
            return {"summary": f"Refund {to_refund} {(p.get('currency_code') or '').upper()} on payment {payment_id}",
                    "captured": captured, "already_refunded": refunded, "refundable": refundable,
                    "refund_amount": to_refund, "refund_reason_id": refund_reason_id, "note": note}

        def execute() -> dict:
            # Always send an explicit amount, re-checked now, rather than relying on
            # Medusa's default when amount is omitted.
            check = preview()
            body = {k: v for k, v in {"amount": check["refund_amount"], "refund_reason_id": refund_reason_id, "note": note}.items() if v is not None}
            p = call(lambda: client.post(f"/admin/payments/{payment_id}/refund", body)).get("payment") or {}
            return {"payment": _slim_payment(p)}

        return confirm_or_preview("refund_payment", params, confirmation_token, preview, execute)

    def cancel_order(order_id: str, confirmation_token: Optional[str] = None) -> dict:
        """Cancel an order. First call returns a preview of the order and a
        confirmation_token; nothing happens until you call again with the token."""
        params = {"order_id": order_id}

        def preview() -> dict:
            o = _slim_order_detail(call(lambda: client.get(f"/admin/orders/{order_id}")).get("order") or {})
            if o.get("status") == "canceled":
                raise ToolError(f"Order {order_id} is already canceled.")
            return {"summary": f"Cancel order #{o.get('display_id')} ({o.get('total')} {(o.get('currency_code') or '').upper()}, status {o.get('status')})",
                    "order": {k: o.get(k) for k in ("id", "display_id", "status", "total", "currency_code", "email")},
                    "items": o.get("items", []),
                    "warning": "Cancelling may release reservations and void or refund payments, depending on store setup."}

        def execute() -> dict:
            o = call(lambda: client.post(f"/admin/orders/{order_id}/cancel")).get("order") or {}
            return {"order": _slim_order_summary(o)}

        return confirm_or_preview("cancel_order", params, confirmation_token, preview, execute)

    def create_fulfillment(
        order_id: str,
        items: list[ItemQuantity],
        location_id: Optional[str] = None,
        notify_customer: bool = True,
        confirmation_token: Optional[str] = None,
    ) -> dict:
        """Create a fulfillment (pick and pack) for some or all items on an order,
        optionally from a specific stock location. Preview first, then confirm."""
        item_dicts = [i.model_dump() for i in items]
        params = {"order_id": order_id, "items": item_dicts, "location_id": location_id, "notify_customer": notify_customer}

        def preview() -> dict:
            o = _slim_order_detail(call(lambda: client.get(f"/admin/orders/{order_id}")).get("order") or {})
            by_id = {i["id"]: i for i in o.get("items", [])}
            lines = []
            for it in item_dicts:
                line = by_id.get(it["id"])
                if line is None:
                    raise ToolError(f"Line item {it['id']} is not on order {order_id}.")
                if it["quantity"] > (line.get("quantity") or 0):
                    raise ToolError(f"Quantity {it['quantity']} exceeds ordered {line.get('quantity')} for {it['id']}.")
                lines.append({"title": line.get("title"), "sku": line.get("sku"), "quantity": it["quantity"]})
            return {"summary": f"Fulfill {sum(i['quantity'] for i in item_dicts)} unit(s) on order #{o.get('display_id')}",
                    "lines": lines, "location_id": location_id, "notify_customer": notify_customer}

        def execute() -> dict:
            body: dict[str, Any] = {"items": item_dicts, "no_notification": not notify_customer}
            if location_id:
                body["location_id"] = location_id
            o = call(lambda: client.post(f"/admin/orders/{order_id}/fulfillments", body)).get("order") or {}
            return {"order": _slim_order_summary(o)}

        return confirm_or_preview("create_fulfillment", params, confirmation_token, preview, execute)

    def create_shipment(
        order_id: str,
        fulfillment_id: str,
        items: list[ItemQuantity],
        tracking_number: Optional[str] = None,
        tracking_url: Optional[str] = None,
        label_url: Optional[str] = None,
        confirmation_token: Optional[str] = None,
    ) -> dict:
        """Mark a fulfillment as shipped, with optional tracking. If you give tracking,
        Medusa needs all three of tracking_number, tracking_url and label_url
        (https URLs). Preview first, then confirm."""
        item_dicts = [i.model_dump() for i in items]
        tracking = [tracking_number, tracking_url, label_url]
        if any(tracking) and not all(tracking):
            raise ToolError("Give all of tracking_number, tracking_url and label_url, or none of them.")
        params = {"order_id": order_id, "fulfillment_id": fulfillment_id, "items": item_dicts,
                  "tracking_number": tracking_number, "tracking_url": tracking_url, "label_url": label_url}

        def preview() -> dict:
            return {"summary": f"Mark fulfillment {fulfillment_id} on order {order_id} as shipped",
                    "items": item_dicts, "tracking_number": tracking_number, "tracking_url": tracking_url}

        def execute() -> dict:
            body: dict[str, Any] = {"items": item_dicts}
            if tracking_number:
                body["labels"] = [{"tracking_number": tracking_number, "tracking_url": tracking_url, "label_url": label_url}]
            o = call(lambda: client.post(
                f"/admin/orders/{order_id}/fulfillments/{fulfillment_id}/shipments", body)).get("order") or {}
            return {"order": _slim_order_summary(o)}

        return confirm_or_preview("create_shipment", params, confirmation_token, preview, execute)

    def adjust_stock(
        inventory_item_id: str,
        location_id: str,
        stocked_quantity: Optional[int] = Field(default=None, ge=0, description="New on-hand quantity (absolute, not a delta)"),
        incoming_quantity: Optional[int] = Field(default=None, ge=0, description="New incoming quantity (absolute)"),
        confirmation_token: Optional[str] = None,
    ) -> dict:
        """Set the stocked and/or incoming quantity for an item at one location.
        Values are absolute, not deltas. Preview shows current vs new."""
        if stocked_quantity is None and incoming_quantity is None:
            raise ToolError("Give stocked_quantity, incoming_quantity, or both.")
        params = {"inventory_item_id": inventory_item_id, "location_id": location_id,
                  "stocked_quantity": stocked_quantity, "incoming_quantity": incoming_quantity}

        def preview() -> dict:
            data = call(lambda: client.get(f"/admin/inventory-items/{inventory_item_id}/location-levels",
                                           {"location_id": location_id}))
            levels = [l for l in data.get("inventory_levels", []) if l.get("location_id") == location_id]
            if not levels:
                raise ToolError(f"Item {inventory_item_id} has no stock level at location {location_id}.")
            cur = levels[0]
            reserved = float(cur.get("reserved_quantity") or 0)
            if stocked_quantity is not None and stocked_quantity < reserved:
                raise ToolError(f"Stocked quantity {stocked_quantity} would be below the {reserved:g} unit(s) reserved for open orders.")
            return {"summary": f"Update stock for {inventory_item_id} at {location_id}",
                    "current": _pick(cur, ["stocked_quantity", "reserved_quantity", "incoming_quantity"]) | {"available_quantity": _available(cur)},
                    "new": {k: v for k, v in {"stocked_quantity": stocked_quantity, "incoming_quantity": incoming_quantity}.items() if v is not None}}

        def execute() -> dict:
            body = {k: v for k, v in {"stocked_quantity": stocked_quantity, "incoming_quantity": incoming_quantity}.items() if v is not None}
            item = call(lambda: client.post(
                f"/admin/inventory-items/{inventory_item_id}/location-levels/{location_id}", body)).get("inventory_item") or {}
            levels = [l for l in item.get("location_levels") or [] if l.get("location_id") == location_id]
            return {"level": (_pick(levels[0], ["location_id", "stocked_quantity", "reserved_quantity", "incoming_quantity"])
                              | {"available_quantity": _available(levels[0])}) if levels else None}

        return confirm_or_preview("adjust_stock", params, confirmation_token, preview, execute)

    def create_return(
        order_id: str,
        items: list[ReturnItem],
        location_id: Optional[str] = None,
        return_shipping_option_id: Optional[str] = None,
        note: Optional[str] = None,
        notify_customer: bool = True,
        confirmation_token: Optional[str] = None,
    ) -> dict:
        """Open and confirm a return request for items on an order. Wraps Medusa's
        steps: create return, add items, optional return shipping method, confirm
        request. Receiving the goods later is a separate step done in the admin.
        Preview first, then confirm."""
        item_dicts = [i.model_dump(exclude_none=True) for i in items]
        params = {"order_id": order_id, "items": item_dicts, "location_id": location_id,
                  "return_shipping_option_id": return_shipping_option_id, "note": note,
                  "notify_customer": notify_customer}

        def preview() -> dict:
            o = _slim_order_detail(call(lambda: client.get(f"/admin/orders/{order_id}")).get("order") or {})
            by_id = {i["id"]: i for i in o.get("items", [])}
            lines = []
            for it in item_dicts:
                line = by_id.get(it["id"])
                if line is None:
                    raise ToolError(f"Line item {it['id']} is not on order {order_id}.")
                if it["quantity"] > (line.get("quantity") or 0):
                    raise ToolError(f"Return quantity {it['quantity']} exceeds ordered {line.get('quantity')} for {it['id']}.")
                lines.append({"title": line.get("title"), "sku": line.get("sku"), "quantity": it["quantity"],
                              "reason_id": it.get("reason_id")})
            return {"summary": f"Request a return of {sum(i['quantity'] for i in item_dicts)} unit(s) on order #{o.get('display_id')}",
                    "lines": lines, "location_id": location_id,
                    "return_shipping_option_id": return_shipping_option_id, "notify_customer": notify_customer,
                    "note": "This does not refund money. Use refund_payment separately if needed."}

        def execute() -> dict:
            create_body: dict[str, Any] = {"order_id": order_id, "no_notification": not notify_customer}
            if location_id:
                create_body["location_id"] = location_id
            if note:
                create_body["internal_note"] = note
            ret = call(lambda: client.post("/admin/returns", create_body)).get("return") or {}
            return_id = ret.get("id")
            if not return_id:
                raise ToolError("Medusa did not return a return ID; nothing further was done.")
            try:
                client.post(f"/admin/returns/{return_id}/request-items", {"items": [
                    {"id": i["id"], "quantity": i["quantity"],
                     **({"reason_id": i["reason_id"]} if i.get("reason_id") else {}),
                     **({"internal_note": i["note"]} if i.get("note") else {})}
                    for i in item_dicts]})
                if return_shipping_option_id:
                    client.post(f"/admin/returns/{return_id}/shipping-method",
                                {"shipping_option_id": return_shipping_option_id})
                final = client.post(f"/admin/returns/{return_id}/request", {})
            except (MedusaAPIError, NotAllowedError) as e:
                rollback = "and it was canceled"
                try:
                    client.post(f"/admin/returns/{return_id}/cancel", {})
                except Exception:
                    rollback = "but canceling it also failed; cancel it manually in the admin"
                raise ToolError(f"Return {return_id} was created but a later step failed ({e}), {rollback}.") from None
            r = final.get("return") or {}
            return {"return": _pick(r, ["id", "order_id", "status"]) or {"id": return_id}}

        return confirm_or_preview("create_return", params, confirmation_token, preview, execute)

    register("refund_payment", refund_payment, read_only=False, destructive=True)
    register("cancel_order", cancel_order, read_only=False, destructive=True)
    register("create_fulfillment", create_fulfillment, read_only=False)
    register("create_shipment", create_shipment, read_only=False)
    register("adjust_stock", adjust_stock, read_only=False, destructive=True)
    register("create_return", create_return, read_only=False)
    return server


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Medusa MCP demo server")
    parser.add_argument("--mode", choices=["read", "write"], default="read")
    parser.add_argument("--transport", choices=["stdio", "streamable-http"], default="stdio")
    args = parser.parse_args(argv)

    api_key = os.environ.get("MEDUSA_API_KEY", "")
    if not api_key:
        sys.exit("Set MEDUSA_API_KEY to a Medusa secret API key (starts with sk_).")
    client = MedusaClient(
        base_url=os.environ.get("MEDUSA_BASE_URL", "http://localhost:9000"),
        api_key=api_key,
        read_only=args.mode == "read",
    )
    log_path = os.environ.get("MEDUSA_MCP_AUDIT_LOG", "medusa-mcp-audit.jsonl")
    audit = AuditLog(path=Path(log_path) if log_path else None)
    build_server(client, mode=args.mode, audit=audit).run(transport=args.transport)


if __name__ == "__main__":
    main()
