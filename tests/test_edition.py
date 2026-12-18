"""Editions: license keys, the community edition's own-mailbox rule, and team access ending with its license."""

import time
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import httpx2
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from imap_mail_mcp.access import ALL, AccessFile, Policy, parse_own
from imap_mail_mcp.app import build_app
from imap_mail_mcp.edition import COMMUNITY
from imap_mail_mcp.ee import team_edition
from imap_mail_mcp.ee.access import parse as parse_team
from imap_mail_mcp.ee.license import LicenseError, issue, verify
from tests.conftest import (
    ACCESS,
    DOMAIN,
    PUBLIC_KEYS,
    PUBLIC_URL,
    SIGNING_KEY,
    access_file,
    call_tool,
    connect,
    copy_userdb,
    error_text,
    make_settings,
    password,
    structured,
)

pytestmark = pytest.mark.anyio
EXISTING = frozenset({"support@example.com", "shop@example.com", "office@example.com", "zoe.adams@example.com"})
TODAY = datetime.now(UTC).date()


def test_a_key_carries_its_licensee_and_end() -> None:
    key = issue(SIGNING_KEY, "Firma Testowa sp. z o.o.", date(2099, 12, 31), issued=date(2026, 12, 15))
    license = verify(key, PUBLIC_KEYS)
    assert license.licensee == "Firma Testowa sp. z o.o."
    assert (license.expires, license.issued) == (date(2099, 12, 31), date(2026, 12, 15))
    assert license.valid_at(time.time())


@pytest.mark.parametrize("change", ["other signer", "edited payload", "garbage", "other prefix"])
def test_a_forged_or_broken_key_is_refused(change: str) -> None:
    prefix, payload, signature = issue(SIGNING_KEY, "Test", None).split(".")
    if change == "other signer":
        key = issue(Ed25519PrivateKey.generate(), "Test", None)
    elif change == "edited payload":
        key = f"{prefix}.{issue(SIGNING_KEY, 'Inna firma', None).split('.')[1]}.{signature}"
    elif change == "garbage":
        key = "nie-klucz"
    else:
        key = f"OTHER1.{payload}.{signature}"
    with pytest.raises(LicenseError):
        verify(key, PUBLIC_KEYS)
    edition = team_edition(key, PUBLIC_KEYS)
    assert edition.name == "community" and "License key refused" in edition.summary


def test_an_expired_key_runs_the_community_edition() -> None:
    edition = team_edition(issue(SIGNING_KEY, "Test", TODAY - timedelta(days=2)), PUBLIC_KEYS)
    assert edition.name == "community"
    assert "expired" in edition.summary


def test_a_key_near_its_end_says_so() -> None:
    edition = team_edition(issue(SIGNING_KEY, "Test", TODAY + timedelta(days=10)), PUBLIC_KEYS)
    assert edition.name == "team"
    assert "Expires in" in edition.summary


def test_the_community_edition_opens_only_own_mailboxes() -> None:
    policy = parse_own(ACCESS, DOMAIN, EXISTING)
    assert policy.mailboxes("zoe.adams@example.com", EXISTING) == ["zoe.adams@example.com"]
    assert policy.mailboxes("support@example.com", EXISTING) == ["support@example.com"]
    assert not policy.allows("zoe.adams@example.com", "shop@example.com", EXISTING)
    assert any("[groups]" in warning for warning in policy.warnings)
    assert any("zoe.adams@example.com: mailboxes other than its own" in warning for warning in policy.warnings)
    assert parse_own('[access]\n"office" = []\n', DOMAIN).mailboxes("office@example.com", None) == []


def test_team_access_closes_when_the_license_ends_while_running(tmp_path: Path) -> None:
    path = tmp_path / "access.toml"
    path.write_text(ACCESS)
    ends = time.time() + 0.5

    # As the team edition's parser after its license's end, without waiting for a day to pass.
    def parser(text: str, domain: str | None, existing: frozenset[str] | None = None) -> Policy:
        return parse_team(text, domain, existing) if time.time() < ends else parse_own(text, domain, existing)

    access = AccessFile(path, DOMAIN, tmp_path / "state", parser=parser, valid_until=ends)
    assert ALL in access.policy().entries("zoe.adams@example.com")
    time.sleep(0.6)
    assert access.policy().entries("zoe.adams@example.com") == frozenset({"zoe.adams@example.com"})


async def test_without_a_key_an_account_opens_only_its_own_mailbox(sandbox: Path, tmp_path: Path) -> None:
    """Approval stays on, as by default, and nobody needs it: no account opens more than its own mailbox."""
    settings = make_settings(
        tmp_path,
        copy_userdb(sandbox, tmp_path),
        require_approval=True,
        approver="zatwierdzajacy@odbiorca.test",
    )
    access_file(settings).write_text(ACCESS, encoding="utf-8")
    app = build_app(settings, edition=COMMUNITY)
    async with app.router.lifespan_context(app):
        transport = httpx2.ASGITransport(app=app, client=("203.0.113.9", 50000))
        async with httpx2.AsyncClient(transport=transport, base_url=PUBLIC_URL, timeout=120) as client:
            token = await connect(client, f"zoe.adams@{DOMAIN}", password("zoe.adams"))
            listed = structured(await call_tool(client, token, "mail_list_mailboxes", {}))
            assert [box["address"] for box in listed["mailboxes"]] == ["zoe.adams@example.com"]
            other = await call_tool(client, token, "mail_search", {"mailboxes": ["shop"], "subject": "x"})
            assert "no access to shop@example.com" in error_text(other)
