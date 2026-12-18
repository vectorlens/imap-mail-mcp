"""Time zones: each connection shows and writes times in the zone of the browser that signed in (sent by the sign-in
page); the service's own zone (MAILMCP_TIMEZONE) is the fallback and the one the administrator sees."""

import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

UTC_ZONE = ZoneInfo("UTC")
# IANA names: "Europe/Warsaw", "America/Argentina/Buenos_Aires", "Etc/GMT+5", "UTC".
_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_+\-]*(/[A-Za-z0-9_+\-]+){0,2}$")
MAX_NAME = 64


def parse_zone(name: str | None) -> ZoneInfo | None:
    """The zone an IANA name names; None for anything else (no paths, no POSIX TZ strings)."""
    text = (name or "").strip()
    if not text or len(text) > MAX_NAME or not _NAME.match(text):
        return None
    try:
        return ZoneInfo(text)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return None
