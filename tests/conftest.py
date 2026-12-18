"""Tests run against the sandbox (sandbox/docker-compose.yml): Dovecot 2.4.5 and Postfix laid out as on a typical
Plesk server, with synthetic mailboxes. No mocks: real IMAP, SMTP, OAuth and MCP over HTTP.

The mail container is started (and the mailboxes reset) once per test session.
"""

import base64
import contextlib
import hashlib
import json
import secrets
import shutil
import socket
import subprocess
import time
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from imapclient import IMAPClient

from imap_mail_mcp.app import build_app
from imap_mail_mcp.config import Endpoint, LocalSettings, Settings
from imap_mail_mcp.edition import Edition
from imap_mail_mcp.ee import team_edition
from imap_mail_mcp.ee.license import issue

ROOT = Path(__file__).resolve().parent.parent
SANDBOX = ROOT / "sandbox"
PUBLIC_URL = "https://mcp.example.test"
REDIRECT = "https://claude.ai/api/mcp/auth_callback"
# What the sign-in page's script sends from a browser in Poland; the tests' expected times are in this zone.
BROWSER_ZONE = "Europe/Warsaw"
MASTER_PASSWORD = "sandbox-master-secret"
PASSWORDS = json.loads((SANDBOX / "mail" / "seed" / "accounts.json").read_text())
MAILPIT = "http://127.0.0.1:8025"
DOMAIN = "example.com"

# Tests sign their own license keys; the production public key is not involved.
SIGNING_KEY = Ed25519PrivateKey.generate()
PUBLIC_KEYS = (SIGNING_KEY.public_key().public_bytes_raw(),)
TEAM: Edition = team_edition(issue(SIGNING_KEY, "Test", None), PUBLIC_KEYS)

ACCESS = """
domain = "example.com"

[groups]
support = ["support", "shop", "office"]

[access]
"zoe.adams" = ["*"]
"support" = ["@support"]
"""


def password(user: str) -> str:
    return str(PASSWORDS.get(user, {}).get("password", f"Test-{user}-2026"))


def compose(*args: str, check: bool = True, timeout: int = 600) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", "compose", *args], cwd=SANDBOX, check=check, capture_output=True, text=True, timeout=timeout
    )


def seed(*args: str) -> None:
    compose("exec", "-T", "mail", "python3", "/seed/seed.py", *args)


def _wait_for(port: int, seconds: float = 60) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1) as sock:
                if port == 1143 and b"Dovecot ready" not in sock.recv(200):
                    raise OSError("not ready")
                return
        except OSError:
            time.sleep(0.5)
    raise RuntimeError(f"sandbox port {port} does not answer")


@pytest.fixture(scope="session")
def sandbox(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The running sandbox with freshly reset mailboxes; returns a copy of Plesk's userdb (the mailbox list)."""
    compose("up", "-d", "--build", "mail", "mailpit")
    _wait_for(1143)
    _wait_for(1465)
    seed("reset")
    httpx2.delete(f"{MAILPIT}/api/v1/messages", timeout=10).raise_for_status()
    return refresh_userdb(tmp_path_factory.mktemp("userdb"))


def refresh_userdb(directory: Path) -> Path:
    """A copy of Plesk's userdb. Like on the server it is in WAL mode, so the -wal file holds recent changes."""
    target = directory / "userdb.db"
    for suffix in ("", "-wal", "-shm"):
        copied = compose("cp", f"mail:/var/lib/plesk/mail/userdb/userdb.db{suffix}", f"{target}{suffix}", check=False)
        if suffix == "" and copied.returncode:
            raise RuntimeError(copied.stderr)
    return target


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@dataclass
class Harness:
    client: httpx2.AsyncClient
    settings: Settings
    access_file: Path
    userdb: Path
    app: Any
    tokens: dict[str, str] = field(default_factory=dict)

    def set_access(self, text: str) -> None:
        self.access_file.write_text(text, encoding="utf-8")
        # A new mtime even within the same clock tick.
        stamp = time.time() + len(text) % 7 + 1
        import os

        os.utime(self.access_file, (stamp, stamp))

    async def connect(self, user: str, secret: str | None = None, time_zone: str | None = BROWSER_ZONE) -> str:
        """The whole connection a person does in Claude: discovery, registration, sign-in page, token."""
        token = await connect(self.client, f"{user}@{DOMAIN}", secret or password(user), time_zone)
        self.tokens[user] = token
        return token

    async def call(self, token: str, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        return await call_tool(self.client, token, name, arguments or {})


def make_settings(tmp: Path, userdb: Path, **local: Any) -> Settings:
    """Local mode against the sandbox; `local` changes LocalSettings fields."""
    fields: dict[str, Any] = {
        "domain": DOMAIN,
        "imap": Endpoint("127.0.0.1", 1143, "none"),
        "smtp": Endpoint("127.0.0.1", 1465, "ssl"),
        "master_user": "imap-mail-mcp",
        "master_password": MASTER_PASSWORD,
        "access_file": tmp / "access.toml",
        "mailbox_db": userdb,
        "directory_ttl": 0.0,
        # Approval has its own tests (test_approval.py); everywhere else a connection works at once.
        "require_approval": False,
    }
    return Settings(
        public_url=PUBLIC_URL,
        secret_key="test-secret-key-0123456789abcdef0123456789",
        state_dir=tmp / "state",
        feedback_to="raporty@odbiorca.test",
        local=LocalSettings(**(fields | local)),
        tls_verify=False,
    )


def access_file(settings: Settings) -> Path:
    assert settings.local is not None
    return settings.local.access_file


@pytest.fixture
async def harness(sandbox: Path, tmp_path: Path) -> AsyncIterator[Harness]:
    userdb = copy_userdb(sandbox, tmp_path)
    settings = make_settings(tmp_path, userdb)
    access_file(settings).write_text(ACCESS, encoding="utf-8")
    app = build_app(settings, edition=TEAM)
    async with app.router.lifespan_context(app):
        transport = httpx2.ASGITransport(app=app, client=("203.0.113.7", 50000))
        async with httpx2.AsyncClient(transport=transport, base_url=PUBLIC_URL, timeout=120) as client:
            yield Harness(client, settings, access_file(settings), userdb, app)


def copy_userdb(source: Path, directory: Path) -> Path:
    target = directory / "userdb.db"
    for suffix in ("", "-wal", "-shm"):
        if Path(f"{source}{suffix}").exists():
            shutil.copy(f"{source}{suffix}", f"{target}{suffix}")
    return target


def pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


async def register(client: httpx2.AsyncClient, redirect: str = REDIRECT) -> httpx2.Response:
    return await client.post(
        "/register",
        json={
            "redirect_uris": [redirect],
            "client_name": "Claude",
            "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
        },
    )


async def start_login(client: httpx2.AsyncClient) -> tuple[str, str, str, str]:
    """Registration and /authorize as Claude does them; returns client_id, verifier, the login path and request id."""
    registered = await register(client)
    assert registered.status_code == 201, registered.text
    client_id = registered.json()["client_id"]
    verifier, challenge = pkce()
    authorize = await client.get(
        "/authorize",
        params={
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": REDIRECT,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": "st-1",
            "resource": f"{PUBLIC_URL}/mcp",
            "scope": "mail",
        },
    )
    assert authorize.status_code == 302, authorize.text
    login_path = authorize.headers["location"].removeprefix(PUBLIC_URL)
    request_id = parse_qs(urlsplit(login_path).query)["request"][0]
    return client_id, verifier, login_path, request_id


def csrf_of(html: str) -> str:
    import re

    match = re.search(r'name="csrf" value="([0-9a-f]+)"', html)
    assert match is not None, html
    return match.group(1)


async def submit_login(
    client: httpx2.AsyncClient,
    login_path: str,
    request_id: str,
    email: str,
    secret: str,
    time_zone: str | None = BROWSER_ZONE,
) -> httpx2.Response:
    page = await client.get(login_path)
    assert page.status_code == 200, page.text
    data = {"request": request_id, "csrf": csrf_of(page.text), "email": email, "password": secret}
    return await client.post("/sign-in", data=data | ({"time_zone": time_zone} if time_zone is not None else {}))


async def connect(client: httpx2.AsyncClient, email: str, secret: str, time_zone: str | None = BROWSER_ZONE) -> str:
    client_id, verifier, login_path, request_id = await start_login(client)
    signed = await submit_login(client, login_path, request_id, email, secret, time_zone)
    assert signed.status_code == 303, signed.text
    redirect = urlsplit(signed.headers["location"])
    assert f"{redirect.scheme}://{redirect.netloc}{redirect.path}" == REDIRECT
    query = parse_qs(redirect.query)
    assert query["state"] == ["st-1"] and query["iss"] == [PUBLIC_URL]
    token = await client.post(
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


async def rpc(client: httpx2.AsyncClient, token: str, method: str, params: dict[str, Any]) -> httpx2.Response:
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": "2025-11-25",
    }
    return await client.post(
        "/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    )


async def call_tool(client: httpx2.AsyncClient, token: str, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """tools/call as a plain client sends it, after initialize."""
    init = await rpc(
        client,
        token,
        "initialize",
        {
            "protocolVersion": "2025-11-25",
            "capabilities": {},
            "clientInfo": {"name": "test", "version": "1"},
        },
    )
    assert init.status_code == 200, init.text
    response = await rpc(client, token, "tools/call", {"name": name, "arguments": arguments})
    assert response.status_code == 200, response.text
    body = response.json()
    assert "result" in body, body
    result: dict[str, Any] = body["result"]
    return result


def approval(preview: dict[str, Any]) -> dict[str, Any]:
    """mail_apply's arguments as an AI app sends them after the person approved the preview's change text."""
    return {"proposal_id": preview["proposal_id"], "change": preview["change"]}


def structured(result: dict[str, Any]) -> dict[str, Any]:
    assert not result.get("isError"), result
    content: dict[str, Any] = result["structuredContent"]
    return content


def error_text(result: dict[str, Any]) -> str:
    assert result.get("isError"), result
    return " ".join(item.get("text", "") for item in result["content"])


@pytest.fixture
def imap() -> Iterator[Any]:
    """Direct IMAP, as Thunderbird would see the mailbox (master login, read-only unless asked)."""
    opened: list[IMAPClient] = []

    def open_mailbox(user: str) -> IMAPClient:
        client = IMAPClient("127.0.0.1", port=1143, ssl=False)
        client.login(f"{user}@{DOMAIN}*imap-mail-mcp", MASTER_PASSWORD)
        opened.append(client)
        return client

    yield open_mailbox
    for client in opened:
        with contextlib.suppress(Exception):
            client.logout()


def mailpit_messages(query: str) -> list[dict[str, Any]]:
    response = httpx2.get(f"{MAILPIT}/api/v1/search", params={"query": query}, timeout=10)
    response.raise_for_status()
    return list(response.json().get("messages") or [])


def mailpit_raw(message_id: str) -> str:
    response = httpx2.get(f"{MAILPIT}/api/v1/message/{message_id}/raw", timeout=10)
    response.raise_for_status()
    return response.text


def wait_for_mailpit(query: str, seconds: float = 30) -> list[dict[str, Any]]:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        found = mailpit_messages(query)
        if found:
            return found
        time.sleep(0.5)
    return []
