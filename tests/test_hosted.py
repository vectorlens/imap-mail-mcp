"""What the hosted service needs: each connection's time zone, ChatGPT as a client (Client ID Metadata Document with
private_key_jwt), the product pages and their metadata, the remote domain allow-list, retention and the log file."""

import contextlib
import json
import logging
import logging.handlers
import time
import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from email import message_from_string
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import httpx2
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from imap_mail_mcp.__main__ import LOG_DAYS, LOG_FILE, _when, setup_logging
from imap_mail_mcp.app import build_app
from imap_mail_mcp.config import ConfigError, Settings, load_settings
from imap_mail_mcp.retention import AUDIT_DAYS, prune
from imap_mail_mcp.site import add_to_claude_url, operator_pages, owner_url
from imap_mail_mcp.store import Store
from imap_mail_mcp.zones import parse_zone
from tests.conftest import (
    ACCESS,
    DOMAIN,
    PUBLIC_URL,
    TEAM,
    Harness,
    access_file,
    approval,
    connect,
    copy_userdb,
    csrf_of,
    make_settings,
    password,
    pkce,
    structured,
)
from tests.test_remote import FakeDns, Names, Remote, no_public_web, remote_settings

pytestmark = pytest.mark.anyio

MCP_URL = f"{PUBLIC_URL}/mcp"
CHATGPT_CIMD = "https://chatgpt.com/oauth/client.json"
CHATGPT_JWKS = "https://chatgpt.com/oauth/jwks.json"
CHATGPT_REDIRECT = "https://chatgpt.com/connector_platform_oauth_redirect"


# --- time zones ----------------------------------------------------------------------------------------------


def test_only_iana_zone_names_are_taken() -> None:
    assert parse_zone("America/Argentina/Buenos_Aires") == ZoneInfo("America/Argentina/Buenos_Aires")
    assert parse_zone("UTC") == ZoneInfo("UTC") and parse_zone(" Europe/Warsaw ") == ZoneInfo("Europe/Warsaw")
    for bad in ("", None, "Mars/Olympus", "../../etc/passwd", "/etc/localtime", "EST5EDT,M3.2.0,M11.1.0", "x" * 80):
        assert parse_zone(bad) is None, bad


def test_the_service_zone_comes_from_the_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("MAILMCP_MODE", "remote")
    monkeypatch.setenv("MAILMCP_PUBLIC_URL", PUBLIC_URL)
    monkeypatch.setenv("MAILMCP_SECRET_KEY", "x" * 40)
    monkeypatch.setenv("MAILMCP_STATE_DIR", str(tmp_path))
    settings = load_settings()
    assert settings.time_zone == ZoneInfo("UTC")
    assert settings.redirect_hosts == ("claude.ai", "claude.com", "chatgpt.com")
    assert settings.remote_domains == frozenset() and settings.log_dir is None and settings.site_dir is None
    monkeypatch.setenv("MAILMCP_TIMEZONE", "Asia/Tokyo")
    monkeypatch.setenv("MAILMCP_REMOTE_DOMAINS", " Example.com, @example.org ,")
    monkeypatch.setenv("MAILMCP_LOG_DIR", str(tmp_path / "logs"))
    settings = load_settings()
    assert settings.time_zone == ZoneInfo("Asia/Tokyo")
    assert settings.remote_domains == {"example.com", "example.org"}
    assert settings.log_dir == tmp_path / "logs"
    monkeypatch.setenv("MAILMCP_TIMEZONE", "Warsaw")
    with pytest.raises(ConfigError, match="MAILMCP_TIMEZONE"):
        load_settings()
    monkeypatch.setenv("MAILMCP_TIMEZONE", "UTC")
    monkeypatch.setenv("MAILMCP_REMOTE_DOMAINS", "example")
    with pytest.raises(ConfigError, match="MAILMCP_REMOTE_DOMAINS"):
        load_settings()


def test_admin_output_shows_the_service_zone_with_its_offset() -> None:
    moment = 1_798_000_000.0  # 2026-12-23 04:26:40 UTC
    assert _when(moment, ZoneInfo("UTC")) == "2026-12-23 04:26 +0000"
    assert _when(moment, ZoneInfo("America/New_York")) == "2026-12-22 23:26 -0500"
    assert _when(None, ZoneInfo("UTC")) == "-"


async def _first_message(harness: Harness, token: str) -> dict[str, Any]:
    found = structured(await harness.call(token, "mail_search", {"mailboxes": ["office"], "limit": 1}))
    message: dict[str, Any] = found["messages"][0]
    return message


async def test_each_connection_shows_times_in_its_browsers_zone(harness: Harness) -> None:
    """The same message, read through connections signed in from Warsaw, New York, and a browser that sent nothing
    usable (the service's zone, UTC by default): the same moment, each with its own offset."""
    warsaw = await harness.connect("zoe.adams", time_zone="Europe/Warsaw")
    new_york = await connect(harness.client, f"zoe.adams@{DOMAIN}", password("zoe.adams"), "America/New_York")
    unknown = await connect(harness.client, f"zoe.adams@{DOMAIN}", password("zoe.adams"), "Not/AZone")
    missing = await connect(harness.client, f"zoe.adams@{DOMAIN}", password("zoe.adams"), None)
    dates = [(await _first_message(harness, token))["date"] for token in (warsaw, new_york, unknown, missing)]
    from datetime import datetime

    moments = {datetime.fromisoformat(value) for value in dates}
    assert len(moments) == 1, dates
    assert dates[0].endswith(("+01:00", "+02:00"))
    assert dates[1].endswith(("-05:00", "-04:00"))
    assert dates[2].endswith("+00:00") and dates[3].endswith("+00:00")


async def test_a_draft_is_dated_and_quoted_in_the_connections_zone(harness: Harness, imap: Any) -> None:
    token = await connect(harness.client, f"zoe.adams@{DOMAIN}", password("zoe.adams"), "Asia/Tokyo")
    original = await _first_message(harness, token)
    marker = f"Thanks{uuid.uuid4().hex[:8]}"
    structured(await harness.call(token, "mail_create_draft", {"body": marker, "reply_to_message_id": original["id"]}))
    client = imap("office")
    drafts = next(name for flags, _, name in client.list_folders() if b"\\Drafts" in flags)
    client.select_folder(drafts, readonly=True)
    [uid] = client.search(["TEXT", marker])
    raw = client.fetch([uid], ["RFC822"])[uid][b"RFC822"].decode()
    message = message_from_string(raw)
    assert parsedate_to_datetime(str(message["Date"])).utcoffset().total_seconds() == 9 * 3600  # type: ignore[union-attr]
    from datetime import datetime

    sent = datetime.fromisoformat(original["date"]).astimezone(ZoneInfo("Asia/Tokyo"))
    assert f"at {sent:%H:%M}" in raw


# --- ChatGPT: Client ID Metadata Document with private_key_jwt -------------------------------------------------


KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
KID = "cimd-test"


def chatgpt_document() -> dict[str, Any]:
    """The shape of https://chatgpt.com/oauth/client.json (December 2026)."""
    return {
        "client_id": CHATGPT_CIMD,
        "client_uri": "https://chatgpt.com/",
        "redirect_uris": [CHATGPT_REDIRECT],
        "client_name": "ChatGPT",
        "logo_uri": "https://persistent.oaistatic.com/sonic/misc/openai-logo.png",
        "token_endpoint_auth_method": "private_key_jwt",
        "token_endpoint_auth_methods_supported": ["none", "private_key_jwt"],
        "grant_types": ["authorization_code", "refresh_token", "urn:ietf:params:oauth:grant-type:jwt-bearer"],
        "response_types": ["code"],
        "token_endpoint_auth_signing_alg": "RS256",
        "jwks_uri": CHATGPT_JWKS,
    }


def jwks() -> dict[str, Any]:
    public = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(KEY.public_key()))
    return {"keys": [public | {"kid": KID, "use": "sig", "alg": "RS256"}]}


def assertion(*, audience: str = f"{PUBLIC_URL}/token", lifetime: int = 300, jti: str | None = None) -> str:
    now = int(time.time())
    claims = {
        "iss": CHATGPT_CIMD,
        "sub": CHATGPT_CIMD,
        "aud": audience,
        "iat": now,
        "exp": now + lifetime,
        "jti": jti or uuid.uuid4().hex,
    }
    return jwt.encode(claims, KEY, algorithm="RS256", headers={"kid": KID})


async def chatgpt_resolve(host: str) -> list[str]:
    return ["104.18.32.47"]


def chatgpt_web(fetched: list[str]) -> Callable[[httpx2.Request], httpx2.Response]:
    def serve(request: httpx2.Request) -> httpx2.Response:
        url = f"https://{request.headers['host']}{request.url.path}"
        fetched.append(url)
        if url == CHATGPT_CIMD:
            return httpx2.Response(200, content=json.dumps(chatgpt_document()))
        if url == CHATGPT_JWKS:
            return httpx2.Response(200, content=json.dumps(jwks()))
        return httpx2.Response(404)

    return serve


async def _authorized_code(client: httpx2.AsyncClient, challenge: str) -> str:
    authorize = await client.get(
        "/authorize",
        params={
            "response_type": "code",
            "client_id": CHATGPT_CIMD,
            "redirect_uri": CHATGPT_REDIRECT,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": "chatgpt-state",
            "resource": MCP_URL,
        },
    )
    assert authorize.status_code == 302, authorize.text
    login_path = authorize.headers["location"].removeprefix(PUBLIC_URL)
    request_id = parse_qs(urlsplit(login_path).query)["request"][0]
    page = await client.get(login_path)
    signed = await client.post(
        "/sign-in",
        data={
            "request": request_id,
            "csrf": csrf_of(page.text),
            "email": f"support@{DOMAIN}",
            "password": password("support"),
            "time_zone": "Europe/Warsaw",
        },
    )
    assert signed.status_code == 303, signed.text
    redirect = urlsplit(signed.headers["location"])
    assert f"{redirect.scheme}://{redirect.netloc}{redirect.path}" == CHATGPT_REDIRECT
    query = parse_qs(redirect.query)
    assert query["iss"] == [PUBLIC_URL] and query["state"] == ["chatgpt-state"]
    return query["code"][0]


@pytest.fixture
async def chatgpt_app(sandbox: Path, tmp_path: Path) -> AsyncIterator[tuple[httpx2.AsyncClient, list[str]]]:
    fetched: list[str] = []
    settings = make_settings(tmp_path, copy_userdb(sandbox, tmp_path))
    access_file(settings).write_text(ACCESS)
    app = build_app(
        settings,
        http=httpx2.AsyncClient(transport=httpx2.MockTransport(chatgpt_web(fetched))),
        resolver=chatgpt_resolve,
        edition=TEAM,
    )
    async with (
        app.router.lifespan_context(app),
        httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url=PUBLIC_URL, timeout=60) as client,
    ):
        yield client, fetched


async def test_chatgpt_connects_with_a_signed_client_assertion(
    chatgpt_app: tuple[httpx2.AsyncClient, list[str]],
) -> None:
    client, fetched = chatgpt_app
    verifier, challenge = pkce()
    code = await _authorized_code(client, challenge)
    form = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": CHATGPT_REDIRECT,
        "client_id": CHATGPT_CIMD,
        "code_verifier": verifier,
        "resource": MCP_URL,
        "client_assertion_type": "urn:ietf:params:oauth:client-assertion-type:jwt-bearer",
    }
    used = assertion()
    token = await client.post("/token", data=form | {"client_assertion": used})
    assert token.status_code == 200, token.text
    tokens = token.json()
    assert CHATGPT_JWKS in fetched

    from tests.conftest import call_tool

    listed = structured(await call_tool(client, tokens["access_token"], "mail_list_mailboxes", {}))
    assert listed["account"] == f"support@{DOMAIN}"

    refresh = {
        "grant_type": "refresh_token",
        "refresh_token": tokens["refresh_token"],
        "client_assertion_type": form["client_assertion_type"],
    }
    # The same assertion again is a replay; a fresh one works, and the client_id may come from the assertion alone.
    replayed = await client.post("/token", data=refresh | {"client_assertion": used})
    assert replayed.status_code == 401 and "already used" in replayed.text
    refreshed = await client.post("/token", data=refresh | {"client_assertion": assertion()})
    assert refreshed.status_code == 200, refreshed.text

    revoked = await client.post(
        "/revoke",
        data={
            "token": refreshed.json()["refresh_token"],
            "client_assertion_type": form["client_assertion_type"],
            "client_assertion": assertion(),
        },
    )
    assert revoked.status_code == 200, revoked.text


@pytest.mark.parametrize(
    "bad",
    [
        {"audience": "https://other.example.test/token"},
        {"lifetime": 7200},
        {"lifetime": -600},
    ],
)
async def test_a_wrong_client_assertion_is_refused(
    chatgpt_app: tuple[httpx2.AsyncClient, list[str]], bad: dict[str, Any]
) -> None:
    client, _ = chatgpt_app
    verifier, challenge = pkce()
    code = await _authorized_code(client, challenge)
    token = await client.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": CHATGPT_REDIRECT,
            "client_id": CHATGPT_CIMD,
            "code_verifier": verifier,
            "client_assertion_type": "urn:ietf:params:oauth:client-assertion-type:jwt-bearer",
            "client_assertion": assertion(**bad),
        },
    )
    assert token.status_code == 401, token.text


async def test_chatgpt_may_also_come_as_a_public_client(chatgpt_app: tuple[httpx2.AsyncClient, list[str]]) -> None:
    """Its document allows `none` too: PKCE alone works, as for Claude."""
    client, _ = chatgpt_app
    verifier, challenge = pkce()
    code = await _authorized_code(client, challenge)
    token = await client.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": CHATGPT_REDIRECT,
            "client_id": CHATGPT_CIMD,
            "code_verifier": verifier,
        },
    )
    assert token.status_code == 200, token.text


async def test_metadata_offers_private_key_jwt_and_chatgpt_registers(harness: Harness) -> None:
    server = (await harness.client.get("/.well-known/oauth-authorization-server")).json()
    assert {"none", "private_key_jwt"} <= set(server["token_endpoint_auth_methods_supported"])
    assert server["token_endpoint_auth_signing_alg_values_supported"] == ["RS256"]
    # Local mode carries no product pages, so no policy links.
    assert "op_policy_uri" not in server
    from tests.conftest import register

    assert (await register(harness.client, CHATGPT_REDIRECT)).status_code == 201
    assert (await register(harness.client, "https://chatgpt.com.evil.test/cb")).status_code == 400


async def test_authorization_errors_carry_the_issuer(harness: Harness) -> None:
    """RFC 9207: the metadata promises iss in every authorization response, errors included."""
    from tests.conftest import REDIRECT, register

    client_id = (await register(harness.client)).json()["client_id"]
    _, challenge = pkce()
    refused = await harness.client.get(
        "/authorize",
        params={
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": REDIRECT,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": "s",
            "resource": "https://elsewhere.example.test/mcp",
        },
    )
    assert refused.status_code == 302
    query = parse_qs(urlsplit(refused.headers["location"]).query)
    assert query["error"] == ["invalid_target"] and query["iss"] == [PUBLIC_URL] and query["state"] == ["s"]


# --- remote mode: product pages, metadata, domain allow-list -------------------------------------------------


@contextlib.asynccontextmanager
async def remote_service(settings: Settings, lookup: Callable[[str, int], Any] | None = None) -> AsyncIterator[Remote]:
    names, dns = Names(), FakeDns()
    app = build_app(settings, resolver=no_public_web, mail_lookup=lookup or names.lookup, dns=dns)
    async with app.router.lifespan_context(app):
        transport = httpx2.ASGITransport(app=app, client=("203.0.113.41", 50000))
        async with httpx2.AsyncClient(transport=transport, base_url=PUBLIC_URL, timeout=120) as client:
            yield Remote(client, app, names, dns)


OPERATOR_PRIVACY = "<!DOCTYPE html><title>Privacy</title><p>Run by Example Operator Ltd.</p>"


@pytest.fixture
async def hosted(sandbox: Path, tmp_path: Path) -> AsyncIterator[Remote]:
    """An operator's instance with its own pages (MAILMCP_SITE_DIR), as the hosted service runs."""
    pages = tmp_path / "site"
    pages.mkdir()
    (pages / "index.html").write_text(
        f'<!DOCTYPE html><title>Operator</title><a href="{add_to_claude_url("https://__PUBLIC_HOST__/mcp")}">Add</a>'
    )
    (pages / "privacy.html").write_text(OPERATOR_PRIVACY)
    (pages / "terms.html").write_text("<!DOCTYPE html><title>Terms</title>")
    (pages / "notes.txt").write_text("not a page")
    settings = replace(remote_settings(tmp_path), site_dir=pages, openai_apps_challenge="challenge-token")
    async with remote_service(settings) as remote:
        yield remote


@pytest.fixture
async def selfhosted(sandbox: Path, tmp_path: Path) -> AsyncIterator[Remote]:
    async with remote_service(remote_settings(tmp_path)) as remote:
        yield remote


async def test_the_default_page_adds_the_connector_to_claude(selfhosted: Remote) -> None:
    page = await selfhosted.client.get("/")
    assert page.status_code == 200 and "public" in page.headers["cache-control"]
    text = page.text
    assert "<title>IMAP Mail: connect Claude and ChatGPT to your email</title>" in text
    assert "<h1>Connect Claude and ChatGPT to your email</h1>" in text
    assert "Works with most mailboxes that have IMAP and SMTP." in text
    assert "held until it is sent or its preview expires" in text and "never stored" not in text
    assert text.count('class="button"') == 1 and "Add to Claude" in text
    claude = add_to_claude_url(MCP_URL)
    assert claude == (
        "https://claude.ai/customize/connectors?modal=add-custom-connector&connectorName=IMAP%20Mail"
        "&connectorUrl=https%3A%2F%2Fmcp.example.test%2Fmcp"
    )
    assert claude.replace("&", "&amp;") in text
    assert owner_url(MCP_URL).startswith("https://claude.ai/admin-settings/connectors?modal=add-custom-connector")
    assert "Copy link for your organization owner" in text
    assert "https://claude.ai/new?q=" in text and "Business, Enterprise and Edu" in text
    assert "/privacy" not in text and "VECTORLENS" not in text and "noindex" not in text
    assert "set-cookie" not in page.headers and "http://" not in text.replace("http://localhost", "")
    assert (await selfhosted.client.get("/privacy")).status_code == 404
    resource = (await selfhosted.client.get("/.well-known/oauth-protected-resource")).json()
    assert "resource_policy_uri" not in resource and "resource_tos_uri" not in resource


async def test_an_operator_serves_its_own_pages(hosted: Remote) -> None:
    home = await hosted.client.get("/")
    assert home.status_code == 200 and "public" in home.headers["cache-control"]
    assert "Operator" in home.text and add_to_claude_url(MCP_URL) in home.text and "__PUBLIC_HOST__" not in home.text
    assert (await hosted.client.get("/privacy")).text == OPERATOR_PRIVACY
    assert (await hosted.client.get("/terms")).status_code == 200
    assert (await hosted.client.get("/notes")).status_code == 404


async def test_an_operator_serves_the_openai_domain_challenge(hosted: Remote) -> None:
    challenge = await hosted.client.get("/.well-known/openai-apps-challenge")
    assert challenge.status_code == 200 and challenge.text == "challenge-token"


async def test_without_a_challenge_token_the_path_is_not_served(selfhosted: Remote) -> None:
    assert (await selfhosted.client.get("/.well-known/openai-apps-challenge")).status_code == 404


def test_a_site_directory_without_an_index_fails_the_start(tmp_path: Path) -> None:
    (tmp_path / "privacy.html").write_text("<p>policy</p>")
    with pytest.raises(ValueError, match="no index.html"):
        operator_pages(tmp_path, MCP_URL)


async def test_icons_are_served_and_named_in_the_metadata(hosted: Remote) -> None:
    for path, media_type in (
        ("/icon.png", "image/png"),
        ("/icon.svg", "image/svg+xml"),
        ("/favicon.ico", "image/x-icon"),
    ):
        icon = await hosted.client.get(path)
        assert icon.status_code == 200 and icon.headers["content-type"].startswith(media_type), path
    assert (await hosted.client.get("/icon.png")).content[:8] == b"\x89PNG\r\n\x1a\n"
    resource = (await hosted.client.get("/.well-known/oauth-protected-resource/mcp")).json()
    assert resource["resource_name"] == "IMAP Mail"
    assert resource["resource_policy_uri"] == f"{PUBLIC_URL}/privacy"
    assert resource["resource_tos_uri"] == f"{PUBLIC_URL}/terms"
    assert resource["resource_documentation"] == f"{PUBLIC_URL}/"
    server = (await hosted.client.get("/.well-known/oauth-authorization-server")).json()
    assert server["op_policy_uri"] == f"{PUBLIC_URL}/privacy" and server["op_tos_uri"] == f"{PUBLIC_URL}/terms"
    token = await hosted.connect("office")
    from tests.conftest import rpc

    init = await rpc(
        hosted.client,
        token,
        "initialize",
        {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}},
    )
    info = init.json()["result"]["serverInfo"]
    assert info["title"] == "IMAP Mail" and info["websiteUrl"] == PUBLIC_URL
    assert {icon["src"] for icon in info["icons"]} == {f"{PUBLIC_URL}/icon.png", f"{PUBLIC_URL}/icon.svg"}


async def test_local_mode_keeps_a_bare_root(harness: Harness) -> None:
    for path in ("/", "/privacy", "/terms", "/icon.png"):
        assert (await harness.client.get(path)).status_code == 404, path


async def test_addresses_outside_the_allowed_domains_are_refused_before_any_lookup(
    sandbox: Path, tmp_path: Path
) -> None:
    looked_up: list[str] = []
    names = Names()

    def lookup(host: str, port: int) -> Any:
        looked_up.append(host)
        return names.lookup(host, port)

    settings = replace(remote_settings(tmp_path), remote_domains=frozenset({DOMAIN}))
    async with remote_service(settings, lookup) as remote:
        from tests.conftest import start_login

        _, _, login_path, request_id = await start_login(remote.client)
        refused = await remote.submit(login_path, request_id, "jan@elsewhere.test", "whatever")
        assert refused.status_code == 400
        assert "This service opens only mailboxes at example.com" in refused.text
        assert looked_up == [] and remote.dns.mx_records == {}
        # An address in the list signs in as before.
        assert (await remote.sign_in("office")).status_code == 303


# --- retention and logs --------------------------------------------------------------------------------------


def test_old_records_are_deleted_and_sent_text_is_dropped(tmp_path: Path) -> None:
    store = Store(tmp_path / "state.sqlite3")
    now = time.time()
    old = now - (AUDIT_DAYS + 1) * 86400
    store.execute(
        "insert into proposals (id, account, kind, payload, summary, created_at, expires_at, result)"
        " values ('sent', 'a@example.com', 'send', ?, ?, ?, ?, '{}')",
        (json.dumps({"raw": "c2VjcmV0", "mailbox": "a@example.com"}), "Send from a to b\nText: secret words", now, now),
    )
    store.execute(
        "insert into proposals (id, account, kind, payload, summary, created_at, expires_at)"
        " values ('waiting', 'a@example.com', 'send', ?, ?, ?, ?)",
        (json.dumps({"raw": "d2FpdA=="}), "Send from a to c\nText: waiting", now, now + 3600),
    )
    store.execute(
        "insert into proposals (id, account, kind, payload, summary, created_at, expires_at)"
        " values ('old', 'a@example.com', 'move', '{}', 'Move', ?, ?)",
        (old, old),
    )
    store.execute(
        "insert into tool_calls (account, tool, ok, duration_ms, at) values ('a@example.com', 'mail_search', 1, 5, ?)",
        (old,),
    )
    store.execute(
        "insert into grants (id, account, client_id, password, created_at, revoked_at) values"
        " ('closed', 'a@example.com', 'c', '', ?, ?), ('live', 'a@example.com', 'c', 'x', ?, null)",
        (old, old, old),
    )
    store.execute(
        "insert into oauth_tokens (token_hash, kind, grant_id, client_id, scopes, expires_at)"
        " values ('h', 'refresh', 'closed', 'c', '[]', ?)",
        (now + 86400,),
    )
    pruned = prune(store, now)
    assert (pruned.previews, pruned.tool_calls, pruned.connections) == (1, 1, 1)
    sent = store.one("select payload, summary from proposals where id = 'sent'")
    assert sent is not None and "raw" not in json.loads(sent["payload"]) and sent["summary"] == "Send from a to b"
    waiting = store.one("select payload, summary from proposals where id = 'waiting'")
    assert waiting is not None and "raw" in json.loads(waiting["payload"]) and "Text: waiting" in waiting["summary"]
    assert [row["id"] for row in store.all("select id from grants")] == ["live"]


def test_the_log_goes_to_a_daily_file_kept_14_days(tmp_path: Path) -> None:
    root = logging.getLogger()
    saved = (list(root.handlers), root.level)
    try:
        setup_logging(tmp_path / "logs")
        files = [h for h in root.handlers if isinstance(h, logging.handlers.TimedRotatingFileHandler)]
        assert len(files) == 1 and files[0].backupCount == LOG_DAYS == 14
        assert files[0].when == "MIDNIGHT" and files[0].utc
        logging.getLogger("imap_mail_mcp.test").info("hello from the test")
        for handler in root.handlers:
            handler.flush()
        assert "hello from the test" in (tmp_path / "logs" / LOG_FILE).read_text()
    finally:
        for handler in list(root.handlers):
            root.removeHandler(handler)
            handler.close()
        for handler in saved[0]:
            root.addHandler(handler)
        root.setLevel(saved[1])


async def test_the_log_carries_no_password_token_or_mail_text(
    selfhosted: Remote, caplog: pytest.LogCaptureFixture
) -> None:
    remote = selfhosted
    caplog.set_level(logging.DEBUG)
    secret_text = f"Confidential body {uuid.uuid4().hex}"
    subject = f"Private subject {uuid.uuid4().hex[:8]}"
    token = await remote.connect("office")
    preview = structured(
        await remote.call(
            token, "mail_propose_send", {"to": ["shop@example.com"], "subject": subject, "body": secret_text}
        )
    )
    structured(await remote.call(token, "mail_apply", approval(preview)))
    logged = "\n".join(record.getMessage() for record in caplog.records)
    for leaked in (password("office"), token, secret_text, subject):
        assert leaked not in logged
    assert "applied send" in logged
