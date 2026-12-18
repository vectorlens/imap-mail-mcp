"""Search timings on a large synthetic mailbox shaped like a busy shared inbox (about 40 000 messages).

Run after `seed.py large big.support 40000 7 524288` (sandbox/README.md). Prints a Markdown table.
Page cache is dropped in the Docker VM before the cold runs; Dovecot's own index cache is removed for the
"first search of a header" case, which is what an unindexed field costs once.

    .venv/bin/python sandbox/measure_search.py
"""

import subprocess
import sys
import time
from collections.abc import Callable
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from imapclient import IMAPClient

SANDBOX = Path(__file__).resolve().parent
USER = "big.support@example.com"
MAILDIR = "/var/qmail/mailnames/example.com/big.support/Maildir"


def sh(*args: str) -> str:
    return subprocess.run(args, cwd=SANDBOX, check=True, capture_output=True, text=True).stdout


def in_mail(command: str) -> str:
    return sh("docker", "compose", "exec", "-T", "mail", "bash", "-c", command)


def drop_page_cache() -> None:
    sh("docker", "run", "--rm", "--privileged", "--pid=host", "alpine:3.20", "sh", "-c",
       "sync; echo 3 > /proc/sys/vm/drop_caches")


def session() -> IMAPClient:
    client = IMAPClient("127.0.0.1", port=1143, ssl=False, timeout=900)
    client.login(f"{USER}*imap-mail-mcp", "sandbox-master-secret")
    client.select_folder("INBOX", readonly=True)
    return client


def timed(label: str, run: Callable[[IMAPClient], Any], *, cold: bool = False) -> tuple[str, float, Any]:
    if cold:
        drop_page_cache()
    client = session()
    started = time.monotonic()
    result = run(client)
    elapsed = time.monotonic() - started
    client.logout()
    return label, elapsed, result


def main() -> None:
    size = in_mail(f"du -sm {MAILDIR} | cut -f1").strip()
    count = in_mail(f"ls {MAILDIR}/cur | wc -l").strip()
    print(f"Mailbox: {USER}, {count} messages, {size} MB on disk")
    print(in_mail("grep -m1 'model name' /proc/cpuinfo; nproc").strip())

    rows = []
    in_mail(f"rm -f {MAILDIR}/dovecot.index*; doveadm force-resync -u {USER} INBOX")
    drop_page_cache()
    started = time.monotonic()
    in_mail(f"doveadm mailbox status -u {USER} messages INBOX")
    rows.append(("First open (Dovecot builds its index)", time.monotonic() - started, count))

    since = date(2026, 11, 30) - timedelta(days=90)
    sender = ["FROM", "customer123@buyers.test"]
    subject = ["SUBJECT", "reklamacja"]
    needle = ["TEXT", "NEEDLE-012000"]
    plan = [
        ("Sender, first time (field not cached yet, cold disk)", sender, True),
        ("Sender, again (field in Dovecot's cache, cold disk)", sender, True),
        ("Sender, again (warm)", sender, False),
        ("Subject, first time (cold disk)", subject, True),
        ("Subject, again (warm)", subject, False),
        ("Body, whole mailbox (cold disk)", needle, True),
        ("Body, whole mailbox (warm)", needle, False),
        ("Body, last 90 days (cold disk)", ["SINCE", since, *needle], True),
        ("Body, last 90 days (warm)", ["SINCE", since, *needle], False),
        ("Sender + 90 days (warm)", ["SINCE", since, *sender], False),
    ]
    for label, criteria, cold in plan:
        row = timed(label, lambda client, c=criteria: len(client.sort(["REVERSE", "ARRIVAL"], c, "UTF-8")),
                    cold=cold)
        rows.append(row)
        print(f"  {row[0]}: {row[1]:.2f} s ({row[2]} hits)", file=sys.stderr)

    print("\n| Search | Time | Hits |\n|---|---:|---:|")
    for label, elapsed, hits in rows:
        print(f"| {label} | {elapsed:.1f} s | {hits} |")


if __name__ == "__main__":
    main()
