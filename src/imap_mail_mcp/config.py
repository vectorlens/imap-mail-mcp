"""Settings from the environment (MAILMCP_*), read once at start.

Two modes. `local` (the default) runs next to the company's own Dovecot and Postfix and opens the domain's mailboxes
through Dovecot's master user; its settings are `Settings.local`. `remote` is a hosted connector for any IMAP/SMTP
provider: everyone signs in with their own mailbox's address and password, which open only that mailbox. There is no
master user, access file or fixed mail server in remote mode, so `Settings.local` is None there and code that needs
them has to check for it.
"""

import logging
import os
from dataclasses import dataclass
from importlib.metadata import version
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from imap_mail_mcp.zones import UTC_ZONE, parse_zone

log = logging.getLogger(__name__)

Security = Literal["none", "starttls", "ssl"]
Mode = Literal["local", "remote"]


# Claude (claude.ai, claude.com) and ChatGPT (chatgpt.com): where tokens may go back, besides loopback.
DEFAULT_REDIRECT_HOSTS = ("claude.ai", "claude.com", "chatgpt.com")


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Endpoint:
    """One mail server: IMAP or SMTP."""

    host: str
    port: int
    security: Security

    def __str__(self) -> str:
        return f"{self.host}:{self.port}"


@dataclass(frozen=True)
class LocalSettings:
    """Local mode only: the company's own mail server and Dovecot's master user."""

    # The mail domain whose mailboxes the connector opens; None: every mail domain in the server's mailbox list
    # (MAILMCP_DOMAIN=*), as on a Plesk server with several domains.
    domain: str | None
    imap: Endpoint
    smtp: Endpoint
    master_user: str
    master_password: str
    access_file: Path
    mailbox_db: Path | None
    directory_ttl: float = 30.0
    # Team edition: a new connection that opens more than its own mailbox waits until an administrator approves it
    # (a signed link mailed to `approver`, or the `approve` command): a mailbox password alone does not open others'
    # mail from someone else's Claude.
    require_approval: bool = True
    approver: str | None = None
    # A key for the team edition (imap_mail_mcp.ee); without one the community edition runs.
    license_key: str | None = None


@dataclass(frozen=True)
class Settings:
    public_url: str
    secret_key: str
    state_dir: Path
    feedback_to: str | None
    # None in remote mode.
    local: LocalSettings | None
    tls_verify: bool = True
    # Remote mode, tests and sandboxes only: lets the connector reach mail servers on non-public addresses.
    remote_allow_private: bool = False
    redirect_hosts: tuple[str, ...] = DEFAULT_REDIRECT_HOSTS
    # Times for connections whose browser sent no zone, and for the administrator (MAILMCP_TIMEZONE).
    time_zone: ZoneInfo = UTC_ZONE
    # Remote mode: mail domains people may sign in with; empty: any (MAILMCP_REMOTE_DOMAINS).
    remote_domains: frozenset[str] = frozenset()
    # Remote mode: a directory of the operator's own pages (index.html, privacy.html, ...) (MAILMCP_SITE_DIR).
    site_dir: Path | None = None
    # Remote mode: the token OpenAI's plugin portal checks at /.well-known/openai-apps-challenge
    # (MAILMCP_OPENAI_APPS_CHALLENGE); empty: the path is not served.
    openai_apps_challenge: str = ""
    # A directory for the service log, rotated daily (MAILMCP_LOG_DIR); None: stderr only.
    log_dir: Path | None = None
    # Messages one mailbox may send through the connector; Thunderbird is not limited.
    send_per_hour: int = 30
    send_per_day: int = 200
    # Erasing for good (skipping Trash); off: deleting only moves to Trash and Trash is emptied in Thunderbird.
    permanent_delete: bool = False
    version: str = version("imap-mail-mcp")

    @property
    def mode(self) -> Mode:
        return "local" if self.local is not None else "remote"

    @property
    def mcp_url(self) -> str:
        return f"{self.public_url}/mcp"

    @property
    def database(self) -> Path:
        return self.state_dir / "state.sqlite3"


def _security(name: str, default: Security) -> Security:
    value = os.environ.get(name, default)
    if value not in ("none", "starttls", "ssl"):
        raise ConfigError(f"{name} must be none, starttls or ssl")
    return value  # type: ignore[return-value]


def _required(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise ConfigError(f"{name} is not set")
    return value


def _time_zone() -> ZoneInfo:
    name = os.environ.get("MAILMCP_TIMEZONE", "UTC").strip() or "UTC"
    zone = parse_zone(name)
    if zone is None:
        raise ConfigError(f"MAILMCP_TIMEZONE: {name!r} is not an IANA time zone (e.g. Europe/Warsaw, UTC)")
    return zone


def _domains(name: str) -> frozenset[str]:
    found = set()
    for item in os.environ.get(name, "").split(","):
        domain = item.strip().lower().lstrip("@").rstrip(".")
        if not domain:
            continue
        if "." not in domain or any(char.isspace() or char in "@/:" for char in domain):
            raise ConfigError(f"{name}: {item.strip()!r} is not a mail domain (e.g. example.com)")
        found.add(domain)
    return frozenset(found)


def mode_from_env() -> Mode:
    mode = os.environ.get("MAILMCP_MODE", "local").strip().lower() or "local"
    if mode not in ("local", "remote"):
        raise ConfigError("MAILMCP_MODE must be local or remote")
    return mode  # type: ignore[return-value]


ALL_DOMAINS = "*"


def domain_from_env() -> str | None:
    """MAILMCP_DOMAIN: one domain, or "*" for every mail domain the server's mailbox list has (None)."""
    value = _required("MAILMCP_DOMAIN").lower()
    return None if value == ALL_DOMAINS else value


def _local() -> LocalSettings:
    mailbox_db = os.environ.get("MAILMCP_MAILBOX_DB", "/var/lib/plesk/mail/userdb/userdb.db").strip()
    domain = domain_from_env()
    if domain is None and not mailbox_db:
        raise ConfigError("MAILMCP_DOMAIN=* needs MAILMCP_MAILBOX_DB, the server's mailbox list")
    return LocalSettings(
        domain=domain,
        imap=Endpoint(
            os.environ.get("MAILMCP_IMAP_HOST", "127.0.0.1"),
            int(os.environ.get("MAILMCP_IMAP_PORT", "143")),
            _security("MAILMCP_IMAP_SECURITY", "none"),
        ),
        smtp=Endpoint(
            os.environ.get("MAILMCP_SMTP_HOST", "127.0.0.1"),
            int(os.environ.get("MAILMCP_SMTP_PORT", "465")),
            _security("MAILMCP_SMTP_SECURITY", "ssl"),
        ),
        master_user=os.environ.get("MAILMCP_MASTER_USER", "imap-mail-mcp"),
        master_password=_required("MAILMCP_MASTER_PASSWORD"),
        access_file=Path(os.environ.get("MAILMCP_ACCESS_FILE", "/etc/imap-mail-mcp/access.toml")),
        mailbox_db=Path(mailbox_db) if mailbox_db else None,
        require_approval=os.environ.get("MAILMCP_REQUIRE_APPROVAL", "1") != "0",
        license_key=os.environ.get("MAILMCP_LICENSE_KEY", "").strip() or None,
        approver=(os.environ.get("MAILMCP_APPROVER") or os.environ.get("MAILMCP_FEEDBACK_TO") or "").strip() or None,
    )


def load_settings() -> Settings:
    mode = mode_from_env()
    secret = _required("MAILMCP_SECRET_KEY")
    if len(secret) < 32:
        raise ConfigError("MAILMCP_SECRET_KEY needs at least 32 characters")
    if mode == "remote" and os.environ.get("MAILMCP_LICENSE_KEY", "").strip():
        log.info("remote mode: MAILMCP_LICENSE_KEY is ignored (every account opens only its own mailbox)")
    return Settings(
        public_url=_required("MAILMCP_PUBLIC_URL").rstrip("/"),
        secret_key=secret,
        state_dir=Path(os.environ.get("MAILMCP_STATE_DIR", "/var/lib/imap-mail-mcp")),
        feedback_to=os.environ.get("MAILMCP_FEEDBACK_TO", "").strip() or None,
        local=_local() if mode == "local" else None,
        tls_verify=os.environ.get("MAILMCP_TLS_VERIFY", "1") != "0",
        remote_allow_private=os.environ.get("MAILMCP_REMOTE_ALLOW_PRIVATE", "0") == "1",
        send_per_hour=int(os.environ.get("MAILMCP_SEND_PER_HOUR", "30")),
        send_per_day=int(os.environ.get("MAILMCP_SEND_PER_DAY", "200")),
        permanent_delete=os.environ.get("MAILMCP_PERMANENT_DELETE", "0") == "1",
        redirect_hosts=tuple(
            host.strip().lower()
            for host in os.environ.get("MAILMCP_REDIRECT_HOSTS", ",".join(DEFAULT_REDIRECT_HOSTS)).split(",")
            if host.strip()
        ),
        time_zone=_time_zone(),
        remote_domains=_domains("MAILMCP_REMOTE_DOMAINS") if mode == "remote" else frozenset(),
        site_dir=Path(site_dir) if (site_dir := os.environ.get("MAILMCP_SITE_DIR", "").strip()) else None,
        openai_apps_challenge=os.environ.get("MAILMCP_OPENAI_APPS_CHALLENGE", "").strip(),
        log_dir=Path(log_dir) if (log_dir := os.environ.get("MAILMCP_LOG_DIR", "").strip()) else None,
    )
