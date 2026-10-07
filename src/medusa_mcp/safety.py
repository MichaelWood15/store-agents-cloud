"""Confirmation tokens and audit logging for the MCP server."""

from __future__ import annotations

import functools
import hashlib
import json
import secrets
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable


def _fingerprint(action: str, params: dict[str, Any]) -> str:
    canonical = json.dumps({"action": action, "params": params}, sort_keys=True, default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()


class ConfirmationError(Exception):
    pass


@dataclass
class ConfirmationStore:
    """Issues single-use tokens tied to one action and its exact arguments.

    A write tool first returns a preview plus a token. The action only runs
    when the tool is called again with the same arguments and that token, so
    the model cannot preview one refund and execute a different one.
    """

    ttl_seconds: int = 300
    _pending: dict[str, tuple[str, float]] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def issue(self, action: str, params: dict[str, Any]) -> str:
        token = secrets.token_urlsafe(9)
        with self._lock:
            self._expire()
            self._pending[token] = (_fingerprint(action, params), time.time() + self.ttl_seconds)
        return token

    def consume(self, token: str, action: str, params: dict[str, Any]) -> None:
        with self._lock:
            self._expire()
            entry = self._pending.get(token)
            if entry is None:
                raise ConfirmationError(
                    "Confirmation token is unknown, already used, or expired. "
                    "Call the tool again without a token to get a fresh preview."
                )
            fingerprint, _ = entry
            if fingerprint != _fingerprint(action, params):
                raise ConfirmationError(
                    "Arguments differ from the previewed action. Call the tool again "
                    "without a token to preview the new arguments."
                )
            del self._pending[token]

    def _expire(self) -> None:
        now = time.time()
        for token in [t for t, (_, exp) in self._pending.items() if exp < now]:
            del self._pending[token]


@dataclass
class AuditLog:
    """Append-only JSON Lines log of every tool call."""

    path: Path | None

    def write(self, record: dict[str, Any]) -> None:
        if self.path is None:
            return
        record = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), **record}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, default=str) + "\n")

    def wrap(self, tool_name: str, fn: Callable[..., Any]) -> Callable[..., Any]:
        """Wrap a tool function so every call and outcome is logged."""

        @functools.wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            try:
                result = fn(*args, **kwargs)
            except Exception as e:
                self.write({"tool": tool_name, "args": kwargs, "outcome": "error", "error": str(e)})
                raise
            outcome = result.get("status", "ok") if isinstance(result, dict) else "ok"
            self.write({"tool": tool_name, "args": kwargs, "outcome": outcome})
            return result

        return wrapper
