"""OAuth Client ID Metadata Documents: a client_id that is an HTTPS URL names a JSON document describing the client.

Claude (https://claude.ai/oauth/mcp-oauth-client-metadata) and ChatGPT (https://chatgpt.com/oauth/client.json) use one
instead of registering a new client for every connection when the server advertises support; dynamic registration
stays as the fallback. A client is public (PKCE alone, Claude) or signs a client assertion with a key from its
`jwks_uri` (private_key_jwt with RS256, ChatGPT). The URL comes from an unauthenticated /authorize request, so the
server would fetch whatever anyone names: documents and key sets are fetched only from the assistants' own hosts
(MAILMCP_REDIRECT_HOSTS) on the standard port, and even there only from public addresses (the one checked is the one
connected to), without redirects, with a small body and a short timeout.
"""

import asyncio
import json
import re
import socket
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Any
from urllib.parse import urlsplit

import httpx2

from imap_mail_mcp.net import FetchError, fetch_pinned, is_public

MAX_BYTES = 64 * 1024
TIMEOUT_SECONDS = 5.0
DEFAULT_TTL = timedelta(hours=1)
MIN_TTL = timedelta(minutes=5)
MAX_TTL = timedelta(hours=24)

Resolver = Callable[[str], Awaitable[list[str]]]
AUTH_METHODS = ("none", "private_key_jwt")
SIGNING_ALG = "RS256"


class MetadataError(Exception):
    pass


@dataclass(frozen=True)
class ClientMetadata:
    document: dict[str, Any]
    ttl: timedelta


def is_metadata_client_id(client_id: str) -> bool:
    return client_id.startswith("https://")


async def system_resolver(host: str) -> list[str]:
    infos = await asyncio.get_running_loop().getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    return sorted({str(info[4][0]) for info in infos})


def on_hosts(host: str, hosts: tuple[str, ...]) -> bool:
    """The host is one of `hosts` or a subdomain of one."""
    host = host.lower()
    return any(host == allowed or host.endswith("." + allowed) for allowed in hosts)


class MetadataFetcher:
    def __init__(self, http: httpx2.AsyncClient, hosts: tuple[str, ...], resolver: Resolver = system_resolver):
        self._http = http
        self._hosts = hosts
        self._resolver = resolver

    async def fetch(self, client_id: str) -> ClientMetadata:
        document, cache_control = await self._json(client_id, "client_id")
        validate(client_id, document)
        return ClientMetadata(document, _ttl(cache_control))

    async def fetch_jwks(self, jwks_uri: str) -> list[dict[str, Any]]:
        """The signing keys a private_key_jwt client publishes."""
        document, _ = await self._json(jwks_uri, "jwks_uri")
        keys = document.get("keys") if isinstance(document, dict) else None
        if not isinstance(keys, list):
            raise MetadataError("jwks_uri must hold a JSON Web Key Set")
        return [key for key in keys if isinstance(key, dict)]

    async def _json(self, url: str, name: str) -> tuple[Any, str]:
        parts = urlsplit(url)
        if parts.scheme != "https" or not parts.hostname or parts.username or parts.password or parts.fragment:
            raise MetadataError(f"{name} must be an https URL without credentials or fragment")
        if parts.path in ("", "/"):
            raise MetadataError(f"{name} URL must have a path")
        try:
            port = parts.port
        except ValueError as error:
            raise MetadataError(f"{name} URL has an invalid port") from error
        if not on_hosts(parts.hostname, self._hosts) or port not in (None, 443):
            raise MetadataError(f"{name} documents are fetched only from the AI assistants' hosts")
        addresses = await self._resolver(parts.hostname)
        if not addresses or not all(is_public(address) for address in addresses):
            raise MetadataError(f"{name} host does not resolve to public addresses only")
        # Connect to the address just checked (no DNS rebinding); Host and SNI keep the name.
        try:
            fetched = await fetch_pinned(
                self._http, url, addresses[0], timeout=TIMEOUT_SECONDS, max_bytes=MAX_BYTES, accept="application/json"
            )
        except FetchError as error:
            raise MetadataError(f"{name} unreachable: {error}") from error
        if fetched.status != 200:
            raise MetadataError(f"{name} answered {fetched.status}")
        try:
            return json.loads(bytes(fetched.body)), fetched.headers.get("cache-control", "")
        except ValueError as error:
            raise MetadataError(f"{name} document is not JSON") from error


def validate(client_id: str, document: Any) -> None:
    if not isinstance(document, dict):
        raise MetadataError("metadata document must be a JSON object")
    if document.get("client_id") != client_id:
        raise MetadataError("client_id in the document differs from its URL")
    uris = document.get("redirect_uris")
    if not isinstance(uris, list) or not uris or not all(isinstance(uri, str) for uri in uris):
        raise MetadataError("redirect_uris must be a non-empty list")
    if not auth_methods(document):
        raise MetadataError(
            "the client must allow token_endpoint_auth_method none (with PKCE) or private_key_jwt (RS256 with an "
            "https jwks_uri)"
        )


def auth_methods(document: dict[str, Any]) -> list[str]:
    """How the client may authenticate at the token endpoint, among the methods this server verifies."""
    declared = document.get("token_endpoint_auth_methods_supported")
    if not isinstance(declared, list) or not declared:
        declared = [document.get("token_endpoint_auth_method") or "none"]
    methods = [method for method in AUTH_METHODS if method in declared]
    jwks_uri = document.get("jwks_uri")
    signs_rs256 = document.get("token_endpoint_auth_signing_alg", SIGNING_ALG) == SIGNING_ALG
    if "private_key_jwt" in methods and not (
        isinstance(jwks_uri, str) and jwks_uri.startswith("https://") and signs_rs256
    ):
        methods.remove("private_key_jwt")
    return methods


def _ttl(cache_control: str) -> timedelta:
    match = re.search(r"max-age=(\d+)", cache_control)
    if not match:
        return DEFAULT_TTL
    return min(max(timedelta(seconds=int(match.group(1))), MIN_TTL), MAX_TTL)
