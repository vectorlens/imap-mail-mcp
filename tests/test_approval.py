"""A new connection works only after the administrator approves it: a mailbox password alone does not open mail
from someone else's Claude. The approval mail, its link (opening it changes nothing), approving, rejecting, the
admin command, and connections made before approvals existed."""

import email
import email.policy
import json
import os
import re
import sqlite3
import subprocess
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from urllib.parse import urlsplit

import httpx2
import pytest

from imap_mail_mcp.app import build_app
from imap_mail_mcp.store import Store
from tests.conftest import (
    ACCESS,
    DOMAIN,
    PUBLIC_URL,
    TEAM,
    Harness,
    access_file,
    call_tool,
    connect,
    copy_userdb,
    csrf_of,
    error_text,
    mailpit_raw,
    make_settings,
    password,
    rpc,
    start_login,
    structured,
    wait_for_mailpit,
)

pytestmark = pytest.mark.anyio
APPROVER = "zatwierdzajacy@odbiorca.test"


@pytest.fixture
async def approving(sandbox: Path, tmp_path: Path) -> AsyncIterator[Harness]:
    settings = make_settings(tmp_path, copy_userdb(sandbox, tmp_path), require_approval=True, approver=APPROVER)
    access_file(settings).write_text(ACCESS, encoding="utf-8")
    app = build_app(settings, edition=TEAM)
    async with app.router.lifespan_context(app):
        transport = httpx2.ASGITransport(app=app, client=("198.51.100.23", 50000))
        async with httpx2.AsyncClient(transport=transport, base_url=PUBLIC_URL, timeout=120) as client:
            yield Harness(client, settings, access_file(settings), tmp_path / "userdb.db", app)


def approval_link(account: str) -> str:
    """The link from the newest approval mail for the account, as a path on the connector."""
    [mailed, *_] = wait_for_mailpit(f'to:{APPROVER} subject:"approve the connection of {account}"')
    message = email.message_from_string(mailpit_raw(mailed["ID"]), policy=email.policy.default)
    body = message.get_body(("plain",))
    assert body is not None
    text = body.get_content()
    assert "Browser IP address: 198.51.100.23" in text and "Mailboxes: 3 (office, shop, support)" in text
    match = re.search(r"https://\S+/approve\?\S+", text)
    assert match is not None, text
    link = urlsplit(match.group(0))
    return f"{link.path}?{link.query}"


def form_of(link: str) -> dict[str, str]:
    query = dict(pair.split("=", 1) for pair in urlsplit(link).query.split("&"))
    return {name: query[name] for name in ("g", "e", "s")}


async def test_a_connection_works_only_after_approval(approving: Harness) -> None:
    client = approving.client
    token = await connect(client, "support@example.com", password("support"))
    waiting = await call_tool(client, token, "mail_list_mailboxes", {})
    assert "waits for the administrator's approval" in error_text(waiting)

    link = approval_link("support@example.com")
    shown = await client.get(link)
    assert shown.status_code == 200 and "Approve this connection?" in shown.text and "support@example.com" in shown.text
    # Opening the link (as a mail scanner does) approves nothing.
    assert "waits for the administrator's approval" in error_text(
        await call_tool(client, token, "mail_list_mailboxes", {})
    )

    forged = {**form_of(link), "s": "0" * 64, "decision": "approve"}
    assert (await client.post("/approve", data=forged)).status_code == 400
    approved = await client.post("/approve", data={**form_of(link), "decision": "approve"})
    assert approved.status_code == 200 and "works from now on" in approved.text
    listed = structured(await call_tool(client, token, "mail_list_mailboxes", {}))
    assert listed["account"] == "support@example.com"


async def test_the_sign_in_page_says_the_connection_waits_for_approval(approving: Harness) -> None:
    """The sign-in went through and the client is connected, but the connection waits: the same form sent again
    (a double click, a password manager) or reopened says so instead of "the link expired"."""
    client = approving.client
    _, _, login_path, request_id = await start_login(client)
    page = await client.get(login_path)
    form = {
        "request": request_id,
        "csrf": csrf_of(page.text),
        "email": "support@example.com",
        "password": password("support"),
    }
    assert (await client.post("/sign-in", data=form)).status_code == 303
    again = await client.post("/sign-in", data=form)
    assert again.status_code == 200 and "waiting for approval by an administrator" in again.text
    link = approval_link("support@example.com")
    assert (await client.post("/approve", data={**form_of(link), "decision": "approve"})).status_code == 200
    reopened = await client.get(login_path)
    assert reopened.status_code == 200 and "You can close this tab" in reopened.text


async def test_a_rejected_connection_is_closed(approving: Harness) -> None:
    client = approving.client
    token = await connect(client, "zoe.adams@example.com", password("zoe.adams"))
    [mailed, *_] = wait_for_mailpit(f'to:{APPROVER} subject:"approve the connection of zoe.adams@example.com"')
    text = email.message_from_string(mailpit_raw(mailed["ID"]), policy=email.policy.default).get_body(("plain",))
    assert text is not None
    match = re.search(r"https://\S+/approve\?\S+", text.get_content())
    assert match is not None
    link = urlsplit(match.group(0))
    rejected = await client.post("/approve", data={**form_of(f"{link.path}?{link.query}"), "decision": "reject"})
    assert rejected.status_code == 200 and "is closed" in rejected.text
    assert (await rpc(client, token, "tools/call", {"name": "mail_list_mailboxes"})).status_code == 401


async def test_the_admin_command_approves_and_lists(approving: Harness) -> None:
    client = approving.client
    token = await connect(client, "support@example.com", password("support"))
    env = {
        **os.environ,
        "MAILMCP_PUBLIC_URL": "https://x",
        "MAILMCP_DOMAIN": DOMAIN,
        "MAILMCP_SECRET_KEY": approving.settings.secret_key,
        "MAILMCP_MASTER_PASSWORD": "x",
        "MAILMCP_STATE_DIR": str(approving.settings.state_dir),
    }

    def admin(*args: str) -> str:
        done = subprocess.run(
            [sys.executable, "-m", "imap_mail_mcp", *args], env=env, capture_output=True, text=True, check=True
        )
        return done.stdout

    assert "support@example.com" in admin("pending") and "from 198.51.100.23" in admin("pending")
    waiting = json.loads(admin("pending", "--json"))
    assert [(row["account"], row["remote"]) for row in waiting] == [("support@example.com", "198.51.100.23")]
    assert "WAITING FOR APPROVAL" in admin("connections")
    assert "Approved 1 connection of support@example.com" in admin("approve", "support")
    assert structured(await call_tool(client, token, "mail_list_mailboxes", {}))["account"] == "support@example.com"
    assert "Waiting for approval: 0" in admin("pending")
    assert json.loads(admin("pending", "--json")) == []
    assert [row["account"] for row in json.loads(admin("connections", "--json"))] == ["support@example.com"]


def test_connections_made_before_approvals_keep_working(tmp_path: Path) -> None:
    """A 1.0.3 database: its grants table has no approval columns; the connections in it stay approved."""
    database = tmp_path / "state.sqlite3"
    with sqlite3.connect(database) as old:
        old.execute(
            "create table grants (id text primary key, account text not null, client_id text not null,"
            " password text not null, created_at real not null, last_used_at real, revoked_at real,"
            " revoked_reason text)"
        )
        old.execute("insert into grants (id, account, client_id, password, created_at) values ('g', 'a', 'c', 'p', 1)")
    store = Store(database)
    row = store.one("select approved_at, approved_by from grants where id = 'g'")
    assert row is not None and row["approved_at"] == 1 and row["approved_by"] == "before approvals"
    store.close()


async def test_an_account_with_only_its_own_mailbox_needs_no_approval(approving: Harness) -> None:
    """Its password opens the same mailbox in Thunderbird. Given more mailboxes later, its connection ends, and the
    next one waits for the administrator."""
    client = approving.client
    approving.set_access(ACCESS + '"office" = ["office"]\n')
    token = await connect(client, "office@example.com", password("office"))
    assert structured(await call_tool(client, token, "mail_list_mailboxes", {}))["account"] == "office@example.com"

    approving.set_access(ACCESS + '"office" = ["office", "shop"]\n')
    assert (await rpc(client, token, "tools/call", {"name": "mail_list_mailboxes"})).status_code == 401
    again = await connect(client, "office@example.com", password("office"))
    assert "waits for the administrator's approval" in error_text(
        await call_tool(client, again, "mail_list_mailboxes", {})
    )
    assert wait_for_mailpit(f'to:{APPROVER} subject:"approve the connection of office@example.com"')
