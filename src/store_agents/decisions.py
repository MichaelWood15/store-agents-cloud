"""Approve or reject proposals. Shared by the approvals page and the CLI so
both follow exactly the same steps.

Approving a refund:
1. Checks the approver is allowed this amount (per-approver ceiling).
2. Claims the proposal (pending -> approved) in one update, so two clicks or
   two people can't both execute it.
3. Checks the daily limit and re-checks the refund against live store data.
4. Runs refund_payment through the write MCP server in-process: preview,
   compare the previewed amount with the approved one, then confirm with the
   single-use token.
Every decision and outcome is recorded in audit_events.
"""
from __future__ import annotations

import json

from mcp import Client
from starlette.concurrency import run_in_threadpool

from medusa_mcp.http import MedusaClient
from medusa_mcp.safety import AuditLog
from medusa_mcp.server import build_server

from . import db
from .approvals import PolicyError, check_refund, executed_today
from .settings import Settings, require_store_key


class DecisionError(Exception):
    """The decision could not be made; the message is safe to show."""


def _claim(s: Settings, pid: str, new_status: str) -> dict:
    eng = db.engine(s.database_url)
    changed = db.execute(eng, "UPDATE proposals SET status = :new WHERE id = :id AND status = 'pending' "
                              "AND expires_at >= :now", new=new_status, id=pid, now=db.now().isoformat())
    row = db.one(eng, "SELECT * FROM proposals WHERE id = :id", id=pid)
    if row is None:
        raise DecisionError(f"No proposal {pid}.")
    if changed != 1:
        raise DecisionError(f"Proposal {pid} is {row['status']}, not pending.")
    return row


def _finish(s: Settings, pid: str, status: str, by: str, note: str | None, result: dict | None = None) -> None:
    db.execute(db.engine(s.database_url),
               "UPDATE proposals SET status = :status, decided_by = :by, decided_at = :at, decision_note = :note,"
               " result = :result WHERE id = :id",
               status=status, by=by, at=db.now().isoformat(), note=note,
               result=json.dumps(result) if result else None, id=pid)


def _client(s: Settings, *, write: bool) -> MedusaClient:
    return MedusaClient(base_url=s.store_base_url, api_key=require_store_key(s), read_only=not write)


async def _execute_refund(s: Settings, params: dict) -> dict:
    """Run refund_payment through the write server: preview, check, confirm."""
    server = build_server(_client(s, write=True), mode="write", audit=AuditLog(None))
    async with Client(server) as mcp:
        first = await mcp.call_tool("refund_payment", params)
        preview = json.loads(first.content[0].text) if not first.is_error else {}
        if first.is_error or preview.get("status") != "confirmation_required":
            raise PolicyError(f"Preview failed: {first.content[0].text[:300]}")
        previewed = preview["preview"]["refund_amount"]
        if abs(float(previewed) - float(params["amount"])) > 0.001:
            raise PolicyError(f"Preview amount {previewed} differs from the approved {params['amount']}.")
        done = await mcp.call_tool("refund_payment", {**params, "confirmation_token": preview["confirmation_token"]})
        result = json.loads(done.content[0].text) if not done.is_error else {}
        if done.is_error or result.get("status") != "done":
            raise PolicyError(f"Refund failed: {done.content[0].text[:300]}")
        return result


async def approve(s: Settings, pid: str, by: str) -> str:
    """Approve and execute a proposal as approver `by` (an email in the config)."""
    eng = db.engine(s.database_url)
    approver = s.approver(by)
    if approver is None:
        raise DecisionError(f"{by} is not an approver for this store.")
    row = db.one(eng, "SELECT amount FROM proposals WHERE id = :id", id=pid)
    if row and row["amount"] is not None and row["amount"] > approver.max_refund:
        raise DecisionError(f"{approver.name} can approve refunds up to {approver.max_refund:.2f}; "
                            f"this one is {row['amount']:.2f}. Ask an approver with a higher limit.")

    p = _claim(s, pid, "approved")
    params = json.loads(p["params"])
    try:
        already = executed_today(s)
        if p["amount"] + already > s.max_refunds_per_day:
            raise PolicyError(f"Approving would exceed today's refund limit of {s.max_refunds_per_day:.2f} "
                              f"({already:.2f} already refunded).")
        await run_in_threadpool(check_refund, s, _client(s, write=False), order_id=p["order_id"],
                                return_id=p["subject"], payment_id=params["payment_id"],
                                amount=float(params["amount"]))
        result = await _execute_refund(s, params)
    except PolicyError as e:
        _finish(s, pid, "failed", by, str(e))
        db.audit(eng, "decisions", {"proposal": pid, "decision": "approved", "by": by, "outcome": "failed", "error": str(e)})
        raise DecisionError(f"Not refunded: {e}") from None
    _finish(s, pid, "executed", by, None, result)
    db.audit(eng, "decisions", {"proposal": pid, "decision": "approved", "by": by, "outcome": "executed",
                                "amount": p["amount"]})
    return f"Refunded. {p['summary']}"


def reject(s: Settings, pid: str, by: str, note: str) -> str:
    """Reject a proposal with a reason. Nothing changes in the store."""
    if s.approver(by) is None:
        raise DecisionError(f"{by} is not an approver for this store.")
    if not note.strip():
        raise DecisionError("Add a short reason for rejecting.")
    _claim(s, pid, "rejected")
    _finish(s, pid, "rejected", by, note.strip())
    db.audit(db.engine(s.database_url), "decisions", {"proposal": pid, "decision": "rejected", "by": by, "note": note.strip()})
    return f"Rejected {pid}. Nothing was refunded."
