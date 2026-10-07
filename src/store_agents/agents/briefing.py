"""Morning briefing: sales, stuck orders, returns, refunds waiting for approval,
low stock and anything unusual. Read-only."""
from __future__ import annotations

from datetime import timedelta

from .. import approvals, db
from ..runner import finish, run_agent
from ..settings import Settings
from .sweep import stuck_rules

TOOLS = ["sales_summary", "list_orders", "get_order", "list_returns", "get_low_stock", "list_inventory", "get_customer"]


def queue_context(s: Settings) -> str:
    """What the approval queue knows, so the briefing doesn't report returns
    that were already refunded as still waiting."""
    lines = [f"- pending approval: {p['summary']} (proposal {p['id']})" for p in approvals.pending(s)]
    recent = [p for p in approvals.history(s, limit=50) if p["status"] == "executed"]
    lines += [f"- already refunded: {p['summary']} (return {p['subject']})" for p in recent]
    return "\n".join(lines) or "- nothing in the approval queue"


def system_prompt(s: Settings) -> str:
    return f"""You write the morning briefing for the owner of {s.client_name}, an
e-commerce store. You only read data; you have no tools that change anything.

Gather, in this order:
1. Sales: sales_summary for yesterday and for the previous 7 days (dates are
   given in the request). Report yesterday's order count, revenue and average
   order value, and the 7-day daily average. Use the tool's numbers; do not
   re-add order totals.
2. Stuck orders: list_orders with status "pending" (limit 100, page with
   offset) and once with "requires_action".
{stuck_rules(s)}
3. Returns: list_returns with status "requested". Each return lists the items
   coming back (product, SKU, quantity, reason). Use the approval queue
   summary in the request: a return already refunded is handled (say so, don't
   list it as waiting), and a refund pending approval should be pointed out.
4. Stock: get_low_stock. For each low SKU, say how many units are available.
5. Anything unusual in the data you already have, for example a customer
   with several cancelled orders on one day. Use list_orders with status
   "canceled" for the last 2 days. Only report what the data shows.

Write the briefing in Markdown, nothing before the title, short enough to
read in a minute:
# Morning briefing, <date>
**Today:** one line with the 2-3 things that most need attention.
## Sales
## Needs attention
Stuck orders by category: count, then at most 5 examples each (order number,
customer, age in days).
## Returns and refunds
## Low stock
## Worth a look
Omit a section if it has nothing, except Sales. Do not invent data. Use
{s.currency}. Do not compute combined money totals beyond what the tools return.
"""


async def run(s: Settings) -> int:
    now = db.now()
    today = now.astimezone(s.timezone).date()
    result = await run_agent(
        s, name="briefing", system_prompt=system_prompt(s),
        prompt=(
            f"Write today's briefing. Today is {today} ({s.timezone.key}); yesterday was "
            f"{today - timedelta(days=1)}; 8 days ago was {today - timedelta(days=8)}.\n\n"
            f"Approval queue:\n{queue_context(s)}"
        ),
        read_tools=TOOLS, max_turns=40, max_budget_usd=float(s.agent("briefing").get("max_budget_usd", 0.75)),
    )
    return finish(s, slug="morning-briefing", title=f"Morning briefing · {s.client_name}", run=result, when=now)
