"""Minimal Medusa Admin API client.

Uses only the Python standard library so the server has a single dependency
(the MCP SDK). Every request is checked against an allowlist before it is sent,
and a read-only client refuses anything that is not a GET.
"""

from __future__ import annotations

import base64
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any

# Exact (method, path) pairs this server may call. Paths are regexes matched
# against the full path. Anything not listed here is refused before sending.
READ_ALLOWLIST: list[tuple[str, str]] = [
    ("GET", r"/admin/orders"),
    ("GET", r"/admin/orders/[^/]+"),
    ("GET", r"/admin/customers"),
    ("GET", r"/admin/customers/[^/]+"),
    ("GET", r"/admin/inventory-items"),
    ("GET", r"/admin/inventory-items/[^/]+"),
    ("GET", r"/admin/inventory-items/[^/]+/location-levels"),
    ("GET", r"/admin/stock-locations"),
    ("GET", r"/admin/returns"),
    ("GET", r"/admin/returns/[^/]+"),
    ("GET", r"/admin/payments/[^/]+"),
    ("GET", r"/admin/refund-reasons"),
    ("GET", r"/admin/return-reasons"),
]

WRITE_ALLOWLIST: list[tuple[str, str]] = [
    ("POST", r"/admin/payments/[^/]+/refund"),
    ("POST", r"/admin/orders/[^/]+/cancel"),
    ("POST", r"/admin/orders/[^/]+/fulfillments"),
    ("POST", r"/admin/orders/[^/]+/fulfillments/[^/]+/shipments"),
    ("POST", r"/admin/inventory-items/[^/]+/location-levels/[^/]+"),
    ("POST", r"/admin/returns"),
    ("POST", r"/admin/returns/[^/]+/request-items"),
    ("POST", r"/admin/returns/[^/]+/shipping-method"),
    ("POST", r"/admin/returns/[^/]+/request"),
    ("POST", r"/admin/returns/[^/]+/cancel"),
]


class MedusaAPIError(Exception):
    """Raised when Medusa returns an error or cannot be reached."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class NotAllowedError(Exception):
    """Raised when a request is outside the allowlist or blocked by read-only mode."""


def _encode_query(params: dict[str, Any] | None) -> str:
    """Encode query params the way Medusa expects.

    Nested operator maps become bracket keys, e.g.
    {"created_at": {"$gte": "2026-01-01"}} -> created_at[$gte]=2026-01-01
    (this format is used in Medusa's own integration tests).
    Lists become repeated keys. None values are dropped.
    """
    if not params:
        return ""
    pairs: list[tuple[str, str]] = []
    for key, value in params.items():
        if value is None:
            continue
        if isinstance(value, dict):
            for op, op_value in value.items():
                if op_value is not None:
                    pairs.append((f"{key}[{op}]", str(op_value)))
        elif isinstance(value, (list, tuple)):
            for item in value:
                pairs.append((key, str(item)))
        elif isinstance(value, bool):
            pairs.append((key, "true" if value else "false"))
        else:
            pairs.append((key, str(value)))
    return urllib.parse.urlencode(pairs, safe="[]$")


@dataclass
class MedusaClient:
    base_url: str
    api_key: str
    read_only: bool = True
    timeout: float = 20.0
    allowlist: list[tuple[str, str]] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.base_url = self.base_url.rstrip("/")
        if not self.api_key.startswith("sk_"):
            raise ValueError(
                "MEDUSA_API_KEY must be a secret API key starting with 'sk_'."
            )
        if not self.allowlist:
            self.allowlist = list(READ_ALLOWLIST)
            if not self.read_only:
                self.allowlist += WRITE_ALLOWLIST
        self._compiled = [
            (m.upper(), re.compile(rf"^{p}$")) for m, p in self.allowlist
        ]
        # Medusa accepts secret keys over HTTP Basic auth, either raw or
        # base64("sk_...:"). Sending one as a Bearer token is rejected.
        token = base64.b64encode(f"{self.api_key}:".encode()).decode()
        self._auth_header = f"Basic {token}"

    def _check_allowed(self, method: str, path: str) -> None:
        if self.read_only and method != "GET":
            raise NotAllowedError(
                f"Blocked {method} {path}: this server is running in read-only mode."
            )
        for allowed_method, pattern in self._compiled:
            if allowed_method == method and pattern.match(path):
                return
        raise NotAllowedError(f"Blocked {method} {path}: not on the allowlist.")

    def request(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        method = method.upper()
        if not path.startswith("/") or ".." in path:
            raise NotAllowedError(f"Invalid path: {path}")
        self._check_allowed(method, path)

        url = self.base_url + path
        query = _encode_query(params)
        if query:
            url += "?" + query

        data = None
        headers = {"Authorization": self._auth_header, "Accept": "application/json"}
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"

        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")
            try:
                detail = json.loads(detail).get("message", detail)
            except (ValueError, AttributeError):
                pass
            raise MedusaAPIError(
                f"Medusa returned {e.code} for {method} {path}: {detail}", e.code
            ) from None
        except urllib.error.URLError as e:
            raise MedusaAPIError(
                f"Could not reach Medusa at {self.base_url}: {e.reason}"
            ) from None

        if not raw:
            return {}
        try:
            return json.loads(raw)
        except ValueError:
            raise MedusaAPIError(f"Medusa returned non-JSON for {method} {path}") from None

    def get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        return self.request("GET", path, params=params)

    def post(self, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        return self.request("POST", path, body=body or {})

    def paginate(
        self,
        path: str,
        key: str,
        params: dict[str, Any] | None = None,
        page_size: int = 100,
        max_items: int = 1000,
    ) -> tuple[list[dict[str, Any]], bool]:
        """Fetch pages until exhausted or max_items reached.

        Returns (items, truncated). Medusa list responses carry
        `count`, `offset` and `limit` alongside the list key.
        """
        items: list[dict[str, Any]] = []
        offset = 0
        total = None
        while len(items) < max_items:
            page_params = dict(params or {})
            page_params["limit"] = min(page_size, max_items - len(items))
            page_params["offset"] = offset
            data = self.get(path, page_params)
            page = data.get(key, [])
            total = data.get("count", total)
            items.extend(page)
            if not page or (total is not None and offset + len(page) >= total):
                return items, False
            offset += len(page)
        truncated = total is None or len(items) < total
        return items, truncated
