"""Team edition: files the person brings to a message from outside the mailbox.

- An upload link (mail_get_upload_link): a page at /upload/<token> where the person drops files from their computer or
  phone. Uploading is open for LINK_SECONDS; the files, encrypted with the service secret, are deleted KEEP_SECONDS
  after the link was made. Only the account that asked for the link attaches them, by its upload_id. The token in the
  link is the only key to the page, as with a signed upload URL: it reaches the person through their own conversation.
- Files attached to a ChatGPT conversation (`openai/fileParams`): downloaded from OpenAI's file hosts only, so a
  model cannot be talked into fetching some other address.

Under the IMAP Mail MCP Commercial License (LICENSE in this folder).
"""

import json
import logging
import mimetypes
import re
import secrets
import time
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime
from email.message import Message
from html import escape
from urllib.parse import unquote, urljoin, urlsplit

import anyio
import anyio.to_thread
import httpx2
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import BaseRoute, Route

from imap_mail_mcp import pages
from imap_mail_mcp.accounts import shown_zone
from imap_mail_mcp.compose import Attachment
from imap_mail_mcp.crypto import new_token, token_hash
from imap_mail_mcp.files import NEEDS_TEAM, ChatFile, UploadDeps, UploadedFile, UploadLink
from imap_mail_mcp.mail import MailError
from imap_mail_mcp.service import OUTGOING_ATTACHMENT_LIMIT, OUTGOING_ATTACHMENTS

log = logging.getLogger(__name__)

LINK_SECONDS = 2 * 3600
KEEP_SECONDS = 24 * 3600
FILES_PER_LINK = OUTGOING_ATTACHMENTS
BYTES_PER_LINK = OUTGOING_ATTACHMENT_LIMIT
# Files waiting on the server: per account, and for the whole service (a full disk stops more than uploads).
BYTES_PER_ACCOUNT = 4 * BYTES_PER_LINK
BYTES_IN_ALL = 2_000_000_000
LINKS_PER_HOUR = 30
# Each file being received is held in memory (25 MB at most) until it is stored.
RECEIVING_AT_ONCE = 4
# A file of 25 MB over a slow phone connection; the page waits as long.
RECEIVE_SECONDS = 300
WAIT_FOR_SLOT_SECONDS = 10
# ChatGPT's temporary download URLs; a redirect elsewhere is refused too.
CHAT_FILE_HOSTS = ("oaiusercontent.com", "openai.com", "chatgpt.com")
CHAT_DOWNLOADS_AT_ONCE = 3
CHAT_DOWNLOAD_SECONDS = 90
CHAT_REDIRECTS = 3
TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
MIME = re.compile(r"[A-Za-z0-9][\w.+-]*/[\w.+-]+")

SCHEMA = (
    """create table if not exists uploads (
        id text primary key,
        token_hash text not null unique,
        -- the link itself, encrypted: the assistant may ask for it again
        token text not null,
        account text not null,
        created_at real not null,
        open_until real not null,
        expires_at real not null
    )""",
    "create index if not exists uploads_account on uploads (account, created_at)",
    "create index if not exists uploads_expires on uploads (expires_at)",
    """create table if not exists upload_files (
        id text primary key,
        upload_id text not null references uploads (id),
        name text not null,
        type text not null,
        size integer not null,
        data blob not null,
        created_at real not null
    )""",
    "create index if not exists upload_files_upload on upload_files (upload_id)",
)


@dataclass(frozen=True)
class Link:
    id: str
    account: str
    # The link's token, encrypted.
    token: str
    open_until: float
    expires_at: float


@dataclass(frozen=True)
class StoredFile:
    id: str
    name: str
    type: str
    size: int


LINK_COLUMNS = "id, account, token, open_until, expires_at"


class Refused(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def clean_name(raw: str) -> str:
    name = raw.replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(char for char in name if char.isprintable() and char not in '"<>')
    return name.strip(" .")[:150] or "attachment"


def clean_type(raw: str | None, name: str) -> str:
    value = (raw or "").split(";", 1)[0].strip().lower()
    if MIME.fullmatch(value) and value != "application/octet-stream":
        return value
    return mimetypes.guess_type(name)[0] or "application/octet-stream"


TOO_MANY = f"At most {FILES_PER_LINK} files per link. Remove one to add another."


def _megabytes(size: int) -> str:
    return f"{size / 1_000_000:.0f} MB"


TOO_BIG = f"The files together may not exceed {_megabytes(BYTES_PER_LINK)}."


class Uploads:
    def __init__(self, deps: UploadDeps, licensed: Callable[[float], bool]):
        self._store = deps.store
        self._box = deps.box
        self._public_url = deps.public_url
        self._http = deps.http
        self._licensed = licensed
        self._receiving = anyio.Semaphore(RECEIVING_AT_ONCE)
        for statement in SCHEMA:
            self._store.execute(statement)

    # --- the assistant's side -------------------------------------------------------------------------------------

    def create(self, account: str) -> UploadLink:
        now = time.time()
        self._check_license(now)
        recent = self._store.one(
            "select count(*) as n from uploads where account = ? and created_at > ?", (account, now - 3600)
        )
        if recent is not None and recent["n"] >= LINKS_PER_HOUR:
            raise MailError(
                "too many upload links in the last hour; give the person an earlier link again (its upload_id)"
            )
        token = new_token()
        upload_id = f"up-{secrets.token_hex(5)}"
        self._store.execute(
            "insert into uploads (id, token_hash, token, account, created_at, open_until, expires_at)"
            " values (?, ?, ?, ?, ?, ?, ?)",
            (
                upload_id,
                token_hash(token),
                self._box.encrypt(token),
                account,
                now,
                now + LINK_SECONDS,
                now + KEEP_SECONDS,
            ),
        )
        return self.status(account, upload_id)

    def status(self, account: str, upload_id: str) -> UploadLink:
        link = self._link(account, upload_id)
        files = self._files(upload_id)
        open_until = datetime.fromtimestamp(link.open_until, shown_zone()).isoformat(timespec="minutes")
        if not files:
            note = (
                "Nothing uploaded yet. Give the person the link and ask them to say when the files are uploaded; "
                "then pass upload_id to mail_create_draft or mail_propose_send."
            )
        else:
            note = (
                f"{len(files)} file(s) uploaded. Pass upload_id to mail_create_draft or mail_propose_send to attach "
                "them all."
            )
        if link.open_until < time.time():
            note += " Uploading through this link has ended; for more files make a new link."
        return UploadLink(
            upload_id=upload_id,
            url=f"{self._public_url}/upload/{self._box.decrypt(link.token)}",
            open_until=open_until,
            files=[UploadedFile(name=item.name, type=item.type, size=item.size) for item in files],
            note=note,
        )

    def attachments(self, account: str, upload_id: str) -> list[Attachment]:
        self._check_license(time.time())
        self._link(account, upload_id)
        rows = self._store.all(
            "select name, type, data from upload_files where upload_id = ? order by created_at", (upload_id,)
        )
        if not rows:
            raise MailError(
                "nothing has been uploaded through this link yet: ask the person to upload the files and say when "
                "they are done"
            )
        return [Attachment(row["name"], row["type"], self._box.unseal(row["data"])) for row in rows]

    def _check_license(self, now: float) -> None:
        if not self._licensed(now):
            raise MailError(NEEDS_TEAM)

    def _link(self, account: str, upload_id: str) -> Link:
        row = self._store.one(f"select {LINK_COLUMNS} from uploads where id = ? and account = ?", (upload_id, account))
        if row is None:
            raise MailError("no upload link with this upload_id for this account; make a new one")
        if row["expires_at"] < time.time():
            raise MailError("this upload link has expired and its files were deleted; make a new one")
        return Link(**dict(row))

    def _files(self, upload_id: str) -> list[StoredFile]:
        return [
            StoredFile(**dict(row))
            for row in self._store.all(
                "select id, name, type, size from upload_files where upload_id = ? order by created_at", (upload_id,)
            )
        ]

    def _listing(self, upload_id: str) -> dict[str, object]:
        return {"files": [asdict(item) for item in self._files(upload_id)]}

    # --- ChatGPT ------------------------------------------------------------------------------------------------

    async def from_chat(self, files: Sequence[ChatFile]) -> list[Attachment]:
        self._check_license(time.time())
        if len(files) > FILES_PER_LINK:
            raise MailError(f"at most {FILES_PER_LINK} files from the chat in one message")
        for item in files:
            self._chat_host(item.download_url)
        found: list[Attachment | None] = [None] * len(files)
        limiter = anyio.CapacityLimiter(CHAT_DOWNLOADS_AT_ONCE)

        async def download(index: int, item: ChatFile) -> None:
            async with limiter:
                found[index] = await self._download(item)

        try:
            with anyio.fail_after(CHAT_DOWNLOAD_SECONDS):
                async with anyio.create_task_group() as tasks:
                    for index, item in enumerate(files):
                        tasks.start_soon(download, index, item)
        except TimeoutError as error:
            raise MailError("downloading the files from the chat took too long; try again") from error
        attachments = [item for item in found if item is not None]
        if sum(len(item.data) for item in attachments) > BYTES_PER_LINK:
            raise MailError(f"the files from the chat together exceed {_megabytes(BYTES_PER_LINK)}")
        return attachments

    def _chat_host(self, url: str) -> None:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        if parts.scheme != "https" or not any(host == base or host.endswith(f".{base}") for base in CHAT_FILE_HOSTS):
            log.warning("refused a chat file from %s", host or "(no host)")
            raise MailError("chat_files takes only files that ChatGPT attached to this conversation")

    async def _download(self, item: ChatFile) -> Attachment:
        url = item.download_url
        for attempt in range(2):
            try:
                for _ in range(CHAT_REDIRECTS + 1):
                    self._chat_host(url)
                    async with self._http.stream("GET", url, follow_redirects=False, timeout=20) as response:
                        if response.is_redirect and "location" in response.headers:
                            url = urljoin(url, response.headers["location"])
                            continue
                        if response.status_code >= 500 and attempt == 0:
                            raise httpx2.TransportError(f"HTTP {response.status_code}")
                        if response.status_code != 200:
                            raise MailError(f"ChatGPT did not hand over a file (HTTP {response.status_code})")
                        data = bytearray()
                        async for chunk in response.aiter_bytes():
                            data += chunk
                            if len(data) > BYTES_PER_LINK:
                                raise MailError(f"a file from the chat is larger than {_megabytes(BYTES_PER_LINK)}")
                        disposition = Message()
                        disposition["content-disposition"] = response.headers.get("content-disposition", "")
                        name = clean_name(item.file_name or disposition.get_filename() or "attachment")
                        mime = clean_type(item.mime_type or response.headers.get("content-type"), name)
                        return Attachment(name, mime, bytes(data))
                raise MailError("ChatGPT's file link redirects too many times")
            except httpx2.TransportError as error:
                if attempt == 1:
                    raise MailError(f"could not download a file from the chat ({error}); try again") from error
                await anyio.sleep(1)
        raise AssertionError("unreachable")

    # --- the person's side: the upload page -----------------------------------------------------------------------

    def routes(self) -> list[BaseRoute]:
        return [
            Route("/upload/{token}", self._link_endpoint, methods=["GET", "POST"]),
            Route("/upload/{token}/{file_id}", self._remove_endpoint, methods=["DELETE"]),
        ]

    def _open_link(self, token: str) -> Link:
        row = (
            self._store.one(f"select {LINK_COLUMNS} from uploads where token_hash = ?", (token_hash(token),))
            if TOKEN.fullmatch(token)
            else None
        )
        if row is None:
            raise Refused(404, "This link does not exist. Ask the assistant for a new one.")
        if row["open_until"] < time.time():
            raise Refused(410, "This link has expired. Ask the assistant for a new one.")
        return Link(**dict(row))

    async def _link_endpoint(self, request: Request) -> Response:
        token = request.path_params["token"]
        try:
            link = self._open_link(token)
        except Refused as refused:
            if request.method == "GET":
                return _page(pages.message_page("Upload files", str(refused)), refused.status)
            return _json({"error": str(refused)}, refused.status)
        if request.method == "GET":
            return _page(self._page(link), 200)
        try:
            await self._receive(request, link)
        except Refused as refused:
            return _json({"error": str(refused)}, refused.status)
        return _json(self._listing(link.id), 200)

    async def _remove_endpoint(self, request: Request) -> Response:
        try:
            link = self._open_link(request.path_params["token"])
        except Refused as refused:
            return _json({"error": str(refused)}, refused.status)
        self._store.execute(
            "delete from upload_files where id = ? and upload_id = ?", (request.path_params["file_id"], link.id)
        )
        return _json(self._listing(link.id), 200)

    async def _receive(self, request: Request, link: Link) -> None:
        # Over HTTP/2 a browser may leave the size out; then the link's room is the limit while reading.
        length = request.headers.get("content-length")
        declared = int(length) if length and length.isdigit() else None
        if declared == 0:
            raise Refused(400, "The file is empty.")
        upload_id, account = link.id, link.account
        self._check_room(upload_id, account, declared or 1)
        limit = declared if declared is not None else BYTES_PER_LINK
        name = clean_name(unquote(request.headers.get("x-file-name", "")))
        mime = clean_type(request.headers.get("content-type"), name)
        try:
            with anyio.fail_after(WAIT_FOR_SLOT_SECONDS):
                await self._receiving.acquire()
        except TimeoutError as error:
            raise Refused(503, "The server is busy receiving other files. Try again in a minute.") from error
        try:
            data = bytearray()
            with anyio.fail_after(RECEIVE_SECONDS):
                async for chunk in request.stream():
                    data += chunk
                    if len(data) > limit:
                        raise Refused(413, TOO_BIG)
            if declared is not None and len(data) != declared:
                raise Refused(400, "The upload was cut short. Try again.")
            if not data:
                raise Refused(400, "The file is empty.")
        except TimeoutError as error:
            raise Refused(408, "The upload took too long. Try again on a faster connection.") from error
        finally:
            self._receiving.release()
        await anyio.to_thread.run_sync(self._save, upload_id, account, name, mime, data)

    def _check_room(self, upload_id: str, account: str, size: int) -> None:
        link = self._store.one(
            "select count(*) as n, coalesce(sum(size), 0) as bytes from upload_files where upload_id = ?", (upload_id,)
        )
        mine = self._store.one(
            "select coalesce(sum(f.size), 0) as bytes from upload_files f join uploads u on u.id = f.upload_id"
            " where u.account = ?",
            (account,),
        )
        everyone = self._store.one("select coalesce(sum(size), 0) as bytes from upload_files")
        assert link is not None and mine is not None and everyone is not None
        if link["n"] >= FILES_PER_LINK:
            raise Refused(409, TOO_MANY)
        if link["bytes"] + size > BYTES_PER_LINK:
            raise Refused(413, TOO_BIG)
        if mine["bytes"] + size > BYTES_PER_ACCOUNT:
            raise Refused(413, "Too many files are waiting from this mailbox. Try again tomorrow.")
        if everyone["bytes"] + size > BYTES_IN_ALL:
            log.error("uploaded files reached the service's limit of %s; refused a file", _megabytes(BYTES_IN_ALL))
            raise Refused(507, "The server cannot take more files right now. Try again later.")

    def _save(self, upload_id: str, account: str, name: str, mime: str, data: bytearray) -> None:
        sealed = self._box.seal(data)
        with self._store.transaction() as db:
            # Again under the lock: two files of the same link may arrive at once.
            self._check_room(upload_id, account, len(data))
            db.execute(
                "insert into upload_files (id, upload_id, name, type, size, data, created_at)"
                " values (?, ?, ?, ?, ?, ?, ?)",
                (secrets.token_hex(8), upload_id, name, mime, len(data), sealed, time.time()),
            )

    def _page(self, link: Link) -> str:
        # The page checks the limits before sending: a browser whose upload is refused mid-body sees only a broken
        # connection, not the refusal.
        initial = {
            **self._listing(link.id),
            "limits": {"files": FILES_PER_LINK, "bytes": BYTES_PER_LINK, "too_many": TOO_MANY, "too_big": TOO_BIG},
        }
        files = json.dumps(initial).replace("<", "\\u003c")
        until = datetime.fromtimestamp(link.open_until, shown_zone()).isoformat(timespec="minutes")
        body = f"""<section class="account-login upload">
<h1>Upload files</h1>
<p>Files to attach to a message from <strong>{escape(link.account)}</strong>. Up to {FILES_PER_LINK} files,
{_megabytes(BYTES_PER_LINK)} together.</p>
<label class="drop" id="drop"><input type="file" id="pick" multiple>
<span class="drop-title">Drop files here</span><span class="button">Choose files</span></label>
<p class="error" id="error" role="alert" hidden></p>
<ul class="files" id="files" aria-live="polite"></ul>
<p class="notice" id="done" hidden>Uploaded. Go back to the conversation and tell the assistant the files are
there.</p>
<p class="small">The link works until <time datetime="{until}">{until[11:16]}</time>. Files are deleted after
{KEEP_SECONDS // 3600} hours.</p>
</section>
<script type="application/json" id="initial">{files}</script>"""
        return pages.page("Upload files", body, style=UPLOAD_STYLE, after=f"<script>{UPLOAD_SCRIPT}</script>")

    def prune(self, now: float) -> int:
        with self._store.transaction() as db:
            expired = "select id from uploads where expires_at < ?"
            deleted = db.execute(f"delete from upload_files where upload_id in ({expired})", (now,)).rowcount
            db.execute("delete from uploads where expires_at < ?", (now,))
        return int(deleted)


# connect-src: the page sends the files to its own address.
HEADERS = {
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
    "connect-src 'self'; font-src 'self'; img-src 'self' data:; form-action 'none'; frame-ancestors 'none'; "
    "base-uri 'none'",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Robots-Tag": "noindex, nofollow",
    "Cache-Control": "no-store",
}


def _page(content: str, status: int) -> HTMLResponse:
    return HTMLResponse(content, status_code=status, headers=HEADERS)


def _json(content: object, status: int) -> JSONResponse:
    return JSONResponse(content, status_code=status, headers=HEADERS)


UPLOAD_STYLE = """
.upload{max-width:520px}
.drop{position:relative;display:flex;flex-direction:column;align-items:center;gap:14px;margin-top:24px;padding:40px 20px;border:2px dashed #aaa;border-radius:10px;background:#fff;text-align:center;cursor:pointer}
.drop.over{border-color:var(--action);background:#eef1fb}
.drop input{position:absolute;width:1px;height:1px;opacity:0}
.drop:focus-within{outline:3px solid var(--ink);outline-offset:4px}
.drop-title{font-size:18px;font-weight:650}
.files{list-style:none;margin:20px 0 0;padding:0}
.files li{display:flex;align-items:center;gap:12px;padding:12px 0;border-bottom:1px solid var(--line);font-size:14px}
.files .name{flex:1;min-width:0;overflow-wrap:anywhere;font-weight:600}.files .size{color:var(--muted);white-space:nowrap}
.files progress{width:90px}
.small{font-size:13px;color:var(--muted)}
"""

UPLOAD_SCRIPT = """
(()=>{
const here=location.pathname,list=document.getElementById('files'),done=document.getElementById('done'),
error=document.getElementById('error'),drop=document.getElementById('drop'),pick=document.getElementById('pick');
const time=document.querySelector('time');
if(time){const d=new Date(time.dateTime);if(!isNaN(d))time.textContent=d.toLocaleTimeString([],{hour:'2-digit',minute:'2-digit'});}
const size=n=>n<1e6?Math.max(1,Math.round(n/1e3))+' KB':(n/1e6).toFixed(1)+' MB';
function row(name,extra){const li=document.createElement('li');const n=document.createElement('span');n.className='name';
n.textContent=name;li.append(n,extra);return li;}
const initial=JSON.parse(document.getElementById('initial').textContent),limits=initial.limits;let current=[];
function render(files){current=files;list.replaceChildren(...files.map(f=>{const s=document.createElement('span');s.className='size';
s.textContent=size(f.size);const li=row(f.name,s);const b=document.createElement('button');b.type='button';
b.className='text-button';b.textContent='Remove';b.setAttribute('aria-label','Remove '+f.name);b.onclick=()=>remove(f.id);
li.append(b);return li;}));done.hidden=!files.length;}
function fail(text){error.textContent=text;error.hidden=false;}
async function remove(id){const r=await fetch(here+'/'+encodeURIComponent(id),{method:'DELETE'});const d=await r.json();
if(r.ok)render(d.files);else fail(d.error);}
function send(file){return new Promise(resolve=>{const bar=document.createElement('progress');bar.max=100;bar.value=0;
const li=row(file.name,bar);list.append(li);const x=new XMLHttpRequest();x.open('POST',here);
x.setRequestHeader('X-File-Name',encodeURIComponent(file.name));
x.setRequestHeader('Content-Type',file.type||'application/octet-stream');
x.upload.onprogress=e=>{if(e.lengthComputable)bar.value=Math.round(e.loaded*100/e.total);};
x.onload=()=>{let d={};try{d=JSON.parse(x.responseText)}catch(e){}li.remove();
if(x.status===200)render(d.files);else fail(d.error||('Upload failed ('+x.status+'). Try again.'));resolve();};
x.onerror=()=>{li.remove();fail('The upload did not go through. Check the connection and try again.');resolve();};
x.send(file);});}
function fits(file){const used=current.reduce((n,f)=>n+f.size,0);
if(current.length>=limits.files){fail(limits.too_many);return false;}
if(used+file.size>limits.bytes){fail(limits.too_big);return false;}return true;}
async function handle(files){error.hidden=true;for(const f of files){if(!fits(f))break;await send(f);}pick.value='';}
pick.addEventListener('change',()=>handle([...pick.files]));
for(const t of ['dragenter','dragover'])drop.addEventListener(t,e=>{e.preventDefault();drop.classList.add('over');});
for(const t of ['dragleave','drop'])drop.addEventListener(t,e=>{e.preventDefault();drop.classList.remove('over');});
drop.addEventListener('drop',e=>handle([...e.dataTransfer.files]));
render(initial.files);
})();
"""
