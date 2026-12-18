"""Every mail domain of the server (MAILMCP_DOMAIN=*) and `everyone_own_mailbox`: on a Plesk server with several
domains, each mailbox signs in with its own password and opens its own mailbox, without being listed."""

import sqlite3
from collections.abc import AsyncIterator
from pathlib import Path

import httpx2
import pytest

from imap_mail_mcp.__main__ import check
from imap_mail_mcp.access import AccessFileError, describe, parse_own
from imap_mail_mcp.app import build_app
from imap_mail_mcp.config import ConfigError, load_settings
from imap_mail_mcp.directory import MailboxDirectory
from imap_mail_mcp.edition import COMMUNITY
from imap_mail_mcp.ee.access import parse as parse_team
from tests.conftest import (
    PUBLIC_URL,
    TEAM,
    Harness,
    access_file,
    copy_userdb,
    make_settings,
    password,
    start_login,
    structured,
    submit_login,
)

pytestmark = pytest.mark.anyio
SERVER = frozenset({"office@example.com", "shop@example.com", "anna@example.net", "sales@example.net"})
EVERYONE = "everyone_own_mailbox = true\n"


def test_everyone_opens_their_own_mailbox_on_every_domain() -> None:
    policy = parse_own(EVERYONE, None, SERVER)
    assert policy.mailboxes("anna@example.net", SERVER) == ["anna@example.net"]
    assert policy.mailboxes("OFFICE@example.com", SERVER) == ["office@example.com"]
    assert policy.allows("anna@example.net", "anna@example.net", SERVER)
    assert not policy.allows("anna@example.net", "sales@example.net", SERVER)
    # Only mailboxes the server has; without its list, any address (Dovecot still checks the password).
    assert not policy.has_account("nobody@example.net", SERVER)
    assert not policy.has_account("anna@example.org", SERVER)
    assert policy.has_account("anna@example.org", None)


def test_a_listed_account_keeps_its_own_entry_and_an_empty_list_shuts_it_out() -> None:
    policy = parse_own(EVERYONE + '[access]\n"shop@example.com" = []\n', None, SERVER)
    assert not policy.has_account("shop@example.com", SERVER)
    assert policy.has_account("office@example.com", SERVER)
    assert any("shop@example.com has an empty mailbox list" in warning for warning in policy.warnings)


def test_team_edition_adds_shared_mailboxes_to_everyone_own() -> None:
    policy = parse_team(EVERYONE + '[access]\n"anna@example.net" = ["anna@example.net", "office@example.com"]\n', None)
    assert policy.mailboxes("anna@example.net", SERVER) == ["anna@example.net", "office@example.com"]
    assert policy.mailboxes("sales@example.net", SERVER) == ["sales@example.net"]
    # "*" without the mailbox list opens nothing when the file names no domain.
    star = parse_team('[access]\n"anna@example.net" = ["*"]\n', None)
    assert not star.allows("anna@example.net", "office@example.com", None)
    assert star.allows("anna@example.net", "office@example.com", SERVER)


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ('[access]\n"office" = ["office"]\n', "'office' needs the full address"),
        ('[access]\n"office@example" = ["office@example"]\n', "is not a valid address"),
        ('everyone_own_mailbox = "yes"\n', "expected true or false"),
        ("", "no [access] table"),
    ],
)
def test_errors_without_a_domain(text: str, message: str) -> None:
    with pytest.raises(AccessFileError) as raised:
        parse_own(text, None)
    assert any(message in line for line in raised.value.errors), raised.value.errors


def test_a_file_with_a_domain_keeps_short_names_and_its_domain() -> None:
    policy = parse_own('domain = "example.com"\n' + EVERYONE + '[access]\n"office" = ["office"]\n', None, SERVER)
    assert policy.mailboxes("office@example.com", SERVER) == ["office@example.com"]
    assert list(describe(policy, SERVER)) == [
        "office@example.com: office",
        "every other mailbox on the server (3): its own mailbox",
    ]


def userdb(path: Path, rows: list[tuple[str, str]]) -> Path:
    """Plesk's mailbox list, with the table Dovecot's userdb query reads."""
    db = sqlite3.connect(path)
    db.execute(
        "create table mailbox_quota (domain_name text not null, mailbox_name text not null, quota text not null,"
        " primary key (domain_name, mailbox_name))"
    )
    db.executemany("insert into mailbox_quota values (?, ?, '0B')", rows)
    db.commit()
    db.close()
    return path


def test_the_directory_reads_every_domain_or_one(tmp_path: Path) -> None:
    path = userdb(tmp_path / "userdb.db", [("example.com", "Office"), ("example.net", "anna")])
    assert MailboxDirectory(path, None).mailboxes() == frozenset({"office@example.com", "anna@example.net"})
    assert MailboxDirectory(path, "example.net").mailboxes() == frozenset({"anna@example.net"})


def test_star_needs_the_mailbox_list(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MAILMCP_PUBLIC_URL", PUBLIC_URL)
    monkeypatch.setenv("MAILMCP_SECRET_KEY", "x" * 40)
    monkeypatch.setenv("MAILMCP_MASTER_PASSWORD", "x")
    monkeypatch.setenv("MAILMCP_DOMAIN", "*")
    monkeypatch.setenv("MAILMCP_MAILBOX_DB", "")
    with pytest.raises(ConfigError, match="needs MAILMCP_MAILBOX_DB"):
        load_settings()
    monkeypatch.setenv("MAILMCP_MAILBOX_DB", "/var/lib/plesk/mail/userdb/userdb.db")
    local = load_settings().local
    assert local is not None and local.domain is None


def test_check_command_for_every_domain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = userdb(tmp_path / "userdb.db", [("example.com", "office"), ("example.net", "anna")])
    monkeypatch.setenv("MAILMCP_DOMAIN", "*")
    monkeypatch.setenv("MAILMCP_MAILBOX_DB", str(path))
    access = tmp_path / "access.toml"
    access.write_text(EVERYONE)
    assert check(access, COMMUNITY) == 0
    out = capsys.readouterr().out
    assert "Mailboxes on the server: 2" in out
    assert "every other mailbox on the server (2): its own mailbox" in out


@pytest.fixture
async def every_domain(sandbox: Path, tmp_path: Path) -> AsyncIterator[Harness]:
    """The service for every domain of the sandbox's server, community edition, no one listed."""
    userdb_copy = copy_userdb(sandbox, tmp_path)
    settings = make_settings(tmp_path, userdb_copy, domain=None)
    access_file(settings).write_text(EVERYONE, encoding="utf-8")
    app = build_app(settings, edition=COMMUNITY)
    async with app.router.lifespan_context(app):
        transport = httpx2.ASGITransport(app=app, client=("203.0.113.7", 50000))
        async with httpx2.AsyncClient(transport=transport, base_url=PUBLIC_URL, timeout=120) as client:
            yield Harness(client, settings, access_file(settings), userdb_copy, app)


async def test_any_mailbox_of_the_server_signs_in_and_opens_only_its_own(every_domain: Harness) -> None:
    token = await every_domain.connect("liam.brooks")
    listed = structured(await every_domain.call(token, "mail_list_mailboxes"))
    assert listed["account"] == "liam.brooks@example.com"
    assert [mailbox["address"] for mailbox in listed["mailboxes"]] == ["liam.brooks@example.com"]

    # An address the server does not have is refused like a wrong password, without asking Dovecot.
    _, _, login_path, request_id = await start_login(every_domain.client)
    refused = await submit_login(
        every_domain.client, login_path, request_id, "liam.brooks@example.org", password("liam.brooks")
    )
    assert refused.status_code == 401


async def test_team_edition_shares_a_mailbox_across_the_server(sandbox: Path, tmp_path: Path) -> None:
    settings = make_settings(tmp_path, copy_userdb(sandbox, tmp_path), domain=None)
    access_file(settings).write_text(
        EVERYONE + '[access]\n"support@example.com" = ["support@example.com", "shop@example.com"]\n'
    )
    app = build_app(settings, edition=TEAM)
    async with app.router.lifespan_context(app):
        transport = httpx2.ASGITransport(app=app, client=("203.0.113.7", 50000))
        async with httpx2.AsyncClient(transport=transport, base_url=PUBLIC_URL, timeout=120) as client:
            harness = Harness(client, settings, access_file(settings), settings.state_dir, app)
            support = structured(await harness.call(await harness.connect("support"), "mail_list_mailboxes"))
            assert [m["address"] for m in support["mailboxes"]] == ["shop@example.com", "support@example.com"]
            office = structured(await harness.call(await harness.connect("office"), "mail_list_mailboxes"))
            assert [m["address"] for m in office["mailboxes"]] == ["office@example.com"]
