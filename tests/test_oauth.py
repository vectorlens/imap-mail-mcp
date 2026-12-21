"""Discovery and sign-in as Claude does them: protected-resource metadata, authorization-server metadata, dynamic
registration or a Client ID Metadata Document, PKCE, the sign-in page, token refresh."""

import json
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest
from mcp.client.auth import OAuthClientProvider
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.auth import AuthorizationCodeResult, OAuthClientInformationFull, OAuthClientMetadata, OAuthToken

from imap_mail_mcp.app import build_app
from imap_mail_mcp.config import Endpoint
from tests.conftest import (
    PUBLIC_URL,
    REDIRECT,
    TEAM,
    Harness,
    access_file,
    csrf_of,
    make_settings,
    password,
    pkce,
    register,
    start_login,
    submit_login,
)

pytestmark = pytest.mark.anyio
CLAUDE_CIMD = "https://claude.ai/oauth/mcp-oauth-client-metadata"


async def test_discovery_metadata(harness: Harness) -> None:
    unauthorized = await harness.client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        headers={"Accept": "application/json, text/event-stream"},
    )
    assert unauthorized.status_code == 401
    challenge = unauthorized.headers["www-authenticate"]
    assert f"{PUBLIC_URL}/.well-known/oauth-protected-resource/mcp" in challenge

    resource = (await harness.client.get("/.well-known/oauth-protected-resource/mcp")).json()
    assert resource["resource"] == f"{PUBLIC_URL}/mcp"
    assert resource["authorization_servers"] == [PUBLIC_URL]

    server = (await harness.client.get("/.well-known/oauth-authorization-server")).json()
    assert server["issuer"] == PUBLIC_URL
    assert server["authorization_endpoint"] == f"{PUBLIC_URL}/authorize"
    assert server["token_endpoint"] == f"{PUBLIC_URL}/token"
    assert server["registration_endpoint"] == f"{PUBLIC_URL}/register"
    assert "S256" in server["code_challenge_methods_supported"]
    assert server["client_id_metadata_document_supported"] is True
    assert server["authorization_response_iss_parameter_supported"] is True


class MemoryTokens:
    def __init__(self) -> None:
        self.tokens: OAuthToken | None = None
        self.client: OAuthClientInformationFull | None = None

    async def get_tokens(self) -> OAuthToken | None:
        return self.tokens

    async def set_tokens(self, tokens: OAuthToken) -> None:
        self.tokens = tokens

    async def get_client_info(self) -> OAuthClientInformationFull | None:
        return self.client

    async def set_client_info(self, client_info: OAuthClientInformationFull) -> None:
        self.client = client_info


async def test_sdk_client_signs_in_and_uses_tools(harness: Harness) -> None:
    """The MCP SDK's own OAuth client walks the whole flow; the person's part is the sign-in page."""
    browser = harness.client
    landed: dict[str, str] = {}

    async def open_browser(url: str) -> None:
        authorize = await browser.get(url.removeprefix(PUBLIC_URL))
        assert authorize.status_code == 302, authorize.text
        login_path = authorize.headers["location"].removeprefix(PUBLIC_URL)
        request_id = parse_qs(urlsplit(login_path).query)["request"][0]
        page = await browser.get(login_path)
        assert "Sign in" in page.text
        signed = await submit_login(browser, login_path, request_id, "support@example.com", password("support"))
        assert signed.status_code == 303, signed.text
        landed.update({key: values[0] for key, values in parse_qs(urlsplit(signed.headers["location"]).query).items()})

    async def callback() -> AuthorizationCodeResult:
        return AuthorizationCodeResult(code=landed["code"], state=landed.get("state"), iss=landed.get("iss"))

    auth = OAuthClientProvider(
        server_url=f"{PUBLIC_URL}/mcp",
        client_metadata=OAuthClientMetadata(
            client_name="Claude",
            redirect_uris=[REDIRECT],  # type: ignore[list-item]
            grant_types=["authorization_code", "refresh_token"],
            response_types=["code"],
            token_endpoint_auth_method="none",
        ),
        storage=MemoryTokens(),
        redirect_handler=open_browser,
        callback_handler=callback,
    )
    transport = httpx2.ASGITransport(app=harness.app)
    async with (
        httpx2.AsyncClient(transport=transport, base_url=PUBLIC_URL, auth=auth, timeout=60) as http,
        streamable_http_client(f"{PUBLIC_URL}/mcp", http_client=http) as (read, write),
        ClientSession(read, write) as session,
    ):
        await session.initialize()
        tools = {tool.name: tool for tool in (await session.list_tools()).tools}
        assert len(tools) == 14
        assert tools["mail_search"].annotations is not None and tools["mail_search"].annotations.read_only_hint
        assert tools["mail_apply"].annotations is not None and tools["mail_apply"].annotations.destructive_hint
        assert "permanent" not in tools["mail_propose_delete"].input_schema["properties"]
        prompts = {prompt.name for prompt in (await session.list_prompts()).prompts}
        assert {"mail_review", "reply", "find_invoices", "clean_up"} <= prompts
        listed = await session.call_tool("mail_list_mailboxes", {})
        assert listed.structured_content is not None
        assert [m["address"] for m in listed.structured_content["mailboxes"]] == [
            "office@example.com",
            "shop@example.com",
            "support@example.com",
        ]


async def test_refresh_rotates_and_old_tokens_stop(harness: Harness) -> None:
    client_id, verifier, login_path, request_id = await start_login(harness.client)
    signed = await submit_login(harness.client, login_path, request_id, "zoe.adams", password("zoe.adams"))
    code = parse_qs(urlsplit(signed.headers["location"]).query)["code"][0]
    first = (
        await harness.client.post(
            "/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": REDIRECT,
                "client_id": client_id,
                "code_verifier": verifier,
                "resource": f"{PUBLIC_URL}/mcp",
            },
        )
    ).json()
    reused = await harness.client.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": REDIRECT,
            "client_id": client_id,
            "code_verifier": verifier,
        },
    )
    assert reused.status_code == 400

    refreshed = await harness.client.post(
        "/token", data={"grant_type": "refresh_token", "refresh_token": first["refresh_token"], "client_id": client_id}
    )
    assert refreshed.status_code == 200, refreshed.text
    second = refreshed.json()
    assert second["access_token"] != first["access_token"]
    replay = await harness.client.post(
        "/token", data={"grant_type": "refresh_token", "refresh_token": first["refresh_token"], "client_id": client_id}
    )
    assert replay.status_code == 400

    old = await harness.client.post(
        "/mcp",
        headers={"Authorization": f"Bearer {first['access_token']}"},
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
    )
    assert old.status_code == 401
    assert (await harness.call(second["access_token"], "mail_list_mailboxes"))["structuredContent"]["account"] == (
        "zoe.adams@example.com"
    )


async def test_only_claude_and_local_clients_register(harness: Harness) -> None:
    evil = await register(harness.client, "https://evil.example/callback")
    assert evil.status_code == 400 and evil.json()["error"] == "invalid_redirect_uri"
    assert (await register(harness.client, "http://localhost:33418/callback")).status_code == 201
    assert (await register(harness.client, "https://claude.com/api/mcp/auth_callback")).status_code == 201


WRONG = "Wrong e-mail or password."


async def test_wrong_password_foreign_address_and_no_access(harness: Harness) -> None:
    _, _, login_path, request_id = await start_login(harness.client)
    wrong = await submit_login(harness.client, login_path, request_id, "zoe.adams@example.com", "nie-to-haslo")
    assert wrong.status_code == 401 and WRONG in wrong.text
    foreign = await submit_login(harness.client, login_path, request_id, "jan@gmail.com", "x")
    assert foreign.status_code == 401 and WRONG in foreign.text
    # shop@ is a real mailbox with a valid password, but no account entry in the access file: the same answer as a
    # wrong password, so the page does not tell which accounts exist or have access.
    outside = await submit_login(harness.client, login_path, request_id, "shop@example.com", password("shop"))
    assert outside.status_code == 401 and WRONG in outside.text
    assert outside.text.replace("shop@example.com", "?") == wrong.text.replace("zoe.adams@example.com", "?")
    # The same request still works after the failures.
    ok = await submit_login(harness.client, login_path, request_id, "zoe.adams", password("zoe.adams"))
    assert ok.status_code == 303


async def test_public_pages_say_nothing_about_the_service(harness: Harness) -> None:
    """The internet sees a bare sign-in screen: apart from the product name in the header, no mention of mailboxes,
    Claude, Thunderbird or the domain."""
    assert (await harness.client.get("/")).status_code == 404
    assert (await harness.client.post("/disconnect")).status_code in (404, 405)
    _, _, login_path, request_id = await start_login(harness.client)
    login = await harness.client.get(login_path)
    wrong = await submit_login(harness.client, login_path, request_id, "jan@gmail.com", "x")
    expired = await harness.client.get("/sign-in?request=nieznany")
    for shown in (login, wrong, expired):
        text = shown.text.lower()
        assert not any(word in text for word in ("claude", "poczt", "thunderbird", "example.com", "skrzyn")), text
        assert "set-cookie" not in shown.headers


async def test_sign_in_page_loads_its_font_from_the_connector(harness: Harness) -> None:
    _, _, login_path, _ = await start_login(harness.client)
    page = await harness.client.get(login_path)
    assert 'url("/manrope.ttf")' in page.text and "font-src 'self'" in page.headers["content-security-policy"]
    font = await harness.client.get("/manrope.ttf")
    assert (
        font.status_code == 200
        and font.headers["content-type"] == "font/ttf"
        and font.content[:4] == b"\x00\x01\x00\x00"
    )


async def test_accounts_without_access_never_reach_the_mail_server(sandbox: Path, tmp_path: Path) -> None:
    """With Dovecot unreachable, an account in the access file gets "the mail server does not answer", because its
    password is checked there. Any other account, and a password with a line break, is refused without asking, as
    slowly as a wrong password."""

    from imap_mail_mcp.accounts import FAILURE_DELAY
    from tests.conftest import ACCESS, copy_userdb

    settings = make_settings(tmp_path, copy_userdb(sandbox, tmp_path), imap=Endpoint("127.0.0.1", 1, "none"))
    access_file(settings).write_text(ACCESS)
    app = build_app(settings, edition=TEAM)
    transport = httpx2.ASGITransport(app=app, client=("198.51.100.4", 50000))
    async with (
        app.router.lifespan_context(app),
        httpx2.AsyncClient(transport=transport, base_url=PUBLIC_URL, timeout=60) as client,
    ):
        _, _, login_path, request_id = await start_login(client)
        asked = await submit_login(client, login_path, request_id, "support", "cokolwiek")
        assert asked.status_code == 503 and "Sign-in is unavailable right now" in asked.text
        for email, secret in (
            ("shop", password("shop")),
            ("anyone@example.com", "x"),
            ("support*imap-mail-mcp@example.com", "x"),
            ("support", 'x"\r\nb LOGIN "support@example.com*imap-mail-mcp" "y'),
        ):
            started = time.monotonic()
            refused = await submit_login(client, login_path, request_id, email, secret)
            assert refused.status_code == 401 and WRONG in refused.text, (email, refused.text)
            assert time.monotonic() - started >= FAILURE_DELAY


async def test_refused_accounts_count_towards_the_limit(harness: Harness) -> None:
    """An account outside the access file is limited after the same number of tries as one with a wrong password."""
    _, _, login_path, request_id = await start_login(harness.client)
    for _ in range(5):
        failed = await submit_login(harness.client, login_path, request_id, "unknown@example.com", "zgadywane")
        assert failed.status_code == 401
    limited = await submit_login(harness.client, login_path, request_id, "unknown@example.com", "zgadywane")
    assert limited.status_code == 429 and "Too many failed attempts" in limited.text


async def test_sign_in_attempts_are_limited(harness: Harness) -> None:
    _, _, login_path, request_id = await start_login(harness.client)
    for _ in range(5):
        failed = await submit_login(harness.client, login_path, request_id, "support@example.com", "zgadywane")
        assert failed.status_code == 401
    limited = await submit_login(harness.client, login_path, request_id, "support@example.com", password("support"))
    assert limited.status_code == 429 and "Too many failed attempts" in limited.text


async def test_the_same_sign_in_sent_twice_says_it_worked(harness: Harness) -> None:
    """A double click, or a password manager that submits the form on its own: the second send is told the sign-in
    went through instead of "the link expired", and makes no second connection."""
    _, _, login_path, request_id = await start_login(harness.client)
    page = await harness.client.get(login_path)
    form = {
        "request": request_id,
        "csrf": csrf_of(page.text),
        "email": "support@example.com",
        "password": password("support"),
    }
    assert (await harness.client.post("/sign-in", data=form)).status_code == 303
    again = await harness.client.post("/sign-in", data=form)
    assert again.status_code == 200 and "Signed in" in again.text
    reopened = await harness.client.get(login_path)
    assert reopened.status_code == 200 and "Signed in" in reopened.text
    assert len(harness.app.state.accounts.live_grants("support@example.com")) == 1
    unknown = await harness.client.get("/sign-in?request=nieznany")
    assert unknown.status_code == 400 and "Link expired" in unknown.text


async def test_cancel_returns_access_denied(harness: Harness) -> None:
    _, _, login_path, request_id = await start_login(harness.client)
    page = await harness.client.get(login_path)
    from tests.conftest import csrf_of

    cancelled = await harness.client.post("/sign-in/cancel", data={"request": request_id, "csrf": csrf_of(page.text)})
    assert cancelled.status_code == 303
    assert parse_qs(urlsplit(cancelled.headers["location"]).query)["error"] == ["access_denied"]


def claude_metadata(redirects: list[str]) -> dict[str, Any]:
    """The shape of Claude's Client ID Metadata Document."""
    return {
        "client_id": CLAUDE_CIMD,
        "client_name": "Claude",
        "client_uri": "https://claude.ai",
        "redirect_uris": redirects,
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
    }


@pytest.mark.parametrize(
    ("redirects", "accepted"),
    [
        (["https://claude.ai/api/mcp/auth_callback", "https://claude.com/api/mcp/auth_callback"], True),
        (["https://evil.example/callback"], False),
    ],
)
async def test_client_id_metadata_document(sandbox: Path, tmp_path: Path, redirects: list[str], accepted: bool) -> None:
    """Claude names itself with a metadata URL instead of registering; the document is fetched from its host."""
    from tests.conftest import ACCESS, copy_userdb

    def serve(request: httpx2.Request) -> httpx2.Response:
        assert request.headers["host"] == "claude.ai" and request.url.path == "/oauth/mcp-oauth-client-metadata"
        return httpx2.Response(
            200, content=json.dumps(claude_metadata(redirects)), headers={"Cache-Control": "max-age=600"}
        )

    async def resolve(host: str) -> list[str]:
        return ["160.79.104.10"]

    userdb = copy_userdb(sandbox, tmp_path)
    settings = make_settings(tmp_path, userdb)
    access_file(settings).write_text(ACCESS)
    app = build_app(
        settings, http=httpx2.AsyncClient(transport=httpx2.MockTransport(serve)), resolver=resolve, edition=TEAM
    )
    async with (
        app.router.lifespan_context(app),
        httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url=PUBLIC_URL) as client,
    ):
        _, challenge = pkce()
        authorize = await client.get(
            "/authorize",
            params={
                "response_type": "code",
                "client_id": CLAUDE_CIMD,
                "redirect_uri": redirects[0],
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "state": "s",
                "resource": f"{PUBLIC_URL}/mcp",
            },
        )
        if accepted:
            assert authorize.status_code == 302, authorize.text
            assert authorize.headers["location"].startswith(f"{PUBLIC_URL}/sign-in?request=")
            page = await client.get(authorize.headers["location"].removeprefix(PUBLIC_URL))
            assert "Sign in" in page.text
        else:
            assert authorize.status_code == 400


@pytest.mark.parametrize(
    "client_id",
    [
        "https://evil.example/oauth/mcp-oauth-client-metadata",
        "https://claude.ai.evil.example/oauth/mcp-oauth-client-metadata",
        "https://claude.ai:8443/oauth/mcp-oauth-client-metadata",
        "https://claude.ai:99999/oauth/mcp-oauth-client-metadata",
    ],
)
async def test_metadata_documents_only_from_claude(sandbox: Path, tmp_path: Path, client_id: str) -> None:
    """/authorize is open to anyone; naming a metadata URL elsewhere must not make the server fetch it (SSRF)."""
    from tests.conftest import ACCESS, copy_userdb

    fetched: list[str] = []

    def serve(request: httpx2.Request) -> httpx2.Response:
        fetched.append(str(request.url))
        return httpx2.Response(500)

    async def resolve(host: str) -> list[str]:
        fetched.append(host)
        return ["160.79.104.10"]

    settings = make_settings(tmp_path, copy_userdb(sandbox, tmp_path))
    access_file(settings).write_text(ACCESS)
    app = build_app(
        settings, http=httpx2.AsyncClient(transport=httpx2.MockTransport(serve)), resolver=resolve, edition=TEAM
    )
    async with (
        app.router.lifespan_context(app),
        httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url=PUBLIC_URL) as client,
    ):
        _, challenge = pkce()
        authorize = await client.get(
            "/authorize",
            params={
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": REDIRECT,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "state": "s",
            },
        )
    assert authorize.status_code == 400
    assert fetched == []
