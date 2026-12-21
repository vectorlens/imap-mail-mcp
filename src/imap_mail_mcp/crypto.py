"""Random tokens, their stored hashes, and encryption of mailbox passwords and uploaded files at rest."""

import base64
import hashlib
import hmac
import os
import secrets

from cryptography.hazmat.primitives.ciphers.aead import AESGCM


def new_token() -> str:
    return secrets.token_urlsafe(32)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class SecretBox:
    """AES-GCM with a key derived from the service secret; a leaked database alone does not reveal passwords or files."""

    def __init__(self, secret: str):
        self._key = hashlib.sha256(b"imap-mail-mcp/passwords:" + secret.encode()).digest()
        self._mac = hashlib.sha256(b"imap-mail-mcp/mac:" + secret.encode()).digest()

    def encrypt(self, plaintext: str) -> str:
        nonce = os.urandom(12)
        sealed = AESGCM(self._key).encrypt(nonce, plaintext.encode(), None)
        return base64.urlsafe_b64encode(nonce + sealed).decode()

    def decrypt(self, token: str) -> str:
        raw = base64.urlsafe_b64decode(token.encode())
        return AESGCM(self._key).decrypt(raw[:12], raw[12:], None).decode()

    def seal(self, data: bytes | bytearray) -> bytes:
        nonce = os.urandom(12)
        return nonce + AESGCM(self._key).encrypt(nonce, data, None)

    def unseal(self, sealed: bytes) -> bytes:
        return AESGCM(self._key).decrypt(sealed[:12], sealed[12:], None)

    def sign(self, value: str) -> str:
        return hmac.new(self._mac, value.encode(), hashlib.sha256).hexdigest()

    def verify(self, value: str, signature: str) -> bool:
        return hmac.compare_digest(self.sign(value), signature)
