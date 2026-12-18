"""The service's own state in one SQLite file: OAuth clients and grants (with the encrypted mailbox password), change
previews, reports, the audit log, and in remote mode the people's mailbox servers (never mail) and discovered server
settings.

Every statement is short and local, so calls run inline; a lock keeps the single connection safe across threads.
"""

import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

# tool_calls.ok of a call that stopped to ask the person "Apply?" (versions before one approval; kept while their
# rows age out of the audit log); nothing was done.
ASKED = 2

SCHEMA = """
create table if not exists oauth_clients (
    client_id text primary key,
    info text not null,
    metadata_expires_at real
);
create table if not exists oauth_requests (
    id text primary key,
    client_id text not null,
    params text not null,
    expires_at real not null
);
-- Sign-ins that went through, kept as long as the request would have lived: the same form sent again (a double
-- click, a password manager that submits on its own) is told it worked instead of "the link expired".
create table if not exists oauth_completed (
    id text primary key,
    grant_id text not null,
    expires_at real not null
);
-- One grant per sign-in: the account, the AI client and the mailbox password it signed in with.
create table if not exists grants (
    id text primary key,
    account text not null,
    client_id text not null,
    password text not null,
    created_at real not null,
    last_used_at real,
    revoked_at real,
    revoked_reason text,
    -- null while the connection waits for an administrator's approval
    approved_at real,
    approved_by text,
    -- the browser that signed in, shown to the approver
    remote text,
    user_agent text
);
create index if not exists grants_account on grants (account);
create table if not exists oauth_codes (
    code_hash text primary key,
    client_id text not null,
    grant_id text not null references grants (id),
    scopes text not null,
    code_challenge text not null,
    redirect_uri text not null,
    redirect_uri_provided_explicitly integer not null,
    resource text,
    expires_at real not null
);
create table if not exists oauth_tokens (
    token_hash text primary key,
    kind text not null check (kind in ('access', 'refresh')),
    grant_id text not null references grants (id),
    client_id text not null,
    scopes text not null,
    resource text,
    expires_at real not null,
    revoked_at real
);
create index if not exists oauth_tokens_grant on oauth_tokens (grant_id);
-- private_key_jwt (RFC 7523, ChatGPT): a client assertion counts once; its jti is kept until the assertion expires.
create table if not exists oauth_client_assertions (
    client_id text not null,
    jti text not null,
    expires_at real not null,
    primary key (client_id, jti)
);
-- Browser sessions of the former setup page; gone with the page.
drop table if exists web_sessions;
create table if not exists login_failures (
    scope text not null,
    at real not null
);
create index if not exists login_failures_scope on login_failures (scope, at);
create table if not exists proposals (
    id text primary key,
    account text not null,
    client_id text,
    kind text not null,
    payload text not null,
    summary text not null,
    -- what the person approves in their AI app's window; cleared once the preview is applied or expires
    change text,
    created_at real not null,
    expires_at real not null,
    applied_at real,
    result text
);
create table if not exists feedback (
    id integer primary key autoincrement,
    account text not null,
    client_id text,
    category text not null,
    tool text,
    message text not null,
    created_at real not null
);
-- Remote mode: one person's mailbox at a provider, as they signed in: login name and servers. The password stays with
-- each connection (grants.password). Keyed by the address, the IMAP server and the login name, so a sign-in elsewhere
-- under the same address leaves this one alone.
create table if not exists remote_mailboxes (
    id integer primary key autoincrement,
    account text not null,
    username text not null,
    imap_host text not null,
    imap_port integer not null,
    imap_security text not null,
    smtp_host text not null,
    smtp_port integer not null,
    smtp_security text not null,
    updated_at real not null,
    unique (account, imap_host, username)
);
-- Remote mode: server settings found for a mail domain (never ones a person typed in).
create table if not exists discovery_cache (
    domain text primary key,
    found text not null,
    expires_at real not null
);
-- ok: 1 done, 0 failed, 2 (ASKED) stopped to ask the person, nothing done yet
create table if not exists tool_calls (
    id integer primary key autoincrement,
    account text not null,
    client_id text,
    tool text not null,
    ok integer not null,
    error text,
    duration_ms integer not null,
    at real not null
);
create index if not exists tool_calls_at on tool_calls (at);
create index if not exists proposals_created on proposals (created_at);
"""


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.execute("pragma journal_mode = wal")
        self._db.execute("pragma foreign_keys = on")
        self._db.executescript(SCHEMA)
        self._migrate()
        self._lock = threading.RLock()

    def _migrate(self) -> None:
        """Columns added after the first schema. Connections made before approvals existed stay working (approved)."""
        columns = {row["name"] for row in self._db.execute("pragma table_info(grants)")}
        if "approved_at" not in columns:
            for column in ("approved_at real", "approved_by text", "remote text", "user_agent text"):
                self._db.execute(f"alter table grants add column {column}")
            self._db.execute("update grants set approved_at = created_at, approved_by = 'before approvals'")
        # Remote mode: the stored mailbox a grant opens; null in local mode.
        if "mailbox_id" not in columns:
            self._db.execute("alter table grants add column mailbox_id integer references remote_mailboxes (id)")
        self._db.execute("create index if not exists grants_mailbox on grants (mailbox_id)")
        # The IANA zone the signing-in browser sent; null: the service's MAILMCP_TIMEZONE.
        if "time_zone" not in columns:
            self._db.execute("alter table grants add column time_zone text")
        # Remote mode's first layout kept one password per mailbox; it lives with each connection now.
        if "change" not in {row["name"] for row in self._db.execute("pragma table_info(proposals)")}:
            self._db.execute("alter table proposals add column change text")
        mailbox_columns = {row["name"] for row in self._db.execute("pragma table_info(remote_mailboxes)")}
        if "password" in mailbox_columns:
            self._db.execute("alter table remote_mailboxes drop column password")

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._db.execute("begin immediate")
            try:
                yield self._db
            except BaseException:
                self._db.execute("rollback")
                raise
            self._db.execute("commit")

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Cursor:
        with self._lock:
            return self._db.execute(sql, params)

    def one(self, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Row | None:
        with self._lock:
            row: sqlite3.Row | None = self._db.execute(sql, params).fetchone()
            return row

    def all(self, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return list(self._db.execute(sql, params).fetchall())

    def close(self) -> None:
        with self._lock:
            self._db.close()
