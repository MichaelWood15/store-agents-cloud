"""Runs one agent: the read-only store MCP server as its only toolbox (plus any
extra in-process tools), then stores, audits and delivers the report.

Each run is one short-lived process, which matches a Cloud Run job: start,
run the agent, record the result, exit.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from claude_agent_sdk import AssistantMessage, ClaudeAgentOptions, ResultMessage, TextBlock, query

from . import db
from .delivery import deliver
from .settings import Settings, require_store_key

SERVER = "store"
SRC_DIR = Path(__file__).resolve().parents[1]


@dataclass
class AgentRun:
    report: str
    failed: bool
    cost_usd: float | None


def _sdk_env() -> dict[str, str]:
    env = {"CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"}
    # In containers, keep Claude Code's config and transcripts in a throwaway
    # directory so nothing leaks between runs or clients.
    if os.environ.get("ISOLATE_CLAUDE_CONFIG") == "1":
        env["CLAUDE_CONFIG_DIR"] = tempfile.mkdtemp(prefix="claude-config-")
    return env


async def run_agent(
    s: Settings, *, name: str, system_prompt: str, prompt: str, read_tools: list[str],
    max_turns: int, max_budget_usd: float,
    extra_servers: dict[str, Any] | None = None, extra_tools: list[str] | None = None,
) -> AgentRun:
    """Run an agent limited to the given read tools on the store server, plus
    any extra_tools (full mcp__server__tool names). No built-in file, shell or
    web tools; anything not allowed is denied, never prompted."""
    audit_file = tempfile.NamedTemporaryFile(prefix=f"{name}-audit-", suffix=".jsonl", delete=False)
    audit_file.close()
    server_env = {
        "MEDUSA_BASE_URL": s.store_base_url,
        "MEDUSA_API_KEY": require_store_key(s),
        "MEDUSA_MCP_AUDIT_LOG": audit_file.name,
        "PYTHONPATH": str(SRC_DIR),
    }
    options = ClaudeAgentOptions(
        model=s.model,
        system_prompt=system_prompt,
        tools=[],
        mcp_servers={
            SERVER: {"type": "stdio", "command": sys.executable,
                     "args": ["-m", "medusa_mcp", "--mode", "read"], "env": server_env},
            **(extra_servers or {}),
        },
        strict_mcp_config=True,
        allowed_tools=[f"mcp__{SERVER}__{t}" for t in read_tools] + (extra_tools or []),
        permission_mode="dontAsk",
        setting_sources=[],
        env=_sdk_env(),
        max_turns=max_turns,
        max_budget_usd=max_budget_usd,
    )

    text_parts: list[str] = []
    result: ResultMessage | None = None
    try:
        async for message in query(prompt=prompt, options=options):
            if isinstance(message, AssistantMessage):
                text_parts = [b.text for b in message.content if isinstance(b, TextBlock)] or text_parts
            elif isinstance(message, ResultMessage):
                result = message
    except Exception as e:  # SDK raises after some error results; keep what we have
        text_parts = text_parts or [f"Agent error: {e}"]
    finally:
        _ingest_audit(s, name, audit_file.name)

    report = (result.result if result and result.result else "\n".join(text_parts)).strip()
    failed = result is None or result.is_error or not report
    if failed:
        reason = f" ({result.subtype})" if result and result.subtype not in (None, "success") else ""
        report = f"The run did not finish{reason}: {report or 'no output'}"
    return AgentRun(report=report, failed=failed,
                    cost_usd=result.total_cost_usd if result and result.total_cost_usd is not None else None)


def _ingest_audit(s: Settings, agent: str, path: str) -> None:
    """Copy the MCP server's tool-call audit lines into the database."""
    eng = db.engine(s.database_url)
    try:
        for line in Path(path).read_text().splitlines():
            if line.strip():
                db.audit(eng, f"agent:{agent}", json.loads(line))
    finally:
        Path(path).unlink(missing_ok=True)


def finish(s: Settings, *, slug: str, title: str, run: AgentRun, when: datetime) -> int:
    """Store the report, deliver it, and return a process exit code."""
    local_date = when.astimezone(s.timezone).date().isoformat()
    cost = f"${run.cost_usd:.4f}" if run.cost_usd is not None else "unknown"
    body = run.report if not run.failed else f"# {title}, {local_date}\n\n{run.report}"
    body += f"\n\n---\nRun at {when.isoformat(timespec='seconds')}, model {s.model}, cost {cost}."
    db.execute(db.engine(s.database_url),
               "INSERT INTO reports (at, agent, ok, cost_usd, body) VALUES (:at, :agent, :ok, :cost, :body)",
               at=when.isoformat(), agent=slug, ok=0 if run.failed else 1, cost=run.cost_usd, body=body)
    deliver(s, title=title + (" (failed)" if run.failed else ""), body=body, slug=slug, date=local_date)
    return 1 if run.failed else 0
