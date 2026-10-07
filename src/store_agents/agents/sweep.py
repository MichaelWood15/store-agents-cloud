"""Stuck-order sweep: finds orders stuck at each stage and suggests next steps.
Read-only."""
from __future__ import annotations

from .. import db
from ..runner import finish, run_agent
from ..settings import Settings

TOOLS = ["list_orders", "get_order", "get_payment", "list_inventory"]


def stuck_rules(s: Settings) -> str:
    c = s.agent("sweep")
    return f"""An order is stuck if any of these hold (times are from the order's created_at):
- status "requires_action" (always stuck).
- Unpaid: payment_status "not_paid" or "awaiting" for more than {c.get('unpaid_hours', 24)} hours.
- Unfulfilled: paid (captured or authorized) but fulfillment_status "not_fulfilled"
  for more than {c.get('unfulfilled_hours', 48)} hours.
- Unshipped: fulfillment_status "fulfilled" (not shipped or delivered) for more
  than {c.get('unshipped_hours', 48)} hours.
Ignore orders with status "canceled", "completed", "archived" or "draft"."""


def system_prompt(s: Settings) -> str:
    return f"""You are the daily stuck-order sweep for {s.client_name}, an e-commerce store.
You only read data. You never change orders, stock or payments, and you have
no tools that could.

{stuck_rules(s)}

Method:
1. Page through list_orders with status "pending" (limit 100, use offset until
   you have all of them), then once with status "requires_action".
2. Classify each order from the list data. Call get_order only for orders whose
   cause is unclear, and for at most 10 orders in total. If an unfulfilled paid
   order might be blocked by stock, check the SKU with list_inventory.
3. Write the report.

Report format (Markdown, nothing before the title):
# Stuck-order sweep, <date>
One-line summary: total stuck, and the count per category.
Then one section per category that has orders, each a table with:
order number, customer email, total and currency, age in days, likely cause,
suggested next step (for a human; you take no action).
End with "Notes" for anything odd. If nothing is stuck, say so in one line.
Do not invent data. If a field is missing, write "unknown".
Do not add up money or report combined totals; give per-order totals only.
"""


async def run(s: Settings) -> int:
    now = db.now()
    local = now.astimezone(s.timezone)
    result = await run_agent(
        s, name="sweep", system_prompt=system_prompt(s),
        prompt=f"Run today's sweep. The current time is {local.isoformat(timespec='minutes')} ({s.timezone.key}).",
        read_tools=TOOLS, max_turns=30, max_budget_usd=float(s.agent("sweep").get("max_budget_usd", 0.50)),
    )
    return finish(s, slug="stuck-orders", title=f"Stuck-order sweep · {s.client_name}", run=result, when=now)
