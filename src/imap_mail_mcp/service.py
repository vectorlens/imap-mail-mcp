"""What the tools do, on top of IMAP and SMTP, with the access rules applied to every mailbox touched.

Reading never changes anything. A draft is saved at once (it is a preview in itself). Sending, moving, deleting and
flag changes are two steps: a preview stored with an id and a change text, then `apply` with that text, which the
person approved in their AI app's window.
"""

import base64
import json
import logging
import re
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime
from email import message_from_bytes
from email.headerregistry import Address
from email.policy import SMTP
from email.policy import default as default_policy
from email.utils import format_datetime, make_msgid, parseaddr
from typing import Any, NamedTuple, TypeVar

import anyio
import anyio.to_thread
from pydantic import BaseModel, Field

from imap_mail_mcp import compose
from imap_mail_mcp.accounts import Accounts, Grant, domain_of, shown_zone
from imap_mail_mcp.change import call_again, listing, same_change, with_text
from imap_mail_mcp.extract import extract_text
from imap_mail_mcp.mail import (
    AnyOf,
    Folder,
    MailError,
    MailSession,
    Message,
    MessageRef,
    Part,
    Sessions,
    Summary,
    decode_header,
    search_term,
)
from imap_mail_mcp.store import Store
from imap_mail_mcp.text import Unreadable, clean, fence, new_nonce, strip_quotes

log = logging.getLogger(__name__)
T = TypeVar("T")

PROPOSAL_TTL = 60 * 60
# Where a send preview's summary quotes the message's opening; retention.prune drops it once the preview is done.
TEXT_LINE = "\nText: "
SEARCH_BUDGET_SECONDS = 50.0
PARALLEL_MAILBOXES = 4
THREAD_LIMIT = 25
IMAGE_LIMIT = 4 * 1024 * 1024
ATTACHMENT_LIMIT = 12_000_000
OUTGOING_ATTACHMENT_LIMIT = 25_000_000
OUTGOING_ATTACHMENTS = 10
# Views of messages kept in other folders (Gmail's All Mail, Starred, Important): a copy found there is the least
# specific one.
VIEW_USES = ("\\All", "\\Flagged", "\\Important")
# A search with no folder leaves out deleted mail, spam, and the two views that hold copies of everything or of
# every starred message.
SKIPPED_BY_DEFAULT = ("\\Trash", "\\Junk", "\\Flagged")
# Kept in drafts only (removed before sending), like Thunderbird's X-Mozilla-Draft-Info.
DRAFT_INFO = "X-Mail-MCP-Draft-Info"
PERMANENT_DELETE_OFF = "erasing messages for good is turned off in this connector; the person empties Trash in {app}"
# Remote mode: many providers (Gmail, iCloud and others) put a message sent over SMTP into Sent themselves. Before
# appending a copy the connector looks for it there, for at most this long.
SENT_COPY_WAIT = 3.0
SENT_COPY_POLL = 0.5
# Free mail: two people on these domains are not one company, so every recipient counts as outside.
FREE_MAIL = frozenset(
    {
        "gmail.com",
        "googlemail.com",
        "outlook.com",
        "hotmail.com",
        "live.com",
        "msn.com",
        "yahoo.com",
        "ymail.com",
        "icloud.com",
        "me.com",
        "mac.com",
        "aol.com",
        "gmx.com",
        "gmx.net",
        "gmx.de",
        "web.de",
        "mail.com",
        "proton.me",
        "protonmail.com",
        "pm.me",
        "fastmail.com",
        "zoho.com",
        "yandex.com",
        "yandex.ru",
        "mail.ru",
        "wp.pl",
        "o2.pl",
        "onet.pl",
        "op.pl",
        "interia.pl",
        "poczta.fm",
        "tlen.pl",
        "gazeta.pl",
        "vp.pl",
    }
)
NO_REPLY = re.compile(r"no-?reply|do-?not-?reply|nie-?odpowiadaj|mailer-daemon", re.IGNORECASE)


# --- results -------------------------------------------------------------------------------------------------


class MessageSummary(BaseModel):
    id: str = Field(description="Message id for the other mail_* tools.")
    mailbox: str
    folder: str
    date: str | None
    sender: str = Field(alias="from")
    to: list[str]
    cc: list[str] = []
    subject: str
    preview: str = ""
    unread: bool
    flagged: bool = False
    answered: bool = False
    draft: bool = False
    attachments: list[str] = []
    size_kb: int

    model_config = {"populate_by_name": True}


class SearchResult(BaseModel):
    messages: list[MessageSummary]
    total_matches: int
    searched: list[str] = Field(description="mailbox/folder pairs searched")
    not_searched: list[str] = Field(
        default=[], description="Folders skipped for time; narrow the search to reach them."
    )
    note: str | None = None


class AttachmentInfo(BaseModel):
    part: str
    filename: str | None
    type: str
    size_kb: int


class MessageDetail(MessageSummary):
    reply_to: list[str] = []
    message_id: str | None = None
    body: str
    body_was_html: bool = False
    attachment_parts: list[AttachmentInfo] = []


class ThreadMessage(BaseModel):
    id: str
    mailbox: str
    folder: str
    date: str | None
    sender: str = Field(alias="from")
    to: list[str]
    subject: str
    new_text: str = Field(description="The message without the quoted history below it.")
    attachments: list[str] = []

    model_config = {"populate_by_name": True}


class Thread(BaseModel):
    messages: list[ThreadMessage]
    note: str | None = None


class FolderInfo(BaseModel):
    name: str
    special_use: str | None
    messages: int | None
    unread: int | None


class MailboxInfo(BaseModel):
    address: str
    own: bool


class Mailboxes(BaseModel):
    account: str
    mailboxes: list[MailboxInfo]
    note: str | None = None


class Folders(BaseModel):
    mailbox: str
    folders: list[FolderInfo]


class DraftResult(BaseModel):
    id: str
    mailbox: str
    folder: str
    sender: str = Field(alias="from")
    to: list[str]
    cc: list[str]
    bcc: list[str]
    subject: str
    body: str
    attachments: list[str]
    note: str

    model_config = {"populate_by_name": True}


class Preview(BaseModel):
    proposal_id: str
    action: str
    summary: str
    details: dict[str, Any]
    change: str = Field(description="What the person approves, to pass on unchanged when applying.")
    expires_in_minutes: int
    note: str


class ApplyResult(BaseModel):
    proposal_id: str
    action: str
    done: bool
    summary: str
    details: dict[str, Any] = {}


class AttachmentRef(BaseModel):
    message_id: str
    part: str = Field(description="The part number from mail_get_message's attachment_parts.")


@dataclass
class ComposeRequest:
    mailbox: str | None
    to: list[str]
    cc: list[str]
    bcc: list[str]
    subject: str | None
    body: str
    reply_to_message_id: str | None
    reply_all: bool
    forward_message_id: str | None
    attachments: list[AttachmentRef]
    # Files from outside the mailbox: uploaded through a link or attached in the chat (imap_mail_mcp.files).
    files: list[compose.Attachment] = field(default_factory=list)


# --- helpers -------------------------------------------------------------------------------------------------


def _iso(moment: datetime | None) -> str | None:
    """In the person's own zone, with its offset: the mail server may keep UTC, and the assistant repeats the hour
    it is given."""
    return moment.astimezone(shown_zone()).isoformat(timespec="minutes") if moment else None


def _summary(item: Summary) -> MessageSummary:
    flags = set(item.flags)
    return MessageSummary(
        id=item.ref.encode(),
        mailbox=item.ref.mailbox,
        folder=item.ref.folder,
        date=_iso(item.date),
        sender=item.sender,
        to=item.to,
        cc=item.cc,
        subject=item.subject,
        preview=item.preview[:300],
        unread="\\Seen" not in flags,
        flagged="\\Flagged" in flags,
        answered="\\Answered" in flags,
        draft="\\Draft" in flags,
        attachments=item.attachments,
        size_kb=max(1, item.size // 1024),
    )


async def _thread[T](fn: Callable[[], T]) -> T:
    return await anyio.to_thread.run_sync(fn)


class Service:
    def __init__(
        self,
        server: Sessions,
        accounts: Accounts,
        store: Store,
        sender: compose.Sender,
        *,
        send_per_hour: int = 30,
        send_per_day: int = 200,
        permanent_delete: bool = False,
        remote: bool = False,
    ):
        """`remote`: one person's own mailbox at any provider (the mail app is not Thunderbird, and the provider may
        save sent mail itself)."""
        self.permanent_delete = permanent_delete
        self._server = server
        self._accounts = accounts
        self._store = store
        self._sender = sender
        self._remote = remote
        self.app = "their mail app" if remote else "Thunderbird"
        self._drafts_in_app = "their mail app's Drafts" if remote else "Thunderbird's Drafts"
        self._send_limits = ((3600, send_per_hour, "hour"), (86400, send_per_day, "24 hours"))
        self._mailbox_searches: anyio.CapacityLimiter | None = None

    def _search_slots(self) -> anyio.CapacityLimiter:
        """Shared by every search at once, so several calls (or a search in every mailbox) put at most
        PARALLEL_MAILBOXES IMAP searches on Dovecot."""
        self._mailbox_searches = self._mailbox_searches or anyio.CapacityLimiter(PARALLEL_MAILBOXES)
        return self._mailbox_searches

    # --- access ------------------------------------------------------------------------------------------

    def mailbox(self, account: str, value: str) -> str:
        address = self._accounts.normalise(value, account)
        if address is None:
            raise MailError(f"'{value}' is not a mailbox in {self._accounts.domain or domain_of(account)}")
        if not self._accounts.allows(account, address):
            raise MailError(f"{account} has no access to {address}; mail_list_mailboxes shows the allowed ones")
        return address

    def ref(self, account: str, message_id: str) -> MessageRef:
        ref = MessageRef.decode(message_id, domain_of(account))
        self.mailbox(account, ref.mailbox)
        return ref

    def default_mailbox(self, account: str) -> str:
        if self._accounts.allows(account, account):
            return account
        allowed = self._accounts.mailboxes(account)
        if len(allowed) == 1:
            return allowed[0]
        raise MailError("say which mailbox: " + ", ".join(allowed[:60]))

    def list_mailboxes(self, account: str) -> Mailboxes:
        allowed = self._accounts.mailboxes(account)
        return Mailboxes(
            account=account,
            mailboxes=[MailboxInfo(address=address, own=address == account) for address in allowed],
            note=None if allowed else "The list of mailboxes is not available right now; name the mailbox to use.",
        )

    async def list_folders(self, account: str, mailbox: str | None) -> Folders:
        address = self.mailbox(account, mailbox) if mailbox else self.default_mailbox(account)

        def run() -> Folders:
            with self._server.session(address) as session:
                found = session.folders(with_counts=True)
            return Folders(
                mailbox=address,
                folders=[
                    FolderInfo(name=f.name, special_use=f.special_use, messages=f.messages, unread=f.unseen)
                    for f in found
                    if f.selectable
                ],
            )

        return await _thread(run)

    # --- search ------------------------------------------------------------------------------------------

    async def search(
        self,
        account: str,
        *,
        mailboxes: list[str] | None,
        folder: str | None,
        query: str | None,
        sender: str | None,
        recipient: str | None,
        subject: str | None,
        text: str | None,
        since: date | None,
        before: date | None,
        unread_only: bool,
        flagged_only: bool,
        with_attachments: bool,
        limit: int,
        offset: int,
    ) -> SearchResult:
        if mailboxes and any(item.strip() in ("*", "all", "wszystkie") for item in mailboxes):
            targets = self._accounts.mailboxes(account)
        elif mailboxes:
            targets = sorted({self.mailbox(account, item) for item in mailboxes})
        else:
            targets = [self.default_mailbox(account)]
        criteria = _criteria(
            query, sender, recipient, subject, text, since, before, unread_only, flagged_only, with_attachments
        )
        wanted = offset + limit
        deadline = time.monotonic() + SEARCH_BUDGET_SECONDS
        found: list[_Hit] = []
        total = 0
        searched: list[str] = []
        skipped: list[str] = []
        limiter = self._search_slots()

        def one_mailbox(address: str) -> None:
            nonlocal total
            if time.monotonic() > deadline:
                skipped.append(f"{address}/*")
                return
            with self._server.session(address) as session:
                if folder:
                    folders = [session.resolve_folder(folder)]
                else:
                    folders = _search_order(session.folders(), session.special("\\Sent"))
                uses = {f.name: f.special_use for f in session.folders()}
                for position, name in enumerate(folders):
                    if time.monotonic() > deadline:
                        skipped.append(f"{address}/{name}")
                        continue
                    session.open(name)
                    uids, count = session.search(criteria, wanted)
                    searched.append(f"{address}/{name}")
                    total += count
                    if not uids:
                        continue
                    fetched = session.client.fetch(uids, ["INTERNALDATE", "ENVELOPE"])
                    rank = (_folder_rank(uses.get(name)), position)
                    for uid in uids:
                        moment = fetched.get(uid, {}).get(b"INTERNALDATE")
                        if isinstance(moment, datetime):
                            envelope = fetched[uid].get(b"ENVELOPE")
                            message_id = _text(envelope.message_id).strip() if envelope else ""
                            found.append(_Hit(moment, address, name, uid, message_id, rank))

        failures: list[str] = []

        async def guarded(address: str) -> None:
            async with limiter:
                try:
                    await anyio.to_thread.run_sync(one_mailbox, address)
                except MailError as error:
                    # One mailbox failing (a folder it lacks, a timeout) does not lose the others' results.
                    failures.append(str(error))
                    skipped.append(f"{address}/*")

        async with anyio.create_task_group() as group:
            for address in targets:
                group.start_soon(guarded, address)
        if failures and not searched:
            raise MailError(failures[0])

        unique = _unique(found)
        total -= len(found) - len(unique)
        unique.sort(key=lambda hit: hit.moment, reverse=True)
        page = unique[offset : offset + limit]
        by_folder: dict[tuple[str, str], list[int]] = {}
        for hit in page:
            by_folder.setdefault((hit.address, hit.folder), []).append(hit.uid)

        def details() -> dict[tuple[str, str, int], Summary]:
            result = {}
            for (address, name), uids in by_folder.items():
                with self._server.session(address) as session:
                    for item in session.summaries(name, uids):
                        result[(address, name, item.ref.uid)] = item
            return result

        summaries = await _thread(details) if page else {}
        keys = [(hit.address, hit.folder, hit.uid) for hit in page]
        messages = [_summary(summaries[key]) for key in keys if key in summaries]
        if with_attachments:
            messages = [message for message in messages if message.attachments]
        note = None
        if failures:
            note = "Not searched: " + "; ".join(failures[:5])
        elif skipped:
            note = (
                "Some folders were not searched in time. Narrow the search: a date range (since/before), "
                "one folder, or sender/subject instead of text."
            )
        elif total > offset + len(messages):
            note = f"Showing {offset + 1}-{offset + len(messages)} of {total}; use offset for more."
        return SearchResult(
            messages=messages, total_matches=total, searched=sorted(searched), not_searched=sorted(skipped), note=note
        )

    # --- reading -----------------------------------------------------------------------------------------

    async def get_message(self, account: str, message_id: str, max_chars: int) -> MessageDetail:
        ref = self.ref(account, message_id)

        def run() -> Message:
            with self._server.session(ref.mailbox) as session:
                return session.read(ref, max_chars)

        return _detail(await _thread(run), new_nonce())

    async def get_thread(self, account: str, message_id: str) -> Thread:
        ref = self.ref(account, message_id)

        nonce = new_nonce()

        def run() -> Thread:
            with self._server.session(ref.mailbox) as session:
                start = session.read(ref, 4000)
                ids = set(start.references) | {
                    mid for mid in (start.summary.message_id, start.summary.in_reply_to) if mid
                }
                folders = list(dict.fromkeys([ref.folder, "INBOX", session.special("\\Sent")]))
                hits: dict[tuple[str, int], None] = {}
                for _ in range(2):  # a second round catches replies to the replies found in the first
                    for name in folders:
                        for uid in session.find_by_message_id(name, sorted(ids)):
                            hits[(name, uid)] = None
                    summaries = [
                        s for name in folders for s in session.summaries(name, [uid for (f, uid) in hits if f == name])
                    ]
                    ids |= {s.message_id for s in summaries if s.message_id}
                summaries = sorted(
                    {s.message_id or s.ref.encode(): s for s in summaries}.values(),
                    key=lambda s: s.date.timestamp() if s.date else 0.0,
                )
                note = None
                if len(summaries) > THREAD_LIMIT:
                    note = f"The conversation has {len(summaries)} messages; the latest {THREAD_LIMIT} are shown."
                    summaries = summaries[-THREAD_LIMIT:]
                messages = []
                for item in summaries:
                    body = session.read(item.ref, 6000).body
                    messages.append(
                        ThreadMessage(
                            id=item.ref.encode(),
                            mailbox=item.ref.mailbox,
                            folder=item.ref.folder,
                            date=_iso(item.date),
                            sender=item.sender,
                            to=item.to,
                            subject=item.subject,
                            new_text=fence(strip_quotes(body)[:3000] or body[:1500], nonce),
                            attachments=item.attachments,
                        )
                    )
                return Thread(messages=messages, note=note)

        return await _thread(run)

    async def get_attachment(
        self, account: str, message_id: str, part: str, max_chars: int
    ) -> tuple[Part, str | bytes]:
        """The attachment as text, or as image bytes for images; raises MailError for other binary files."""
        ref = self.ref(account, message_id)

        def run() -> tuple[Part, bytes]:
            with self._server.session(ref.mailbox) as session:
                return session.part(ref, part, ATTACHMENT_LIMIT)

        found, data = await _thread(run)
        if found.mime in ("image/png", "image/jpeg", "image/gif", "image/webp"):
            if len(data) > IMAGE_LIMIT:
                raise MailError(f"the image is {len(data) // 1024} KB, too large to show here")
            return found, data
        if found.mime == "message/rfc822":
            inner = message_from_bytes(data, policy=default_policy)
            body = inner.get_body(preferencelist=("plain", "html"))
            text = body.get_content() if body is not None else ""
            header = f"From: {inner['From']}\nTo: {inner['To']}\nDate: {inner['Date']}\nSubject: {inner['Subject']}\n\n"
            return found, fence(clean(header + str(text))[:max_chars], new_nonce())
        try:
            text = await extract_text(data, found.mime, found.filename, found.charset, max_chars)
            return found, fence(text, new_nonce())
        except Unreadable as error:
            raise MailError(f"{found.filename or found.mime}: {error}") from error

    # --- composing ---------------------------------------------------------------------------------------

    def _compose(self, account: str, request: ComposeRequest, session_for: Callable[[str], Any]) -> compose.Outgoing:
        """Builds the outgoing message (runs in a worker thread)."""
        original: Message | None = None
        source = request.reply_to_message_id or request.forward_message_id
        if request.reply_to_message_id and request.forward_message_id:
            raise MailError("give reply_to_message_id or forward_message_id, not both")
        source_ref = self.ref(account, source) if source else None
        mailbox = (
            self.mailbox(account, request.mailbox)
            if request.mailbox
            else (source_ref.mailbox if source_ref else self.default_mailbox(account))
        )
        with session_for(mailbox) as session:
            sender = _identity(session, mailbox)
        if source_ref is not None:
            with session_for(source_ref.mailbox) as session:
                original = session.read(source_ref, 60_000)
        to = compose.addresses(request.to, "to")
        cc = compose.addresses(request.cc, "cc")
        bcc = compose.addresses(request.bcc, "bcc")
        body = request.body
        subject = request.subject
        in_reply_to = None
        references: list[str] = []
        files: list[compose.Attachment] = []
        if original is not None and request.reply_to_message_id:
            default_to, default_cc = compose.reply_recipients(original, mailbox, request.reply_all)
            to = to or default_to
            cc = cc or default_cc
            subject = subject or compose.reply_subject(original.summary.subject)
            body = compose.quoted_reply(body, original)
            in_reply_to = original.summary.message_id
            references = [*original.references, *([in_reply_to] if in_reply_to else [])][-20:]
        elif original is not None and request.forward_message_id:
            subject = subject or compose.forward_subject(original.summary.subject)
            body = compose.forwarded(body, original)
            assert source_ref is not None
            with session_for(source_ref.mailbox) as session:
                for part in original.attachment_parts:
                    found, data = session.part(source_ref, part.number, OUTGOING_ATTACHMENT_LIMIT)
                    files.append(compose.Attachment(found.filename or f"attachment-{part.number}", found.mime, data))
        if len(request.attachments) > OUTGOING_ATTACHMENTS:
            raise MailError(f"at most {OUTGOING_ATTACHMENTS} attachments from other messages in one message")
        for item in request.attachments:
            attached = self.ref(account, item.message_id)
            with session_for(attached.mailbox) as session:
                found, data = session.part(attached, item.part, OUTGOING_ATTACHMENT_LIMIT)
            files.append(compose.Attachment(found.filename or f"attachment-{item.part}", found.mime, data))
        files.extend(request.files)
        if sum(len(item.data) for item in files) > OUTGOING_ATTACHMENT_LIMIT:
            raise MailError(f"the attachments together exceed {OUTGOING_ATTACHMENT_LIMIT // 1_000_000} MB")
        if subject is None:
            raise MailError("a new message needs a subject")
        return compose.Outgoing(
            sender=sender,
            to=to,
            cc=cc,
            bcc=bcc,
            subject=subject,
            body=body,
            in_reply_to=in_reply_to,
            references=references,
            attachments=files,
        )

    async def create_draft(self, account: str, request: ComposeRequest) -> DraftResult:
        def run() -> DraftResult:
            outgoing = self._compose(account, request, self._server.session)
            message = compose.build(outgoing, _sender_domain(outgoing), with_bcc=True)
            for key, original in (("answered", request.reply_to_message_id), ("forwarded", request.forward_message_id)):
                if original:
                    message[DRAFT_INFO] = f"{key}={original}"
            mailbox = parseaddr(outgoing.sender)[1].lower()
            with self._server.session(mailbox) as session:
                drafts = session.special("\\Drafts")
                ref = session.append(drafts, message.as_bytes(policy=SMTP), ["\\Draft", "\\Seen"])
                if ref is None:
                    raise MailError("the draft was saved but the server did not return its id")
            return DraftResult(
                id=ref.encode(),
                mailbox=mailbox,
                folder=drafts,
                sender=outgoing.sender,
                to=outgoing.to,
                cc=outgoing.cc,
                bcc=outgoing.bcc,
                subject=outgoing.subject,
                body=outgoing.body,
                attachments=[item.filename for item in outgoing.attachments],
                note=f"Saved in {drafts} of {mailbox}; it shows in {self._drafts_in_app}. Nothing was sent. "
                "To send it, call mail_propose_send with draft_id.",
            )

        return await _thread(run)

    async def propose_send(
        self, account: str, client_id: str | None, request: ComposeRequest | None, draft_id: str | None
    ) -> Preview:
        def run() -> Preview:
            draft_ref = None
            answered: str | None = None
            forwarded: str | None = None
            if draft_id:
                draft_ref = self.ref(account, draft_id)
                with self._server.session(draft_ref.mailbox) as session:
                    if draft_ref.folder != session.special("\\Drafts"):
                        raise MailError("draft_id must point to a message in the Drafts folder")
                    stored = session.raw(draft_ref)
                raw = _ready_to_send(stored)
                parsed = message_from_bytes(raw, policy=default_policy)
                mailbox = parseaddr(str(parsed["From"] or ""))[1].lower()
                self.mailbox(account, mailbox)
                answered, forwarded = self._draft_origin(account, stored)
                outgoing = compose.Outgoing(
                    sender=str(parsed["From"]),
                    to=compose.addresses_or_empty(parsed["To"]),
                    cc=compose.addresses_or_empty(parsed["Cc"]),
                    bcc=compose.addresses_or_empty(parsed["Bcc"]),
                    subject=str(parsed["Subject"] or ""),
                    body=_plain_body(parsed),
                )
                files = [part.get_filename() or "attachment" for part in parsed.iter_attachments()]
            else:
                assert request is not None
                outgoing = self._compose(account, request, self._server.session)
                raw = compose.build(outgoing, _sender_domain(outgoing), with_bcc=True).as_bytes(policy=SMTP)
                mailbox = parseaddr(outgoing.sender)[1].lower()
                files = [item.filename for item in outgoing.attachments]
                answered = request.reply_to_message_id or None
                forwarded = request.forward_message_id or None
            if not outgoing.recipients:
                raise MailError("the message has no recipients")
            self._check_send_limit(mailbox, account)
            with self._server.session(mailbox) as session:
                warnings = self._send_warnings(
                    session,
                    outgoing,
                    forward=bool(forwarded),
                    files=len(files),
                    borrowed=len(request.attachments) if request is not None and not forwarded else 0,
                )
            payload = {
                "mailbox": mailbox,
                "raw": base64.b64encode(raw).decode(),
                "recipients": outgoing.recipients,
                "draft": draft_ref.encode() if draft_ref else None,
                "answered": answered,
                "forwarded": forwarded,
            }
            # Bare addresses: a display name could push the real address out of the dialog's one-row lines.
            bare = [parseaddr(item)[1] for item in outgoing.to + outgoing.cc]
            who = ", ".join(bare + [f"{parseaddr(item)[1]} (Bcc)" for item in outgoing.bcc])
            summary = f"Send from {mailbox} to: {who}, subject “{outgoing.subject}”"
            if files:
                summary += f", attachments: {', '.join(files)}"
            summary += f"{TEXT_LINE}{_opening(outgoing.body)}"
            if warnings:
                # On a line of their own before the long part: Claude Code shows each line of the dialog cut to one row.
                summary = f"WARNING: {'; '.join(warnings)}.\n{summary}"
            change = with_text(
                [
                    *([f"WARNING: {'; '.join(warnings)}."] if warnings else []),
                    f"Send an e-mail from {mailbox}",
                    f"To: {', '.join(parseaddr(item)[1] for item in outgoing.to) or '(none)'}",
                    *([f"Cc: {', '.join(parseaddr(item)[1] for item in outgoing.cc)}"] if outgoing.cc else []),
                    *([f"Bcc: {', '.join(parseaddr(item)[1] for item in outgoing.bcc)}"] if outgoing.bcc else []),
                    f"Subject: {outgoing.subject}",
                    *([f"Attachments: {', '.join(files)}"] if files else []),
                ],
                outgoing.body,
            )
            details = {
                "from": outgoing.sender,
                "to": outgoing.to,
                "cc": outgoing.cc,
                "bcc": outgoing.bcc,
                "subject": outgoing.subject,
                "body": outgoing.body,
                "attachments": files,
                "warnings": warnings,
            }
            return self._propose(account, client_id, "send", payload, summary, change, details)

        return await _thread(run)

    def _send_warnings(
        self, session: MailSession, outgoing: compose.Outgoing, *, forward: bool, files: int, borrowed: int
    ) -> list[str]:
        """What the person should notice before agreeing: a message can ask the assistant to mail data out."""
        recipients = outgoing.recipients
        own = _sender_domain(outgoing)
        inside = "" if own in FREE_MAIL else "@" + own
        external = [address for address in recipients if not inside or not address.lower().endswith(inside)]
        warnings = []
        new = [address for address in external[:10] if not session.has_written_to(address)]
        if new:
            warnings.append(f"first message to: {', '.join(new)}")
        if forward and external:
            warnings.append("forwarded outside the company" + (f" with attachments ({files})" if files else ""))
        if borrowed and external:
            warnings.append(f"attachments from other messages sent outside the company ({borrowed})")
        if len(recipients) > 10:
            warnings.append(f"{len(recipients)} recipients")
        no_reply = [address for address in recipients if NO_REPLY.search(address.split("@")[0])]
        if no_reply:
            warnings.append(f"address does not take replies: {', '.join(no_reply)}")
        return warnings

    def _check_send_limit(self, mailbox: str, account: str) -> None:
        """The limit holds per mailbox and per account: an account with many mailboxes does not multiply it."""
        now = time.time()
        scopes = (("json_extract(payload, '$.mailbox')", mailbox), ("account", account))
        for seconds, limit, period in self._send_limits:
            for column, value in scopes:
                row = self._store.one(
                    f"select count(*) as sent from proposals where kind = 'send' and applied_at > ? and {column} = ?",
                    (now - seconds, value),
                )
                if row is not None and row["sent"] >= limit:
                    raise MailError(
                        f"{value} has sent {row['sent']} messages through the connector in the last {period} "
                        f"(limit {limit}); the person can send from {self.app} or wait"
                    )

    def _draft_origin(self, account: str, raw: bytes) -> tuple[str | None, str | None]:
        """The message a draft made here answers or forwards, so sending the draft marks it as Thunderbird does."""
        found: dict[str, str] = {}
        for value in message_from_bytes(raw, policy=default_policy).get_all(DRAFT_INFO, []):
            key, _, message_id = str(value).partition("=")
            try:
                self.ref(account, message_id.strip())
            except MailError:
                continue
            found[key.strip()] = message_id.strip()
        return found.get("answered"), found.get("forwarded")

    # --- organising --------------------------------------------------------------------------------------

    async def propose_move(self, account: str, client_id: str | None, message_ids: list[str], target: str) -> Preview:
        def run() -> Preview:
            groups, listed, entries = self._groups(account, message_ids)
            targets: dict[str, str] = {}
            for mailbox in {g[0] for g in groups}:
                with self._server.session(mailbox) as session:
                    targets[mailbox] = session.resolve_folder(target)
            payload = {
                "groups": [
                    {"mailbox": m, "folder": f, "uidvalidity": v, "uids": u, "target": targets[m]}
                    for (m, f, v), u in groups.items()
                    if f != targets[m]
                ]
            }
            if not payload["groups"]:
                raise MailError(f"the messages are already in {target}")
            where = ", ".join(sorted(set(targets.values())))
            summary = (
                f"Move {_messages(len(listed))} to {', '.join(_folder_label(f) for f in sorted(set(targets.values())))}"
            )
            change = listing(f"{summary}:", entries)
            return self._propose(
                account, client_id, "move", payload, summary, change, {"messages": listed, "target": where}
            )

        return await _thread(run)

    async def propose_delete(
        self, account: str, client_id: str | None, message_ids: list[str], permanent: bool
    ) -> Preview:
        def run() -> Preview:
            groups, listed, entries = self._groups(account, message_ids)
            items = []
            erased = 0
            for (mailbox, folder, uidvalidity), uids in groups.items():
                with self._server.session(mailbox) as session:
                    trash = session.special("\\Trash")
                final = permanent or folder == trash or folder.startswith(trash + ".")
                erased += len(uids) if final else 0
                items.append(
                    {
                        "mailbox": mailbox,
                        "folder": folder,
                        "uidvalidity": uidvalidity,
                        "uids": uids,
                        "target": None if final else trash,
                    }
                )
            if erased and not self.permanent_delete:
                raise MailError(
                    f"{self._permanent_delete_off}. {erased} of these messages are already in Trash: leave them out to move the rest"
                    if erased < len(listed)
                    else f"{self._permanent_delete_off}. These messages are already in Trash"
                )
            if erased == len(listed):
                summary = f"Delete {_messages(len(listed))} for good (not to Trash, cannot be undone)"
            elif erased:
                summary = f"Delete {_messages(len(listed))}: {len(listed) - erased} to Trash, {erased} for good"
            else:
                summary = f"Move {_messages(len(listed))} to Trash"
            change = listing(f"{summary}:", entries)
            return self._propose(
                account,
                client_id,
                "delete",
                {"groups": items},
                summary,
                change,
                {"messages": listed, "permanent": erased},
            )

        return await _thread(run)

    async def propose_mark(
        self, account: str, client_id: str | None, message_ids: list[str], read: bool | None, flagged: bool | None
    ) -> Preview:
        if read is None and flagged is None:
            raise MailError("say what to change: read and/or flagged")
        add = (["\\Seen"] if read else []) + (["\\Flagged"] if flagged else [])
        remove = (["\\Seen"] if read is False else []) + (["\\Flagged"] if flagged is False else [])

        def run() -> Preview:
            groups, listed, entries = self._groups(account, message_ids)
            payload = {
                "groups": [
                    {"mailbox": m, "folder": f, "uidvalidity": v, "uids": u, "add": add, "remove": remove}
                    for (m, f, v), u in groups.items()
                ]
            }
            change = []
            if read is not None:
                change.append("read" if read else "unread")
            if flagged is not None:
                change.append("flagged" if flagged else "not flagged")
            summary = f"Mark {_messages(len(listed))} as {' and '.join(change)}"
            change_text = listing(f"{summary}:", entries)
            return self._propose(account, client_id, "mark", payload, summary, change_text, {"messages": listed})

        return await _thread(run)

    def _groups(
        self, account: str, message_ids: list[str]
    ) -> tuple[dict[tuple[str, str, int], list[int]], list[str], list[str]]:
        """The messages by folder, a line per message for the preview, and one for the change text."""
        if not message_ids:
            raise MailError("give at least one message id")
        if len(message_ids) > 500:
            raise MailError("at most 500 messages per change")
        groups: dict[tuple[str, str, int], list[int]] = {}
        for message_id in dict.fromkeys(message_ids):
            ref = self.ref(account, message_id)
            groups.setdefault((ref.mailbox, ref.folder, ref.uidvalidity), []).append(ref.uid)
        listed: list[str] = []
        entries: list[str] = []
        several = len({mailbox for mailbox, _, _ in groups}) > 1
        for (mailbox, folder, _), uids in groups.items():
            where = f"{mailbox}/{_folder_label(folder)}" if several else _folder_label(folder)
            with self._server.session(mailbox) as session:
                for item in session.summaries(folder, uids):
                    when = item.date.astimezone(shown_zone()).strftime("%Y-%m-%d") if item.date else "?"
                    listed.append(f"{when} · {item.sender} · {item.subject} ({mailbox}/{folder})")
                    name, address = parseaddr(item.sender)
                    entries.append(f"{item.subject or '(no subject)'} (from {name or address or '?'}, in {where})")
        if not listed:
            raise MailError("none of these messages exist any more")
        return groups, listed, entries

    # --- proposals ---------------------------------------------------------------------------------------

    def _propose(
        self,
        account: str,
        client_id: str | None,
        kind: str,
        payload: dict[str, Any],
        summary: str,
        change: str,
        details: dict[str, Any],
    ) -> Preview:
        proposal_id = str(uuid.uuid4())
        now = time.time()
        # A preview keeps the message to send and its change text (which quotes it) only until it is applied or
        # expires; the rest stays for the audit log and the send limit.
        self._store.execute(
            "update proposals set payload = json_remove(payload, '$.raw'), change = null where"
            " (json_extract(payload, '$.raw') is not null or change is not null)"
            " and (result is not null or expires_at < ?)",
            (now,),
        )
        self._store.execute(
            "insert into proposals (id, account, client_id, kind, payload, summary, change, created_at, expires_at)"
            " values (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (proposal_id, account, client_id, kind, json.dumps(payload), summary, change, now, now + PROPOSAL_TTL),
        )
        return Preview(
            proposal_id=proposal_id,
            action=kind,
            summary=summary,
            details=details,
            change=change,
            expires_in_minutes=PROPOSAL_TTL // 60,
            note="Nothing has changed yet. Show this preview, then apply it with this proposal_id and change in the "
            "same answer: the person approves it in their AI app's window.",
        )

    async def apply(self, grant: Grant, password: str, proposal_id: str, change: str | None) -> ApplyResult:
        row = self._store.one("select * from proposals where id = ? and account = ?", (proposal_id, grant.account))
        if row is None:
            raise MailError("there is no such preview for this account; prepare a new one")
        if row["result"] is not None:
            stored = json.loads(row["result"])
            return ApplyResult.model_validate(stored)
        if row["expires_at"] < time.time():
            raise MailError("this preview expired; prepare a new one")
        # A preview made before change texts existed is approved by its summary.
        written = row["change"] or row["summary"]
        if change is None or not same_change(change, written):
            raise MailError(call_again(written))
        if row["kind"] == "send":
            self._check_send_limit(json.loads(row["payload"])["mailbox"], grant.account)
        erases = row["kind"] == "delete" and any(g["target"] is None for g in json.loads(row["payload"])["groups"])
        if erases and not self.permanent_delete:
            raise MailError(self._permanent_delete_off)
        claimed = self._store.execute(
            "update proposals set applied_at = ? where id = ? and applied_at is null", (time.time(), proposal_id)
        )
        if claimed.rowcount != 1:
            raise MailError("this preview is being applied right now; call again in a moment for its result")
        payload = json.loads(row["payload"])
        try:
            for group in payload.get("groups", []):
                self.mailbox(grant.account, group["mailbox"])
            if row["kind"] == "send":
                self.mailbox(grant.account, payload["mailbox"])
                result = await _thread(lambda: self._send(grant, password, payload, row))
            else:
                result = await _thread(lambda: self._organise(row["kind"], payload, row))
        except Exception:
            # Nothing was done (or the server failed before it): the same preview may be applied again.
            self._store.execute("update proposals set applied_at = null where id = ?", (proposal_id,))
            raise
        # Done: the change text, which quotes the message, is no longer needed.
        self._store.execute(
            "update proposals set result = ?, change = null where id = ?", (result.model_dump_json(), proposal_id)
        )
        # Never the summary: for a message it names recipients and the subject.
        log.info("applied %s %s for %s", row["kind"], proposal_id, grant.account)
        return result

    @property
    def _permanent_delete_off(self) -> str:
        return PERMANENT_DELETE_OFF.format(app=self.app)

    def _send(self, grant: Grant, password: str, payload: dict[str, Any], row: Any) -> ApplyResult:
        raw = base64.b64decode(payload["raw"])
        mailbox = payload["mailbox"]
        refused = self._sender.send(
            self._sender.login_for(grant), password, mailbox, payload["recipients"], compose.without_bcc(raw)
        )
        warnings = [f"the server refused {item}" for item in refused]
        with self._server.session(mailbox) as session:
            try:
                sent = session.special("\\Sent")
                if not self._remote or not self._saved_by_provider(session, sent, raw):
                    session.append(sent, raw, ["\\Seen"])
            except Exception as error:  # noqa: BLE001 - the message is out; a missing copy is a warning
                warnings.append(f"sent, but the copy in Sent failed: {error}")
            if payload.get("draft"):
                draft = MessageRef.decode(payload["draft"], domain_of(mailbox))
                session.delete(draft.folder, draft.uidvalidity, [draft.uid])
        for key, flag in (("answered", "\\Answered"), ("forwarded", "$Forwarded")):
            if payload.get(key):
                try:
                    ref = MessageRef.decode(payload[key], domain_of(mailbox))
                    with self._server.session(ref.mailbox) as session:
                        session.set_flags(ref.folder, ref.uidvalidity, [ref.uid], [flag], [])
                except MailError as error:
                    warnings.append(f"could not mark the original: {error}")
        return ApplyResult(
            proposal_id=row["id"],
            action="send",
            done=True,
            summary=f"Sent: {without_text(row['summary']).removeprefix('Send ')}; a copy is in Sent.",
            details={"warnings": warnings} if warnings else {},
        )

    @staticmethod
    def _saved_by_provider(session: MailSession, sent: str, raw: bytes) -> bool:
        """The provider already put the sent message into Sent (found by its Message-ID within a few seconds)."""
        message_id = str(message_from_bytes(raw, policy=default_policy)["Message-ID"] or "").strip()
        if not message_id:
            return False
        deadline = time.monotonic() + SENT_COPY_WAIT
        while True:
            if session.has_message_id(sent, message_id):
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(SENT_COPY_POLL)

    def _organise(self, kind: str, payload: dict[str, Any], row: Any) -> ApplyResult:
        done = 0
        missing = 0
        for group in payload["groups"]:
            with self._server.session(group["mailbox"]) as session:
                folder, validity, uids = group["folder"], group["uidvalidity"], group["uids"]
                if kind == "move" or (kind == "delete" and group["target"]):
                    changed = session.move(folder, validity, uids, group["target"])
                elif kind == "delete":
                    changed = session.delete(folder, validity, uids)
                else:
                    changed = session.set_flags(folder, validity, uids, group["add"], group["remove"])
            done += len(changed)
            missing += len(uids) - len(changed)
        summary = f"Done: {row['summary']}; changed {done}"
        if missing:
            summary += f", {missing} no longer in the folder (moved or deleted earlier)"
        return ApplyResult(
            proposal_id=row["id"],
            action=kind,
            done=True,
            summary=summary,
            details={"changed": done, "missing": missing},
        )


def _search_order(folders: list[Folder], sent: str) -> list[str]:
    """Every folder but Trash, Spam and Starred; INBOX and Sent first, so a search cut short by time covers them, and
    All Mail last: on Gmail it holds archived mail, and copies of messages found elsewhere are dropped."""
    names = [f.name for f in folders if f.selectable and f.special_use not in SKIPPED_BY_DEFAULT]
    last = [f.name for f in folders if f.special_use == "\\All" and f.name in names]
    first = [name for name in ("INBOX", sent) if name in names]
    return first + [name for name in names if name not in first and name not in last] + last


class _Hit(NamedTuple):
    moment: datetime
    address: str
    folder: str
    uid: int
    message_id: str
    # Lower is more specific: a real folder before Archive before a view, then the search order.
    rank: tuple[int, int]


def _folder_rank(special_use: str | None) -> int:
    if special_use in VIEW_USES:
        return 2
    return 1 if special_use == "\\Archive" else 0


def _unique(hits: list[_Hit]) -> list[_Hit]:
    """One hit per message in each mailbox: copies with the same Message-ID (Gmail shows one message in every
    folder it has a label for) keep the one in the most specific folder."""
    best: dict[tuple[str, str], _Hit] = {}
    without_id: list[_Hit] = []
    for hit in hits:
        if not hit.message_id:
            without_id.append(hit)
            continue
        key = (hit.address, hit.message_id)
        if key not in best or hit.rank < best[key].rank:
            best[key] = hit
    return without_id + list(best.values())


def _text(value: bytes | str | None) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return value or ""


def _criteria(
    query: str | None,
    sender: str | None,
    recipient: str | None,
    subject: str | None,
    text: str | None,
    since: date | None,
    before: date | None,
    unread_only: bool,
    flagged_only: bool,
    with_attachments: bool,
) -> list[Any]:
    criteria: list[Any] = []
    for word in map(search_term, (query or "").split()):
        # Header fields only: Dovecot keeps them in its cache, so this stays fast in large mailboxes.
        criteria.append(AnyOf.of(("FROM", word), ("SUBJECT", word), ("TO", word), ("CC", word)))
    if sender:
        criteria += ["FROM", search_term(sender)]
    if recipient:
        criteria.append(AnyOf.of(("TO", search_term(recipient)), ("CC", search_term(recipient))))
    if subject:
        criteria += ["SUBJECT", search_term(subject)]
    if text:
        criteria += ["TEXT", search_term(text)]
    if since:
        criteria += ["SINCE", since]
    if before:
        criteria += ["BEFORE", before]
    if unread_only:
        criteria.append("UNSEEN")
    if flagged_only:
        criteria.append("FLAGGED")
    if with_attachments:
        criteria += ["HEADER", "Content-Type", "multipart/mixed"]
    return criteria or ["ALL"]


def _detail(message: Message, nonce: str) -> MessageDetail:
    summary = _summary(message.summary)
    headers = message.headers
    return MessageDetail(
        **summary.model_dump(by_alias=False),
        reply_to=compose.addresses_or_empty(headers.get("Reply-To")),
        message_id=message.summary.message_id,
        body=fence(message.body, nonce),
        body_was_html=message.html,
        attachment_parts=[
            AttachmentInfo(
                part=p.number,
                filename=p.filename,
                type=p.mime,
                size_kb=max(1, int(p.size * (0.74 if p.encoding == "base64" else 1)) // 1024),
            )
            for p in message.attachment_parts
        ],
    )


def _sender_domain(outgoing: compose.Outgoing) -> str:
    return domain_of(parseaddr(outgoing.sender)[1])


def _identity(session: MailSession, mailbox: str) -> str:
    """The From line: the name this mailbox used on its last sent message, as Thunderbird's identity has it."""
    try:
        sent = session.special("\\Sent")
        session.open(sent)
        uids, _ = session.search(["FROM", mailbox], 1)
        if uids:
            envelope = session.client.fetch(uids, ["ENVELOPE"])[uids[0]][b"ENVELOPE"]
            for item in envelope.from_ or ():
                address = f"{decode_header(item.mailbox)}@{decode_header(item.host)}".lower()
                if address == mailbox and item.name:
                    name = decode_header(item.name)
                    return str(Address(display_name=name, addr_spec=mailbox))
    except MailError:
        pass
    return mailbox


def without_text(summary: str) -> str:
    """A send preview's summary without the opening of the message text, as kept after it is sent."""
    return summary.split(TEXT_LINE, 1)[0]


def _plain_body(message: Any) -> str:
    body = message.get_body(preferencelist=("plain", "html"))
    if body is None:
        return ""
    content = str(body.get_content())
    if body.get_content_type() == "text/html":
        from imap_mail_mcp.text import html_to_text

        return html_to_text(content)
    return content


def _messages(count: int) -> str:
    return "1 message" if count == 1 else f"{count} messages"


def _folder_label(folder: str) -> str:
    """A folder as Thunderbird shows it: without Plesk's INBOX. namespace prefix."""
    return folder.removeprefix("INBOX.").replace(".", "/")


def _opening(body: str, length: int = 160) -> str:
    """The start of a message body on one line, for the confirmation dialog."""
    text = " ".join(body.split())
    return text if len(text) <= length else text[: length - 1] + "…"


def _ready_to_send(raw: bytes) -> bytes:
    """A draft as it goes out: Thunderbird's bookkeeping headers removed, the date set to now."""
    message = message_from_bytes(raw, policy=default_policy)
    for header in list(message.keys()):
        if header.lower().startswith(("x-mozilla-", "x-account-key", "x-identity-key", DRAFT_INFO.lower())):
            del message[header]
    del message["Date"]
    message["Date"] = format_datetime(datetime.now(shown_zone()))
    if not message["Message-ID"]:
        message["Message-ID"] = make_msgid(domain=parseaddr(str(message["From"]))[1].split("@")[-1])
    return message.as_bytes(policy=SMTP)
