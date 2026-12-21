"""imap-mail-mcp: the server and its admin commands.

imap-mail-mcp serve                 run the MCP server (HOST/PORT, default 127.0.0.1:8765)
imap-mail-mcp check [file]          validate the access file and show who opens which mailboxes (local mode)
imap-mail-mcp connections [--json]  live connections (account, AI client, since, last use, approval)
imap-mail-mcp pending [--json]      connections waiting for approval (account, AI client, when, from where)
imap-mail-mcp approve <account>     approve the account's waiting connections
imap-mail-mcp revoke <account>      close every connection of an account at once
imap-mail-mcp feedback [n]          the latest reports sent with mail_send_feedback
imap-mail-mcp audit [n]             the latest tool calls and applied changes
"""

import json
import logging
import logging.handlers
import os
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from imap_mail_mcp.access import AccessFileError, describe
from imap_mail_mcp.config import ConfigError, Settings, domain_from_env, load_settings, mode_from_env
from imap_mail_mcp.directory import MailboxDirectory
from imap_mail_mcp.edition import Edition, load_edition
from imap_mail_mcp.store import ASKED, Store

LOG_FILE = "imap-mail-mcp.log"
LOG_DAYS = 14


def _connections(count: int) -> str:
    return "1 connection" if count == 1 else f"{count} connections"


def _when(value: float | None, zone: ZoneInfo) -> str:
    """The administrator's times: MAILMCP_TIMEZONE, with its offset."""
    return datetime.fromtimestamp(value, zone).strftime("%Y-%m-%d %H:%M %z") if value else "-"


def setup_logging(log_dir: Path | None) -> None:
    """The service log on stderr and, with MAILMCP_LOG_DIR, in <dir>/imap-mail-mcp.log, rotated at midnight UTC with
    14 days kept: a container's own log is gone when it is recreated. Tool calls are audited in SQLite, not here."""
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    if log_dir is not None:
        log_dir.mkdir(parents=True, exist_ok=True)
        handlers.append(
            logging.handlers.TimedRotatingFileHandler(
                log_dir / LOG_FILE, when="midnight", utc=True, backupCount=LOG_DAYS, encoding="utf-8"
            )
        )
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")
    root = logging.getLogger()
    for handler in list(root.handlers):
        root.removeHandler(handler)
        handler.close()
    for handler in handlers:
        handler.setFormatter(formatter)
        root.addHandler(handler)
    root.setLevel(logging.INFO)
    # Every stateless request opens and closes an MCP session; that is not worth a line in the log.
    logging.getLogger("mcp.server.streamable_http").setLevel(logging.WARNING)
    logging.getLogger("mcp.server.streamable_http_manager").setLevel(logging.WARNING)
    # httpx logs every request URL (discovery, client metadata): not worth a line either.
    logging.getLogger("httpx2").setLevel(logging.WARNING)


def check(path: Path | None, edition: Edition | None = None) -> int:
    """Works without the service's secrets: reads only the access file, the mailbox list and the license key."""
    try:
        mode = mode_from_env()
    except ConfigError as error:
        print(f"ERROR: {error}")
        return 1
    edition = edition or load_edition(os.environ.get("MAILMCP_LICENSE_KEY", "").strip() or None)
    if mode == "remote":
        print(
            "OK: remote mode (MAILMCP_MODE=remote). The access file is not used: every account opens only its own "
            "mailbox, signed in with its own password."
        )
        print(f"  {edition.summary}")
        return 0
    try:
        domain = domain_from_env()
    except ConfigError:
        print("ERROR: MAILMCP_DOMAIN is not set (the mailboxes' domain, e.g. example.com, or * for every domain)")
        return 1
    target = path or Path(os.environ.get("MAILMCP_ACCESS_FILE", "/etc/imap-mail-mcp/access.toml"))
    database = os.environ.get("MAILMCP_MAILBOX_DB", "/var/lib/plesk/mail/userdb/userdb.db")
    existing = MailboxDirectory(Path(database) if database else None, domain).mailboxes()
    try:
        policy = edition.parse_access(target.read_text(encoding="utf-8"), domain, existing)
    except OSError as error:
        print(f"ERROR: cannot read {target}: {error}")
        return 1
    except AccessFileError as error:
        print(f"ERROR: {target} is invalid and will NOT be used (the last valid version stays in force):")
        for line in error.errors:
            print(f"  - {line}")
        return 1
    print(f"OK: {target} is valid. Changes apply from the next request, without a restart.")
    print(f"  {edition.summary}")
    if existing is None:
        print("  (the server's mailbox list is unavailable: not checked whether the mailboxes exist)")
    else:
        print(f"  Mailboxes on the server: {len(existing)}")
    for line in describe(policy, existing):
        print(f"  {line}")
    for warning in policy.warnings:
        print(f"  WARNING: {warning}")
    return 0


def _account(settings: Settings, value: str) -> str:
    """A full address; local mode also takes the part before @."""
    if "@" in value or settings.local is None or settings.local.domain is None:
        return value.lower()
    return f"{value.lower()}@{settings.local.domain}"


def _connection(row: sqlite3.Row) -> dict[str, Any]:
    """A connection for --json (the Plesk extension's page): no secrets, times as Unix timestamps."""
    keys = ("account", "client", "created_at", "last_used_at", "approved_at", "remote", "user_agent")
    present = set(row.keys())
    return {key: row[key] for key in keys if key in present}


def main() -> None:
    args = sys.argv[1:] or ["serve"]
    command = args[0]
    if command in ("-h", "--help", "help"):
        print(__doc__)
        return
    if command == "check":
        sys.exit(check(Path(args[1]) if len(args) > 1 else None))
    try:
        settings = load_settings()
    except ConfigError as error:
        sys.exit(f"configuration: {error}")
    zone = settings.time_zone
    if command == "serve":
        setup_logging(settings.log_dir)
        import uvicorn

        from imap_mail_mcp.app import build_app
        from imap_mail_mcp.extract import keep_memory_private

        keep_memory_private()
        uvicorn.run(
            build_app(settings),
            host=os.environ.get("HOST", "127.0.0.1"),
            port=int(os.environ.get("PORT", "8765")),
            proxy_headers=True,
            forwarded_allow_ips=os.environ.get("FORWARDED_ALLOW_IPS", "127.0.0.1"),
            access_log=False,
            # Uvicorn's own lines go through the handlers above (stderr and the log file).
            log_config=None,
        )
        return
    store = Store(settings.database)
    limit = int(args[1]) if len(args) > 1 and args[1].isdigit() else 30
    as_json = "--json" in args[1:]
    if command == "connections":
        rows = store.all(
            "select g.account, coalesce(json_extract(c.info, '$.client_name'), g.client_id) as client,"
            " g.created_at, g.last_used_at, g.approved_at from grants g left join oauth_clients c using (client_id)"
            " where g.revoked_at is null order by g.account, g.created_at"
        )
        if as_json:
            print(json.dumps([_connection(row) for row in rows]))
            return
        for row in rows:
            state = "" if row["approved_at"] else "  WAITING FOR APPROVAL"
            print(
                f"{row['account']:40} {row['client'][:30]:30} since {_when(row['created_at'], zone)}  "
                f"last used {_when(row['last_used_at'], zone)}{state}"
            )
        print(f"Active: {_connections(len(rows))}")
    elif command == "pending":
        rows = store.all(
            "select g.account, coalesce(json_extract(c.info, '$.client_name'), g.client_id) as client, g.created_at,"
            " g.remote, g.user_agent from grants g left join oauth_clients c using (client_id)"
            " where g.revoked_at is null and g.approved_at is null order by g.created_at"
        )
        if as_json:
            print(json.dumps([_connection(row) for row in rows]))
            return
        for row in rows:
            print(
                f"{row['account']:40} {row['client'][:20]:20} {_when(row['created_at'], zone)}  from {row['remote'] or '?'}"
                f"  {(row['user_agent'] or '')[:60]}"
            )
        print(f"Waiting for approval: {_connections(len(rows))}")
    elif command == "approve" and len(args) > 1:
        account = _account(settings, args[1])
        approved = store.execute(
            "update grants set approved_at = ?, approved_by = 'administrator (command)' where account = ?"
            " and approved_at is null and revoked_at is null",
            (datetime.now().timestamp(), account),
        )
        print(f"Approved {_connections(approved.rowcount)} of {account}.")
    elif command == "revoke" and len(args) > 1:
        account = _account(settings, args[1])
        rows = store.all("select id from grants where account = ? and revoked_at is null", (account,))
        now = datetime.now().timestamp()
        with store.transaction() as db:
            db.execute(
                "update grants set revoked_at = ?, revoked_reason = 'revoked by admin' where account = ?"
                " and revoked_at is null",
                (now, account),
            )
            db.execute(
                "update oauth_tokens set revoked_at = ? where revoked_at is null and grant_id in"
                " (select id from grants where account = ?)",
                (now, account),
            )
        print(f"Closed {_connections(len(rows))} of {account}.")
    elif command == "feedback":
        for row in store.all("select * from feedback order by id desc limit ?", (limit,)):
            print(
                f"#{row['id']} {_when(row['created_at'], zone)} {row['account']} [{row['category']}] "
                f"{row['tool'] or '-'}\n    {row['message']}"
            )
    elif command == "audit":
        for row in store.all("select * from tool_calls order by id desc limit ?", (limit,)):
            status = {1: "ok", ASKED: "asked to confirm"}.get(row["ok"], f"ERROR {row['error']}")
            print(f"{_when(row['at'], zone)} {row['account']:35} {row['tool']:22} {row['duration_ms']:>6} ms  {status}")
        for row in store.all(
            "select * from proposals where result is not null order by applied_at desc limit ?", (limit,)
        ):
            print(
                f"{_when(row['applied_at'], zone)} {row['account']:35} {row['kind']:8} {' '.join(row['summary'].split())}"
            )
    else:
        print(__doc__)
        sys.exit(2)


if __name__ == "__main__":
    main()
