"""Authorization server for Claude and ChatGPT (and MCP clients on the person's computer), on SQLite.

The client is sent to our sign-in page; the person signs in with an address of the domain and its mailbox password, which
creates a grant. Tokens carry the grant id as their subject. A token is valid only while its grant is live and the
grant's account is still in the access file.
"""

import json
import time
from dataclasses import dataclass
from typing import Any

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    OAuthAuthorizationServerProvider,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import InvalidRedirectUriError, OAuthClientInformationFull, OAuthToken
from pydantic import AnyUrl

from imap_mail_mcp.accounts import Accounts
from imap_mail_mcp.cimd import MetadataError, MetadataFetcher, auth_methods, is_metadata_client_id, on_hosts
from imap_mail_mcp.crypto import new_token, token_hash
from imap_mail_mcp.store import Store

# How long the sign-in link from "Connect" works: long enough to type a password, short for a link passed on.
REQUEST_TTL = 10 * 60
CODE_TTL = 5 * 60
ACCESS_TTL = 60 * 60
REFRESH_TTL = 90 * 24 * 3600
SCOPE = "mail"
SCOPES = [SCOPE]
LOOPBACK_HOSTS = ("localhost", "127.0.0.1", "::1", "[::1]")


def redirect_allowed(uri: object, hosts: tuple[str, ...]) -> bool:
    """Only the assistants in `hosts` (Claude: claude.ai, claude.com; ChatGPT: chatgpt.com) and clients on the
    person's own computer (Claude Code, Codex) get tokens: a sign-in link prepared by some other app cannot hand a
    mailbox to that app."""
    parsed = AnyUrl(str(uri))
    host = (parsed.host or "").lower()
    if host in LOOPBACK_HOSTS:
        return parsed.scheme in ("http", "https")
    return parsed.scheme == "https" and on_hosts(host, hosts)


class PublicClient(OAuthClientInformationFull):
    """A client whose loopback redirect may use any port (Claude Code picks a free one), RFC 8252 §7.3.

    `token_endpoint_auth_methods` lists how a client from a metadata document may authenticate at the token endpoint
    (none, private_key_jwt); registered clients leave it empty and follow `token_endpoint_auth_method`.
    """

    token_endpoint_auth_methods: list[str] | None = None

    def validate_redirect_uri(self, redirect_uri: AnyUrl | None) -> AnyUrl:
        if redirect_uri is not None and redirect_uri.host in ("localhost", "127.0.0.1", "::1", "[::1]"):
            for registered in self.redirect_uris or []:
                if (
                    registered.scheme == redirect_uri.scheme
                    and registered.host == redirect_uri.host
                    and (registered.path or "/") == (redirect_uri.path or "/")
                ):
                    return redirect_uri
            raise InvalidRedirectUriError(f"Redirect URI '{redirect_uri}' not registered for client")
        return super().validate_redirect_uri(redirect_uri)


@dataclass(frozen=True)
class PendingAuthorization:
    id: str
    client: OAuthClientInformationFull
    params: AuthorizationParams

    @property
    def client_label(self) -> str:
        host = self.params.redirect_uri.host if self.params.redirect_uri else None
        return self.client.client_name or host or "AI assistant"


class OAuthProvider(OAuthAuthorizationServerProvider[AuthorizationCode, RefreshToken, AccessToken]):
    def __init__(
        self,
        store: Store,
        accounts: Accounts,
        public_url: str,
        resource: str,
        metadata: MetadataFetcher,
        redirect_hosts: tuple[str, ...],
    ):
        self._redirect_hosts = redirect_hosts
        self._store = store
        self._accounts = accounts
        self._public_url = public_url
        self._resource = resource
        self._metadata = metadata

    # --- clients -----------------------------------------------------------------------------------------

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        row = self._store.one("select info, metadata_expires_at from oauth_clients where client_id = ?", (client_id,))
        if is_metadata_client_id(client_id) and (row is None or (row["metadata_expires_at"] or 0) <= time.time()):
            return await self._fetch_metadata_client(client_id)
        return PublicClient.model_validate_json(row["info"]) if row else None

    async def _fetch_metadata_client(self, client_id: str) -> OAuthClientInformationFull | None:
        try:
            metadata = await self._metadata.fetch(client_id)
        except MetadataError:
            return None
        document = metadata.document
        if not all(redirect_allowed(uri, self._redirect_hosts) for uri in document["redirect_uris"]):
            return None
        methods = auth_methods(document)
        client = PublicClient.model_validate(
            {
                "client_id": client_id,
                "client_name": document.get("client_name"),
                "client_uri": document.get("client_uri"),
                "redirect_uris": document["redirect_uris"],
                "grant_types": document.get("grant_types") or ["authorization_code", "refresh_token"],
                "response_types": document.get("response_types") or ["code"],
                # "none" lets the SDK accept a public client; a client assertion, when sent, is verified all the same.
                "token_endpoint_auth_method": "none" if "none" in methods else "private_key_jwt",
                "token_endpoint_auth_methods": methods,
                "jwks_uri": document.get("jwks_uri") if "private_key_jwt" in methods else None,
                "scope": SCOPE,
            }
        )
        self._store.execute(
            "insert into oauth_clients (client_id, info, metadata_expires_at) values (?, ?, ?)"
            " on conflict (client_id) do update set info = excluded.info,"
            " metadata_expires_at = excluded.metadata_expires_at",
            (client_id, client.model_dump_json(exclude_none=True), time.time() + metadata.ttl.total_seconds()),
        )
        return client

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        assert client_info.client_id is not None
        if not client_info.redirect_uris or not all(
            redirect_allowed(uri, self._redirect_hosts) for uri in client_info.redirect_uris
        ):
            raise RegistrationError(
                "invalid_redirect_uri",
                "this server gives access to Claude, ChatGPT and clients on the person's computer only",
            )
        self._store.execute(
            "insert into oauth_clients (client_id, info) values (?, ?)",
            (client_info.client_id, client_info.model_dump_json(exclude_none=True)),
        )

    # --- authorization -----------------------------------------------------------------------------------

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        if params.resource and params.resource.rstrip("/") != self._resource.rstrip("/"):
            raise AuthorizeError("invalid_target", "unknown resource")
        assert client.client_id is not None
        request_id = new_token()
        self._store.execute("delete from oauth_requests where expires_at < ?", (time.time(),))
        self._store.execute(
            "insert into oauth_requests (id, client_id, params, expires_at) values (?, ?, ?, ?)",
            (request_id, client.client_id, params.model_dump_json(), time.time() + REQUEST_TTL),
        )
        return f"{self._public_url}/sign-in?request={request_id}"

    def pending(self, request_id: str) -> PendingAuthorization | None:
        row = self._store.one(
            "select r.params, c.info from oauth_requests r join oauth_clients c using (client_id)"
            " where r.id = ? and r.expires_at > ?",
            (request_id, time.time()),
        )
        if row is None:
            return None
        return PendingAuthorization(
            request_id,
            PublicClient.model_validate_json(row["info"]),
            AuthorizationParams.model_validate_json(row["params"]),
        )

    def approve(self, pending: PendingAuthorization, grant_id: str) -> str:
        code = new_token()
        params = pending.params
        with self._store.transaction() as db:
            deleted = db.execute("delete from oauth_requests where id = ?", (pending.id,))
            if deleted.rowcount != 1:
                raise AuthorizeError("invalid_request", "authorization request already used")
            db.execute("delete from oauth_completed where expires_at < ?", (time.time(),))
            db.execute(
                "insert or replace into oauth_completed (id, grant_id, expires_at) values (?, ?, ?)",
                (pending.id, grant_id, time.time() + REQUEST_TTL),
            )
            db.execute(
                "insert into oauth_codes (code_hash, client_id, grant_id, scopes, code_challenge, redirect_uri,"
                " redirect_uri_provided_explicitly, resource, expires_at) values (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    token_hash(code),
                    pending.client.client_id,
                    grant_id,
                    json.dumps(SCOPES),
                    params.code_challenge,
                    str(params.redirect_uri),
                    int(params.redirect_uri_provided_explicitly),
                    params.resource or self._resource,
                    time.time() + CODE_TTL,
                ),
            )
        return construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state, iss=self._public_url)

    def completed(self, request_id: str) -> str | None:
        """The grant of a sign-in that already went through for this request (its code went back to the client)."""
        row = self._store.one(
            "select grant_id from oauth_completed where id = ? and expires_at > ?", (request_id, time.time())
        )
        return str(row["grant_id"]) if row else None

    def deny(self, pending: PendingAuthorization) -> str:
        self._store.execute("delete from oauth_requests where id = ?", (pending.id,))
        return construct_redirect_uri(
            str(pending.params.redirect_uri), error="access_denied", state=pending.params.state, iss=self._public_url
        )

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        row = self._store.one(
            "select * from oauth_codes where code_hash = ? and client_id = ? and expires_at > ?",
            (token_hash(authorization_code), client.client_id, time.time()),
        )
        if row is None:
            return None
        return AuthorizationCode(
            code=authorization_code,
            scopes=json.loads(row["scopes"]),
            expires_at=row["expires_at"],
            client_id=row["client_id"],
            code_challenge=row["code_challenge"],
            redirect_uri=AnyUrl(row["redirect_uri"]),
            redirect_uri_provided_explicitly=bool(row["redirect_uri_provided_explicitly"]),
            resource=row["resource"],
            subject=row["grant_id"],
        )

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        with self._store.transaction() as db:
            deleted = db.execute("delete from oauth_codes where code_hash = ?", (token_hash(authorization_code.code),))
            if deleted.rowcount != 1:
                raise TokenError("invalid_grant", "authorization code already used")
            assert authorization_code.subject is not None
            return self._issue(
                db,
                authorization_code.client_id,
                authorization_code.subject,
                authorization_code.scopes,
                authorization_code.resource or self._resource,
            )

    # --- tokens ------------------------------------------------------------------------------------------

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str) -> RefreshToken | None:
        row = self._token_row(refresh_token, "refresh")
        if row is None or row["client_id"] != client.client_id or self._accounts.grant(row["grant_id"]) is None:
            return None
        return RefreshToken(
            token=refresh_token,
            client_id=row["client_id"],
            scopes=json.loads(row["scopes"]),
            expires_at=int(row["expires_at"]),
            resource=row["resource"],
            subject=row["grant_id"],
        )

    async def exchange_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: RefreshToken, scopes: list[str]
    ) -> OAuthToken:
        with self._store.transaction() as db:
            now = time.time()
            used = db.execute(
                "update oauth_tokens set revoked_at = ? where token_hash = ? and kind = 'refresh' and revoked_at is null",
                (now, token_hash(refresh_token.token)),
            )
            if used.rowcount != 1:
                raise TokenError("invalid_grant", "refresh token already used")
            assert refresh_token.subject is not None
            db.execute(
                "update oauth_tokens set revoked_at = ? where grant_id = ? and kind = 'access' and revoked_at is null",
                (now, refresh_token.subject),
            )
            return self._issue(
                db,
                refresh_token.client_id,
                refresh_token.subject,
                scopes or refresh_token.scopes,
                refresh_token.resource or self._resource,
            )

    async def load_access_token(self, token: str) -> AccessToken | None:
        row = self._token_row(token, "access")
        if row is None or self._accounts.grant(row["grant_id"]) is None:
            return None
        return AccessToken(
            token=token,
            client_id=row["client_id"],
            scopes=json.loads(row["scopes"]),
            expires_at=int(row["expires_at"]),
            resource=row["resource"],
            subject=row["grant_id"],
        )

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        row = self._store.one("select grant_id from oauth_tokens where token_hash = ?", (token_hash(token.token),))
        if row is not None:
            self._accounts.revoke(row["grant_id"], "revoked by the client")

    def _token_row(self, token: str, kind: str) -> Any:
        return self._store.one(
            "select * from oauth_tokens where token_hash = ? and kind = ? and revoked_at is null and expires_at > ?",
            (token_hash(token), kind, time.time()),
        )

    def _issue(self, db: Any, client_id: str, grant_id: str, scopes: list[str], resource: str) -> OAuthToken:
        access, refresh = new_token(), new_token()
        now = time.time()
        for value, kind, ttl in ((access, "access", ACCESS_TTL), (refresh, "refresh", REFRESH_TTL)):
            db.execute(
                "insert into oauth_tokens (token_hash, kind, grant_id, client_id, scopes, resource, expires_at)"
                " values (?, ?, ?, ?, ?, ?, ?)",
                (token_hash(value), kind, grant_id, client_id, json.dumps(scopes), resource, now + ttl),
            )
        return OAuthToken(
            access_token=access,
            token_type="Bearer",
            expires_in=ACCESS_TTL,
            scope=" ".join(scopes),
            refresh_token=refresh,
        )
