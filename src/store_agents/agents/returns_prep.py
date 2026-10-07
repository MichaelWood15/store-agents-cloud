"""Returns prep: reads open return requests, applies the client's return
policy and files refund proposals. It cannot refund anything; its only write
is a proposal, which a person approves or rejects."""
from __future__ import annotations

import json

from claude_agent_sdk import create_sdk_mcp_server, tool

from medusa_mcp.http import MedusaClient

from .. import approvals, db
from ..notify import send_proposal_emails
from ..runner import finish, run_agent
from ..settings import Settings, require_store_key

AGENT = "returns-prep"
READ_TOOLS = ["list_returns", "get_order", "get_payment", "list_refund_reasons"]


def system_prompt(s: Settings) -> str:
    c = s.agent("returns_prep")
    now_reasons = ", ".join(f'"{r}"' for r in c.get("refund_now_reasons", ["Arrived damaged", "Not as described"]))
    return f"""You prepare refunds for {s.client_name}'s return requests. You never refund
anything yourself. For each return that qualifies, you file a proposal with
propose_refund; a person reviews and approves it later.

Return policy:
- The order must have been placed within {c.get('return_window_days', 30)} days.
- Reason {now_reasons}: refund now. The customer should not have to wait for
  the item to come back.
- Any other reason: do not refund yet; the refund is due once the item has
  been received back. Report it as waiting.
- Refund the price of the returned items only (unit price x quantity of the
  items on the return). Do not refund shipping. Never refund more than the
  returned items are worth or more than {s.max_refund_per_proposal:.0f} {s.currency} per return.
- If anything is unclear (missing payment, item not on the order, return older
  than the window), do not propose; report it for a human.

Method:
1. list_returns with status "requested". Each return lists its items with
   unit price, quantity and reason.
2. For each return, get_order to find the captured payment ID, the order date
   and the customer.
3. Optionally list_refund_reasons and pass a matching refund_reason_id.
4. For qualifying returns, call propose_refund once. If it is rejected, do not
   retry with a different amount to get around the rule; report the rejection.
   A return that already has an open or executed proposal is already handled.

Report (Markdown, nothing before the title):
# Returns prep, <date>
One-line summary: proposals filed, returns waiting, returns needing a human.
## Proposed refunds (awaiting approval)
## Already handled
## Waiting for the item
## Needs a human
Omit empty sections. Do not invent data.
"""


def build_propose_server(s: Settings, client: MedusaClient, filed: list[str]):
    @tool(
        "propose_refund",
        "File a refund proposal for a return request. Nothing is refunded until a person "
        "approves it. The proposal is checked against the store first and rejected if it "
        "breaks a rule (amount over the returned items' value or the per-refund limit, return "
        "not 'requested', payment not on the order, or a proposal already exists for this return).",
        {
            "type": "object",
            "properties": {
                "order_id": {"type": "string"},
                "return_id": {"type": "string"},
                "payment_id": {"type": "string", "description": "Captured payment on the order"},
                "amount": {"type": "number", "description": "Refund amount in the order's currency"},
                "refund_reason_id": {"type": "string", "description": "Optional, from list_refund_reasons"},
                "rationale": {"type": "string", "description": "Which policy rule applies and why"},
                "evidence": {"type": "array", "items": {"type": "string"}, "description": "Facts relied on"},
            },
            "required": ["order_id", "return_id", "payment_id", "amount", "rationale", "evidence"],
        },
    )
    async def propose(args: dict) -> dict:
        try:
            result = approvals.propose_refund(
                s, client, agent=AGENT, order_id=args["order_id"], return_id=args["return_id"],
                payment_id=args["payment_id"], amount=float(args["amount"]),
                refund_reason_id=args.get("refund_reason_id") or None,
                rationale=args["rationale"], evidence=list(args.get("evidence") or []),
            )
            filed.append(result["proposal_id"])
            return {"content": [{"type": "text", "text": json.dumps(result)}]}
        except approvals.PolicyError as e:
            return {"content": [{"type": "text", "text": f"Rejected: {e}"}], "is_error": True}

    return create_sdk_mcp_server(name="approvals", tools=[propose])


async def run(s: Settings) -> int:
    now = db.now()
    client = MedusaClient(base_url=s.store_base_url, api_key=require_store_key(s))  # read-only
    filed: list[str] = []
    result = await run_agent(
        s, name=AGENT, system_prompt=system_prompt(s),
        prompt=f"Process today's return requests. The current time is "
               f"{now.astimezone(s.timezone).isoformat(timespec='minutes')} ({s.timezone.key}).",
        read_tools=READ_TOOLS,
        extra_servers={"approvals": build_propose_server(s, client, filed)},
        extra_tools=["mcp__approvals__propose_refund"],
        max_turns=40, max_budget_usd=float(s.agent("returns_prep").get("max_budget_usd", 0.75)),
    )
    # Email approvers their links before the report goes out, so the report can say what happened.
    if filed:
        outcome = send_proposal_emails(s, filed)
        result.report += (f"\n\n**Approval emails:** {outcome['sent']} sent for {len(filed)} proposal(s)."
                          + "".join(f"\n- Problem: {p}" for p in outcome["problems"]))
        if outcome["problems"]:
            print("Approval email problems:\n" + "\n".join(outcome["problems"]), flush=True)
    return finish(s, slug="returns-prep", title=f"Returns prep · {s.client_name}", run=result, when=now)
