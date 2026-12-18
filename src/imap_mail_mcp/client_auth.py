"""Client authentication at the token and revocation endpoints.

Public clients (PKCE, Claude) and registered clients with a secret work as in the SDK, and every client may revoke its
tokens (RFC 7009). A client described by a metadata document may also prove itself with private_key_jwt (RFC 7523, as
ChatGPT does): a JWT signed with RS256 by a key from its `jwks_uri`, issued and subjected to its own client_id, meant
for this server, short-lived and used once. A client whose document allows `none` may still come as a public client
with PKCE; an assertion it does send must be valid.
"""

import time
from collections.abc import Sequence
from typing import Any

import jwt
from mcp.server.auth.middleware.client_auth import AuthenticationError, ClientAuthenticator
from mcp.server.auth.provider import OAuthAuthorizationServerProvider
from mcp.shared.auth import OAuthClientInformationFull
from starlette.datastructures import FormData
from starlette.requests import Request

from imap_mail_mcp.cimd import SIGNING_ALG, MetadataError, MetadataFetcher
from imap_mail_mcp.store import Store

CLIENT_ASSERTION_TYPE = "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"
LEEWAY_SECONDS = 60
MAX_LIFETIME_SECONDS = 3600
KEYS_TTL_SECONDS = 3600.0
KEYS_REFETCH_SECONDS = 60.0


class ClientAssertions:
    """Verifies private_key_jwt client assertions; keys are cached per jwks_uri and fetched again for a new kid."""

    def __init__(self, store: Store, fetcher: MetadataFetcher, audiences: Sequence[str]):
        self._store = store
        self._fetcher = fetcher
        self._audiences = list(audiences)
        self._keys: dict[str, tuple[float, list[dict[str, Any]]]] = {}

    async def verify(self, client: OAuthClientInformationFull, assertion: str) -> None:
        try:
            header = jwt.get_unverified_header(assertion)
        except jwt.PyJWTError as error:
            raise AuthenticationError("client_assertion is not a signed JWT") from error
        if header.get("alg") != SIGNING_ALG:
            raise AuthenticationError(f"client_assertion must be signed with {SIGNING_ALG}")
        key = await self._key(str(client.jwks_uri), header.get("kid"))
        try:
            claims = jwt.decode(
                assertion,
                key,
                algorithms=[SIGNING_ALG],
                audience=self._audiences,
                issuer=client.client_id,
                leeway=LEEWAY_SECONDS,
                options={"require": ["iss", "sub", "aud", "exp", "jti"]},
            )
        except jwt.PyJWTError as error:
            raise AuthenticationError(f"client_assertion rejected: {error}") from error
        if claims["sub"] != client.client_id:
            raise AuthenticationError("client_assertion sub must be the client_id")
        expires = float(claims["exp"])
        if expires - time.time() > MAX_LIFETIME_SECONDS:
            raise AuthenticationError("client_assertion must expire within an hour")
        if not self._first_use(str(client.client_id), str(claims["jti"])[:200], expires):
            raise AuthenticationError("client_assertion was already used")

    async def _key(self, jwks_uri: str, kid: Any) -> Any:
        cached = self._keys.get(jwks_uri)
        now = time.monotonic()
        found = _pick(cached[1], kid) if cached and now - cached[0] < KEYS_TTL_SECONDS else None
        # A key not seen yet (rotation) fetches the set again, at most once a minute per client.
        if found is None and (cached is None or now - cached[0] >= KEYS_REFETCH_SECONDS):
            try:
                keys = await self._fetcher.fetch_jwks(jwks_uri)
            except MetadataError as error:
                raise AuthenticationError(f"client keys unavailable: {error}") from error
            self._keys[jwks_uri] = (now, keys)
            found = _pick(keys, kid)
        if found is None:
            raise AuthenticationError("no key in the client's jwks_uri matches the client_assertion")
        try:
            return jwt.PyJWK(found, algorithm=SIGNING_ALG).key
        except jwt.PyJWTError as error:
            raise AuthenticationError("the client's key cannot verify RS256") from error

    def _first_use(self, client_id: str, jti: str, expires: float) -> bool:
        with self._store.transaction() as db:
            db.execute("delete from oauth_client_assertions where expires_at < ?", (time.time() - 300,))
            inserted = db.execute(
                "insert into oauth_client_assertions (client_id, jti, expires_at) values (?, ?, ?)"
                " on conflict do nothing",
                (client_id, jti, expires),
            )
        return inserted.rowcount == 1


class AssertionClientAuthenticator(ClientAuthenticator):
    def __init__(self, provider: OAuthAuthorizationServerProvider[Any, Any, Any], assertions: ClientAssertions):
        super().__init__(provider)
        self._assertions = assertions

    async def authenticate_request(self, request: Request) -> OAuthClientInformationFull:
        client = await self._authenticate(request)
        form = await request.form()
        if "client_secret" not in form:
            # RFC 7009 lets a client without a secret revoke with its client_id alone, but the SDK's revocation
            # request requires the field, so public and private_key_jwt clients were refused with "Field required".
            request._form = FormData([*form.multi_items(), ("client_secret", "")])
        return client

    async def _authenticate(self, request: Request) -> OAuthClientInformationFull:
        form = await request.form()
        assertion_type, assertion = form.get("client_assertion_type"), form.get("client_assertion")
        if assertion_type is None and assertion is None:
            client_id = form.get("client_id")
            client = await self.provider.get_client(str(client_id)) if isinstance(client_id, str) else None
            if client is not None and "none" not in _methods(client) and "private_key_jwt" in _methods(client):
                raise AuthenticationError("this client authenticates with private_key_jwt")
            return await super().authenticate_request(request)
        if assertion_type != CLIENT_ASSERTION_TYPE or not isinstance(assertion, str) or not assertion:
            raise AuthenticationError(f"client_assertion_type must be {CLIENT_ASSERTION_TYPE}")
        issuer = assertion_issuer(assertion)
        client_id = form.get("client_id")
        if client_id is not None and client_id != issuer:
            raise AuthenticationError("client_id differs from the client_assertion issuer")
        client = await self.provider.get_client(issuer)
        if client is None or "private_key_jwt" not in _methods(client) or client.jwks_uri is None:
            raise AuthenticationError("this client cannot authenticate with private_key_jwt")
        await self._assertions.verify(client, assertion)
        if client_id is None:
            # RFC 7523 lets the assertion name the client; the SDK's token request reads client_id from the form.
            request._form = FormData([*form.multi_items(), ("client_id", issuer)])
        return client


def assertion_issuer(assertion: str) -> str:
    try:
        claims = jwt.decode(assertion, options={"verify_signature": False})
    except jwt.PyJWTError as error:
        raise AuthenticationError("client_assertion is not a signed JWT") from error
    issuer = claims.get("iss")
    if not isinstance(issuer, str) or not issuer:
        raise AuthenticationError("client_assertion has no iss")
    return issuer


def _methods(client: OAuthClientInformationFull) -> list[str]:
    declared = getattr(client, "token_endpoint_auth_methods", None)
    return list(declared) if declared else [client.token_endpoint_auth_method or "none"]


def _pick(keys: list[dict[str, Any]], kid: Any) -> dict[str, Any] | None:
    signing = [key for key in keys if key.get("kty") == "RSA" and key.get("use", "sig") == "sig"]
    if kid is not None:
        return next((key for key in signing if key.get("kid") == kid), None)
    return signing[0] if len(signing) == 1 else None
