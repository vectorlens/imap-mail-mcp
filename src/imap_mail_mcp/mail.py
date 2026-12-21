"""IMAP access to the Dovecot mailboxes.

Every mailbox is opened with Dovecot's master user (`office@example.com*imap-mail-mcp`), so the connector never needs
other people's passwords. Reading uses EXAMINE and BODY.PEEK: nothing read through the connector becomes "read" in
Thunderbird. A person's own password is checked with a plain LOGIN, which is also how Dovecot sees a revoked one.
"""

import base64
import binascii
import contextlib
import email.header
import email.policy
import imaplib
import logging
import quopri
import random
import re
import ssl
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from email.message import EmailMessage
from email.parser import BytesHeaderParser
from typing import Any, Protocol
from urllib.parse import unquote_to_bytes

from imapclient import IMAPClient, literal
from imapclient.exceptions import IMAPClientError

from imap_mail_mcp.config import LocalSettings
from imap_mail_mcp.text import clean, decode_text, html_to_text, says_more

log = logging.getLogger(__name__)

# RFC 6154, plus \\Important (Gmail). \\All, \\Flagged and \\Important are views of messages kept in other folders.
SPECIAL_USES = ("\\Sent", "\\Drafts", "\\Trash", "\\Junk", "\\Archive", "\\All", "\\Flagged", "\\Important")
DEFAULT_FOLDERS = {"\\Sent": "INBOX.Sent", "\\Drafts": "INBOX.Drafts", "\\Trash": "INBOX.Trash", "\\Junk": "INBOX.Spam"}
PER_MAILBOX_SESSIONS = 4
CONNECT_TIMEOUT = 10.0
COMMAND_TIMEOUT = 120.0
MAX_REFERENCES = 20
# Message ids one thread search looks for (the References above plus replies found in the first round).
MAX_THREAD_IDS = 60
TEXT_PART_BYTES = 2_000_000


PREVIEW_HTML_BYTES = 8000
PREVIEW_CHARS = 200
DIFFERENT_VERSIONS = "[note: the plain-text version of this message differs from the HTML version Thunderbird shows; the HTML version follows]"


class MailError(Exception):
    """A problem the person can act on; the message goes to the assistant as is."""


class MailServerUnavailable(MailError):
    pass


# --- identifiers ---------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class MessageRef:
    """Where a message lives. UIDVALIDITY guards against a folder that was recreated since the id was given out."""

    mailbox: str
    folder: str
    uidvalidity: int
    uid: int

    def encode(self) -> str:
        folder = base64.urlsafe_b64encode(self.folder.encode()).decode().rstrip("=")
        return f"{self.mailbox.split('@')[0]}/{self.uidvalidity}/{self.uid}/{folder}"

    @classmethod
    def decode(cls, value: str, domain: str) -> "MessageRef":
        try:
            local, uidvalidity, uid, folder = value.strip().split("/", 3)
            name = base64.urlsafe_b64decode(folder + "=" * (-len(folder) % 4)).decode()
            return cls(f"{local.lower()}@{domain}", name, int(uidvalidity), int(uid))
        except (ValueError, binascii.Error, UnicodeDecodeError) as error:
            raise MailError(f"'{value}' is not a message id from this connector") from error


# --- message structure ---------------------------------------------------------------------------------------


@dataclass
class Part:
    number: str
    mime: str
    params: dict[str, str]
    encoding: str
    size: int
    disposition: str | None
    filename: str | None
    children: list["Part"] = field(default_factory=list)

    @property
    def is_attachment(self) -> bool:
        if self.children:
            return False
        if self.disposition == "attachment":
            return True
        if self.mime == "message/rfc822":
            return True
        return bool(self.filename) and not self.mime.startswith("text/")

    @property
    def charset(self) -> str | None:
        return self.params.get("charset")


def _s(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value)


# IMAP syntax characters imapclient would send unquoted (it quotes only spaces, quotes and backslashes).
_SYNTAX = frozenset("(){%*]")


def search_term(value: str) -> str | bytes:
    """A value typed by the person. Printable ASCII goes as an atom or a quoted string; 8-bit text and IMAP syntax
    characters go as a literal. Either way parentheses, quotes and the like are not query syntax."""
    if value.isascii() and value.isprintable() and not _SYNTAX & set(value):
        return value
    term: bytes = literal(value.encode("utf-8"))
    return term


@dataclass(frozen=True)
class AnyOf:
    """A SEARCH criterion matching any of `keys`, each one search key with its arguments (e.g. ("FROM", term)).

    Some servers' SEARCH parsers (seen at a large free mail provider) refuse, or answer wrongly, an OR whose operand
    is itself an OR, and stall on a literal inside parentheses. Every server takes an OR of parenthesised groups of
    atoms and quoted strings, and a literal outside parentheses, so `variants` uses only those shapes: one balanced
    tree for the keys without literals, and plain `OR a b` pairs for keys with one, each searched on its own."""

    keys: tuple[tuple[Any, ...], ...]

    @classmethod
    def of(cls, *keys: Sequence[Any]) -> "AnyOf":
        if not keys:
            raise ValueError("AnyOf needs at least one search key")
        return cls(tuple(tuple(key) for key in keys))

    def variants(self) -> list[list[Any]]:
        """Criteria whose matches, put together, are this criterion's matches."""
        plain = [key for key in self.keys if not any(isinstance(item, literal) for item in key)]
        spelled = [key for key in self.keys if key not in plain]
        found = [_or_tree(plain)] if plain else []
        found += [_or_tree(spelled[i : i + 2]) for i in range(0, len(spelled), 2)]
        return found


def _or_tree(keys: Sequence[tuple[Any, ...]]) -> list[Any]:
    if len(keys) == 1:
        return list(keys[0])
    half = len(keys) // 2
    return ["OR", *_operand(keys[:half]), *_operand(keys[half:])]


def _operand(keys: Sequence[tuple[Any, ...]]) -> list[Any]:
    return list(keys[0]) if len(keys) == 1 else [_or_tree(keys)]


# SEARCH commands one search may take (an 8-bit word in `query` takes two per word).
MAX_SEARCH_COMMANDS = 16


def search_commands(criteria: Sequence[Any]) -> list[list[Any]]:
    """The SEARCH criteria to send, whose matches put together are `criteria`'s; AnyOf items are expanded."""
    commands: list[list[Any]] = [[]]
    for item in criteria:
        options = item.variants() if isinstance(item, AnyOf) else [[item]]
        commands = [command + option for command in commands for option in options]
        if len(commands) > MAX_SEARCH_COMMANDS:
            raise MailError(
                "this search has too many words with accented letters or symbols; use fewer words, or sender "
                "or subject instead of query"
            )
    return [command or ["ALL"] for command in commands]


def decode_header(value: Any) -> str:
    return clean(_decode_header(value))


def _decode_header(value: Any) -> str:
    text = _s(value)
    if "=?" not in text:
        return text
    try:
        return str(email.header.make_header(email.header.decode_header(text)))
    except (email.errors.HeaderParseError, LookupError, UnicodeDecodeError):
        return text


def _params(raw: Any) -> dict[str, str]:
    """Body parameters, with RFC 2231 values (filename*=utf-8''...) and their continuations decoded."""
    if not raw or not isinstance(raw, list | tuple):
        return {}
    items = list(raw)
    extended: dict[str, list[tuple[str, str]]] = {}
    plain: dict[str, str] = {}
    for index in range(0, len(items) - 1, 2):
        key, value = _s(items[index]).lower(), _s(items[index + 1])
        if "*" in key:
            base, _, rest = key.partition("*")
            extended.setdefault(base, []).append((rest, value))
        else:
            plain[key] = decode_header(value)
    for base, pieces in extended.items():
        pieces.sort(key=lambda piece: int(re.sub(r"\D", "", piece[0]) or 0))
        joined = "".join(value for _, value in pieces)
        charset = "utf-8"
        if pieces[0][0].endswith("*") or pieces[0][0] == "":
            match = re.match(r"^([\w-]*)'[\w-]*'(.*)$", joined)
            if match:
                charset, joined = match.group(1) or "utf-8", match.group(2)
        try:
            plain[base] = unquote_to_bytes(joined).decode(charset, "replace")
        except LookupError:
            plain[base] = unquote_to_bytes(joined).decode("utf-8", "replace")
    return plain


def parse_structure(raw: Any, number: str = "") -> Part:
    """BODYSTRUCTURE as imapclient returns it, numbered as IMAP numbers BODY[...] sections."""
    if isinstance(raw[0], list | tuple) and raw and isinstance(raw[0], list):
        children = [
            parse_structure(child, f"{number}.{index}" if number else str(index))
            for index, child in enumerate(raw[0], 1)
        ]
        params = _params(raw[2]) if len(raw) > 2 else {}
        disposition = raw[3] if len(raw) > 3 else None
        return Part(
            number or "",
            f"multipart/{_s(raw[1]).lower()}",
            params,
            "",
            0,
            _s(disposition[0]).lower() if isinstance(disposition, tuple) and disposition else None,
            None,
            children,
        )
    mime = f"{_s(raw[0]).lower()}/{_s(raw[1]).lower()}"
    params = _params(raw[2])
    encoding = _s(raw[5]).lower()
    size = int(raw[6] or 0)
    # The disposition sits after the type-specific fields: text has a line count, message/rfc822 three more.
    offset = 9 if mime.startswith("text/") else 11 if mime == "message/rfc822" else 8
    disposition_raw = raw[offset] if len(raw) > offset else None
    disposition = None
    filename = params.get("name")
    if isinstance(disposition_raw, tuple) and disposition_raw:
        disposition = _s(disposition_raw[0]).lower()
        found = _params(disposition_raw[1]) if len(disposition_raw) > 1 else {}
        filename = found.get("filename") or filename
    return Part(number or "1", mime, params, encoding, size, disposition, filename)


def leaves(part: Part) -> Iterator[Part]:
    if part.children:
        for child in part.children:
            yield from leaves(child)
    else:
        yield part


def attachments(part: Part) -> list[Part]:
    return [leaf for leaf in leaves(part) if leaf.is_attachment]


def text_parts(part: Part, prefer: str = "text/plain") -> list[Part]:
    """The parts that make up the readable body: the preferred type where an alternative offers it, else the other."""
    if part.children:
        if part.mime == "multipart/alternative":
            for wanted in dict.fromkeys((prefer, "text/plain", "text/html")):
                for child in part.children:
                    chosen = text_parts(child, prefer)
                    if chosen and all(leaf.mime == wanted for leaf in chosen):
                        return chosen
            return text_parts(part.children[-1], prefer)
        return [leaf for child in part.children for leaf in text_parts(child, prefer)]
    if part.mime in ("text/plain", "text/html") and not part.is_attachment:
        return [part]
    return []


def decode_transfer(data: bytes, encoding: str) -> bytes:
    if encoding == "base64":
        try:
            return base64.b64decode(data, validate=False)
        except binascii.Error:
            # Damaged, or cut short by a partial fetch: decode the whole 4-character groups.
            clean = re.sub(rb"[^A-Za-z0-9+/]", b"", data)
            return base64.b64decode(clean[: len(clean) - len(clean) % 4])
    if encoding == "quoted-printable":
        return quopri.decodestring(data)
    return data


# --- data returned to the tools ------------------------------------------------------------------------------


@dataclass
class Folder:
    name: str
    special_use: str | None
    selectable: bool
    messages: int | None = None
    unseen: int | None = None


@dataclass
class Summary:
    ref: MessageRef
    date: datetime | None
    sender: str
    to: list[str]
    cc: list[str]
    subject: str
    flags: list[str]
    size: int
    preview: str
    attachments: list[str]
    message_id: str | None
    in_reply_to: str | None


@dataclass
class Message:
    summary: Summary
    headers: EmailMessage
    body: str
    html: bool
    attachment_parts: list[Part]
    references: list[str]


def listed_folder(flags: Sequence[bytes | str], name: str) -> Folder:
    """A folder from one line of the server's LIST answer."""
    names = {_s(flag) for flag in flags}
    special = next((use for use in SPECIAL_USES if use in names), None)
    return Folder(name, special, "\\Noselect" not in names and "\\NonExistent" not in names)


def _address(item: Any) -> str:
    name = decode_header(item.name) if item.name else ""
    mailbox = f"{_s(item.mailbox)}@{_s(item.host)}" if item.host else _s(item.mailbox)
    return f"{name} <{mailbox}>" if name else mailbox


def _addresses(items: Any) -> list[str]:
    return [_address(item) for item in items or () if item.mailbox]


def _aware(value: Any) -> datetime | None:
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


# --- sessions ------------------------------------------------------------------------------------------------


class MailSession:
    """One logged-in IMAP connection to one mailbox. Not thread-safe; used inside one worker thread."""

    def __init__(self, client: IMAPClient, mailbox: str):
        self.client = client
        self.mailbox = mailbox
        self._folders: list[Folder] | None = None
        self._selected: tuple[str, bool] | None = None
        self._uidvalidity = 0

    # folders

    def folders(self, with_counts: bool = False) -> list[Folder]:
        if self._folders is None:
            self._folders = [listed_folder(flags, name) for flags, _, name in self.client.list_folders()]
        if with_counts:
            for folder in self._folders:
                if folder.selectable and folder.messages is None:
                    status = self.client.folder_status(folder.name, [b"MESSAGES", b"UNSEEN"])
                    folder.messages = int(status.get(b"MESSAGES", 0))
                    folder.unseen = int(status.get(b"UNSEEN", 0))
        return self._folders

    def special(self, use: str) -> str:
        for folder in self.folders():
            if folder.special_use == use:
                return folder.name
        return DEFAULT_FOLDERS[use]

    def resolve_folder(self, wanted: str) -> str:
        """A folder by its exact name, case-insensitively, without the INBOX. prefix, or by special use."""
        folders = [folder for folder in self.folders() if folder.selectable]
        aliases = {
            "sent": "\\Sent",
            "wysłane": "\\Sent",
            "gesendet": "\\Sent",
            "enviados": "\\Sent",
            "drafts": "\\Drafts",
            "szkice": "\\Drafts",
            "entwürfe": "\\Drafts",
            "borradores": "\\Drafts",
            "trash": "\\Trash",
            "kosz": "\\Trash",
            "papierkorb": "\\Trash",
            "papelera": "\\Trash",
            "spam": "\\Junk",
            "junk": "\\Junk",
        }
        for candidate in (wanted, f"INBOX.{wanted}"):
            for folder in folders:
                if folder.name == candidate:
                    return folder.name
            for folder in folders:
                if folder.name.lower() == candidate.lower():
                    return folder.name
        use = aliases.get(wanted.strip().lower())
        if use:
            return self.special(use)
        names = ", ".join(folder.name for folder in folders)
        raise MailError(f"there is no folder '{wanted}' in {self.mailbox}; folders: {names}")

    def open(self, folder: str, *, write: bool = False) -> int:
        """EXAMINE for reading, SELECT only for a confirmed change; returns UIDVALIDITY."""
        if self._selected != (folder, write):
            try:
                response = self.client.select_folder(folder, readonly=not write)
            except IMAPClientError as error:
                raise MailError(f"cannot open folder '{folder}' in {self.mailbox}: {error}") from error
            self._selected = (folder, write)
            self._uidvalidity = int(response[b"UIDVALIDITY"])
        return self._uidvalidity

    def check(self, ref: MessageRef, *, write: bool = False) -> None:
        if self.open(ref.folder, write=write) != ref.uidvalidity:
            raise MailError("the folder of this message changed since it was listed; search again for a fresh id")

    # reading

    def search(self, criteria: Sequence[Any], limit: int) -> tuple[list[int], int]:
        """Matching UIDs, newest arrival first, at most `limit`, and the total number of matches."""
        commands = search_commands(criteria)
        if len(commands) == 1 and self.client.has_capability("SORT"):
            try:
                uids = list(self.client.sort(["REVERSE", "ARRIVAL"], commands[0], charset="UTF-8"))
            except imaplib.IMAP4.error as error:
                raise self._refused(error) from error
        else:
            # Servers without SORT (Gmail, among others): UIDs grow with arrival in a folder.
            uids = sorted(self._matching(commands), reverse=True)
        return uids[:limit], len(uids)

    def _matching(self, commands: list[list[Any]]) -> set[int]:
        found: set[int] = set()
        for command in commands:
            try:
                found.update(self.client.search(command, charset="UTF-8"))
            except imaplib.IMAP4.error as error:
                raise self._refused(error) from error
        return found

    def _refused(self, error: Exception) -> MailError:
        folder = self._selected[0] if self._selected else "?"
        return MailError(f"the mail server refused the search in {self.mailbox}/{folder}: {error}")

    def summaries(self, folder: str, uids: Sequence[int]) -> list[Summary]:
        if not uids:
            return []
        uidvalidity = self.open(folder)
        server_previews = self.client.has_capability("PREVIEW")
        items = ["ENVELOPE", "FLAGS", "INTERNALDATE", "RFC822.SIZE", "BODYSTRUCTURE"]
        data = self.client.fetch(list(uids), [*items, "PREVIEW"] if server_previews else items)
        result = []
        html_only: dict[str, list[tuple[int, Part]]] = {}
        for uid in uids:
            item = data.get(uid)
            if item is None:
                continue
            envelope = item[b"ENVELOPE"]
            structure = parse_structure(item[b"BODYSTRUCTURE"])
            body = text_parts(structure)
            preview = clean(_s(item.get(b"PREVIEW"))).strip()
            if body and (not server_previews or all(part.mime == "text/html" for part in body)):
                html_only.setdefault(body[0].number, []).append((uid, body[0]))
                preview = ""
            result.append(
                Summary(
                    ref=MessageRef(self.mailbox, folder, uidvalidity, uid),
                    date=_aware(item.get(b"INTERNALDATE")) or _aware(envelope.date),
                    sender=", ".join(_addresses(envelope.from_)),
                    to=_addresses(envelope.to),
                    cc=_addresses(envelope.cc),
                    subject=decode_header(envelope.subject),
                    flags=[_s(flag) for flag in item.get(b"FLAGS", ()) if _s(flag) != "\\Recent"],
                    size=int(item.get(b"RFC822.SIZE", 0)),
                    preview=preview,
                    attachments=[part.filename or part.mime for part in attachments(structure)],
                    message_id=_s(envelope.message_id) or None,
                    in_reply_to=_s(envelope.in_reply_to) or None,
                )
            )
        if html_only:
            previews = self._html_previews(html_only)
            result = [replace(item, preview=previews.get(item.ref.uid, "")) for item in result]
        return result

    def _html_previews(self, wanted: dict[str, list[tuple[int, Part]]]) -> dict[int, str]:
        """Dovecot's PREVIEW of an HTML-only message includes text the message hides (display:none), where
        instructions to an assistant can sit. These previews are made from the start of the HTML instead (and from
        the start of the text on servers without PREVIEW)."""
        previews: dict[int, str] = {}
        for number, items in wanted.items():
            fetched = self.client.fetch([uid for uid, _ in items], [f"BODY.PEEK[{number}]<0.{PREVIEW_HTML_BYTES}>"])
            for uid, part in items:
                raw = fetched.get(uid, {}).get(f"BODY[{number}]<0>".encode())
                if raw:
                    content = decode_text(decode_transfer(raw, part.encoding), part.charset)
                    text = html_to_text(content, mark_hidden=False) if part.mime == "text/html" else clean(content)
                    previews[uid] = " ".join(text.split())[:PREVIEW_CHARS]
        return previews

    def read(self, ref: MessageRef, max_chars: int) -> Message:
        self.check(ref)
        meta = self.client.fetch([ref.uid], ["BODYSTRUCTURE", "BODY.PEEK[HEADER]"]).get(ref.uid)
        if meta is None:
            raise MailError("this message no longer exists in that folder (moved or deleted)")
        structure = parse_structure(meta[b"BODYSTRUCTURE"])
        headers = BytesHeaderParser(policy=email.policy.default).parsebytes(meta[b"BODY[HEADER]"])
        chosen = text_parts(structure)
        as_shown = text_parts(structure, prefer="text/html")
        numbers = list(dict.fromkeys(part.number for part in [*chosen, *as_shown]))
        # At most TEXT_PART_BYTES of each text part: the body shown is cut to max_chars anyway, and a crafted
        # multi-megabyte part would otherwise be parsed whole.
        sections = [f"BODY.PEEK[{n}]<0.{TEXT_PART_BYTES}>" for n in numbers]
        fetched = self.client.fetch([ref.uid], sections).get(ref.uid, {}) if numbers else {}

        def text_of(parts: list[Part]) -> str:
            texts: list[str] = []
            for part in parts:
                raw = fetched.get(f"BODY[{part.number}]<0>".encode()) or fetched.get(f"BODY[{part.number}]".encode())
                raw = raw or b""
                decoded = decode_text(decode_transfer(raw, part.encoding), part.charset)
                texts.append((html_to_text(decoded) if part.mime == "text/html" else decoded).strip())
            return "\n\n".join(text for text in texts if text)

        body = text_of(chosen)
        html = any(part.mime == "text/html" for part in chosen)
        if [part.number for part in as_shown] != [part.number for part in chosen]:
            html_body = text_of(as_shown)
            if says_more(html_body, body):
                body = f"{DIFFERENT_VERSIONS}\n\n{html_body}"
                html = True
        if len(body) > max_chars:
            body = body[:max_chars] + f"\n[… cut short; the message has {len(body)} characters]"
        summary = self.summaries(ref.folder, [ref.uid])[0]
        # The newest few are enough to find a thread; a crafted header with thousands of ids would turn into one
        # enormous IMAP search.
        references = (headers.get("References") or "").split()[-MAX_REFERENCES:]
        return Message(summary, headers, body, html, attachments(structure), references)

    def part(self, ref: MessageRef, number: str, max_bytes: int) -> tuple[Part, bytes]:
        """One part, decoded; raises MailError when it is larger than max_bytes (before downloading it)."""
        self.check(ref)
        meta = self.client.fetch([ref.uid], ["BODYSTRUCTURE"]).get(ref.uid)
        if meta is None:
            raise MailError("this message no longer exists in that folder (moved or deleted)")
        found = next((leaf for leaf in leaves(parse_structure(meta[b"BODYSTRUCTURE"])) if leaf.number == number), None)
        if found is None:
            raise MailError(f"the message has no part {number}; get_message lists its attachments")
        if found.size * 3 // 4 > max_bytes:
            raise MailError(
                f"{found.filename or found.mime} has about {found.size * 3 // 4 // 1_000_000} MB, more than the "
                f"{max_bytes // 1_000_000} MB that can be read here; the person can open it in Thunderbird"
            )
        raw = self.client.fetch([ref.uid], [f"BODY.PEEK[{number}]"]).get(ref.uid, {})
        return found, decode_transfer(raw.get(f"BODY[{number}]".encode(), b"") or b"", found.encoding)

    def raw(self, ref: MessageRef) -> bytes:
        self.check(ref)
        data = self.client.fetch([ref.uid], ["BODY.PEEK[]"]).get(ref.uid)
        if data is None:
            raise MailError("this message no longer exists in that folder (moved or deleted)")
        return bytes(data[b"BODY[]"])

    def has_written_to(self, address: str) -> bool:
        """Whether this mailbox ever sent mail to the address (Sent). Mail received from it does not count: anyone
        can write first, also to ask the assistant to send something back."""
        term = search_term(address)
        self.open(self.special("\\Sent"))
        return bool(self._matching(search_commands([AnyOf.of(("TO", term), ("CC", term), ("BCC", term))])))

    def find_by_message_id(self, folder: str, message_ids: Sequence[str]) -> list[int]:
        """UIDs of messages whose Message-ID, In-Reply-To or References mention any of the ids."""
        ids = [mid for mid in dict.fromkeys(message_ids) if mid][:MAX_THREAD_IDS]
        if not ids:
            return []
        self.open(folder)
        keys = [
            ("HEADER", header, search_term(mid))
            for mid in ids
            for header in ("Message-ID", "In-Reply-To", "References")
        ]
        return sorted(self._matching(search_commands([AnyOf.of(*keys)])))

    def has_message_id(self, folder: str, message_id: str) -> bool:
        """A message with exactly this Message-ID is in the folder now (also one that arrived a moment ago)."""
        self.open(folder)
        self.client.noop()
        return bool(self._matching(search_commands(["HEADER", "Message-ID", search_term(message_id)])))

    # changing

    def append(self, folder: str, raw: bytes, flags: Sequence[str], when: datetime | None = None) -> MessageRef | None:
        response = self.client.append(folder, raw, flags=list(flags), msg_time=when)
        match = re.search(rb"APPENDUID (\d+) (\d+)", response or b"")
        if match is None:
            return None
        return MessageRef(self.mailbox, folder, int(match.group(1)), int(match.group(2)))

    def move(self, folder: str, uidvalidity: int, uids: Sequence[int], target: str) -> list[int]:
        """Moves the messages that still exist; returns the UIDs moved."""
        present = self._present(folder, uidvalidity, uids)
        if present and self.client.has_capability("MOVE"):
            self.client.move(present, target)
        elif present:
            # Servers without MOVE: copy, then remove only these messages (UID EXPUNGE needs UIDPLUS; without it they
            # stay marked as deleted, as other mail apps leave them).
            self.client.copy(present, target)
            self.client.delete_messages(present)
            if self.client.has_capability("UIDPLUS"):
                self.client.uid_expunge(present)
        return present

    def delete(self, folder: str, uidvalidity: int, uids: Sequence[int]) -> list[int]:
        present = self._present(folder, uidvalidity, uids)
        if present:
            self.client.delete_messages(present)
            if self.client.has_capability("UIDPLUS"):
                self.client.uid_expunge(present)
        return present

    def set_flags(
        self, folder: str, uidvalidity: int, uids: Sequence[int], add: Sequence[str], remove: Sequence[str]
    ) -> list[int]:
        present = self._present(folder, uidvalidity, uids)
        if present and add:
            self.client.add_flags(present, list(add))
        if present and remove:
            self.client.remove_flags(present, list(remove))
        return present

    def _present(self, folder: str, uidvalidity: int, uids: Sequence[int]) -> list[int]:
        if self.open(folder, write=True) != uidvalidity:
            return []
        found = set(self.client.search(["UID", ",".join(str(uid) for uid in uids)])) if uids else set()
        return [uid for uid in uids if uid in found]


class Sessions(Protocol):
    """Opens logged-in sessions to mailboxes: Dovecot's master user (local mode) or the person's own login
    (remote mode)."""

    def session(self, mailbox: str, timeout: float = COMMAND_TIMEOUT) -> AbstractContextManager[MailSession]: ...


class MailServer:
    """Opens sessions to the Dovecot server; a few at a time per mailbox (Dovecot counts connections per user+IP)."""

    def __init__(self, local: LocalSettings, tls_verify: bool):
        self._local = local
        self._tls_verify = tls_verify
        self._lock = threading.Lock()
        self._limits: dict[str, threading.BoundedSemaphore] = {}

    def _connect(self, timeout: float = COMMAND_TIMEOUT) -> IMAPClient:
        imap = self._local.imap
        context = tls_context(imap.host, self._tls_verify) if imap.security != "none" else None
        try:
            client = IMAPClient(
                imap.host,
                port=imap.port,
                ssl=imap.security == "ssl",
                ssl_context=context,
                timeout=timeout,
            )
            if imap.security == "starttls":
                client.starttls(context)
        except (OSError, IMAPClientError) as error:
            raise MailServerUnavailable(f"the mail server does not answer: {error}") from error
        client.normalise_times = False
        return client

    def verify_password(self, address: str, password: str) -> bool:
        """True when Dovecot accepts the password; False when it refuses; raises when it cannot be asked."""
        try:
            client = imap_sign_in(lambda: self._connect(CONNECT_TIMEOUT), address, password, self._local.imap.host)
        except imaplib.IMAP4.error:
            return False
        except OSError as error:
            raise MailServerUnavailable(f"the mail server does not answer: {error}") from error
        close_quietly(client)
        return True

    @contextmanager
    def session(self, mailbox: str, timeout: float = COMMAND_TIMEOUT) -> Iterator[MailSession]:
        limit = self._limit(mailbox)
        with limit:
            master = f"{mailbox}*{self._local.master_user}"
            try:
                client = imap_sign_in(
                    lambda: self._connect(timeout), master, self._local.master_password, self._local.imap.host
                )
            except imaplib.IMAP4.error as error:
                raise MailError(f"the mailbox {mailbox} cannot be opened (does it exist?)") from error
            except OSError as error:
                raise MailServerUnavailable(f"the mail server does not answer: {error}") from error
            try:
                yield MailSession(client, mailbox)
            except TimeoutError as error:
                raise MailError("the mail server took too long; narrow the search (dates, folder, sender)") from error
            except (imaplib.IMAP4.abort, ConnectionError) as error:
                raise MailServerUnavailable(f"the connection to the mail server broke: {error}") from error
            finally:
                close_quietly(client)

    def _limit(self, mailbox: str) -> threading.BoundedSemaphore:
        with self._lock:
            return self._limits.setdefault(mailbox, threading.BoundedSemaphore(PER_MAILBOX_SESSIONS))


# Servers drop a sign-in now and then, more often after many logins in a row. One more try, on a new connection,
# follows such a drop after a short pause; a drop that came only after a slow start is reported at once, so two slow
# tries never add up beyond the AI app's wait for a tool call.
RETRY_PAUSE = (0.5, 1.5)
QUICK_DROP = 10.0
IMAP_DROPPED = (imaplib.IMAP4.abort, ConnectionError, ssl.SSLEOFError)


def retry_dropped_sign_in[T](sign_in: Callable[[], T], dropped: tuple[type[BaseException], ...], server: str) -> T:
    """sign_in(), once more when it fails with one of `dropped`. Raises MailServerUnavailable for a second drop."""
    started = time.monotonic()
    try:
        return sign_in()
    except dropped as error:
        if time.monotonic() - started > QUICK_DROP:
            raise MailServerUnavailable(f"the connection to {server} broke during sign-in ({error})") from error
        log.info("the connection to %s broke during sign-in (%s); trying once more", server, error)
    time.sleep(random.uniform(*RETRY_PAUSE))
    try:
        return sign_in()
    except dropped as error:
        raise MailServerUnavailable(f"the connection to {server} broke during sign-in ({error})") from error


def imap_sign_in(connect: Callable[[], IMAPClient], username: str, password: str, server: str) -> IMAPClient:
    """A client from connect(), logged in. A refusal raises imaplib.IMAP4.error and a timeout OSError, both from the
    first try; a dropped connection is tried once more (retry_dropped_sign_in)."""

    def sign_in() -> IMAPClient:
        client = connect()
        try:
            # imaplib's own login keeps a dropped connection (abort) apart from a refusal; imapclient's wraps both.
            client._imap.login(username, password)
        except BaseException:
            close_quietly(client)
            raise
        return client

    return retry_dropped_sign_in(sign_in, IMAP_DROPPED, server)


def close_quietly(client: IMAPClient) -> None:
    try:
        client.logout()
    except Exception:  # noqa: BLE001 - the connection may already be gone
        with contextlib.suppress(Exception):
            client.shutdown()


LOOPBACK = ("127.0.0.1", "localhost", "::1")


def tls_context(host: str, verify: bool) -> ssl.SSLContext:
    """TLS to the mail server. On the same machine (loopback) nothing travels over a network and the certificate,
    issued for the mail server's public name, cannot match 127.0.0.1, so it is not checked there; elsewhere it is, unless the
    deployment says otherwise (the sandbox's self-signed server)."""
    context = ssl.create_default_context()
    if host in LOOPBACK or not verify:
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    return context


def since_criteria(since: date | None, before: date | None) -> list[Any]:
    criteria: list[Any] = []
    if since:
        criteria += ["SINCE", since]
    if before:
        criteria += ["BEFORE", before]
    return criteria
