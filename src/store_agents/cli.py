"""Command line, also the container entrypoint.

    store-agents run sweep|briefing|returns-prep     one agent run (a Cloud Run job)
    store-agents web                                 the refund confirm page (a Cloud Run service)
    store-agents approvals list [--all]
    store-agents approvals resend <id>               email fresh approve links for a pending proposal
    store-agents approvals approve <id> --by EMAIL   admin fallback; same checks as the web page
    store-agents approvals reject <id> --by EMAIL --note "why"
    store-agents email-test --to ADDRESS             send a test email with the configured transport
    store-agents check-config                        validate config and environment
"""
from __future__ import annotations

import argparse
import asyncio
import sys

from . import approvals, db, notify, settings
from .decisions import DecisionError, approve, reject

AGENTS = {"sweep": "sweep", "briefing": "briefing", "returns-prep": "returns_prep"}


def _run(name: str) -> int:
    import importlib
    module = importlib.import_module(f"store_agents.agents.{AGENTS[name]}")
    return asyncio.run(module.run(settings.get()))


def _approvals(args) -> int:
    s = settings.get()
    if args.action == "list":
        rows = approvals.pending(s) + (approvals.history(s, limit=100) if args.all else [])
        for p in rows:
            print(f"{p['id']}  [{p['status']}]  {p['summary']}\n    why: {p['rationale']}")
        if not rows:
            print("No pending proposals.")
        print(f"\nRefunds executed today: {approvals.executed_today(s):.2f} of {s.max_refunds_per_day:.2f}.")
        return 0
    if args.action == "resend":
        if not args.id:
            print("resend needs a proposal id", file=sys.stderr)
            return 2
        result = notify.send_proposal_emails(s, [args.id])
        print(f"Sent {result['sent']} email(s).")
        for problem in result["problems"]:
            print(f"Problem: {problem}", file=sys.stderr)
        return 1 if result["problems"] or not result["sent"] else 0
    try:
        if args.action == "approve":
            print(asyncio.run(approve(s, args.id, args.by)))
        else:
            print(reject(s, args.id, args.by, args.note or ""))
        return 0
    except DecisionError as e:
        print(e, file=sys.stderr)
        return 1


def _email_test(to: str) -> int:
    s = settings.get()
    notify.send_mail(s, to=to, subject=f"Test from {s.client_name}'s store agents",
                     text="If you can read this, email sending works.\n\nCheck that it landed in your inbox, not spam.")
    print(f"Sent a test email to {to} using the {s.email_transport} transport.")
    return 0


def _check_config() -> int:
    s = settings.get()
    db.engine(s.database_url)
    print(f"Client:      {s.client_name} ({s.timezone.key}, {s.currency})")
    print(f"Store:       {s.store_platform} at {s.store_base_url} (key {'set' if s.store_api_key else 'MISSING'})")
    print(f"Model:       {s.model}")
    print(f"Database:    {s.database_url.split('@')[-1]}")
    print(f"Delivery:    {s.delivery_channel}")
    print(f"Email:       {s.email_transport}" + (f" via {s.smtp_host}:{s.smtp_port}" if s.email_transport == "smtp" else ""))
    print(f"Approve URL: {s.public_base_url}/r/<token>   (links valid {s.email_link_ttl_hours} h)")
    print(f"Approvers:   {', '.join(f'{a.email} (≤{a.max_refund:g})' for a in s.approvers) or 'NONE'}")
    print(f"Limits:      {s.max_refund_per_proposal:g} per refund, {s.max_refunds_per_day:g} per day")
    return 0


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="store-agents", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run"); r.add_argument("agent", choices=sorted(AGENTS))
    sub.add_parser("web")
    sub.add_parser("check-config")
    t = sub.add_parser("email-test"); t.add_argument("--to", required=True)
    a = sub.add_parser("approvals"); a.add_argument("action", choices=["list", "resend", "approve", "reject"])
    a.add_argument("id", nargs="?"); a.add_argument("--by"); a.add_argument("--note"); a.add_argument("--all", action="store_true")
    args = ap.parse_args(argv)

    try:
        if args.cmd == "run":
            sys.exit(_run(args.agent))
        if args.cmd == "web":
            from .web.app import serve
            serve()
            return
        if args.cmd == "check-config":
            sys.exit(_check_config())
        if args.cmd == "email-test":
            sys.exit(_email_test(args.to))
        if args.action in ("approve", "reject") and not (args.id and args.by):
            ap.error("approve and reject need a proposal id and --by EMAIL")
        sys.exit(_approvals(args))
    except settings.ConfigError as e:
        sys.exit(f"Config error: {e}")
