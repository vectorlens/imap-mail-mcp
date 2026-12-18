"""After deploy/install.sh and deploy/dovecot-master.sh on the rehearsal server: Claude's sign-in and a few tools
against the installed service (127.0.0.1:8765, public URL https://mcp.example.com), with the app's own Python.

    docker exec -i mailmcp-rehearsal podman exec -i imap-mail-mcp python - < sandbox/rehearsal/smoke.py
"""

import base64
import hashlib
import json
import re
import secrets
import sys
from urllib.parse import parse_qs, urlsplit

import httpx2

PUBLIC = "https://mcp.example.com"
REDIRECT = "https://claude.ai/api/mcp/auth_callback"
client = httpx2.Client(base_url="http://127.0.0.1:8765", headers={"X-Forwarded-Proto": "https"}, timeout=120)


def local(url: str) -> str:
    return url.removeprefix(PUBLIC)


def sign_in(email: str, password: str) -> str:
    registered = client.post("/register", json={"redirect_uris": [REDIRECT], "client_name": "Claude",
                                                "token_endpoint_auth_method": "none",
                                                "grant_types": ["authorization_code", "refresh_token"],
                                                "response_types": ["code"]}).json()
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    authorize = client.get("/authorize", params={
        "response_type": "code", "client_id": registered["client_id"], "redirect_uri": REDIRECT,
        "code_challenge": challenge, "code_challenge_method": "S256", "state": "s", "resource": f"{PUBLIC}/mcp"})
    login = local(authorize.headers["location"])
    page = client.get(login).text
    csrf = re.search(r'name="csrf" value="([0-9a-f]+)"', page).group(1)  # type: ignore[union-attr]
    request_id = parse_qs(urlsplit(login).query)["request"][0]
    signed = client.post("/sign-in", data={"request": request_id, "csrf": csrf, "email": email, "password": password})
    assert signed.status_code == 303, signed.text[:500]
    code = parse_qs(urlsplit(signed.headers["location"]).query)["code"][0]
    token = client.post("/token", data={"grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT,
                                        "client_id": registered["client_id"], "code_verifier": verifier,
                                        "resource": f"{PUBLIC}/mcp"})
    assert token.status_code == 200, token.text
    return str(token.json()["access_token"])


def call(token: str, name: str, arguments: dict[str, object]) -> dict[str, object]:
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream",
               "MCP-Protocol-Version": "2025-11-25"}
    client.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "smoke", "version": "1"}}})
    response = client.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                                          "params": {"name": name, "arguments": arguments}})
    result: dict[str, object] = response.json()["result"]
    assert not result.get("isError"), result
    return result["structuredContent"]  # type: ignore[return-value]


zoe = sign_in("zoe.adams@example.com", "Zoe-Sandbox-1")
mailboxes = call(zoe, "mail_list_mailboxes", {})["mailboxes"]
print("zoe.adams: mailboxes", len(mailboxes))  # type: ignore[arg-type]
found = call(zoe, "mail_search", {"subject": "Order WEB/2026/4471"})
print("search:", [m["subject"] for m in found["messages"]][:3])  # type: ignore[index]
support = sign_in("support@example.com", "Support-Sandbox-1")
preview = call(support, "mail_propose_send", {"mailbox": "shop", "to": ["office@example.com"],
                                              "subject": "Deployment rehearsal", "body": "A test message from the connector."})
print("preview:", preview["summary"])
print("send:", call(support, "mail_apply", {"proposal_id": preview["proposal_id"]})["summary"])
draft = call(support, "mail_create_draft", {"mailbox": "support", "to": ["klient@odbiorca.test"],
                                            "subject": "Test draft", "body": "Text"})
print("draft:", draft["folder"], draft["mailbox"])
print(json.dumps({"ok": True}))
sys.exit(0)
