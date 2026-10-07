"""Configuration: the client's TOML file for behaviour, environment variables
for secrets and anything that differs between local and cloud."""
from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

PROJECT_DIR = Path(__file__).resolve().parents[2]  # the source tree; only right for editable installs


class ConfigError(Exception):
    pass


def resolve(path: str | os.PathLike) -> Path:
    """Resolve a relative path from the working directory (/app in the image),
    falling back to the source tree for local editable installs."""
    p = Path(path)
    if p.is_absolute():
        return p
    for base in (Path.cwd(), PROJECT_DIR):
        if (base / p).exists():
            return base / p
    return Path.cwd() / p  # doesn't exist yet (e.g. a report directory): create it under the working dir


@dataclass(frozen=True)
class Approver:
    email: str
    name: str
    max_refund: float


@dataclass(frozen=True)
class Settings:
    client_name: str
    timezone: ZoneInfo
    currency: str
    store_platform: str
    store_base_url: str
    store_api_key: str
    model: str
    agents: dict
    max_refund_per_proposal: float
    max_refunds_per_day: float
    proposal_ttl_hours: int
    approvers: tuple[Approver, ...]
    delivery_channel: str
    delivery_file_dir: Path
    slack_webhook_url: str
    database_url: str
    public_base_url: str
    email_transport: str
    email_from: str
    email_link_ttl_hours: int
    email_report_recipients: tuple[str, ...]
    smtp_host: str
    smtp_port: int
    smtp_user: str
    smtp_password: str = field(repr=False, default="")
    web_secret: str = field(repr=False, default="")

    def agent(self, name: str) -> dict:
        return self.agents.get(name, {})

    def approver(self, email: str) -> Approver | None:
        email = email.strip().lower()
        return next((a for a in self.approvers if a.email.lower() == email), None)


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def load(config_path: str | os.PathLike | None = None) -> Settings:
    path = resolve(config_path or _env("CLIENT_CONFIG") or "config/client.example.toml")
    if not path.exists():
        raise ConfigError(f"Client config not found: {path}")
    with path.open("rb") as f:
        cfg = tomllib.load(f)

    platform = cfg.get("store", {}).get("platform", "medusa")
    if platform != "medusa":
        raise ConfigError(f"Store platform '{platform}' isn't supported yet; only 'medusa' is built.")

    limits = cfg.get("limits", {})
    delivery = cfg.get("delivery", {})
    email = cfg.get("email", {})

    channel = delivery.get("channel", "stdout")
    if channel not in ("stdout", "file", "slack", "email"):
        raise ConfigError(f"Unknown delivery channel '{channel}'.")
    if channel == "slack" and not _env("SLACK_WEBHOOK_URL"):
        raise ConfigError("Delivery channel is slack but SLACK_WEBHOOK_URL is not set.")

    transport = email.get("transport", "console")
    if transport not in ("console", "smtp"):
        raise ConfigError(f"Unknown email transport '{transport}'.")
    if transport == "smtp" and not (_env("SMTP_HOST") and email.get("from")):
        raise ConfigError("Email transport is smtp but SMTP_HOST or [email].from is not set.")
    recipients = tuple(r.strip() for r in email.get("report_recipients", []) if r.strip())
    if channel == "email" and not recipients:
        raise ConfigError("Delivery channel is email but [email].report_recipients is empty.")

    approvers = tuple(
        Approver(email=a["email"].strip().lower(), name=a.get("name", a["email"]), max_refund=float(a["max_refund"]))
        for a in cfg.get("approvers", [])
    )
    public_base_url = _env("PUBLIC_BASE_URL", "http://127.0.0.1:8765").rstrip("/")

    return Settings(
        client_name=cfg.get("client", {}).get("name", "Store"),
        timezone=ZoneInfo(cfg.get("client", {}).get("timezone", "UTC")),
        currency=cfg.get("client", {}).get("currency", "EUR").upper(),
        store_platform=platform,
        store_base_url=_env("STORE_BASE_URL", "http://localhost:9000"),
        store_api_key=_env("STORE_API_KEY"),
        model=_env("AGENT_MODEL") or cfg.get("agents", {}).get("model", "claude-sonnet-5-5"),
        agents={k: v for k, v in cfg.get("agents", {}).items() if isinstance(v, dict)},
        max_refund_per_proposal=float(limits.get("max_refund_per_proposal", 150.0)),
        max_refunds_per_day=float(limits.get("max_refunds_per_day", 500.0)),
        proposal_ttl_hours=int(limits.get("proposal_ttl_hours", 72)),
        approvers=approvers,
        delivery_channel=channel,
        delivery_file_dir=resolve(delivery.get("file_dir", "data/reports")),
        slack_webhook_url=_env("SLACK_WEBHOOK_URL"),
        database_url=_env("DATABASE_URL") or f"sqlite:///{resolve('data') / 'store-agents.db'}",
        public_base_url=public_base_url,
        email_transport=transport,
        email_from=email.get("from", ""),
        email_link_ttl_hours=int(email.get("link_ttl_hours", 24)),
        email_report_recipients=recipients,
        smtp_host=_env("SMTP_HOST"),
        smtp_port=int(_env("SMTP_PORT", "587")),
        smtp_user=_env("SMTP_USER"),
        smtp_password=_env("SMTP_PASSWORD"),
        web_secret=_env("WEB_SECRET"),
    )


@lru_cache(maxsize=1)
def get() -> Settings:
    """Settings for this process, loaded once."""
    return load()


def require_store_key(s: Settings) -> str:
    if not s.store_api_key:
        raise ConfigError("STORE_API_KEY is not set.")
    return s.store_api_key
