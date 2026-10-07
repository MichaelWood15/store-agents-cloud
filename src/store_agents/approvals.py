"""Approval queue for actions agents propose but may not take.

Agents file proposals; a person approves or rejects them on the approvals page
(or with the CLI), and only then does anything change in the store. The checks
and limits here run in code when an agent proposes and again right before an
approved action executes, so a prompt can't override them.
"""
from __future__ import annotations

import json
import uuid
from datetime import timedelta
from typing import Any

from medusa_mcp.http import MedusaClient
from medusa_mcp.server import RETURN_LIST_FIELDS, _slim_order_detail, _slim_payment, _slim_return

from . import db
from .settings import Settings


class PolicyError(Exception):
    """A proposal or execution that breaks a hard rule."""


def expire_stale(s: Settings) -> None:
    db.execute(db.engine(s.database_url),
               "UPDATE proposals SET status = 'expired' WHERE status = 'pending' AND expires_at < :now",
               now=db.now().isoformat())


def returned_items_value(ret: dict[str, Any]) -> float:
    """Value of the items on a return, computed here rather than trusted from the agent."""
    return round(sum(float(i.get("unit_price") or 0) * float(i.get("quantity") or 0)
                     for i in ret.get("items") or []), 2)


def check_refund(s: Settings, client: MedusaClient, *, order_id: str, return_id: str,
                 payment_id: str, amount: float) -> dict[str, Any]:
    """Validate a refund against live store data. Returns the facts used, or
    raises PolicyError."""
    if amount <= 0:
        raise PolicyError("Refund amount must be positive.")
    if amount > s.max_refund_per_proposal:
        raise PolicyError(f"Refund {amount} is over the per-refund limit of {s.max_refund_per_proposal}.")

    returns = client.get("/admin/returns", {"order_id": order_id, "fields": RETURN_LIST_FIELDS}).get("returns", [])
    ret = next((_slim_return(r) for r in returns if r.get("id") == return_id), None)
    if ret is None:
        raise PolicyError(f"Return {return_id} not found on order {order_id}.")
    if ret.get("status") != "requested":
        raise PolicyError(f"Return {return_id} is '{ret.get('status')}', not 'requested'.")
    items_value = returned_items_value(ret)
    if amount > items_value:
        raise PolicyError(f"Refund {amount} is more than the returned items are worth ({items_value}).")

    order = _slim_order_detail(client.get(f"/admin/orders/{order_id}", {"fields": "+email"}).get("order") or {})
    if payment_id not in {p.get("id") for p in order.get("payments", [])}:
        raise PolicyError(f"Payment {payment_id} does not belong to order {order_id}.")
    payment = _slim_payment(client.get(f"/admin/payments/{payment_id}").get("payment") or {})
    # Our refunds always put the return ID in the note. If one is already there, this
    # return was refunded (perhaps by another queue or by hand), even though the store
    # may still show the return as "requested".
    earlier = [r for r in payment.get("refunds", []) if return_id in (r.get("note") or "")]
    if earlier:
        raise PolicyError(f"Return {return_id} was already refunded ({earlier[0].get('amount')} in refund "
                          f"{earlier[0].get('id')}).")
    refundable = round(payment.get("captured_total", 0.0) - payment.get("refunded_total", 0.0), 2)
    if amount > refundable:
        raise PolicyError(f"Refund {amount} is more than the refundable {refundable} on {payment_id}.")

    return {"return": ret, "items_value": items_value, "refundable": refundable,
            "currency": (order.get("currency_code") or payment.get("currency_code") or s.currency).upper(),
            "order_display_id": order.get("display_id"), "email": order.get("email")}


def propose_refund(s: Settings, client: MedusaClient, *, agent: str, order_id: str, return_id: str,
                   payment_id: str, amount: float, refund_reason_id: str | None,
                   rationale: str, evidence: list[str]) -> dict[str, Any]:
    """File a refund proposal after checking it. Returns the stored proposal."""
    facts = check_refund(s, client, order_id=order_id, return_id=return_id, payment_id=payment_id, amount=amount)
    eng = db.engine(s.database_url)
    expire_stale(s)
    live = db.one(eng, "SELECT id, status FROM proposals WHERE subject = :subject AND status IN "
                       "('pending', 'approved', 'executed')", subject=return_id)
    if live:
        raise PolicyError(f"Return {return_id} already has proposal {live['id']} ({live['status']}).")

    pid = "prop_" + uuid.uuid4().hex[:10]
    note = f"Return {return_id} on order #{facts['order_display_id']}. Proposal {pid}."
    params = {"payment_id": payment_id, "amount": amount, "refund_reason_id": refund_reason_id, "note": note}
    items = ", ".join(f"{i.get('quantity')} x {i.get('title')} {i.get('variant_title') or ''} ({i.get('reason')})".strip()
                      for i in facts["return"].get("items", []))
    summary = f"Refund {amount:.2f} {facts['currency']} on order #{facts['order_display_id']} ({facts['email']}): {items}"
    created = db.now()
    expires = created + timedelta(hours=s.proposal_ttl_hours)
    db.execute(
        eng,
        "INSERT INTO proposals (id, created_at, expires_at, agent, action, subject, order_id, params, amount,"
        " currency, summary, rationale, evidence, status) VALUES (:id, :created, :expires, :agent,"
        " 'refund_payment', :subject, :order_id, :params, :amount, :currency, :summary, :rationale, :evidence,"
        " 'pending')",
        id=pid, created=created.isoformat(), expires=expires.isoformat(), agent=agent, subject=return_id,
        order_id=order_id, params=json.dumps(params), amount=amount, currency=facts["currency"],
        summary=summary, rationale=rationale, evidence=json.dumps(evidence),
    )
    db.audit(eng, "approvals", {"proposal": pid, "event": "proposed", "agent": agent, "amount": amount})
    return {"proposal_id": pid, "status": "pending", "summary": summary,
            "expires_at": expires.isoformat(timespec="minutes")}


def executed_today(s: Settings) -> float:
    """Refunds executed since midnight in the client's timezone."""
    start = db.now().astimezone(s.timezone).replace(hour=0, minute=0, second=0, microsecond=0)
    row = db.one(db.engine(s.database_url),
                 "SELECT COALESCE(SUM(amount), 0) AS total FROM proposals WHERE action = 'refund_payment' "
                 "AND status = 'executed' AND decided_at >= :start", start=start.isoformat())
    return float(row["total"] if row else 0)


def pending(s: Settings) -> list[dict]:
    expire_stale(s)
    return db.rows(db.engine(s.database_url), "SELECT * FROM proposals WHERE status = 'pending' ORDER BY created_at")


def history(s: Settings, limit: int = 20) -> list[dict]:
    return db.rows(db.engine(s.database_url),
                   "SELECT * FROM proposals WHERE status != 'pending' "
                   "ORDER BY COALESCE(decided_at, created_at) DESC LIMIT :limit", limit=limit)
