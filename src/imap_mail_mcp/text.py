"""Turning mail bodies and attachments into text an assistant can read."""

import codecs
import csv
import io
import re
import secrets
import zipfile
from collections import Counter
from dataclasses import dataclass
from html.parser import HTMLParser
from urllib.parse import urlsplit
from xml.etree.ElementTree import ParseError

from defusedxml import ElementTree

# Polish mail arrives in these when the declared charset is missing or wrong.
FALLBACK_CHARSETS = ("utf-8", "windows-1250", "iso-8859-2")


def decode_text(data: bytes, charset: str | None) -> str:
    return clean(_decode(data, charset))


def _decode(data: bytes, charset: str | None) -> str:
    if charset:
        try:
            codecs.lookup(charset)
            if charset.lower() in ("us-ascii", "ascii"):
                charset = "utf-8"  # mislabelled 8-bit text is common; utf-8 is a superset
            return data.decode(charset)
        except (LookupError, UnicodeDecodeError):
            pass
    for fallback in FALLBACK_CHARSETS:
        try:
            return data.decode(fallback)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", "replace")


# Characters a reader cannot see but a model reads: zero-width, bidi controls, Unicode tag characters.
_INVISIBLE = re.compile("[­᠎​-‏‪-‮⁠-⁤⁦-⁩﻿\U000e0000-\U000e007f]")


def clean(text: str) -> str:
    """Mail text as a person sees it: invisible characters removed, and no Markdown image syntax that a client
    could render as an image request to an outside address."""
    return _INVISIBLE.sub("", text).replace("![", "! [")


def fence(text: str, nonce: str) -> str:
    """Mail text between markers it cannot forge: the nonce is new for every answer, so a message cannot close the
    block early and continue as if the connector or the person were speaking."""
    return f"[mail content {nonce}]\n{text}\n[end of mail content {nonce}]"


def new_nonce() -> str:
    return secrets.token_hex(4)


def _zero(value: str | None) -> bool:
    return value is not None and re.fullmatch(r"0+(?:\.0+)?(?:px|pt|em|rem|%)?", value) is not None


def _hidden(attrs: list[tuple[str, str | None]]) -> bool:
    """An element a mail program does not show: hidden attribute or a style that hides it."""
    values = dict(attrs)
    if "hidden" in values:
        return True
    style = re.sub(r"\s+|!important", "", (values.get("style") or "").lower())
    rules = dict(rule.split(":", 1) for rule in style.split(";") if ":" in rule)
    if rules.get("display") == "none" or rules.get("visibility") == "hidden" or rules.get("mso-hide") == "all":
        return True
    if _zero(rules.get("opacity")) or _zero(rules.get("font-size")) or _zero(rules.get("max-height")):
        return True
    return _zero(rules.get("height")) and rules.get("overflow") == "hidden"


# A link's text is checked for a site name only this far; a long run of "a-a-a…" makes the pattern backtrack.
LINK_TEXT_CHARS = 300
_NAMED_HOST = re.compile(
    r"\b((?:[a-z0-9-]+\.)+(?:pl|com|eu|net|org|de|uk|io|info|biz|shop|store|online|app|cz|sk|ua|ro|it|fr|es|nl))\b"
)


def _site(host: str) -> str:
    return ".".join(host.split(".")[-2:])


def _link(href: str, text: str) -> str:
    """How a link is shown after its text: the real target (long tracking links cut to the host), and a warning
    when the text names a different site than the one the link opens."""
    parts = urlsplit(href)
    host = (parts.hostname or "").lower()
    shown = href if len(href) <= 100 else f"{parts.scheme}://{host}/…"
    named = _NAMED_HOST.search(text.lower())
    if named and host and _site(named.group(1)) != _site(host):
        return f" ({shown}) [note: the link text names {named.group(1)}, but the link opens {host}]"
    return f" ({shown})"


@dataclass
class _Open:
    tag: str
    hidden: bool
    href: str | None = None
    start: int = 0


class _HtmlText(HTMLParser):
    BLOCK = {
        "p",
        "div",
        "tr",
        "table",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "ul",
        "ol",
        "blockquote",
        "section",
        "article",
        "header",
        "footer",
        "pre",
        "hr",
    }
    SKIP = {"script", "style", "head", "title"}
    VOID = {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.skip = 0
        self.hidden = 0
        self.removed_hidden = False
        self.open: list[_Open] = []
        # How many elements of each tag are open: a crafted page with thousands of unclosed tags would otherwise
        # make every end tag scan the whole stack.
        self.open_tags: Counter[str] = Counter()
        self.links: set[str] = set()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag not in self.VOID:
            element = _Open(tag, _hidden(attrs))
            self.open.append(element)
            self.open_tags[tag] += 1
            self.hidden += element.hidden
            if tag == "a" and not self.hidden:
                element.href = dict(attrs).get("href")
                element.start = len(self.out)
        if tag in self.SKIP:
            self.skip += 1
        if self.hidden or self.skip:
            return
        if tag == "br":
            self.out.append("\n")
        elif tag == "li":
            self.out.append("\n- ")
        elif tag in ("td", "th"):
            self.out.append(" | ")
        elif tag in self.BLOCK:
            self.out.append("\n\n")
        elif tag == "img":
            alt = dict(attrs).get("alt")
            if alt:
                self.out.append(f"[{alt}]")

    def handle_endtag(self, tag: str) -> None:
        if tag in self.SKIP:
            self.skip = max(0, self.skip - 1)
        if not self.open_tags[tag]:
            return
        while self.open:
            element = self.open.pop()
            self.open_tags[element.tag] -= 1
            self.hidden -= element.hidden
            if element.tag == tag:
                break
        if self.hidden or self.skip:
            return
        if tag in self.BLOCK:
            self.out.append("\n\n")
        elif tag == "a" and element.href and element.href.startswith(("http://", "https://")):
            shown = _link(element.href, "".join(self.out[element.start : element.start + 40])[:LINK_TEXT_CHARS])
            if shown not in self.links:
                self.links.add(shown)
                self.out.append(shown)

    def handle_data(self, data: str) -> None:
        if self.skip:
            return
        if self.hidden:
            self.removed_hidden = self.removed_hidden or bool(data.strip())
            return
        self.out.append(data)


def html_to_text(html: str, *, mark_hidden: bool = True) -> str:
    parser = _HtmlText()
    parser.feed(html)
    parser.close()
    text = "".join(parser.out)
    text = re.sub(r"[ \t\r\f\v ]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    text = re.sub(r"(?: *\| *){2,}", " | ", text)
    text = re.sub(r"^ *\| *| *\| *$", "", text, flags=re.MULTILINE)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if parser.removed_hidden and mark_hidden:
        text += "\n\n[hidden text left out: the HTML hides it from the reader]"
    return clean(text)


_CONNECTOR_NOTES = re.compile(r"\((?:https?|mailto):[^)\s]*\)|\[note: [^\]]*\]|\[hidden text left out[^\]]*\]")
_NUMBER_SEPARATOR = re.compile(r"(?<=\d)[  .-](?=\d)")


def _words(text: str) -> set[str]:
    return set(re.findall(r"\w+", _NUMBER_SEPARATOR.sub("", text).lower()))


def says_more(html_text: str, plain: str) -> bool:
    """Whether the HTML version of a message says something its plain-text version leaves out: a long number such as
    a bank account, or more than a few words. The sender writes both, and Thunderbird shows the person the HTML."""
    shown = _words(_CONNECTOR_NOTES.sub(" ", html_text))
    missing = shown - _words(plain)
    return len(missing) > max(3, len(shown) // 20) or any(sum(c.isdigit() for c in word) >= 5 for word in missing)


_ATTRIBUTION = re.compile(
    r"^(W dniu .{5,160} pisze:"
    r"|On .{5,160} wrote:"
    r"|.{5,200}@.{3,120} napisał(?:a|\(a\))?:"
    r"|Wiadomość napisana przez .{3,160} w dniu .{5,80}:"
    r"|-{2,} ?(?:Original Message|Wiadomość oryginalna|Oryginalna wiadomość) ?-{2,})$",
    re.IGNORECASE,
)
# Outlook quotes the earlier message under a header block: "Od: …" followed by "Wysłano: …", "Do: …" and so on.
_HEADER_FROM = re.compile(r"^\*?(?:Od|From)\*?: .+", re.IGNORECASE)
_HEADER_NEXT = re.compile(r"^\*?(?:Wysłano|Sent|Data|Date|Do|To|DW|Cc|Temat|Subject)\*?: ", re.IGNORECASE)


def strip_quotes(text: str) -> str:
    """The new part of a reply: everything above the quoted history."""
    lines = text.splitlines()
    kept: list[str] = []
    for index, line in enumerate(lines):
        stripped = line.strip()
        if _ATTRIBUTION.match(stripped):
            break
        if _HEADER_FROM.match(stripped):
            following = [item.strip() for item in lines[index + 1 : index + 5] if item.strip()][:3]
            if any(_HEADER_NEXT.match(item) for item in following):
                break
        if line.lstrip().startswith(">"):
            continue
        kept.append(line)
    return "\n".join(kept).strip()


# --- attachments ---------------------------------------------------------------------------------------------

TEXT_TYPES = ("text/", "application/json", "application/xml", "application/csv", "message/")
WORD = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
EXCEL = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


class Unreadable(Exception):
    pass


def attachment_text(data: bytes, mime: str, filename: str | None, charset: str | None, limit: int) -> str:
    """Text from a document attachment; raises Unreadable for formats without text."""
    name = (filename or "").lower()
    if mime == "application/pdf" or name.endswith(".pdf"):
        text = _pdf(data)
    elif mime == WORD or name.endswith(".docx"):
        text = _docx(data)
    elif mime == EXCEL or name.endswith(".xlsx"):
        text = _xlsx(data)
    elif mime == "text/html" or name.endswith((".html", ".htm")):
        text = html_to_text(decode_text(data, charset))
    elif mime == "text/csv" or name.endswith(".csv"):
        text = _csv(decode_text(data, charset))
    elif mime.startswith(TEXT_TYPES) or name.endswith((".txt", ".json", ".xml", ".eml")):
        text = decode_text(data, charset)
    else:
        raise Unreadable(f"{mime} has no text to read")
    text = text.strip()
    if not text:
        raise Unreadable("the file has no text layer (a scan or an image)")
    text = clean(text)
    if len(text) > limit:
        text = text[:limit] + f"\n[… cut short; the file has {len(text)} characters]"
    return text


def _pdf(data: bytes) -> str:
    from pypdf import PdfReader
    from pypdf.errors import PdfReadError

    try:
        reader = PdfReader(io.BytesIO(data))
        pages = [page.extract_text() or "" for page in reader.pages[:50]]
    except (PdfReadError, ValueError, KeyError) as error:
        raise Unreadable(f"the PDF cannot be read: {error}") from error
    return "\n\n".join(f"[page {number}]\n{text.strip()}" for number, text in enumerate(pages, 1) if text.strip())


def _docx(data: bytes) -> str:
    namespace = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            root = ElementTree.fromstring(archive.read("word/document.xml"))
    except (zipfile.BadZipFile, KeyError, ParseError, ValueError) as error:
        raise Unreadable(f"the Word file cannot be read: {error}") from error
    paragraphs = []
    for paragraph in root.iter(f"{namespace}p"):
        text = "".join(node.text or "" for node in paragraph.iter(f"{namespace}t"))
        paragraphs.append(text)
    return "\n".join(paragraphs)


def _xlsx(data: bytes) -> str:
    from openpyxl import load_workbook

    try:
        workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as error:  # noqa: BLE001 - openpyxl raises many kinds for a broken file
        raise Unreadable(f"the Excel file cannot be read: {error}") from error
    sheets = []
    for sheet in workbook.worksheets[:10]:
        rows = []
        for row in sheet.iter_rows(values_only=True, max_row=2000):
            if any(cell is not None for cell in row):
                rows.append("\t".join("" if cell is None else str(cell) for cell in row))
        sheets.append(f"[sheet {sheet.title}]\n" + "\n".join(rows))
    workbook.close()
    return "\n\n".join(sheets)


def _csv(text: str) -> str:
    try:
        dialect = csv.Sniffer().sniff(text[:4096], delimiters=";,\t")
    except csv.Error:
        return text
    return "\n".join("\t".join(row) for row in csv.reader(io.StringIO(text), dialect))
