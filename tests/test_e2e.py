"""The connector as deployed: its own container behind nginx with TLS (Plesk's layout and the same additional
directives as deploy/), the mailbox list read-only from Plesk's userdb. Claude's path end to end over HTTPS, the
official MCP Inspector listing the tools, and what anyone else on the internet can reach.

The sandbox's nginx takes the client's address from the X-Test-Client-IP header, so a test can come from Claude's
servers (Anthropic's outbound range) or from anywhere else."""

import json
import os
import secrets
import shutil
import ssl
import subprocess
import time
from collections.abc import Iterator
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest
from mcp.client.auth import OAuthClientProvider
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.auth import AuthorizationCodeResult, OAuthClientMetadata

from tests.conftest import REDIRECT, SANDBOX, call_tool, compose, csrf_of, password, structured
from tests.test_oauth import MemoryTokens

pytestmark = pytest.mark.anyio
URL = "https://localhost:8443"
CA = SANDBOX / ".state" / "certs" / "ca.pem"
INSPECTOR = "@modelcontextprotocol/inspector@2.15.0"
CLAUDE = {"X-Test-Client-IP": "160.79.106.10"}


async def as_claude(request: httpx2.Request) -> None:
    """Also on the OAuth client's own requests (discovery, registration, token), which skip the client's headers."""
    request.headers.update(CLAUDE)


def somebody() -> dict[str, str]:
    """An address of its own for each test (198.18.0.0/15), so per-address rate limits do not carry over."""
    return {
        "X-Test-Client-IP": f"198.{18 + secrets.randbelow(2)}.{secrets.randbelow(256)}.{secrets.randbelow(254) + 1}"
    }


@pytest.fixture(scope="module")
def deployed(sandbox: Any) -> Iterator[ssl.SSLContext]:
    subprocess.run([str(SANDBOX / "certs.sh")], check=True)
    # Only the connector and nginx: recreating the mail server would drop the passwords set by the reset.
    compose("up", "-d", "--build", "--no-deps", "app", "nginx", timeout=900)
    context = ssl.create_default_context(cafile=str(CA))
    deadline = time.monotonic() + 90
    while True:
        try:
            if httpx2.post(f"{URL}/mcp", headers=CLAUDE, verify=context, timeout=3).status_code == 401:
                break
        except httpx2.HTTPError:
            pass
        if time.monotonic() > deadline:
            raise RuntimeError(compose("logs", "app", "nginx", check=False).stdout[-3000:])
        time.sleep(1)
    yield context


async def test_discovery_over_https_through_nginx(deployed: ssl.SSLContext) -> None:
    async with httpx2.AsyncClient(base_url=URL, verify=deployed) as client:
        assert (await client.get("/.well-known/acme-challenge/x")).text == "acme\n"
        unauthorized = await client.post(
            "/mcp", headers=CLAUDE, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        )
        assert unauthorized.status_code == 401
        assert f"{URL}/.well-known/oauth-protected-resource/mcp" in unauthorized.headers["www-authenticate"]
        resource = (await client.get("/.well-known/oauth-protected-resource/mcp")).json()
        assert resource["resource"] == f"{URL}/mcp"
        server = (await client.get("/.well-known/oauth-authorization-server")).json()
        assert server["token_endpoint"] == f"{URL}/token"
        assert (await client.get("/")).status_code == 404
        expired = await client.get("/sign-in?request=nieznany")
        assert expired.headers["content-security-policy"].startswith("default-src 'none'")


async def sign_in(deployed: ssl.SSLContext, user: str) -> tuple[str, MemoryTokens]:
    """Claude's sign-in through the deployed server; returns an access token."""
    landed: dict[str, str] = {}
    async with httpx2.AsyncClient(base_url=URL, verify=deployed) as browser:

        async def open_browser(url: str) -> None:
            authorize = await browser.get(url)
            login = authorize.headers["location"]
            request_id = parse_qs(urlsplit(login).query)["request"][0]
            page = await browser.get(login)
            signed = await browser.post(
                "/sign-in",
                data={
                    "request": request_id,
                    "csrf": csrf_of(page.text),
                    "email": f"{user}@example.com",
                    "password": password(user),
                },
            )
            assert signed.status_code == 303, signed.text
            assert "set-cookie" not in signed.headers
            landed.update({k: v[0] for k, v in parse_qs(urlsplit(signed.headers["location"]).query).items()})

        async def callback() -> AuthorizationCodeResult:
            return AuthorizationCodeResult(code=landed["code"], state=landed.get("state"), iss=landed.get("iss"))

        storage = MemoryTokens()
        auth = OAuthClientProvider(
            server_url=f"{URL}/mcp",
            client_metadata=OAuthClientMetadata(
                client_name="Claude",
                redirect_uris=[REDIRECT],  # type: ignore[list-item]
                grant_types=["authorization_code", "refresh_token"],
                response_types=["code"],
                token_endpoint_auth_method="none",
            ),
            storage=storage,
            redirect_handler=open_browser,
            callback_handler=callback,
        )
        async with (
            httpx2.AsyncClient(verify=deployed, auth=auth, timeout=60, event_hooks={"request": [as_claude]}) as http,
            streamable_http_client(f"{URL}/mcp", http_client=http) as (read, write),
            ClientSession(read, write) as session,
        ):
            await session.initialize()
            listed = await session.call_tool("mail_list_mailboxes", {})
            assert listed.structured_content is not None, listed
            assert listed.structured_content["account"] == f"{user}@example.com"
    assert storage.tokens is not None
    return storage.tokens.access_token, storage


async def test_claude_sign_in_and_search_over_https(deployed: ssl.SSLContext) -> None:
    token, _ = await sign_in(deployed, "support")
    async with httpx2.AsyncClient(base_url=URL, verify=deployed, headers=CLAUDE, timeout=60) as claude:
        found = structured(await call_tool(claude, token, "mail_search", {"subject": "Complaint about order 70412"}))
    assert found["messages"][0]["mailbox"] == "support@example.com"


@pytest.mark.skipif(shutil.which("npx") is None, reason="MCP Inspector needs Node.js")
async def test_mcp_inspector_lists_the_tools(deployed: ssl.SSLContext) -> None:
    token, _ = await sign_in(deployed, "zoe.adams")
    env = {**os.environ, "NODE_EXTRA_CA_CERTS": str(CA)}
    base = [
        "npx",
        "-y",
        INSPECTOR,
        "--cli",
        f"{URL}/mcp",
        "--transport",
        "http",
        "--header",
        f"Authorization: Bearer {token}",
        "--header",
        f"X-Test-Client-IP: {CLAUDE['X-Test-Client-IP']}",
    ]
    listed = subprocess.run([*base, "--method", "tools/list"], env=env, capture_output=True, text=True, timeout=300)
    assert listed.returncode == 0, listed.stderr[-2000:]
    tools = {tool["name"] for tool in json.loads(listed.stdout)["tools"]}
    assert {"mail_search", "mail_get_message", "mail_create_draft", "mail_apply", "mail_send_feedback"} <= tools
    called = subprocess.run(
        [*base, "--method", "tools/call", "--tool-name", "mail_list_mailboxes"],
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert called.returncode == 0, called.stderr[-2000:]
    assert "zoe.adams@example.com" in called.stdout


async def test_only_claudes_servers_reach_the_api(deployed: ssl.SSLContext) -> None:
    async with httpx2.AsyncClient(base_url=URL, verify=deployed, headers=somebody()) as client:
        for path in ("/mcp", "/token", "/register", "/revoke"):
            assert (await client.post(path, json={})).status_code == 403, path
            assert (await client.post(path, json={}, headers=CLAUDE)).status_code in (400, 401), path
        for path in ("/health", "/plesk-stat/webstat/", "/webstat-ssl/", "/.env", "/mcp/", "/docs", "/sign-in/x"):
            assert (await client.get(path)).status_code == 404, path
        assert (await client.request("PUT", "/sign-in")).status_code == 403
        assert (await client.get("/")).status_code == 404
        discovery = await client.get("/.well-known/oauth-authorization-server")
        assert discovery.status_code == 200
        assert discovery.headers["strict-transport-security"] == "max-age=31536000"
        assert (await client.get("/.well-known/oauth-protected-resource/mcp")).status_code == 200
        # The administrator's approval link reaches the connector (which refuses a link without a signature).
        assert (await client.get("/approve")).status_code == 400


async def test_browser_pages_are_limited_per_address(deployed: ssl.SSLContext) -> None:
    async with httpx2.AsyncClient(base_url=URL, verify=deployed, headers=somebody()) as client:
        codes = [(await client.get("/.well-known/oauth-protected-resource/mcp")).status_code for _ in range(40)]
    assert codes[:30] == [200] * 30 and 429 in codes
    async with httpx2.AsyncClient(base_url=URL, verify=deployed, headers=somebody()) as other:
        assert (await other.get("/.well-known/oauth-protected-resource/mcp")).status_code == 200


async def test_service_memory_is_private_and_attachments_still_read(deployed: ssl.SSLContext) -> None:
    """The attachment reader runs as the service's user; the service is not readable to it (nor to anything else
    running in the container), and reading attachments works that way."""
    peek = compose("exec", "-T", "app", "cat", "/proc/1/environ", check=False)
    assert peek.returncode != 0 and "MAILMCP_MASTER_PASSWORD" not in peek.stdout
    token, _ = await sign_in(deployed, "zoe.adams")
    async with httpx2.AsyncClient(base_url=URL, verify=deployed, headers=CLAUDE, timeout=60) as claude:
        found = structured(await call_tool(claude, token, "mail_search", {"subject": "INV-58213"}))
        invoice = found["messages"][0]
        pdf = await call_tool(claude, token, "mail_get_attachment", {"message_id": invoice["id"], "part": "2"})
    assert "total due 4,870.25 EUR" in " ".join(item.get("text", "") for item in pdf["content"])


async def test_upload_links_reach_the_connector_with_bodies_up_to_26_mb(deployed: ssl.SSLContext) -> None:
    """The sandbox runs the community edition, so the connector itself answers an upload link with 404: plain text,
    where nginx's own refusals are HTML."""
    link = "/upload/" + "a" * 43
    async with httpx2.AsyncClient(base_url=URL, verify=deployed, headers=somebody(), timeout=60) as client:
        for method in ("GET", "POST", "DELETE"):
            path = link + ("/0123456789abcdef" if method == "DELETE" else "")
            answer = await client.request(method, path, content=b"x" if method == "POST" else None)
            assert answer.status_code == 404 and "nginx" not in answer.text, method
        assert (await client.request("PUT", link)).status_code == 403
        assert (await client.get("/upload/short")).status_code == 404
        too_big = await client.post(link, content=b"x" * (27 * 1024 * 1024))
        assert too_big.status_code == 413 and "nginx" in too_big.text
