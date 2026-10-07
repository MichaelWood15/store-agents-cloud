"""Email: sending (SMTP or a console stand-in), and the approval links that go
in refund proposal emails.

An approval link is a long random token in a URL. Only its SHA-256 hash is
stored, so a database leak doesn't leak working links. Each link belongs to one
proposal and one approver, expires, and only opens a confirm page: opening it
changes nothing, so email scanners that follow links can't approve a refund.
"""
from __future__ import annotations

import hashlib
import html
import json
import secrets
import smtplib
import ssl
from datetime import datetime, timedelta
from email.message import EmailMessage
from email.utils import formataddr, parseaddr

from . import db
from .settings import Settings

OUTBOX: list[dict] = []  # console transport: what would have been sent (also used by tests)

e = html.escape


# ------------------------------------------------------------------ sending
def send_mail(s: Settings, *, to: str, subject: str, text: str, html_body: str | None = None) -> None:
    """Send one email. Raises on SMTP failure so callers can report it."""
    if s.email_transport == "console":
        OUTBOX.append({"to": to, "subject": subject, "text": text, "html": html_body})
        print(f"----- email (console transport, not sent) -----\nTo: {to}\nSubject: {subject}\n\n{text}\n", flush=True)
        return

    msg = EmailMessage()
    name, addr = parseaddr(s.email_from)
    msg["From"] = formataddr((name, addr))
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(text)
    if html_body:
        msg.add_alternative(html_body, subtype="html")

    context = ssl.create_default_context()
    if s.smtp_port == 465:
        with smtplib.SMTP_SSL(s.smtp_host, s.smtp_port, context=context, timeout=20) as smtp:
            _login_and_send(smtp, s, msg)
    else:
        with smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=20) as smtp:
            smtp.starttls(context=context)
            _login_and_send(smtp, s, msg)


def _login_and_send(smtp: smtplib.SMTP, s: Settings, msg: EmailMessage) -> None:
    if s.smtp_user:
        smtp.login(s.smtp_user, s.smtp_password)
    smtp.send_message(msg)


# ------------------------------------------------------------------ links
def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def create_link(s: Settings, proposal: dict, approver_email: str) -> str:
    """Create a link for one approver and proposal; returns the full URL.
    It never outlives the proposal."""
    token = secrets.token_urlsafe(32)
    now = db.now()
    expires = min(now + timedelta(hours=s.email_link_ttl_hours), datetime.fromisoformat(proposal["expires_at"]))
    db.execute(
        db.engine(s.database_url),
        "INSERT INTO approval_links (token_hash, proposal_id, approver_email, created_at, expires_at)"
        " VALUES (:h, :pid, :email, :created, :expires)",
        h=_hash(token), pid=proposal["id"], email=approver_email.lower(),
        created=now.isoformat(), expires=expires.isoformat(),
    )
    return f"{s.public_base_url}/r/{token}"


def lookup_link(s: Settings, token: str) -> dict | None:
    """The link row if the token is real and unexpired, else None. The same
    answer for 'unknown' and 'expired' so a guesser learns nothing."""
    row = db.one(db.engine(s.database_url), "SELECT * FROM approval_links WHERE token_hash = :h", h=_hash(token))
    if row is None or row["expires_at"] < db.now().isoformat():
        return None
    return row


def mark_used(s: Settings, token: str) -> None:
    db.execute(db.engine(s.database_url), "UPDATE approval_links SET used_at = :at WHERE token_hash = :h",
               at=db.now().isoformat(), h=_hash(token))


# ------------------------------------------------------------------ proposal emails
def eligible_approvers(s: Settings, amount: float):
    return [a for a in s.approvers if a.max_refund >= amount]


def _money(s: Settings, amount: float, currency: str | None) -> str:
    cur = (currency or s.currency).upper()
    symbol = {"EUR": "€", "USD": "$", "GBP": "£"}.get(cur)
    return f"{symbol}{amount:,.2f}" if symbol else f"{amount:,.2f} {cur}"


def build_proposal_email(s: Settings, p: dict, approver_name: str, url: str, expires_at: str) -> tuple[str, str, str]:
    """(subject, plain text, html) for one proposal and one approver."""
    head, _, detail = p["summary"].partition(":")
    amount = _money(s, p["amount"], p["currency"])
    evidence = [str(x) for x in json.loads(p["evidence"])]
    when = datetime.fromisoformat(expires_at).astimezone(s.timezone).strftime("%a %b %d, %I:%M %p %Z").replace(" 0", " ")
    subject = f"Refund waiting for your approval: {amount}"

    text = "\n".join([
        f"Hi {approver_name},", "",
        f"{s.client_name}'s returns agent proposed a refund. Nothing has been refunded yet.", "",
        head.strip(), detail.strip(), "",
        f"Why: {p['rationale']}",
        *(["Evidence:"] + [f"  - {x}" for x in evidence] if evidence else []), "",
        f"Review and confirm (opens a page; nothing happens until you click Confirm):",
        url, "",
        f"This link is for you only and works until {when}. Please don't forward it.",
        "If you don't recognise this request, ignore this email: without your click, nothing is refunded.",
    ])
    html_body = f"""<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"></head><body style="margin:0;padding:24px;background:#faf9f5;font-family:-apple-system,Segoe UI,Helvetica,Arial,sans-serif;color:#1f1e1d;">
<div style="max-width:520px;margin:0 auto;background:#ffffff;border:1px solid #e3e1d9;border-radius:12px;padding:24px;">
<p style="margin:0 0 4px;font-size:13px;color:#6b6a64;">{e(s.client_name)} · returns agent</p>
<h1 style="margin:0 0 4px;font-size:20px;font-weight:600;">Refund of {e(amount)} needs your approval</h1>
<p style="margin:0 0 16px;color:#6b6a64;">Nothing has been refunded yet.</p>
<p style="margin:0 0 4px;font-weight:600;">{e(head.strip())}</p>
<p style="margin:0 0 16px;color:#444;">{e(detail.strip())}</p>
<div style="background:#f0eee6;border-radius:8px;padding:12px 14px;margin:0 0 20px;font-size:14px;">
<p style="margin:0 0 4px;color:#6b6a64;font-size:13px;">Why the agent proposed this</p>
<p style="margin:0;">{e(p['rationale'])}</p>
{('<ul style="margin:8px 0 0;padding-left:18px;color:#444;">' + ''.join(f'<li>{e(x)}</li>' for x in evidence) + '</ul>') if evidence else ''}
</div>
<p style="margin:0 0 20px;"><a href="{e(url)}" style="display:inline-block;background:#185fa5;color:#ffffff;text-decoration:none;padding:11px 20px;border-radius:8px;font-weight:600;">Review and confirm</a></p>
<p style="margin:0;font-size:13px;color:#6b6a64;">The button opens a page; nothing is refunded until you click Confirm there. This link is for you only and works until {e(when)}. Please don't forward it. If you don't recognise this request, ignore this email.</p>
</div></body></html>"""
    return subject, text, html_body


def send_proposal_emails(s: Settings, proposal_ids: list[str]) -> dict:
    """Email every eligible approver a link for each proposal. Returns counts
    and any problems, which the caller shows in its report."""
    eng = db.engine(s.database_url)
    sent, problems = 0, []
    if s.email_transport == "smtp" and s.public_base_url.startswith(("http://127.0.0.1", "http://localhost")):
        return {"sent": 0, "problems": [
            "PUBLIC_BASE_URL still points at this machine, so emailed approve links would not work for "
            "anyone. Deploy the confirm page and set PUBLIC_BASE_URL to its address. No emails were sent."]}
    for pid in proposal_ids:
        p = db.one(eng, "SELECT * FROM proposals WHERE id = :id AND status = 'pending'", id=pid)
        if p is None:
            continue
        recipients = eligible_approvers(s, p["amount"])
        if not recipients:
            problems.append(f"{pid}: {_money(s, p['amount'], p['currency'])} is above every approver's limit; nobody was emailed.")
            continue
        for a in recipients:
            try:
                url = create_link(s, p, a.email)
                link = lookup_link(s, url.rsplit("/", 1)[-1])
                subject, text, html_body = build_proposal_email(s, p, a.name, url, link["expires_at"])
                send_mail(s, to=a.email, subject=subject, text=text, html_body=html_body)
                db.audit(eng, "notify", {"proposal": pid, "event": "emailed", "to": a.email})
                sent += 1
            except Exception as err:  # SMTP down etc.; keep going with the other approvers
                problems.append(f"{pid} to {a.email}: {err}")
                db.audit(eng, "notify", {"proposal": pid, "event": "email_failed", "to": a.email, "error": str(err)})
    return {"sent": sent, "problems": problems}
