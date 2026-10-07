"""Refund confirm page, opened from the link in a proposal email.

    /r/<token>              shows one refund proposal for one approver. Opening
                            it changes nothing, so email scanners can't approve.
    POST /r/<token>/approve runs the refund through decisions.approve.
    POST /r/<token>/reject  rejects it, with a reason.

The token is the credential: long, random, stored only as a hash, tied to one
proposal and one approver, and expiring. Everything else (limits, live store
checks, double-approval protection, per-person ceilings) is enforced in
decisions.py, not here. Invalid and expired tokens get the same answer, and
repeated bad guesses from one address are rate limited.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import html
import json
import os
import secrets
import time
from collections import defaultdict, deque
from datetime import datetime
from urllib.parse import quote, urlparse

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, PlainTextResponse, RedirectResponse
from starlette.routing import Route

from medusa_mcp.http import MedusaClient

from .. import approvals, db, notify, settings
from ..decisions import DecisionError, approve, reject

e = html.escape
_SECRET = os.environ.get("WEB_SECRET") or secrets.token_urlsafe(32)  # per-process fallback for local use
INVALID = "This link isn't valid anymore. It may have expired or already been used. Ask for a new one."

_FAILS: dict[str, deque] = defaultdict(deque)  # client address -> times of recent bad token guesses
MAX_FAILS, WINDOW = 15, 600


# ------------------------------------------------------------------ helpers
def _client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for")  # Cloud Run puts the caller first
    return fwd.split(",")[0].strip() if fwd else (request.client.host if request.client else "unknown")


def _limited(request: Request) -> bool:
    q, now = _FAILS[_client_ip(request)], time.time()
    while q and q[0] < now - WINDOW:
        q.popleft()
    return len(q) >= MAX_FAILS


def _note_failure(request: Request) -> None:
    _FAILS[_client_ip(request)].append(time.time())


def _csrf(token: str) -> str:
    return hmac.new(_SECRET.encode(), notify._hash(token).encode(), hashlib.sha256).hexdigest()


def _money(amount, currency: str) -> str:
    symbol = {"EUR": "€", "USD": "$", "GBP": "£"}.get((currency or "").upper())
    return f"{symbol}{float(amount):,.2f}" if symbol else f"{float(amount):,.2f} {currency}"


def _live_check(s, p) -> str | None:
    client = MedusaClient(base_url=s.store_base_url, api_key=settings.require_store_key(s))
    params = json.loads(p["params"])
    try:
        approvals.check_refund(s, client, order_id=p["order_id"], return_id=p["subject"],
                               payment_id=params["payment_id"], amount=float(params["amount"]))
        return None
    except approvals.PolicyError as err:
        return str(err)
    except Exception as err:
        return f"Could not check the store: {err}"


# ------------------------------------------------------------------ routes
async def review(request: Request):
    s = settings.get()
    token = request.path_params["token"]
    if _limited(request):
        return PlainTextResponse("Too many attempts. Try again later.", 429)
    link = notify.lookup_link(s, token)
    if link is None:
        _note_failure(request)
        return HTMLResponse(_page(s, f'<p class="empty">{e(INVALID)}</p>'), 404)

    approver = s.approver(link["approver_email"])
    p = db.one(db.engine(s.database_url), "SELECT * FROM proposals WHERE id = :id", id=link["proposal_id"])
    if approver is None or p is None:
        return HTMLResponse(_page(s, f'<p class="empty">{e(INVALID)}</p>'), 404)
    flash = request.query_params.get("msg")
    flash_html = f'<p class="flash {"bad" if request.query_params.get("err") else "ok"}">{e(flash)}</p>' if flash else ""

    head, _, detail = p["summary"].partition(":")
    top = (f'<p class="muted small">{e(s.client_name)} · refund approval</p>'
           f'<h1>{e(head.strip())}</h1><p class="muted">{e(detail.strip())}</p>{flash_html}')

    if p["status"] != "pending":
        label = {"executed": "Refunded", "rejected": "Rejected", "failed": "Not refunded (checks failed)",
                 "expired": "Expired", "approved": "In progress"}.get(p["status"], p["status"])
        by = f" by {e(p['decided_by'])}" if p["decided_by"] else ""
        note = f'<p class="muted small">{e(p["decision_note"])}</p>' if p["decision_note"] else ""
        return HTMLResponse(_page(s, f'{top}<div class="card"><p class="strong">{e(label)}{by}</p>{note}'
                                     f'<p class="muted small">Nothing more to do here.</p></div>'))

    over_me = p["amount"] > approver.max_refund
    today = approvals.executed_today(s)
    over_day = p["amount"] + today > s.max_refunds_per_day
    problem = await run_in_threadpool(_live_check, s, p)
    checks = [
        (problem is None, "Store checks pass" if problem is None else problem),
        (not over_day, "Fits today's refund limit" if not over_day else "Would exceed today's refund limit"),
        (not over_me, "Within your approval limit" if not over_me else
         f"Above your approval limit ({_money(approver.max_refund, s.currency)})"),
    ]
    badges = "".join(f'<span class="badge {"ok" if ok else "bad"}">{"✓" if ok else "!"} {e(t)}</span>' for ok, t in checks)
    evidence = "".join(f"<li>{e(x)}</li>" for x in json.loads(p["evidence"]))
    hours = max(0, int((datetime.fromisoformat(p["expires_at"]) - db.now()).total_seconds() // 3600))
    can_approve = problem is None and not over_day and not over_me
    csrf = _csrf(token)
    body = f"""{top}
<div class="why"><p class="muted small">Why the agent proposed this</p><p>{e(p['rationale'])}</p>
<details><summary class="small">Evidence it relied on</summary><ul class="small">{evidence}</ul></details></div>
<div class="badges">{badges}</div>
<p class="muted small">You're approving as {e(approver.name)} ({e(approver.email)}). Proposal expires in {hours} h.</p>
<form method="post" action="/r/{e(token)}/approve"><input type="hidden" name="csrf" value="{csrf}">
  <button type="submit" class="primary" {'' if can_approve else 'disabled'}>Confirm refund of {e(_money(p['amount'], p['currency']))}</button></form>
<details class="reject"><summary class="button">Reject instead</summary>
  <form method="post" action="/r/{e(token)}/reject"><input type="hidden" name="csrf" value="{csrf}">
    <input name="note" required maxlength="300" placeholder="Why? e.g. customer already got a replacement">
    <button type="submit">Confirm reject</button></form></details>"""
    return HTMLResponse(_page(s, body))


async def decide(request: Request):
    s = settings.get()
    token, action = request.path_params["token"], request.path_params["action"]
    if action not in ("approve", "reject"):
        return PlainTextResponse("Not found", 404)
    if _limited(request):
        return PlainTextResponse("Too many attempts. Try again later.", 429)
    link = notify.lookup_link(s, token)
    if link is None:
        _note_failure(request)
        return HTMLResponse(_page(s, f'<p class="empty">{e(INVALID)}</p>'), 404)
    # A browser sends Origin "null" for some form posts (privacy modes, some in-app
    # browsers). Only a real, different origin is refused; the form token is the
    # main protection either way.
    origin = request.headers.get("origin")
    foreign = bool(origin) and origin != "null" and urlparse(origin).netloc != request.headers.get("host")
    form = dict(await request.form())
    if foreign or \
            not hmac.compare_digest(str(form.get("csrf", "")), _csrf(token)):
        return PlainTextResponse("Form expired or invalid. Reload the page.", 403)

    who = link["approver_email"]
    try:
        if action == "approve":
            msg = await approve(s, link["proposal_id"], who)
        else:
            msg = await run_in_threadpool(reject, s, link["proposal_id"], who, str(form.get("note", "")))
        notify.mark_used(s, token)
        return RedirectResponse(f"/r/{quote(token)}?msg={quote(msg)}", 303)
    except DecisionError as err:
        if str(err).startswith("Not refunded"):  # the proposal was decided (failed); the link is spent
            notify.mark_used(s, token)
        return RedirectResponse(f"/r/{quote(token)}?err=1&msg={quote(str(err))}", 303)


async def root(request: Request):
    return PlainTextResponse("Refund approvals. Use the link from your approval email.")


async def health(request: Request):
    return PlainTextResponse("ok")


# ------------------------------------------------------------------ rendering
def _page(s, body: str) -> str:
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><meta name="robots" content="noindex">
<title>Refund approval · {e(s.client_name)}</title>
<style>
:root {{ --bg:#faf9f5; --card:#fff; --soft:#f0eee6; --text:#1f1e1d; --muted:#6b6a64; --line:#e3e1d9;
  --ok-bg:#eaf3de; --ok:#3b6d11; --bad-bg:#fcebeb; --bad:#a32d2d; --accent:#185fa5; }}
@media (prefers-color-scheme: dark) {{ :root {{ --bg:#1a1a19; --card:#232322; --soft:#2b2b29; --text:#ecebe6; --muted:#a3a29b;
  --line:#3a3a37; --ok-bg:#27500a; --ok:#c0dd97; --bad-bg:#501313; --bad:#f7c1c1; --accent:#378add; }} }}
* {{ box-sizing:border-box }} body {{ margin:0; background:var(--bg); color:var(--text); font:16px/1.6 -apple-system,system-ui,sans-serif }}
main {{ max-width:560px; margin:0 auto; padding:24px 16px 48px }}
h1 {{ font-size:21px; font-weight:600; margin:2px 0 4px }} p {{ margin:0 0 10px }}
.muted {{ color:var(--muted) }} .small {{ font-size:13px }} .strong {{ font-weight:600 }}
.card {{ background:var(--card); border:1px solid var(--line); border-radius:12px; padding:16px 18px; margin-top:16px }}
.why {{ background:var(--soft); border-radius:8px; padding:12px 14px; margin:16px 0 }} .why ul {{ margin:6px 0 0; padding-left:18px }}
.badges {{ display:flex; flex-wrap:wrap; gap:6px; margin-bottom:14px }} .badge {{ font-size:13px; padding:3px 10px; border-radius:8px }}
.ok {{ background:var(--ok-bg); color:var(--ok) }} .bad {{ background:var(--bad-bg); color:var(--bad) }}
button,.button {{ font:inherit; font-size:16px; padding:11px 18px; border-radius:8px; border:1px solid var(--line); background:transparent; color:var(--text); cursor:pointer; list-style:none; display:inline-block }}
button.primary {{ width:100%; background:var(--accent); color:#fff; border-color:transparent; font-weight:600 }} button:disabled {{ opacity:.45; cursor:not-allowed }}
details.reject {{ margin-top:14px }} details.reject form {{ display:flex; gap:8px; margin-top:10px; flex-wrap:wrap }}
summary::-webkit-details-marker {{ display:none }} summary {{ cursor:pointer }}
input {{ flex:1; min-width:180px; font:inherit; padding:10px 12px; border-radius:8px; border:1px solid var(--line); background:var(--card); color:var(--text) }}
.flash {{ padding:10px 14px; border-radius:8px; margin:12px 0 }} .empty {{ color:var(--muted); padding:12px 0 }}
</style></head><body><main>{body}</main></body></html>"""


async def _headers(request: Request, call_next):
    resp = await call_next(request)
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Content-Security-Policy"] = "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'"
    # The token is in the URL: never send it to other sites. "no-referrer" would also
    # make browsers send Origin "null" on this page's own forms, so use same-origin.
    resp.headers["Referrer-Policy"] = "same-origin"
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["X-Robots-Tag"] = "noindex"
    return resp


app = Starlette(
    routes=[Route("/", root), Route("/healthz", health), Route("/r/{token}", review),
            Route("/r/{token}/{action}", decide, methods=["POST"])],
    middleware=[Middleware(BaseHTTPMiddleware, dispatch=_headers)],
)


def serve() -> None:
    import uvicorn
    s = settings.get()
    on_cloud_run = bool(os.environ.get("K_SERVICE"))
    if on_cloud_run and not os.environ.get("WEB_SECRET"):
        raise SystemExit("Set WEB_SECRET (from Secret Manager) before running on Cloud Run.")
    host = "0.0.0.0" if on_cloud_run else "127.0.0.1"
    port = int(os.environ.get("PORT", 8765))
    db.engine(s.database_url)  # create tables up front
    uvicorn.run(app, host=host, port=port, log_level="warning")
