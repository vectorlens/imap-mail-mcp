"""Who sees which mailbox: the access file, its reloading, `*`, and taking access away at once."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from imap_mail_mcp.__main__ import check
from imap_mail_mcp.access import ALL, AccessFile, AccessFileError
from imap_mail_mcp.ee.access import parse
from tests.conftest import (
    ACCESS,
    DOMAIN,
    MASTER_PASSWORD,
    TEAM,
    Harness,
    compose,
    error_text,
    password,
    refresh_userdb,
    seed,
    structured,
)

pytestmark = pytest.mark.anyio
EXISTING = frozenset({"support@example.com", "shop@example.com", "office@example.com", "zoe.adams@example.com"})


def test_groups_star_and_short_names() -> None:
    policy = parse(ACCESS, "example.com", EXISTING)
    assert policy.entries("zoe.adams@example.com") == {ALL}
    assert policy.mailboxes("zoe.adams@example.com", EXISTING) == sorted(EXISTING)
    assert policy.mailboxes("support@example.com", EXISTING) == [
        "office@example.com",
        "shop@example.com",
        "support@example.com",
    ]
    assert policy.allows("support@example.com", "SHOP@example.com", EXISTING)
    assert not policy.allows("support@example.com", "zoe.adams@example.com", EXISTING)
    # "*" reaches a mailbox created after the file was written, and nothing outside the server's list.
    assert policy.allows("zoe.adams@example.com", "newcomer@example.com", EXISTING | {"newcomer@example.com"})
    assert not policy.allows("zoe.adams@example.com", "no.one@example.com", EXISTING)
    assert not policy.has_account("shop@example.com")


def test_a_mailbox_missing_on_the_server_is_not_listed() -> None:
    policy = parse('[access]\n"support" = ["support", "shpo"]', "example.com", EXISTING)
    assert policy.mailboxes("support@example.com", EXISTING) == ["support@example.com"]
    assert policy.mailboxes("support@example.com", None) == ["shpo@example.com", "support@example.com"]


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ('[access]\n"support" = ["@brak"]', "there is no group 'brak'"),
        ('[access]\n"support" = ["jan@gmail.com"]', "is outside the domain example.com"),
        ('[access]\n"support" = "shop"', "expected a list"),
        ('[access]\n"support" = ["sho p"]', "is not a valid mailbox name"),
        ('[acess]\n"support" = ["shop"]', "unknown sections"),
        ('[groups]\na = ["@b"]\nb = ["x"]\n[access]\n"support" = ["@a"]', "a group cannot contain another group"),
        ('[access]\n"support" = ["shop"', "syntax error at the end of the file"),
        ("[access]\nsupport = [shop]", "syntax error at line 2, column 12"),
    ],
)
def test_errors_are_named(text: str, message: str) -> None:
    with pytest.raises(AccessFileError) as raised:
        parse(text, "example.com")
    assert any(message in line for line in raised.value.errors), raised.value.errors


def test_reload_refuses_a_broken_file_and_keeps_the_last_valid(tmp_path: Path) -> None:
    path = tmp_path / "access.toml"
    path.write_text('[access]\n"support" = ["support"]\n')
    access = AccessFile(path, "example.com", tmp_path / "state", parser=parse)
    assert access.policy().mailboxes("support@example.com", None) == ["support@example.com"]

    path.write_text('[access]\n"support" = ["support", "shop"]\n')
    os.utime(path, (1, 1))
    assert access.policy().mailboxes("support@example.com", None) == ["shop@example.com", "support@example.com"]

    path.write_text('[access]\n"support" = ["@nie-ma"]\n')
    os.utime(path, (2, 2))
    assert access.policy().mailboxes("support@example.com", None) == ["shop@example.com", "support@example.com"]
    assert access.status.error is not None and "nie-ma" in access.status.error

    # A restart while the file is still broken starts from the last valid copy.
    restarted = AccessFile(path, "example.com", tmp_path / "state", parser=parse)
    assert restarted.policy().mailboxes("support@example.com", None) == ["shop@example.com", "support@example.com"]
    assert restarted.status.error is not None


def run_check(path: Path, userdb: Path | None) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "MAILMCP_DOMAIN": DOMAIN, "MAILMCP_MAILBOX_DB": str(userdb) if userdb else ""}
    env.pop("MAILMCP_LICENSE_KEY", None)
    return subprocess.run(
        [sys.executable, "-m", "imap_mail_mcp", "check", str(path)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_check_command(
    tmp_path: Path, sandbox: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("MAILMCP_DOMAIN", DOMAIN)
    monkeypatch.setenv("MAILMCP_MAILBOX_DB", str(sandbox))
    good = tmp_path / "access.toml"
    good.write_text(ACCESS + '"liam.brooks" = ["liam.brooks", "nonexistent"]\n')
    assert check(good, TEAM) == 0
    out = capsys.readouterr().out
    assert "OK:" in out
    assert "Team edition: licensed to Test, no end date." in out
    assert "zoe.adams@example.com: all mailboxes (24)" in out
    assert "support@example.com: office, shop, support" in out
    assert "WARNING: mailbox nonexistent@example.com does not exist on the server" in out

    bad = tmp_path / "bad.toml"
    bad.write_text('[access]\n"support" = ["@support"]\n')
    assert check(bad, TEAM) == 1
    out = capsys.readouterr().out
    assert "will NOT be used" in out and "there is no group 'support'" in out


def test_check_command_without_a_license_key(tmp_path: Path, sandbox: Path) -> None:
    good = tmp_path / "access.toml"
    good.write_text(ACCESS)
    result = run_check(good, sandbox)
    assert result.returncode == 0, result.stdout
    assert "Community edition: every account opens only its own mailbox." in result.stdout
    assert "zoe.adams@example.com: zoe.adams" in result.stdout
    assert "WARNING: account zoe.adams@example.com: mailboxes other than its own need the team edition" in result.stdout
    assert "WARNING: [groups] works only in the team edition" in result.stdout


async def test_each_account_sees_only_its_mailboxes(harness: Harness) -> None:
    support = await harness.connect("support")
    zoe = await harness.connect("zoe.adams")
    found = structured(await harness.call(zoe, "mail_search", {"subject": "Wholesale offer"}))
    offer = found["messages"][0]["id"]

    denied = await harness.call(support, "mail_search", {"mailboxes": ["zoe.adams"], "subject": "Wholesale"})
    assert "no access to zoe.adams@example.com" in error_text(denied)
    assert "no access" in error_text(await harness.call(support, "mail_get_message", {"message_id": offer}))
    assert "no access" in error_text(await harness.call(support, "mail_get_thread", {"message_id": offer}))
    assert "no access" in error_text(
        await harness.call(support, "mail_create_draft", {"reply_to_message_id": offer, "body": "x"})
    )
    assert "no access" in error_text(await harness.call(support, "mail_propose_delete", {"message_ids": [offer]}))
    assert "no access" in error_text(
        await harness.call(
            support,
            "mail_create_draft",
            {"mailbox": "zoe.adams", "to": ["a@odbiorca.test"], "subject": "x", "body": "x"},
        )
    )
    # "*" in other mailboxes: every mailbox of the domain at once.
    everywhere = structured(await harness.call(support, "mail_search", {"mailboxes": ["*"], "query": "Faktura"}))
    assert {m["mailbox"] for m in everywhere["messages"]} <= {
        "support@example.com",
        "shop@example.com",
        "office@example.com",
    }


async def test_star_includes_a_mailbox_created_later(harness: Harness) -> None:
    token = await harness.connect("zoe.adams")
    before = structured(await harness.call(token, "mail_list_mailboxes"))
    assert "new.person@example.com" not in [m["address"] for m in before["mailboxes"]]
    seed("add", "new.person", "New-Person-1")
    try:
        refresh_userdb(harness.userdb.parent)
        after = structured(await harness.call(token, "mail_list_mailboxes"))
        assert "new.person@example.com" in [m["address"] for m in after["mailboxes"]]
        folders = structured(await harness.call(token, "mail_list_folders", {"mailbox": "new.person"}))
        assert "INBOX.Sent" in [f["name"] for f in folders["folders"]]
    finally:
        seed("remove", "new.person")


async def test_removing_an_account_or_mailbox_takes_effect_at_once(harness: Harness) -> None:
    token = await harness.connect("support")
    structured(await harness.call(token, "mail_list_folders", {"mailbox": "shop"}))

    harness.set_access(ACCESS.replace('support = ["support", "shop", "office"]', 'support = ["support", "office"]'))
    assert "no access to shop@example.com" in error_text(
        await harness.call(token, "mail_list_folders", {"mailbox": "shop"})
    )

    harness.set_access(ACCESS.replace('"support" = ["@support"]\n', ""))
    from tests.conftest import rpc

    gone = await rpc(harness.client, token, "tools/call", {"name": "mail_list_mailboxes", "arguments": {}})
    assert gone.status_code == 401

    # A broken file does not lock anyone out: the last valid rules stay in force.
    harness.set_access(ACCESS + '"x" = ["@nie-ma"]\n')
    still_out = await rpc(harness.client, token, "tools/call", {"name": "mail_list_mailboxes", "arguments": {}})
    assert still_out.status_code == 401

    # Putting the account back does not revive old connections (someone who left keeps no access); a new sign-in works.
    harness.set_access(ACCESS)
    revived = await rpc(harness.client, token, "tools/call", {"name": "mail_list_mailboxes", "arguments": {}})
    assert revived.status_code == 401
    again = await harness.connect("support")
    assert len(structured(await harness.call(again, "mail_list_mailboxes"))["mailboxes"]) == 3


async def test_changed_password_closes_the_connection(harness: Harness) -> None:
    token = await harness.connect("support")
    structured(await harness.call(token, "mail_list_mailboxes"))
    seed("password", "support", "Support-Nowe-Haslo-2")
    try:
        ended = await harness.call(token, "mail_list_mailboxes")
        assert "password of support@example.com was changed" in error_text(ended)
        from tests.conftest import rpc

        after = await rpc(harness.client, token, "tools/call", {"name": "mail_list_mailboxes", "arguments": {}})
        assert after.status_code == 401
        renewed = await harness.connect("support", "Support-Nowe-Haslo-2")
        assert len(structured(await harness.call(renewed, "mail_list_mailboxes"))["mailboxes"]) == 3
    finally:
        seed("password", "support", password("support"))


async def test_admin_revoke(harness: Harness) -> None:
    token = await harness.connect("zoe.adams")
    connections = harness.app.state.accounts.live_grants("zoe.adams@example.com")
    assert connections and connections[0]["client"] == "Claude"
    env = {
        **os.environ,
        "MAILMCP_PUBLIC_URL": "https://x",
        "MAILMCP_DOMAIN": DOMAIN,
        "MAILMCP_SECRET_KEY": harness.settings.secret_key,
        "MAILMCP_MASTER_PASSWORD": "x",
        "MAILMCP_STATE_DIR": str(harness.settings.state_dir),
    }
    listed = subprocess.run(
        [sys.executable, "-m", "imap_mail_mcp", "connections"], env=env, capture_output=True, text=True, check=True
    )
    assert "zoe.adams@example.com" in listed.stdout
    revoked = subprocess.run(
        [sys.executable, "-m", "imap_mail_mcp", "revoke", "zoe.adams"],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert "Closed 1 connection of zoe.adams@example.com" in revoked.stdout
    from tests.conftest import rpc

    assert (await rpc(harness.client, token, "tools/call", {"name": "mail_list_mailboxes"})).status_code == 401


async def test_star_keeps_working_when_the_mailbox_list_is_unreadable(harness: Harness) -> None:
    """If Plesk's userdb cannot be read for a moment, "*" still opens mailboxes by name; nobody is locked out."""
    for suffix in ("", "-wal", "-shm"):
        Path(f"{harness.userdb}{suffix}").unlink(missing_ok=True)
    token = await harness.connect("zoe.adams")
    listed = structured(await harness.call(token, "mail_list_mailboxes"))
    assert listed["mailboxes"] == [] and "name the mailbox" in listed["note"]
    found = structured(await harness.call(token, "mail_search", {"mailboxes": ["shop"], "query": "EAN"}))
    assert found["messages"][0]["mailbox"] == "shop@example.com"


@pytest.mark.parametrize(("address", "accepted"), [("127.0.0.1", True), ("::1", True), ("203.0.113.7", False)])
def test_master_user_only_from_the_server(sandbox: Path, address: str, accepted: bool) -> None:
    """The master user line as deploy/dovecot-master.sh writes it (allow_nets): Dovecot refuses it from anywhere
    else, with the right password. On the server only loopback is allowed; the sandbox adds Docker's networks."""
    answer = compose(
        "exec", "-T", "mail", "doveadm", "auth", "test", "-x", "service=imap", "-x", f"rip={address}",
        "support@example.com*imap-mail-mcp", MASTER_PASSWORD, check=False,
    )  # fmt: skip
    assert ("auth succeeded" in answer.stdout) is accepted, answer.stdout + answer.stderr
