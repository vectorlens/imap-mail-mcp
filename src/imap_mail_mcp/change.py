"""The `change` text of a preview: what the person reads in their AI app's approval window before a write.

The server writes it; applying checks that the text the AI app sent is that text, so the window cannot show
something other than what is done.
"""

from collections.abc import Sequence
from difflib import SequenceMatcher

# Lines of a change text; longer lists end with "and N more".
CHANGE_LINES = 10
LINE_CHARS = 160

_SAME_SIGN = str.maketrans({"–": "-", "—": "-", "‑": "-", "„": '"', "”": '"', "“": '"', "»": '"', "«": '"', "’": "'"})


def short(line: str, length: int = LINE_CHARS) -> str:
    text = " ".join(line.split())
    return text if len(text) <= length else text[: length - 1] + "…"


def listing(header: str, entries: Sequence[str]) -> str:
    """A header line and one line per entry, at most CHANGE_LINES lines in all."""
    room = CHANGE_LINES - 1
    shown = list(entries) if len(entries) <= room else list(entries[: room - 1])
    lines = [header, *(f"• {short(entry)}" for entry in shown)]
    if len(entries) > len(shown):
        lines.append(f"and {len(entries) - len(shown)} more")
    return "\n".join(lines)


def with_text(lines: Sequence[str], body: str) -> str:
    """`lines` followed by the first lines of a message text, at most CHANGE_LINES lines in all."""
    text = [short(line) for line in body.splitlines() if line.strip()]
    room = max(CHANGE_LINES - len(lines), 2)
    shown = text if len(text) <= room else text[: room - 1]
    out = list(lines)
    if shown:
        out.append(f"Text: {shown[0]}")
        out += shown[1:]
    else:
        out.append("Text: (empty)")
    if len(text) > len(shown):
        out.append(f"and {len(text) - len(shown)} more lines of text")
    return "\n".join(out)


def same_change(given: str, written: str) -> bool:
    """The text the person approved is the one the server wrote for this preview, word for word.

    Line breaks, spaces, bullets, dash and quote styles may differ, and a word may carry a typo the model made
    copying it ("Mgężawicy" for "Mgławicy"). Every number and address stays exact and no word may be replaced by
    another.
    """
    words, approved = _words(given), _words(written)
    return len(words) == len(approved) and all(map(_same_word, words, approved))


def _words(text: str) -> list[str]:
    return [word for word in text.translate(_SAME_SIGN).split() if any(sign.isalnum() for sign in word)]


def _same_word(given: str, written: str) -> bool:
    if given == written:
        return True
    if any(sign.isdigit() for sign in given + written):
        return False
    if "@" in given + written:
        return given.casefold() == written.casefold()
    return SequenceMatcher(None, given.casefold(), written.casefold()).ratio() >= 0.75


def call_again(written: str) -> str:
    """The refusal of an approval whose `change` is not the preview's text. Its first line says what to do; the
    lines after it carry the text, so the model calls again at once instead of looking for it in the preview."""
    return (
        "Nothing was done: `change` was not this preview's text. Call again now with the same proposal_id and this "
        f"`change`:\n{written}"
    )
