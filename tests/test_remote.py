"""Remote mode end to end: the sandbox's Dovecot and Postfix act as "a provider" (imap.provider.test,
smtp.provider.test) and people sign in with their own mailbox and its password. No master user, no access file.

The provider's names resolve to the sandbox through a hand-written lookup, which is also how a test makes the
provider unreachable or swaps in a server that turns logins away.
"""

import base64
import datetime
import email
import email.policy
import json
import socket
import ssl
import threading
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from imap_mail_mcp.access import OwnMailboxOnly
from imap_mail_mcp.accounts import DOMAIN_FAILURES, Accounts
from imap_mail_mcp.app import build_app
from imap_mail_mcp.config import Settings
from imap_mail_mcp.crypto import SecretBox
from imap_mail_mcp.net import SockAddr
from imap_mail_mcp.remote import ACCESS_OFF, access_off
from imap_mail_mcp.store import Store
from imap_mail_mcp.tools import TOOLS
from tests.conftest import (
    BROWSER_ZONE,
    DOMAIN,
    PUBLIC_URL,
    REDIRECT,
    Harness,
    approval,
    call_tool,
    csrf_of,
    error_text,
    password,
    rpc,
    seed,
    start_login,
    structured,
    wait_for_mailpit,
)

pytestmark = pytest.mark.anyio

PROVIDER = {
    "imap_host": "imap.provider.test",
    "imap_port": "993",
    "smtp_host": "smtp.provider.test",
    "smtp_port": "465",
}
SANDBOX_IMAP: SockAddr = ("127.0.0.1", 1993)
SANDBOX_SMTP: SockAddr = ("127.0.0.1", 1465)


@dataclass
class FakeDns:
    mx_records: dict[str, list[str]] = field(default_factory=dict)

    async def mx(self, domain: str) -> list[str]:
        return self.mx_records.get(domain, [])

    async def srv(self, name: str) -> list[tuple[str, int]]:
        return []


@dataclass
class Names:
    """The provider's DNS as the connector sees it; a test changes it to move or break the provider."""

    answers: dict[tuple[str, int], list[SockAddr]] = field(
        default_factory=lambda: {
            ("imap.provider.test", 993): [SANDBOX_IMAP],
            ("smtp.provider.test", 465): [SANDBOX_SMTP],
        }
    )

    def lookup(self, host: str, port: int) -> list[SockAddr]:
        found = self.answers.get((host, port))
        if found is None:
            raise socket.gaierror(f"{host} not found")
        return found


@dataclass
class Remote:
    client: httpx2.AsyncClient
    app: Any
    names: Names
    dns: FakeDns

    @property
    def store(self) -> Store:
        store: Store = self.app.state.store
        return store

    async def sign_in(self, user: str, secret: str | None = None, **servers: str) -> httpx2.Response:
        """The sign-in page with the provider's servers typed into "Server settings" (`servers` changes them)."""
        _, _, login_path, request_id = await start_login(self.client)
        return await self.submit(
            login_path, request_id, f"{user}@{DOMAIN}", secret or password(user), PROVIDER | servers
        )

    async def submit(
        self, login_path: str, request_id: str, email: str, secret: str, servers: dict[str, str] | None = None
    ) -> httpx2.Response:
        """Without `servers` the section stays empty and the connector looks the servers up."""
        page = await self.client.get(login_path)
        assert page.status_code == 200, page.text
        data = {
            "request": request_id,
            "csrf": csrf_of(page.text),
            "email": email,
            "password": secret,
            "time_zone": BROWSER_ZONE,
        }
        return await self.client.post("/sign-in", data=data | (servers or {}))

    def count(self, sql: str) -> int:
        row = self.store.one(sql)
        assert row is not None
        return int(row[0])

    async def connect(self, user: str, secret: str | None = None) -> str:
        client_id, verifier, login_path, request_id = await start_login(self.client)
        signed = await self.submit(login_path, request_id, f"{user}@{DOMAIN}", secret or password(user), PROVIDER)
        assert signed.status_code == 303, signed.text
        query = parse_qs(urlsplit(signed.headers["location"]).query)
        token = await self.client.post(
            "/token",
            data={
                "grant_type": "authorization_code",
                "code": query["code"][0],
                "redirect_uri": REDIRECT,
                "client_id": client_id,
                "code_verifier": verifier,
                "resource": f"{PUBLIC_URL}/mcp",
            },
        )
        assert token.status_code == 200, token.text
        return str(token.json()["access_token"])

    async def call(self, token: str, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        return await call_tool(self.client, token, name, arguments or {})

    def drop_connections(self) -> None:
        """As if every pooled connection had been idle for a minute."""
        self.app.state.remote_server.close_all()


def remote_settings(tmp: Path) -> Settings:
    return Settings(
        public_url=PUBLIC_URL,
        secret_key="test-secret-key-0123456789abcdef0123456789",
        state_dir=tmp / "state",
        feedback_to="raporty@odbiorca.test",
        local=None,
        # The sandbox: private addresses and a self-signed certificate (tests only).
        tls_verify=False,
        remote_allow_private=True,
    )


async def no_public_web(host: str) -> list[str]:
    """Discovery's HTTPS lookups find only a private address, so they are refused without leaving the machine."""
    return ["10.255.255.1"]


@pytest.fixture
async def remote(sandbox: Path, tmp_path: Path) -> AsyncIterator[Remote]:
    names, dns = Names(), FakeDns()
    app = build_app(remote_settings(tmp_path), resolver=no_public_web, mail_lookup=names.lookup, dns=dns)
    async with app.router.lifespan_context(app):
        transport = httpx2.ASGITransport(app=app, client=("203.0.113.40", 50000))
        async with httpx2.AsyncClient(transport=transport, base_url=PUBLIC_URL, timeout=120) as client:
            yield Remote(client, app, names, dns)


@contextmanager
def changed_password(user: str, new: str) -> Iterator[None]:
    seed("password", user, new)
    try:
        yield
    finally:
        seed("password", user, password(user))


def unique(label: str) -> str:
    return f"{label} {uuid.uuid4().hex[:8]}"


def sent_copies(imap: Any, user: str, message_id: str) -> int:
    client = imap(user)
    client.select_folder("INBOX.Sent", readonly=True)
    return len(client.search(["HEADER", "Message-ID", message_id]))


# --- signing in and what a connection opens ---------------------------------------------------------------


async def test_a_connection_opens_only_its_own_mailbox(remote: Remote) -> None:
    token = await remote.connect("emma.carter")
    mailboxes = structured(await remote.call(token, "mail_list_mailboxes"))
    assert mailboxes["mailboxes"] == [{"address": "emma.carter@example.com", "own": True}]

    found = structured(await remote.call(token, "mail_search", {"subject": "Sales plan Q1 2027"}))["messages"]
    assert found and all(item["mailbox"] == "emma.carter@example.com" for item in found)
    message = structured(await remote.call(token, "mail_get_message", {"message_id": found[0]["id"]}))
    assert message["subject"] == "Sales plan Q1 2027"

    other = await remote.call(token, "mail_list_folders", {"mailbox": "zoe.adams"})
    assert "no access to zoe.adams@example.com" in error_text(other)
    searched = await remote.call(token, "mail_search", {"mailboxes": ["zoe.adams@example.com"]})
    assert "no access" in error_text(searched)

    stored = remote.store.one("select * from remote_mailboxes where account = ?", ("emma.carter@example.com",))
    assert stored is not None and stored["imap_host"] == "imap.provider.test" and stored["smtp_port"] == 465
    assert password("emma.carter") not in json.dumps(dict(stored))


async def test_the_tool_list_is_the_same_as_in_local_mode(remote: Remote, harness: Harness) -> None:
    remote_token = await remote.connect("emma.carter")
    local_token = await harness.connect("zoe.adams")
    listed = []
    for client, token in ((remote.client, remote_token), (harness.client, local_token)):
        response = await rpc(client, token, "tools/list", {})
        listed.append({tool["name"]: tool for tool in response.json()["result"]["tools"]})
    assert set(listed[0]) == set(listed[1]) == set(TOOLS)
    assert all("Thunderbird" not in tool.get("description", "") for tool in listed[0].values())
    assert "own" in listed[0]["mail_list_mailboxes"]["description"]
    health = await remote.client.get("/health")
    assert health.json() == {"status": "ok", "mode": "remote"}


async def test_draft_and_send_through_the_provider_keep_one_sent_copy(remote: Remote, imap: Any) -> None:
    token = await remote.connect("emma.carter")
    subject = unique("Oferta zdalna")
    draft = structured(
        await remote.call(
            token, "mail_create_draft", {"to": ["jan@odbiorca.test"], "subject": subject, "body": "Szkic oferty."}
        )
    )
    assert draft["mailbox"] == "emma.carter@example.com" and "Thunderbird" not in draft["note"]

    preview = structured(await remote.call(token, "mail_propose_send", {"draft_id": draft["id"]}))
    applied = structured(await remote.call(token, "mail_apply", approval(preview)))
    assert applied["done"], applied
    [delivered] = wait_for_mailpit(f'subject:"{subject}"')
    assert delivered["From"]["Address"] == "emma.carter@example.com"
    row = remote.store.one("select payload from proposals where id = ?", (preview["proposal_id"],))
    assert row is not None
    sent = email.message_from_bytes(base64.b64decode(json.loads(row["payload"])["raw"]), policy=email.policy.default)
    # The provider (the sandbox's Postfix) does not save sent mail: the connector added the one copy.
    assert sent_copies(imap, "emma.carter", str(sent["Message-ID"])) == 1
    # The draft is gone from Drafts.
    assert not structured(await remote.call(token, "mail_search", {"folder": "Drafts", "subject": subject}))["messages"]


async def test_a_copy_the_provider_saved_itself_is_not_added_again(remote: Remote, imap: Any) -> None:
    token = await remote.connect("emma.carter")
    subject = unique("Zapisana przez dostawcę")
    preview = structured(
        await remote.call(
            token, "mail_propose_send", {"to": ["anna@odbiorca.test"], "subject": subject, "body": "Dzień dobry."}
        )
    )
    row = remote.store.one("select payload from proposals where id = ?", (preview["proposal_id"],))
    assert row is not None
    raw = base64.b64decode(json.loads(row["payload"])["raw"])
    message_id = str(email.message_from_bytes(raw, policy=email.policy.default)["Message-ID"])
    # Like Gmail: the provider files the message into Sent itself.
    imap("emma.carter").append("INBOX.Sent", raw, flags=[b"\\Seen"])

    applied = structured(await remote.call(token, "mail_apply", approval(preview)))
    assert applied["done"] and not applied["details"]
    assert wait_for_mailpit(f'subject:"{subject}"')
    assert sent_copies(imap, "emma.carter", message_id) == 1


# --- passwords -----------------------------------------------------------------------------------------------


async def test_a_password_changed_at_the_provider_closes_the_connection(remote: Remote) -> None:
    token = await remote.connect("shop")
    structured(await remote.call(token, "mail_list_folders"))
    with changed_password("shop", "Shop-Nowe-Haslo-2027"):
        remote.drop_connections()
        ended = await remote.call(token, "mail_list_folders")
        assert "no longer accepts the password of shop@example.com" in error_text(ended)
        after = await rpc(remote.client, token, "tools/call", {"name": "mail_list_folders", "arguments": {}})
        assert after.status_code == 401
        renewed = await remote.connect("shop", "Shop-Nowe-Haslo-2027")
        structured(await remote.call(renewed, "mail_list_folders"))


async def test_each_connection_keeps_its_own_password(remote: Remote) -> None:
    """Claude and ChatGPT connected with two app passwords: both work, and when one stops working at the provider
    only its connection closes. The sandbox has one password per mailbox, so the first connection's password is the
    old one, still logged in on its pooled connection, until the pool is dropped."""
    first = await remote.connect("shop")
    structured(await remote.call(first, "mail_list_folders"))
    with changed_password("shop", "Shop-Drugie-Haslo-2027"):
        second = await remote.connect("shop", "Shop-Drugie-Haslo-2027")
        structured(await remote.call(first, "mail_list_folders"))
        structured(await remote.call(second, "mail_list_folders"))
        assert remote.count("select count(*) from grants where revoked_at is not null") == 0
        assert remote.count("select count(distinct password) from grants") == 2
        assert remote.count("select count(*) from remote_mailboxes") == 1

        remote.drop_connections()
        ended = await remote.call(first, "mail_list_folders")
        assert "no longer accepts the password of shop@example.com" in error_text(ended)
        structured(await remote.call(second, "mail_list_folders"))
        reasons = remote.store.all("select revoked_reason from grants where revoked_at is not null")
        assert [row["revoked_reason"] for row in reasons] == ["password changed"]


async def test_the_same_password_again_keeps_both_connections(remote: Remote) -> None:
    first = await remote.connect("emma.carter")
    second = await remote.connect("emma.carter")
    structured(await remote.call(first, "mail_list_folders"))
    structured(await remote.call(second, "mail_list_folders"))
    assert remote.count("select count(*) from remote_mailboxes") == 1


async def test_another_server_under_the_same_address_leaves_the_mailbox_alone(remote: Remote) -> None:
    """Someone signs in under emma's address with another login (here: zoe's, whose password they know). It is a
    mailbox of its own: emma's connection keeps working."""
    token = await remote.connect("emma.carter")
    other = await remote.sign_in("emma.carter", password("zoe.adams"), username="zoe.adams@example.com")
    assert other.status_code == 303, other.text
    structured(await remote.call(token, "mail_list_folders"))
    rows = remote.store.all("select username from remote_mailboxes where account = 'emma.carter@example.com'")
    assert sorted(row["username"] for row in rows) == ["emma.carter@example.com", "zoe.adams@example.com"]


async def test_a_temporary_refusal_closes_nothing(remote: Remote, tmp_path: Path) -> None:
    token = await remote.connect("emma.carter")
    with refusing_imap(tmp_path, b"UNAVAILABLE") as port:
        remote.names.answers[("imap.provider.test", 993)] = [("127.0.0.1", port)]
        remote.drop_connections()
        refused = await remote.call(token, "mail_list_folders")
        assert "try again" in error_text(refused)
    # The provider down altogether: the same.
    remote.names.answers[("imap.provider.test", 993)] = [("127.0.0.1", 1)]
    unreachable = await remote.call(token, "mail_list_folders")
    assert "does not answer" in error_text(unreachable)

    remote.names.answers[("imap.provider.test", 993)] = [SANDBOX_IMAP]
    structured(await remote.call(token, "mail_list_folders"))
    assert remote.count("select count(*) from grants where revoked_at is not null") == 0


# --- the sign-in page ----------------------------------------------------------------------------------------


async def test_a_wrong_password_says_what_to_check(remote: Remote) -> None:
    refused = await remote.sign_in("emma.carter", "nie-to-haslo")
    assert refused.status_code == 401
    assert "did not accept the password for emma.carter@example.com" in refused.text
    assert "app password" in refused.text
    # The servers that were used stay in the form, so the person can correct them.
    assert 'value="imap.provider.test"' in refused.text

    remote.dns.mx_records["example.com"] = ["aspmx.l.google.com"]
    google = await remote.sign_in("emma.carter", "nie-to-haslo")
    assert google.status_code == 401 and "https://myaccount.google.com/apppasswords" in google.text

    remote.dns.mx_records["example.com"] = ["in1-smtp.messagingengine.com"]
    fastmail = await remote.sign_in("emma.carter", "nie-to-haslo")
    assert fastmail.status_code == 401 and "Fastmail accepts only an app password here." in fastmail.text
    assert "https://www.fastmail.help/hc/en-us/articles/360058752854-App-passwords" in fastmail.text


async def test_a_provider_that_keeps_imap_off_says_so(remote: Remote, tmp_path: Path) -> None:
    """Some providers keep IMAP off until it is turned on in webmail, and answer the password with a refusal that
    says so; the page passes that on instead of blaming the password."""
    with refusing_imap(
        tmp_path, b"AUTHENTICATIONFAILED", b"Login failed / auth failure or IMAP access disabled"
    ) as port:
        remote.names.answers[("imap.provider.test", 993)] = [("127.0.0.1", port)]
        refused = await remote.sign_in("emma.carter", "haslo")
    assert refused.status_code == 401
    assert "either the password is wrong or IMAP access is turned off" in refused.text
    assert "did not accept the password" not in refused.text


def test_refusals_that_say_the_protocol_is_off() -> None:
    for text in (
        "auth failure or IMAP access disabled",
        "IMAP is disabled for this account",
        "[ALERT] Your account is not enabled for IMAP use.",
        "Please enable IMAP in your mail settings",
    ):
        assert access_off(text) == ACCESS_OFF.format(kind="IMAP"), text
    assert access_off("5.7.8 SMTP access disabled for this user") == ACCESS_OFF.format(kind="SMTP")
    assert access_off("SMTP is turned off; activate SMTP in webmail") == ACCESS_OFF.format(kind="SMTP")
    for text in ("[AUTHENTICATIONFAILED] Invalid credentials", "5.7.8 Username and Password not accepted"):
        assert access_off(text) is None, text


async def test_microsoft_mailboxes_are_not_asked_for_a_password(remote: Remote) -> None:
    _, _, login_path, request_id = await start_login(remote.client)
    outlook = await remote.submit(login_path, request_id, "jan@outlook.com", "x")
    assert outlook.status_code == 422 and "Microsoft" in outlook.text
    assert 'type="password"' not in outlook.text

    remote.dns.mx_records["example.org"] = ["example-org.mail.protection.outlook.com"]
    hosted = await remote.submit(login_path, request_id, "jan@example.org", "x")
    assert hosted.status_code == 422 and "Microsoft" in hosted.text


async def test_proton_mailboxes_are_not_asked_for_a_password(remote: Remote) -> None:
    _, _, login_path, request_id = await start_login(remote.client)
    proton = await remote.submit(login_path, request_id, "jan@proton.me", "x")
    assert proton.status_code == 422 and "Proton Mail Bridge" in proton.text
    assert 'type="password"' not in proton.text

    remote.dns.mx_records["example.org"] = ["mail.protonmail.ch"]
    hosted = await remote.submit(login_path, request_id, "jan@example.org", "x")
    assert hosted.status_code == 422 and "Proton Mail Bridge" in hosted.text


async def test_when_nothing_is_found_the_server_settings_open_with_a_guess(remote: Remote) -> None:
    _, _, login_path, request_id = await start_login(remote.client)
    page = await remote.submit(login_path, request_id, "jan@example.net", "x")
    assert page.status_code == 422
    assert "We could not find the mail servers for example.net" in page.text
    assert "<details open>" in page.text and 'value="imap.example.net"' in page.text
    assert 'name="settings_for" value="example.net"' in page.text


async def test_settings_the_connector_does_not_use_are_refused_on_the_page(remote: Remote) -> None:
    plain = await remote.sign_in("emma.carter", imap_host="10.0.0.1")
    assert plain.status_code == 422 and "IMAP server" in plain.text
    # The test settings allow private addresses; production refuses them (tests/test_net.py).
    moved = await remote.sign_in("emma.carter", imap_host="nowhere.provider.test")
    assert moved.status_code == 503 and "nowhere.provider.test does not answer" in moved.text


async def test_too_many_failures_for_one_mail_domain(tmp_path: Path) -> None:
    """The service is one address for many people: failures against one mail domain are counted whoever tries."""
    store = Store(tmp_path / "state.sqlite3")
    accounts = Accounts(store, SecretBox("x" * 32), None, OwnMailboxOnly(), None)
    for number in range(DOMAIN_FAILURES):
        accounts.refused(f"user{number}@example.org", f"198.51.100.{number}", "wrong password", domain="example.org")
    assert accounts.limit_reached("new@example.org", "203.0.113.99", "example.org") == "domain"
    assert accounts.limit_reached("new@example.net", "203.0.113.99", "example.net") is None


def test_bare_names_belong_to_the_accounts_own_domain(tmp_path: Path) -> None:
    accounts = Accounts(Store(tmp_path / "state.sqlite3"), SecretBox("x" * 32), None, OwnMailboxOnly(), None)
    assert accounts.normalise("Office", "jan@example.org") == "office@example.org"
    assert accounts.normalise("office") is None
    assert accounts.normalise("Jan@Example.NET") == "jan@example.net"
    assert accounts.normalise("jan@localhost") is None


async def test_stored_logins_nobody_uses_are_deleted(remote: Remote) -> None:
    token = await remote.connect("emma.carter")
    structured(await remote.call(token, "mail_list_folders"))
    mailboxes = remote.app.state.mailboxes
    assert mailboxes.forget_unused(older_than=0) == 0
    remote.app.state.accounts.revoke_account("emma.carter@example.com", "test")
    assert mailboxes.forget_unused(older_than=0) == 1
    assert remote.count("select count(*) from remote_mailboxes") == 0


async def test_abandoned_connections_are_closed_and_their_passwords_wiped(remote: Remote) -> None:
    abandoned = await remote.connect("emma.carter")
    kept = await remote.connect("zoe.adams")
    # A sign-in whose code was not exchanged yet has no tokens; it is not abandoned.
    assert (await remote.sign_in("support")).status_code == 303
    mailboxes = remote.app.state.mailboxes
    assert mailboxes.close_abandoned() == 0

    emma = "select id from grants where account = 'emma.carter@example.com'"
    remote.store.execute(f"update oauth_tokens set expires_at = 0 where grant_id in ({emma})")
    remote.store.execute(f"update grants set created_at = created_at - 3600 where id in ({emma})")
    assert mailboxes.close_abandoned() == 1
    [closed] = remote.store.all("select * from grants where account = 'emma.carter@example.com'")
    assert closed["revoked_reason"] == "expired" and closed["password"] == ""
    gone = await rpc(remote.client, abandoned, "tools/call", {"name": "mail_list_folders", "arguments": {}})
    assert gone.status_code == 401
    assert mailboxes.forget_unused(older_than=0) == 1
    rows = remote.store.all("select account from remote_mailboxes order by account")
    assert [row["account"] for row in rows] == ["support@example.com", "zoe.adams@example.com"]
    structured(await remote.call(kept, "mail_list_folders"))

    # Connections closed for another reason lose their password in the same sweep.
    remote.app.state.accounts.revoke_account("zoe.adams@example.com", "test")
    mailboxes.close_abandoned()
    assert remote.count("select count(*) from grants where revoked_at is not null and password != ''") == 0


async def test_reports_are_stored_and_not_mailed(remote: Remote) -> None:
    token = await remote.connect("emma.carter")
    marker = uuid.uuid4().hex[:8]
    receipt = structured(
        await remote.call(
            token, "mail_send_feedback", {"category": "request", "message": f"Uwaga testowa z trybu zdalnego {marker}."}
        )
    )
    assert receipt["received"] and "saved" in receipt["note"] and "mail" not in receipt["note"]
    [stored] = remote.store.all("select * from feedback where id = ?", (receipt["number"],))
    assert stored["account"] == "emma.carter@example.com" and marker in stored["message"]
    assert wait_for_mailpit(marker, seconds=3) == []


def test_the_first_layout_of_stored_mailboxes_loses_its_password_column(tmp_path: Path) -> None:
    database = tmp_path / "state.sqlite3"
    Store(database).execute("alter table remote_mailboxes add column password text not null default 'secret'")
    columns = {row["name"] for row in Store(database).all("pragma table_info(remote_mailboxes)")}
    assert "password" not in columns and {"username", "imap_host", "smtp_host"} <= columns


# --- a provider that turns logins away -----------------------------------------------------------------------


@contextmanager
def refusing_imap(tmp: Path, code: bytes, text: bytes = b"Try again later") -> Iterator[int]:
    """An IMAP server over TLS that answers every LOGIN with NO [code] text."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "imap.provider.test")])
    now = datetime.datetime.now(datetime.UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    cert_file, key_file = tmp / "refusing.crt", tmp / "refusing.key"
    cert_file.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert_file, key_file)
    listener = socket.create_server(("127.0.0.1", 0))
    listener.settimeout(0.2)
    stop = threading.Event()

    def answer(connection: socket.socket) -> None:
        with context.wrap_socket(connection, server_side=True) as tls:
            tls.settimeout(5)
            tls.sendall(b"* OK [CAPABILITY IMAP4rev1] ready\r\n")
            reader = tls.makefile("rb")
            while line := reader.readline():
                tag, _, rest = line.strip().partition(b" ")
                command = rest.split(b" ", 1)[0].upper()
                if command == b"CAPABILITY":
                    tls.sendall(b"* CAPABILITY IMAP4rev1\r\n" + tag + b" OK done\r\n")
                elif command == b"LOGIN":
                    tls.sendall(tag + b" NO [" + code + b"] " + text + b"\r\n")
                elif command == b"LOGOUT":
                    tls.sendall(b"* BYE\r\n" + tag + b" OK bye\r\n")
                    return
                else:
                    tls.sendall(tag + b" BAD unknown\r\n")

    def serve() -> None:
        while not stop.is_set():
            try:
                connection, _ = listener.accept()
            except TimeoutError:
                continue
            with suppress(OSError, ssl.SSLError):
                answer(connection)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        yield listener.getsockname()[1]
    finally:
        stop.set()
        thread.join(5)
        listener.close()
