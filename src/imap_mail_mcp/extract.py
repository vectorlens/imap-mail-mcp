"""Reading attachment text in a separate, limited process.

Attachments come from anyone who can send mail. A crafted PDF or spreadsheet can make a parser use gigabytes of
memory or loop for minutes, and the connector runs on the company's mail server. Each file is therefore read by a
fresh `python -I -m imap_mail_mcp.extract` with memory, CPU and file-size limits, a wall-clock timeout, and one at a time. The reader gets none of the service's environment (master password, secret key), and the service
makes itself unreadable to it (`serve` calls `keep_memory_private`).
"""

import contextlib
import ctypes
import json
import logging
import os
import resource
import sys

import anyio

from imap_mail_mcp.text import Unreadable, attachment_text

MEMORY_BYTES = 768 * 1024 * 1024
CPU_SECONDS = 15
WALL_SECONDS = 20
# One at a time: two readers at MEMORY_BYTES each would not fit the container's 1 GB next to the service.
PARALLEL = 1
# What a Python interpreter needs; nothing from the service's configuration.
CHILD_ENVIRONMENT = ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "TZ")
PR_SET_DUMPABLE = 4

log = logging.getLogger(__name__)

_slots: anyio.Semaphore | None = None


async def extract_text(data: bytes, mime: str, filename: str | None, charset: str | None, limit: int) -> str:
    """The attachment's text, read by a limited child process; raises Unreadable."""
    global _slots
    _slots = _slots or anyio.Semaphore(PARALLEL)
    header = json.dumps({"mime": mime, "filename": filename, "charset": charset, "limit": limit}).encode()
    async with _slots:
        try:
            with anyio.fail_after(WALL_SECONDS):
                done = await anyio.run_process(
                    [sys.executable, "-I", "-m", "imap_mail_mcp.extract"],
                    input=header + b"\n" + data,
                    check=False,
                    env=child_environment(),
                )
        except TimeoutError as error:
            raise Unreadable(f"reading the file took longer than {WALL_SECONDS} s") from error
    try:
        answer = json.loads(done.stdout)
    except ValueError as error:
        raise Unreadable("the file is too large or damaged to read here") from error
    if "text" in answer:
        return str(answer["text"])
    raise Unreadable(str(answer.get("unreadable") or "the file cannot be read"))


def child_environment() -> dict[str, str]:
    return {name: os.environ[name] for name in CHILD_ENVIRONMENT if name in os.environ}


def keep_memory_private() -> None:
    """Processes of the same user (the attachment reader above all) cannot read this process's memory or its
    /proc/<pid>/environ, where the master password and the secret key live. A kernel with
    kernel.yama.ptrace_scope = 0 otherwise allows that. Linux only; elsewhere nothing happens."""
    if not sys.platform.startswith("linux"):
        return
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(PR_SET_DUMPABLE, 0, 0, 0, 0) != 0:
        log.warning("prctl(PR_SET_DUMPABLE) failed: %s", os.strerror(ctypes.get_errno()))


def _limit_self() -> None:
    limits = (
        (resource.RLIMIT_AS, MEMORY_BYTES),
        (resource.RLIMIT_CPU, CPU_SECONDS),
        (resource.RLIMIT_FSIZE, 0),
        (resource.RLIMIT_NPROC, 0),
    )
    for kind, value in limits:
        # macOS refuses some limits; the server (Linux) applies them all.
        with contextlib.suppress(ValueError, OSError):
            resource.setrlimit(kind, (value, value))


def main() -> None:
    _limit_self()
    header, _, data = sys.stdin.buffer.read().partition(b"\n")
    request = json.loads(header)
    try:
        text = attachment_text(data, request["mime"], request["filename"], request["charset"], request["limit"])
        answer: dict[str, str] = {"text": text}
    except Unreadable as error:
        answer = {"unreadable": str(error)}
    except MemoryError:
        answer = {"unreadable": "the file needs too much memory to read"}
    except Exception as error:  # noqa: BLE001 - any parser failure means the file cannot be read
        answer = {"unreadable": f"the file cannot be read ({type(error).__name__})"}
    sys.stdout.write(json.dumps(answer))


if __name__ == "__main__":
    main()
