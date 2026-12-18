"""Every mailbox on the mail server, read from Plesk's userdb: the same table Dovecot's userdb query uses. One domain's
mailboxes, or every domain's when the connector serves all of them (domain None)."""

import logging
import sqlite3
import threading
import time
from pathlib import Path

log = logging.getLogger(__name__)
TTL_SECONDS = 30.0


class MailboxDirectory:
    def __init__(self, path: Path | None, domain: str | None, ttl: float = TTL_SECONDS):
        self._ttl = ttl
        self._path = path
        self._domain = domain
        self._lock = threading.Lock()
        self._cached: tuple[float, frozenset[str] | None] = (0.0, None)

    def mailboxes(self) -> frozenset[str] | None:
        """Addresses of all mailboxes in the domain (or on the server); None when the list cannot be read."""
        with self._lock:
            at, cached = self._cached
            if time.monotonic() - at < self._ttl and cached is not None:
                return cached
            found = self._read()
            self._cached = (time.monotonic(), found)
            return found

    def _read(self) -> frozenset[str] | None:
        if self._path is None or not self._path.exists():
            return None
        # Plesk keeps the file in WAL mode; read-only works once -wal and -shm exist, immutable is the fallback.
        for flags in ("mode=ro", "mode=ro&immutable=1"):
            try:
                db = sqlite3.connect(f"file:{self._path}?{flags}", uri=True, timeout=2)
                try:
                    if self._domain is None:
                        rows = db.execute("select mailbox_name, domain_name from mailbox_quota").fetchall()
                    else:
                        rows = db.execute(
                            "select mailbox_name, domain_name from mailbox_quota where domain_name = ?",
                            (self._domain,),
                        ).fetchall()
                finally:
                    db.close()
                return frozenset(f"{name}@{domain}".lower() for name, domain in rows)
            except sqlite3.Error as error:
                log.warning("mailbox list %s (%s): %s", self._path, flags, error)
        return None
