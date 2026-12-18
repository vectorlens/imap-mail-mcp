"""After `connector install`, `dovecot` and `start` on the systemd test server (plesk/test/systemd.sh): Claude's
sign-in and MCP calls against the installed service (127.0.0.1:8765, public URL https://mcp.example.com), with the
extension's own Python. Every person sees only their own mailbox (the page's default).

    docker exec -i <container> /opt/imap-mail-mcp/current/python/bin/python3 -I - < plesk/test/smoke.py
"""

import base64
import hashlib
import json
import re
import secrets
from urllib.parse import parse_qs, urlsplit

import httpx2

PUBLIC = "https://mcp.example.com"
REDIRECT = "https://claude.ai/api/mcp/auth_callback"
client = httpx2.Client(base_url="http://127.0.0.1:8765", headers={"X-Forwarded-Proto": "https"}, timeout=120)


def sign_in(email: str, password: str) -> httpx2.Response:
    registered = client.post("/register", json={"redirect_uris": [REDIRECT], "client_name": "Claude",
                                                "token_endpoint_auth_method": "none",
                                                "grant_types": ["authorization_code", "refresh_token"],
                                                "response_types": ["code"]}).json()
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    authorize = client.get("/authorize", params={
        "response_type": "code", "client_id": registered["client_id"], "redirect_uri": REDIRECT,
        "code_challenge": challenge, "code_challenge_method": "S256", "state": "s", "resource": f"{PUBLIC}/mcp"})
    login = authorize.headers["location"].removeprefix(PUBLIC)
    page = client.get(login).text
    csrf = re.search(r'name="csrf" value="([0-9a-f]+)"', page).group(1)  # type: ignore[union-attr]
    request_id = parse_qs(urlsplit(login).query)["request"][0]
    signed = client.post("/sign-in", data={"request": request_id, "csrf": csrf, "email": email, "password": password})
    if signed.status_code != 303:
        return signed
    code = parse_qs(urlsplit(signed.headers["location"]).query)["code"][0]
    return client.post("/token", data={"grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT,
                                       "client_id": registered["client_id"], "code_verifier": verifier,
                                       "resource": f"{PUBLIC}/mcp"})


def call(token: str, name: str, arguments: dict[str, object]) -> dict[str, object]:
    return rpc(token, name, arguments)["structuredContent"]  # type: ignore[return-value]


def rpc(token: str, name: str, arguments: dict[str, object]) -> dict[str, object]:
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream",
               "MCP-Protocol-Version": "2025-11-25"}
    client.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "smoke", "version": "1"}}})
    response = client.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                                          "params": {"name": name, "arguments": arguments}})
    result: dict[str, object] = response.json()["result"]
    assert not result.get("isError"), result
    return result


wrong = sign_in("zoe.adams@example.com", "not-the-password")
assert wrong.status_code == 401, wrong.status_code
print("wrong password: 401")

signed = sign_in("zoe.adams@example.com", "Zoe-Sandbox-1")
assert signed.status_code == 200, signed.text
zoe = str(signed.json()["access_token"])
listed = call(zoe, "mail_list_mailboxes", {})
addresses = [mailbox["address"] for mailbox in listed["mailboxes"]]  # type: ignore[attr-defined]
assert addresses == ["zoe.adams@example.com"], addresses
print("zoe.adams sees:", addresses)
found = call(zoe, "mail_search", {"limit": 3})
print("search:", len(found["messages"]), "messages")  # type: ignore[arg-type]
# The attachment reader: a separate process without the service's secrets, inside the hardened unit.
with_files = call(zoe, "mail_search", {"with_attachments": True, "limit": 20})["messages"]
read = None
for message in with_files:  # type: ignore[attr-defined]
    detail = call(zoe, "mail_get_message", {"message_id": message["id"]})
    for attachment in detail.get("attachment_parts", []):  # type: ignore[attr-defined]
        if str(attachment.get("filename") or "").lower().endswith((".pdf", ".docx", ".xlsx", ".csv", ".txt")):
            read = rpc(zoe, "mail_get_attachment", {"message_id": message["id"], "part": attachment["part"]})
            print("attachment:", attachment["filename"], "->", len(str(read["content"])), "chars")
            break
    if read:
        break
assert read, "no readable attachment in the seeded mailbox"
draft = call(zoe, "mail_create_draft", {"to": ["someone@example.net"], "subject": "Plesk test draft", "body": "Text"})
print("draft:", draft["folder"], draft["mailbox"])
print(json.dumps({"ok": True}))
