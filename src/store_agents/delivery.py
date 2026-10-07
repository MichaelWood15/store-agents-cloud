"""Deliver agent reports and notices: stdout (always, for logs), plus a file,
a Slack incoming webhook or email depending on the client config."""
from __future__ import annotations

import html
import json
import re
import urllib.request

from .settings import Settings

SLACK_LIMIT = 3500  # stay under Slack's message size; the full report is in the database


def deliver(s: Settings, *, title: str, body: str, slug: str, date: str) -> None:
    print(f"===== {title} =====\n{body}\n", flush=True)
    if s.delivery_channel == "file":
        s.delivery_file_dir.mkdir(parents=True, exist_ok=True)
        (s.delivery_file_dir / f"{slug}-{date}.md").write_text(body + "\n")
    elif s.delivery_channel == "slack":
        text = body if len(body) <= SLACK_LIMIT else body[:SLACK_LIMIT] + "\n\n_(truncated)_"
        post_slack(s.slack_webhook_url, f"*{title}*\n{text}")
    elif s.delivery_channel == "email":
        from .notify import send_mail
        for to in s.email_report_recipients:
            try:
                send_mail(s, to=to, subject=title, text=body, html_body=_markdown_email(body))
            except Exception as err:  # the report is already stored; don't fail the run over mail
                print(f"Could not email the report to {to}: {err}", flush=True)


def _markdown_email(md: str) -> str:
    """A readable HTML version of a report: headings, bullets, tables (pipe
    rows), bold. Not a full Markdown parser; the plain-text part carries the
    original."""
    out, in_list, table = [], False, []

    def flush_table():
        nonlocal table
        if not table:
            return
        rows = [r for r in table if not re.fullmatch(r"\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?", r)]
        cells = [[c.strip() for c in r.strip().strip("|").split("|")] for r in rows]
        html_rows = []
        for i, row in enumerate(cells):
            tag = "th" if i == 0 else "td"
            html_rows.append("<tr>" + "".join(
                f'<{tag} style="border:1px solid #e3e1d9;padding:4px 8px;text-align:left;font-size:13px;">{_inline(c)}</{tag}>'
                for c in row) + "</tr>")
        out.append('<table style="border-collapse:collapse;margin:8px 0;">' + "".join(html_rows) + "</table>")
        table = []

    for line in md.splitlines():
        if line.lstrip().startswith("|"):
            if in_list:
                out.append("</ul>"); in_list = False
            table.append(line)
            continue
        flush_table()
        if m := re.match(r"(#{1,3})\s+(.*)", line):
            if in_list:
                out.append("</ul>"); in_list = False
            size = {1: 20, 2: 17, 3: 15}[len(m.group(1))]
            out.append(f'<h{len(m.group(1))} style="font-size:{size}px;margin:16px 0 6px;">{_inline(m.group(2))}</h{len(m.group(1))}>')
        elif re.match(r"\s*[-*]\s+", line):
            if not in_list:
                out.append('<ul style="padding-left:20px;">'); in_list = True
            out.append(f"<li>{_inline(re.sub(r'^\s*[-*]\s+', '', line))}</li>")
        elif line.strip() == "---":
            out.append('<hr style="border:none;border-top:1px solid #e3e1d9;">')
        elif line.strip():
            if in_list:
                out.append("</ul>"); in_list = False
            out.append(f'<p style="margin:6px 0;">{_inline(line)}</p>')
    flush_table()
    if in_list:
        out.append("</ul>")
    return ('<!doctype html><html><head><meta charset="utf-8"></head><body style="margin:0;padding:20px;font-family:-apple-system,Segoe UI,Helvetica,Arial,sans-serif;'
            'color:#1f1e1d;line-height:1.5;">' + "".join(out) + "</body></html>")


def _inline(text: str) -> str:
    escaped = html.escape(text)
    return re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", escaped)


def notice(s: Settings, text: str) -> None:
    """A short operational message to Slack, if that's the delivery channel."""
    if s.delivery_channel == "slack":
        post_slack(s.slack_webhook_url, text)


def post_slack(webhook_url: str, text: str) -> None:
    req = urllib.request.Request(
        webhook_url, data=json.dumps({"text": text}).encode(),
        headers={"Content-Type": "application/json"}, method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        resp.read()
