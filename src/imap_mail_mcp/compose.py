"""Building outgoing messages the way Thunderbird writes them: replies quote below an attribution line,
forwards carry the original header block and attachments."""

import re
import smtplib
import ssl
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from email.headerregistry import Address
from email.message import EmailMessage
from email.utils import format_datetime, getaddresses, make_msgid, parseaddr

from imap_mail_mcp.accounts import Grant, shown_zone
from imap_mail_mcp.config import Endpoint
from imap_mail_mcp.mail import MailError, MailServerUnavailable, Message, retry_dropped_sign_in, tls_context

_ADDRESS = re.compile(r"^[^@\s<>()\[\],;:\"]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")
MAX_RECIPIENTS = 50
SEND_TIMEOUT = 60.0


@dataclass
class Attachment:
    filename: str
    mime: str
    data: bytes


@dataclass
class Outgoing:
    sender: str
    to: list[str]
    cc: list[str] = field(default_factory=list)
    bcc: list[str] = field(default_factory=list)
    subject: str = ""
    body: str = ""
    in_reply_to: str | None = None
    references: list[str] = field(default_factory=list)
    attachments: list[Attachment] = field(default_factory=list)

    @property
    def recipients(self) -> list[str]:
        return [parseaddr(item)[1] for item in self.to + self.cc + self.bcc]


def addresses(values: list[str] | str | None, field_name: str) -> list[str]:
    """Normalised "Name <address>" entries; refuses anything that is not a plain e-mail address."""
    if not values:
        return []
    items = [values] if isinstance(values, str) else values
    result = []
    for item in items:
        if "\n" in item or "\r" in item:
            raise MailError(f"{field_name}: line breaks are not allowed in addresses")
        for name, address in getaddresses([item]):
            if not _ADDRESS.match(address):
                raise MailError(f"{field_name}: '{item}' is not an e-mail address")
            result.append(str(Address(display_name=name, addr_spec=address)) if name else address)
    return result


# Reply and forward prefixes mail apps write in common languages, so a thread never gets "Re: Odp:".
_REPLY_PREFIX = re.compile(r"^\s*(re|aw|sv|vs|antw|odp|res|rif|r)\s*:", re.IGNORECASE)
_FORWARD_PREFIX = re.compile(r"^\s*(fwd?|pd|przek|wg|tr|enc|rv|doorst)\s*:", re.IGNORECASE)
_MONTHS = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)


def reply_subject(subject: str) -> str:
    return subject if _REPLY_PREFIX.match(subject) else f"Re: {subject}"


def forward_subject(subject: str) -> str:
    return subject if _FORWARD_PREFIX.match(subject) else f"Fwd: {subject}"


def _when(message: Message) -> str:
    moment = message.summary.date
    if moment is None:
        return "(no date)"
    local = moment.astimezone(shown_zone())
    return f"{local.day} {_MONTHS[local.month - 1]} {local.year} at {local:%H:%M}"


def quoted_reply(body: str, original: Message) -> str:
    quoted = "\n".join(f"> {line}" if line else ">" for line in original.body.splitlines())
    return f"{body.rstrip()}\n\nOn {_when(original)}, {original.summary.sender} wrote:\n{quoted}\n"


def forwarded(body: str, original: Message) -> str:
    summary = original.summary
    block = [
        "-------- Forwarded Message --------",
        f"Subject: \t{summary.subject}",
        f"Date: \t{_when(original)}",
        f"From: \t{summary.sender}",
        f"To: \t{', '.join(summary.to)}",
    ]
    if summary.cc:
        block.append(f"CC: \t{', '.join(summary.cc)}")
    return f"{body.rstrip()}\n\n\n" + "\n".join(block) + f"\n\n\n{original.body}\n"


def reply_recipients(original: Message, own: str, everyone: bool) -> tuple[list[str], list[str]]:
    headers = original.headers
    reply_to = addresses_or_empty(headers.get("Reply-To")) or addresses_or_empty(headers.get("From"))
    to = [item for item in reply_to if parseaddr(item)[1].lower() != own]
    if not everyone:
        return to or reply_to, []
    taken = {parseaddr(item)[1].lower() for item in to} | {own}
    cc = []
    for item in addresses_or_empty(headers.get("To")) + addresses_or_empty(headers.get("Cc")):
        address = parseaddr(item)[1].lower()
        if address not in taken:
            taken.add(address)
            cc.append(item)
    return to or reply_to, cc


def addresses_or_empty(value: object) -> list[str]:
    if not value:
        return []
    found = []
    for name, address in getaddresses([str(value)]):
        if _ADDRESS.match(address):
            found.append(str(Address(display_name=name, addr_spec=address)) if name else address)
    return found


def build(outgoing: Outgoing, domain: str, *, with_bcc: bool, message_id: str | None = None) -> EmailMessage:
    if not outgoing.to and not outgoing.cc and not outgoing.bcc:
        raise MailError("the message needs at least one recipient")
    if len(outgoing.recipients) > MAX_RECIPIENTS:
        raise MailError(f"at most {MAX_RECIPIENTS} recipients per message")
    message = EmailMessage()
    message["From"] = outgoing.sender
    if outgoing.to:
        message["To"] = ", ".join(outgoing.to)
    if outgoing.cc:
        message["Cc"] = ", ".join(outgoing.cc)
    if outgoing.bcc and with_bcc:
        message["Bcc"] = ", ".join(outgoing.bcc)
    message["Subject"] = outgoing.subject
    message["Date"] = format_datetime(datetime.now(shown_zone()))
    message["Message-ID"] = message_id or make_msgid(domain=domain)
    if outgoing.in_reply_to:
        message["In-Reply-To"] = outgoing.in_reply_to
    if outgoing.references:
        message["References"] = " ".join(outgoing.references)
    message["MIME-Version"] = "1.0"
    message.set_content(outgoing.body, charset="utf-8")
    for attachment in outgoing.attachments:
        maintype, _, subtype = attachment.mime.partition("/")
        message.add_attachment(
            attachment.data,
            maintype=maintype or "application",
            subtype=subtype or "octet-stream",
            filename=attachment.filename,
        )
    return message


def without_bcc(raw: bytes) -> bytes:
    """The bytes that travel: the Bcc header stays only in the copy saved in Sent."""
    head, separator, body = raw.partition(b"\r\n\r\n")
    if not separator:
        head, separator, body = raw.partition(b"\n\n")
    lines = re.split(rb"(\r?\n)(?![ \t])", head)
    kept: list[bytes] = []
    skipping = False
    for piece in lines:
        if piece in (b"\r\n", b"\n"):
            if not skipping:
                kept.append(piece)
            continue
        skipping = piece.lower().startswith(b"bcc:")
        if not skipping:
            kept.append(piece)
    cleaned = b"".join(kept).rstrip(b"\r\n")
    return cleaned + separator + body


@dataclass(frozen=True)
class SmtpLogin:
    """Where a person sends from: the SMTP server and their login name there."""

    endpoint: Endpoint
    username: str


# Opens a connection (TLS up) to an SMTP server; local mode connects directly, remote mode through the guard.
SmtpOpener = Callable[[Endpoint, float], smtplib.SMTP]


def direct_smtp(tls_verify: bool) -> SmtpOpener:
    """Local mode: the configured server, usually the same machine."""

    def open_smtp(endpoint: Endpoint, timeout: float) -> smtplib.SMTP:
        context = tls_context(endpoint.host, tls_verify)
        if endpoint.security == "ssl":
            return smtplib.SMTP_SSL(endpoint.host, endpoint.port, context=context, timeout=timeout)
        client = smtplib.SMTP(endpoint.host, endpoint.port, timeout=timeout)
        if endpoint.security == "starttls":
            client.starttls(context=context)
        return client

    return open_smtp


class Sender:
    """Submits with the person's own SMTP login. Local mode: the server's Postfix, which then signs the message with
    DKIM for the domain, as it does for Thunderbird; a typical Plesk Postfix lets an authenticated login send as any
    of the domain's addresses. Remote mode: the person's own provider."""

    def __init__(self, opener: SmtpOpener, route: Callable[[Grant], SmtpLogin]):
        self._open = opener
        self._route = route

    def login_for(self, grant: Grant) -> SmtpLogin:
        return self._route(grant)

    def send(self, login: SmtpLogin, password: str, envelope_from: str, recipients: list[str], raw: bytes) -> list[str]:
        """Sends; returns the recipients the server refused while accepting the others (the message is out)."""
        client = self._signed_in(login, password)
        try:
            refused = client.sendmail(envelope_from, recipients, raw)
        except smtplib.SMTPRecipientsRefused as error:
            details = ", ".join(
                f"{address} ({code} {_text(text)})" for address, (code, text) in error.recipients.items()
            )
            raise MailError(f"the mail server refused every recipient: {details}") from error
        except smtplib.SMTPResponseException as error:
            raise MailError(
                f"the mail server refused the message: {error.smtp_code} {_text(error.smtp_error)}"
            ) from error
        except (TimeoutError, OSError, smtplib.SMTPException) as error:
            raise MailServerUnavailable(f"sending failed: {error}") from error
        finally:
            close_smtp(client)
        return [f"{address} ({code} {_text(text)})" for address, (code, text) in refused.items()]

    def _signed_in(self, login: SmtpLogin, password: str) -> smtplib.SMTP:
        """Only the sign-in is tried again after a drop: nothing has been sent yet."""

        def connect() -> smtplib.SMTP:
            try:
                return self._open(login.endpoint, SEND_TIMEOUT)
            except MailError:
                raise
            except (OSError, smtplib.SMTPException) as error:
                raise MailServerUnavailable(f"the mail server (SMTP) does not answer: {error}") from error

        try:
            return smtp_sign_in(connect, login.username, password, login.endpoint.host)
        except smtplib.SMTPAuthenticationError as error:
            raise MailError("the mail server refused the sign-in for sending; connect the connector again") from error
        except (OSError, smtplib.SMTPException) as error:
            raise MailServerUnavailable(f"sending failed: {error}") from error


SMTP_DROPPED = (smtplib.SMTPServerDisconnected, ConnectionError, ssl.SSLEOFError)


def smtp_sign_in(connect: Callable[[], smtplib.SMTP], username: str, password: str, server: str) -> smtplib.SMTP:
    """A client from connect(), logged in; a dropped connection is tried once more (retry_dropped_sign_in)."""

    def sign_in() -> smtplib.SMTP:
        client = connect()
        try:
            client.login(username, password)
        except BaseException:
            close_smtp(client)
            raise
        return client

    return retry_dropped_sign_in(sign_in, SMTP_DROPPED, server)


def close_smtp(client: smtplib.SMTP) -> None:
    try:
        client.quit()
    except (OSError, smtplib.SMTPException):
        client.close()


def _text(value: bytes | str) -> str:
    return value.decode(errors="replace") if isinstance(value, bytes) else value
