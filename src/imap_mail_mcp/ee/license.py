"""License keys of the team edition: who may use ee/ and until when, signed by VECTORLENS and checked offline.

A key is "MAILMCP1.<payload>.<signature>" in base64url without padding. The payload is JSON:
{"licensee": "...", "expires": "YYYY-MM-DD" or null, "issued": "YYYY-MM-DD"}; the signature is Ed25519 over
"MAILMCP1.<payload>". The server only checks the signature against PUBLIC_KEYS and never contacts anyone.

Issuing a key (VECTORLENS, with the private key from its vault, as 32 bytes in base64):

    MAILMCP_LICENSE_SIGNING_KEY=... python -m imap_mail_mcp.ee.license issue "Licensee" 2027-12-31
"""

import base64
import binascii
import json
import os
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

PREFIX = "MAILMCP1"
# VECTORLENS's signing keys, newest first; an old key stays here while keys it signed are in use.
PUBLIC_KEYS: tuple[bytes, ...] = (base64.b64decode("m60Ii7Sa9jJ1QdaV1+2IQxg25wLbleeZf5tyZhhOYzw="),)


class LicenseError(Exception):
    pass


@dataclass(frozen=True)
class License:
    licensee: str
    expires: date | None
    issued: date

    @property
    def valid_until(self) -> float | None:
        """End of the expiry day (UTC) as a timestamp; None for a key without an end."""
        if self.expires is None:
            return None
        return datetime.combine(self.expires + timedelta(days=1), time(), UTC).timestamp()

    def valid_at(self, timestamp: float) -> bool:
        until = self.valid_until
        return until is None or timestamp < until


def _b64encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _b64decode(text: str) -> bytes:
    try:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except (binascii.Error, ValueError) as error:
        raise LicenseError("the key is damaged") from error


def issue(signing_key: Ed25519PrivateKey, licensee: str, expires: date | None, issued: date | None = None) -> str:
    payload = {
        "licensee": licensee,
        "expires": expires.isoformat() if expires else None,
        "issued": (issued or datetime.now(UTC).date()).isoformat(),
    }
    signed = f"{PREFIX}.{_b64encode(json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode())}"
    return f"{signed}.{_b64encode(signing_key.sign(signed.encode()))}"


def verify(key: str, public_keys: Iterable[bytes] = PUBLIC_KEYS) -> License:
    parts = key.strip().split(".")
    if len(parts) != 3 or parts[0] != PREFIX:
        raise LicenseError("this is not an IMAP Mail MCP license key")
    signed = f"{parts[0]}.{parts[1]}".encode()
    signature = _b64decode(parts[2])
    for raw in public_keys:
        try:
            Ed25519PublicKey.from_public_bytes(raw).verify(signature, signed)
            break
        except InvalidSignature:
            continue
    else:
        raise LicenseError("the key's signature does not match")
    try:
        payload = json.loads(_b64decode(parts[1]))
        licensee = payload["licensee"]
        expires = date.fromisoformat(payload["expires"]) if payload["expires"] else None
        issued = date.fromisoformat(payload["issued"])
    except (ValueError, KeyError, TypeError) as error:
        raise LicenseError("the key's content is invalid") from error
    if not isinstance(licensee, str) or not licensee.strip():
        raise LicenseError("the key has no licensee")
    return License(licensee=licensee.strip(), expires=expires, issued=issued)


def main(args: list[str]) -> int:
    if len(args) not in (2, 3) or args[0] != "issue":
        print('usage: python -m imap_mail_mcp.ee.license issue "Licensee" [YYYY-MM-DD]', file=sys.stderr)
        return 2
    raw = os.environ.get("MAILMCP_LICENSE_SIGNING_KEY", "")
    if not raw:
        print("ERROR: MAILMCP_LICENSE_SIGNING_KEY is not set", file=sys.stderr)
        return 1
    signing_key = Ed25519PrivateKey.from_private_bytes(base64.b64decode(raw))
    expires = date.fromisoformat(args[2]) if len(args) == 3 else None
    print(issue(signing_key, args[1], expires))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
