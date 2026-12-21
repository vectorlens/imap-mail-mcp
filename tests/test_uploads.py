"""Files from outside the mailbox: the upload link and files attached in ChatGPT (team edition), in local and remote
mode, and what the community edition says instead."""

import os
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

import httpx2
import pytest

from imap_mail_mcp.app import build_app
from imap_mail_mcp.crypto import SecretBox
from imap_mail_mcp.edition import COMMUNITY
from imap_mail_mcp.ee.uploads import BYTES_PER_LINK, FILES_PER_LINK, Uploads
from imap_mail_mcp.files import UploadDeps
from imap_mail_mcp.mail import MailError
from imap_mail_mcp.store import Store
from tests.conftest import (
    ACCESS,
    PUBLIC_URL,
    TEAM,
    Harness,
    access_file,
    approval,
    copy_userdb,
    error_text,
    mailpit_raw,
    make_settings,
    structured,
    wait_for_mailpit,
)
from tests.test_remote import FakeDns, Names, Remote, no_public_web, remote_settings
from tests.test_writing import fetch, unique

pytestmark = pytest.mark.anyio
PDF = b"%PDF-1.4\n" + os.urandom(3000)
CHAT_FILE = "https://files.oaiusercontent.com/file-abc123?se=2027&sig=x"


def path(url: str) -> str:
    return urlsplit(url).path


async def upload(
    client: httpx2.AsyncClient, url: str, name: str, data: bytes, mime: str = "application/pdf"
) -> httpx2.Response:
    return await client.post(path(url), content=data, headers={"X-File-Name": quote(name), "Content-Type": mime})


async def build(sandbox: Path, tmp_path: Path, **options: Any) -> AsyncIterator[Harness]:
    userdb = copy_userdb(sandbox, tmp_path)
    settings = make_settings(tmp_path, userdb)
    access_file(settings).write_text(ACCESS, encoding="utf-8")
    app = build_app(settings, **options)
    async with app.router.lifespan_context(app):
        transport = httpx2.ASGITransport(app=app, client=("203.0.113.7", 50000))
        async with httpx2.AsyncClient(transport=transport, base_url=PUBLIC_URL, timeout=120) as client:
            yield Harness(client, settings, access_file(settings), userdb, app)


# --- the upload link ------------------------------------------------------------------------------------------


async def test_files_uploaded_through_the_link_go_into_the_draft(harness: Harness, imap: Any) -> None:
    token = await harness.connect("zoe.adams")
    link = structured(await harness.call(token, "mail_get_upload_link"))
    assert link["url"].startswith(f"{PUBLIC_URL}/upload/") and link["files"] == []
    assert "Nothing uploaded yet" in link["note"]

    page = await harness.client.get(path(link["url"]))
    assert page.status_code == 200 and "zoe.adams@example.com" in page.text
    assert "connect-src 'self'" in page.headers["content-security-policy"]
    assert "noindex" in page.headers["x-robots-tag"]

    uploaded = await upload(harness.client, link["url"], "Oferta – 2027.pdf", PDF)
    assert uploaded.status_code == 200, uploaded.text
    assert [(item["name"], item["size"]) for item in uploaded.json()["files"]] == [("Oferta – 2027.pdf", len(PDF))]
    listed = structured(await harness.call(token, "mail_get_upload_link", {"upload_id": link["upload_id"]}))
    assert listed["url"] == link["url"]
    assert listed["files"] == [{"name": "Oferta – 2027.pdf", "type": "application/pdf", "size": len(PDF)}]

    subject = unique("Oferta z załącznikiem")
    draft = structured(
        await harness.call(
            token,
            "mail_create_draft",
            {
                "to": ["jan@odbiorca.test"],
                "subject": subject,
                "body": "W załączniku oferta.",
                "upload_id": link["upload_id"],
            },
        )
    )
    assert draft["attachments"] == ["Oferta – 2027.pdf"]
    [(_, message)] = fetch(imap, "zoe.adams", "INBOX.Drafts", ["SUBJECT", subject])
    [part] = list(message.iter_attachments())
    assert part.get_filename() == "Oferta – 2027.pdf" and part.get_content_type() == "application/pdf"
    assert part.get_payload(decode=True) == PDF


async def test_a_sent_message_carries_the_uploaded_files_and_the_approval_names_them(harness: Harness) -> None:
    token = await harness.connect("zoe.adams")
    link = structured(await harness.call(token, "mail_get_upload_link"))
    await upload(harness.client, link["url"], "faktura.pdf", PDF)
    await upload(harness.client, link["url"], "zdjęcie.png", b"\x89PNG\r\n\x1a\n" + os.urandom(500), "image/png")
    subject = unique("Dokumenty")
    preview = structured(
        await harness.call(
            token,
            "mail_propose_send",
            {
                "to": ["jan@odbiorca.test"],
                "subject": subject,
                "body": "Przesyłam dokumenty.",
                "upload_id": link["upload_id"],
            },
        )
    )
    assert "Attachments: faktura.pdf, zdjęcie.png" in preview["change"]
    structured(await harness.call(token, "mail_apply", approval(preview)))
    [sent] = wait_for_mailpit(f'subject:"{subject}"')
    raw = mailpit_raw(sent["ID"])
    assert "faktura.pdf" in raw and "image/png" in raw


async def test_only_the_account_that_asked_attaches_the_files(harness: Harness) -> None:
    owner = await harness.connect("zoe.adams")
    other = await harness.connect("support")
    link = structured(await harness.call(owner, "mail_get_upload_link"))
    await upload(harness.client, link["url"], "umowa.pdf", PDF)
    refused = await harness.call(
        other,
        "mail_create_draft",
        {"to": ["jan@odbiorca.test"], "subject": "x", "body": "x", "upload_id": link["upload_id"]},
    )
    assert "no upload link with this upload_id" in error_text(refused)
    asked = await harness.call(other, "mail_get_upload_link", {"upload_id": link["upload_id"]})
    assert "no upload link" in error_text(asked)


async def test_a_file_without_a_stated_size_is_taken_within_the_links_room(harness: Harness) -> None:
    token = await harness.connect("zoe.adams")
    link = structured(await harness.call(token, "mail_get_upload_link"))

    async def chunks() -> AsyncIterator[bytes]:
        yield PDF[:1000]
        yield PDF[1000:]

    streamed = await harness.client.post(
        path(link["url"]), content=chunks(), headers={"X-File-Name": "strumien.pdf", "Content-Type": "application/pdf"}
    )
    assert streamed.status_code == 200, streamed.text
    assert streamed.json()["files"][0]["size"] == len(PDF)


async def test_a_saved_draft_is_sent_as_it_is(harness: Harness) -> None:
    token = await harness.connect("zoe.adams")
    link = structured(await harness.call(token, "mail_get_upload_link"))
    refused = await harness.call(token, "mail_propose_send", {"draft_id": "x", "upload_id": link["upload_id"]})
    assert "save a new draft with upload_id" in error_text(refused)


async def test_a_draft_waits_until_something_is_uploaded(harness: Harness) -> None:
    token = await harness.connect("zoe.adams")
    link = structured(await harness.call(token, "mail_get_upload_link"))
    empty = await harness.call(
        token,
        "mail_create_draft",
        {"to": ["jan@odbiorca.test"], "subject": "x", "body": "x", "upload_id": link["upload_id"]},
    )
    assert "nothing has been uploaded through this link yet" in error_text(empty)


async def test_the_page_lets_the_person_remove_a_file(harness: Harness) -> None:
    token = await harness.connect("zoe.adams")
    link = structured(await harness.call(token, "mail_get_upload_link"))
    await upload(harness.client, link["url"], "zły plik.pdf", PDF)
    kept = await upload(harness.client, link["url"], "dobry plik.pdf", PDF)
    wrong = next(item for item in kept.json()["files"] if item["name"] == "zły plik.pdf")
    removed = await harness.client.delete(f"{path(link['url'])}/{wrong['id']}")
    assert [item["name"] for item in removed.json()["files"]] == ["dobry plik.pdf"]


async def test_the_link_takes_at_most_ten_files_and_25_mb(harness: Harness) -> None:
    token = await harness.connect("zoe.adams")
    link = structured(await harness.call(token, "mail_get_upload_link"))
    too_big = await upload(harness.client, link["url"], "film.mp4", b"x" * (BYTES_PER_LINK + 1), "video/mp4")
    assert too_big.status_code == 413 and "25 MB" in too_big.json()["error"]
    for number in range(FILES_PER_LINK):
        assert (
            await upload(harness.client, link["url"], f"plik-{number}.txt", b"abc", "text/plain")
        ).status_code == 200
    eleventh = await upload(harness.client, link["url"], "plik-10.txt", b"abc", "text/plain")
    assert eleventh.status_code == 409 and "At most 10 files" in eleventh.json()["error"]
    empty = await upload(harness.client, link["url"], "pusty.txt", b"", "text/plain")
    assert empty.status_code in (400, 409)


async def test_an_expired_link_stops_uploads_and_its_files_are_deleted(harness: Harness) -> None:
    token = await harness.connect("zoe.adams")
    link = structured(await harness.call(token, "mail_get_upload_link"))
    await upload(harness.client, link["url"], "raport.pdf", PDF)
    store: Store = harness.app.state.store
    store.execute("update uploads set open_until = 0 where id = ?", (link["upload_id"],))
    page = await harness.client.get(path(link["url"]))
    assert page.status_code == 410 and "expired" in page.text
    assert (await upload(harness.client, link["url"], "drugi.pdf", PDF)).status_code == 410
    # The files already uploaded still go into a message until the link's files are deleted.
    status = structured(await harness.call(token, "mail_get_upload_link", {"upload_id": link["upload_id"]}))
    assert len(status["files"]) == 1 and "Uploading through this link has ended" in status["note"]

    store.execute("update uploads set expires_at = 1 where id = ?", (link["upload_id"],))
    assert harness.app.state.uploads.prune(2.0) == 1
    assert store.all("select id from upload_files") == []
    gone = await harness.call(
        token,
        "mail_create_draft",
        {"to": ["jan@odbiorca.test"], "subject": "x", "body": "x", "upload_id": link["upload_id"]},
    )
    assert "make a new one" in error_text(gone)


async def test_an_unknown_link_is_not_found(harness: Harness) -> None:
    assert (await harness.client.get("/upload/" + "A" * 43)).status_code == 404
    assert (await harness.client.get("/upload/short")).status_code == 404
    assert (await harness.client.post("/upload/" + "A" * 43, content=b"x")).status_code == 404


async def test_files_are_stored_encrypted(harness: Harness) -> None:
    token = await harness.connect("zoe.adams")
    link = structured(await harness.call(token, "mail_get_upload_link"))
    marker = b"POUFNE-" + os.urandom(16).hex().encode()
    await upload(harness.client, link["url"], "poufne.txt", marker * 50, "text/plain")
    store: Store = harness.app.state.store
    [row] = store.all("select data, (select token from uploads where id = upload_id) as token from upload_files")
    assert marker not in row["data"] and path(link["url"]).rsplit("/", 1)[1] not in row["token"]


def test_an_expired_license_makes_no_links(tmp_path: Path) -> None:
    store = Store(tmp_path / "state.sqlite3")
    uploads = Uploads(UploadDeps(store, SecretBox("x" * 32), PUBLIC_URL, httpx2.AsyncClient()), lambda now: False)
    with pytest.raises(MailError, match="team edition"):
        uploads.create("zoe.adams@example.com")


# --- files attached in ChatGPT --------------------------------------------------------------------------------


class ChatGPTFiles:
    """OpenAI's file host as ChatGPT's download links reach it: a redirect, then the file."""

    def __init__(self) -> None:
        self.requests: list[str] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(str(request.url))
        if request.url.host == "files.oaiusercontent.com":
            return httpx2.Response(302, headers={"location": "https://sdmntprwestus.oaiusercontent.com/files/abc"})
        if request.url.host == "sdmntprwestus.oaiusercontent.com":
            return httpx2.Response(200, content=PDF, headers={"content-type": "application/pdf"})
        return httpx2.Response(404)


@pytest.fixture
async def chatgpt(sandbox: Path, tmp_path: Path) -> AsyncIterator[tuple[Harness, ChatGPTFiles]]:
    files = ChatGPTFiles()
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(files)) as http:
        async for harness in build(sandbox, tmp_path, edition=TEAM, http=http):
            yield harness, files


async def test_files_attached_in_chatgpt_go_into_the_draft(chatgpt: tuple[Harness, ChatGPTFiles], imap: Any) -> None:
    harness, host = chatgpt
    token = await harness.connect("zoe.adams")
    subject = unique("Z czatu")
    chat_file = {
        "download_url": CHAT_FILE,
        "file_id": "file-abc123",
        "mime_type": "application/pdf",
        "file_name": "cennik.pdf",
    }
    draft = structured(
        await harness.call(
            token,
            "mail_create_draft",
            {"to": ["jan@odbiorca.test"], "subject": subject, "body": "Cennik.", "chat_files": [chat_file]},
        )
    )
    assert draft["attachments"] == ["cennik.pdf"]
    [(_, message)] = fetch(imap, "zoe.adams", "INBOX.Drafts", ["SUBJECT", subject])
    [part] = list(message.iter_attachments())
    assert part.get_payload(decode=True) == PDF
    assert host.requests == [CHAT_FILE, "https://sdmntprwestus.oaiusercontent.com/files/abc"]


async def test_chat_files_come_only_from_openai(chatgpt: tuple[Harness, ChatGPTFiles]) -> None:
    harness, host = chatgpt
    token = await harness.connect("zoe.adams")
    for url in ("https://intranet.example.test/secret.pdf", "http://files.oaiusercontent.com/x", "file:///etc/passwd"):
        refused = await harness.call(
            token,
            "mail_create_draft",
            {
                "to": ["jan@odbiorca.test"],
                "subject": "x",
                "body": "x",
                "chat_files": [{"download_url": url, "file_id": "f"}],
            },
        )
        assert "only files that ChatGPT attached" in error_text(refused)
    assert host.requests == []


async def test_the_tools_tell_chatgpt_where_files_go(harness: Harness) -> None:
    from tests.conftest import rpc

    token = await harness.connect("zoe.adams")
    tools = {
        tool["name"]: tool for tool in (await rpc(harness.client, token, "tools/list", {})).json()["result"]["tools"]
    }
    for name in ("mail_create_draft", "mail_propose_send"):
        assert tools[name]["_meta"]["openai/fileParams"] == ["chat_files"]
        schema = tools[name]["inputSchema"]
        item = schema["properties"]["chat_files"]["items"]
        chat_file = schema["$defs"][item["$ref"].rsplit("/", 1)[1]]
        assert set(chat_file["properties"]) == {"download_url", "file_id", "mime_type", "file_name"}
        assert sorted(chat_file["required"]) == ["download_url", "file_id"]
        assert chat_file["additionalProperties"] is False
    assert tools["mail_get_upload_link"]["annotations"]["readOnlyHint"] is True


# --- remote mode and the community edition --------------------------------------------------------------------


@pytest.fixture
async def licensed_remote(sandbox: Path, tmp_path: Path) -> AsyncIterator[Remote]:
    names, dns = Names(), FakeDns()
    app = build_app(remote_settings(tmp_path), edition=TEAM, resolver=no_public_web, mail_lookup=names.lookup, dns=dns)
    async with app.router.lifespan_context(app):
        transport = httpx2.ASGITransport(app=app, client=("203.0.113.40", 50000))
        async with httpx2.AsyncClient(transport=transport, base_url=PUBLIC_URL, timeout=120) as client:
            yield Remote(client, app, names, dns)


async def test_the_hosted_service_with_a_license_takes_uploads(licensed_remote: Remote, imap: Any) -> None:
    token = await licensed_remote.connect("emma.carter")
    link = structured(await licensed_remote.call(token, "mail_get_upload_link"))
    assert (await upload(licensed_remote.client, link["url"], "oferta.pdf", PDF)).status_code == 200
    subject = unique("Oferta zdalna z plikiem")
    draft = structured(
        await licensed_remote.call(
            token,
            "mail_create_draft",
            {"to": ["jan@odbiorca.test"], "subject": subject, "body": "Oferta.", "upload_id": link["upload_id"]},
        )
    )
    assert draft["attachments"] == ["oferta.pdf"] and draft["mailbox"] == "emma.carter@example.com"


@pytest.fixture
async def community(sandbox: Path, tmp_path: Path) -> AsyncIterator[Harness]:
    async for harness in build(sandbox, tmp_path, edition=COMMUNITY):
        yield harness


async def test_the_community_edition_says_what_uploads_take(community: Harness) -> None:
    token = await community.connect("zoe.adams")
    asked = await community.call(token, "mail_get_upload_link")
    assert "needs the team edition" in error_text(asked) and "attach files from other messages" in error_text(asked)
    draft = await community.call(
        token,
        "mail_create_draft",
        {
            "to": ["jan@odbiorca.test"],
            "subject": "x",
            "body": "x",
            "chat_files": [{"download_url": CHAT_FILE, "file_id": "f"}],
        },
    )
    assert "needs the team edition" in error_text(draft)
    assert (await community.client.get("/upload/" + "A" * 43)).status_code == 404
