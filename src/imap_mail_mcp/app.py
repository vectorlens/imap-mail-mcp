import contextlib
import hashlib
import logging
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

import anyio
import httpx2
from mcp.server.auth.handlers.authorize import AuthorizationHandler
from mcp.server.auth.handlers.revoke import RevocationHandler
from mcp.server.auth.handlers.token import TokenHandler
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.routes import AUTHORIZATION_PATH, REVOCATION_PATH, TOKEN_PATH, build_metadata
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.caching import CacheHint
from mcp.server.context import CallNext, HandlerResult, ServerRequestContext
from mcp.server.mcpserver import MCPServer
from mcp.server.request_state import RequestStateSecurity
from mcp.server.transport_security import DEFAULT_MAX_REQUEST_BODY_SIZE, RequestBodyLimitMiddleware
from mcp.shared.inbound import MCP_PROTOCOL_VERSION_HEADER
from mcp_types import Icon
from starlette.applications import Starlette
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route, request_response
from starlette.types import ASGIApp

from imap_mail_mcp.access import AccessFile, FileAccess, OwnMailboxOnly
from imap_mail_mcp.accounts import PENDING, Accounts, Grant, GrantEnded
from imap_mail_mcp.cimd import SIGNING_ALG, MetadataFetcher, Resolver, system_resolver
from imap_mail_mcp.client_auth import AssertionClientAuthenticator, ClientAssertions
from imap_mail_mcp.compose import Sender, SmtpLogin, direct_smtp
from imap_mail_mcp.config import LocalSettings, Settings
from imap_mail_mcp.crypto import SecretBox
from imap_mail_mcp.directory import MailboxDirectory
from imap_mail_mcp.discovery import ConnectorProber, Discovery, Dns, PublicWeb, SystemDns
from imap_mail_mcp.edition import ApprovalFlow, Edition, NoApprovals, load_edition
from imap_mail_mcp.feedback import Feedback
from imap_mail_mcp.files import UploadDeps
from imap_mail_mcp.mail import MailServer, MailServerUnavailable, Sessions
from imap_mail_mcp.net import ConnectionGuard, Lookup, RemoteConnector, system_lookup
from imap_mail_mcp.oauth import SCOPES, OAuthProvider
from imap_mail_mcp.remote import RemoteMailboxes, RemoteMailServer, RemoteSignIn
from imap_mail_mcp.retention import prune
from imap_mail_mcp.service import Service
from imap_mail_mcp.site import operator_pages
from imap_mail_mcp.store import Store
from imap_mail_mcp.tools import Deps, instructions, register_tools
from imap_mail_mcp.web import WebDeps, register_routes

log = logging.getLogger(__name__)
ACCESS_CHECK_SECONDS = 10
POOL_SWEEP_SECONDS = 15
FORGET_UNUSED_SECONDS = 600
UPLOAD_SWEEP_SECONDS = 300


@dataclass(frozen=True)
class CallGuard:
    """Before every tool call, local mode: the grant's mailbox password must still open the mailbox (a changed
    password ends the connection at once). Remote mode asks nothing extra: the call's own login to the provider is
    the check. Records each call (tool, outcome, time; never content) for the audit log."""

    accounts: Accounts
    store: Store
    recheck: bool = True

    async def __call__(self, ctx: ServerRequestContext[Any, Any], call_next: CallNext) -> HandlerResult:
        if ctx.method != "tools/call":
            return await call_next(ctx)
        token = get_access_token()
        grant = self.accounts.grant(token.subject) if token and token.subject else None
        if grant is None:
            return await call_next(ctx)
        name = str((ctx.params or {}).get("name") or "")[:64]
        started = time.monotonic()
        if not grant.approved:
            self._record(grant.account, grant.client_id, name, False, "waiting for approval", started)
            return _error(PENDING.format(account=grant.account))
        try:
            if self.recheck:
                await self.accounts.recheck(grant)
            else:
                self.accounts.touch(grant)
        except GrantEnded as ended:
            self._record(grant.account, grant.client_id, name, False, "password changed", started)
            return _error(str(ended))
        except MailServerUnavailable as error:
            self._record(grant.account, grant.client_id, name, False, "mail server unavailable", started)
            return _error(f"The company mail server does not answer right now ({error}). Try again in a moment.")
        try:
            result = await call_next(ctx)
        except Exception as error:
            self._record(grant.account, grant.client_id, name, False, type(error).__name__, started)
            raise
        failed = _is_error(result)
        self._record(grant.account, grant.client_id, name, not failed, _error_text(result) if failed else None, started)
        return result

    def _record(
        self, account: str, client_id: str | None, tool: str, ok: int, error: str | None, started: float
    ) -> None:
        self.store.execute(
            "insert into tool_calls (account, client_id, tool, ok, error, duration_ms, at) values (?, ?, ?, ?, ?, ?, ?)",
            (
                account,
                client_id,
                tool,
                int(ok),
                (error or "")[:300] or None,
                int((time.monotonic() - started) * 1000),
                time.time(),
            ),
        )


def _error(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "isError": True}


def _is_error(result: HandlerResult) -> bool:
    if isinstance(result, dict):
        return bool(result.get("isError"))
    return bool(getattr(result, "is_error", False))


def _error_text(result: HandlerResult) -> str:
    content = result.get("content") if isinstance(result, dict) else getattr(result, "content", None)
    for item in content or []:
        text = item.get("text") if isinstance(item, dict) else getattr(item, "text", None)
        if text:
            # The first line says what went wrong; the lines after it may quote mail (a change text to copy).
            return str(text).splitlines()[0]
    return "error"


@dataclass(frozen=True)
class _Mode:
    accounts: Accounts
    sessions: Sessions
    sender: Sender
    approvals: ApprovalFlow
    require_approval: bool
    description: str
    access: AccessFile | None = None
    remote: RemoteSignIn | None = None
    remote_server: RemoteMailServer | None = None
    mailboxes: RemoteMailboxes | None = None


def _local_mode(settings: Settings, local: LocalSettings, store: Store, box: SecretBox, edition: Edition) -> _Mode:
    access = AccessFile(
        local.access_file,
        local.domain,
        settings.state_dir,
        parser=edition.parse_access,
        valid_until=edition.valid_until,
    )
    directory = MailboxDirectory(local.mailbox_db, local.domain, local.directory_ttl)
    dovecot = MailServer(local, settings.tls_verify)
    accounts = Accounts(store, box, dovecot, FileAccess(access, directory), local.domain, settings.time_zone)

    def own_login(grant: Grant) -> SmtpLogin:
        return SmtpLogin(local.smtp, grant.account)

    sender = Sender(direct_smtp(settings.tls_verify), own_login)
    return _Mode(
        accounts=accounts,
        sessions=dovecot,
        sender=sender,
        approvals=edition.approvals(accounts, box, sender, local.approver, settings.public_url),
        require_approval=local.require_approval,
        description=f"Company mail at {local.domain or 'the company'}: search, read, draft, send and organise the "
        "mailboxes.",
        access=access,
    )


def _remote_mode(
    settings: Settings,
    store: Store,
    box: SecretBox,
    http: httpx2.AsyncClient,
    resolver: Resolver,
    mail_lookup: Lookup,
    dns: Dns | None,
) -> _Mode:
    log.info("remote mode: each person signs in with their own mailbox at any provider")
    if not settings.tls_verify:
        log.warning("remote mode with MAILMCP_TLS_VERIFY=0: mail server certificates are not checked (tests only)")
    if settings.remote_allow_private:
        log.warning("remote mode with MAILMCP_REMOTE_ALLOW_PRIVATE=1: non-public mail servers are allowed (tests only)")
    accounts = Accounts(store, box, None, OwnMailboxOnly(), None, settings.time_zone)
    mailboxes = RemoteMailboxes(store, accounts)
    connector = RemoteConnector(
        ConnectionGuard(allow_private=settings.remote_allow_private, lookup=mail_lookup),
        tls_verify=settings.tls_verify,
        ehlo_name=urlsplit(settings.public_url).hostname,
    )
    server = RemoteMailServer(mailboxes, accounts, connector)
    discovery = Discovery(PublicWeb(http, resolver), dns or SystemDns(), ConnectorProber(connector), store)
    return _Mode(
        accounts=accounts,
        sessions=server,
        sender=Sender(connector.smtp, mailboxes.smtp_login),
        approvals=NoApprovals(),
        require_approval=False,
        description="Your mailbox at any provider (IMAP): search, read, draft, send and organise.",
        remote=RemoteSignIn(accounts, mailboxes, server, connector, discovery, settings.remote_domains),
        remote_server=server,
        mailboxes=mailboxes,
    )


def build_app(
    settings: Settings,
    *,
    edition: Edition | None = None,
    http: httpx2.AsyncClient | None = None,
    resolver: Resolver = system_resolver,
    mail_lookup: Lookup = system_lookup,
    dns: Dns | None = None,
) -> Starlette:
    """`mail_lookup` and `dns` are remote mode's name lookups (mail servers; MX and SRV); tests pass fakes."""
    store = Store(settings.database)
    box = SecretBox(settings.secret_key)
    client = http or httpx2.AsyncClient()
    edition = edition or load_edition(settings.license_key)
    log.info("%s", edition.summary)
    uploads = edition.uploads(UploadDeps(store, box, settings.public_url, client))
    if settings.local is not None:
        mode = _local_mode(settings, settings.local, store, box, edition)
    else:
        mode = _remote_mode(settings, store, box, client, resolver, mail_lookup, dns)
    accounts = mode.accounts
    fetcher = MetadataFetcher(client, settings.redirect_hosts, resolver)
    oauth = OAuthProvider(store, accounts, settings.public_url, settings.mcp_url, fetcher, settings.redirect_hosts)
    issuer = settings.public_url
    authenticator = AssertionClientAuthenticator(
        oauth, ClientAssertions(store, fetcher, [f"{issuer}{TOKEN_PATH}", issuer, f"{issuer}/"])
    )
    remote = settings.mode == "remote"
    # Remote mode is a public product: its pages, icon, privacy policy and terms go into the metadata directories read.
    own_pages = operator_pages(settings.site_dir, settings.mcp_url) if remote and settings.site_dir else {}
    icons = (
        [
            Icon(src=f"{settings.public_url}/icon.png", mime_type="image/png", sizes=["512x512"]),
            Icon(src=f"{settings.public_url}/icon.svg", mime_type="image/svg+xml", sizes=["any"]),
        ]
        if remote
        else None
    )
    service = Service(
        mode.sessions,
        accounts,
        store,
        mode.sender,
        send_per_hour=settings.send_per_hour,
        send_per_day=settings.send_per_day,
        permanent_delete=settings.permanent_delete,
        remote=remote,
    )

    server = MCPServer(
        name="imap-mail-mcp",
        title="IMAP Mail",
        description=mode.description,
        instructions=instructions(settings.permanent_delete, remote),
        website_url=settings.public_url,
        icons=icons,
        version=settings.version,
        auth_server_provider=oauth,
        # model_validate keeps path-less URLs without a trailing slash (RFC 8414 compares issuers exactly).
        auth=AuthSettings.model_validate(
            {
                "issuer_url": settings.public_url,
                "resource_server_url": settings.mcp_url,
                "client_registration_options": ClientRegistrationOptions(
                    enabled=True, valid_scopes=SCOPES, default_scopes=SCOPES
                ),
                "revocation_options": RevocationOptions(enabled=True),
                "validate_token_resource": True,
            }
        ),
        request_state_security=RequestStateSecurity(
            keys=[hashlib.sha256(b"request-state:" + settings.secret_key.encode()).digest()]
        ),
        cache_hints={"tools/list": CacheHint(ttl_ms=0, scope="private")},
        middleware=[CallGuard(accounts, store, recheck=not remote)],
    )
    register_tools(
        server,
        Deps(
            service=service,
            accounts=accounts,
            # Remote mode stores reports only: mailing them would send from the person's own mailbox.
            feedback=Feedback(store, mode.sender, None if remote else settings.feedback_to),
            uploads=uploads,
            remote=remote,
        ),
    )
    register_routes(
        server,
        WebDeps(
            oauth=oauth,
            accounts=accounts,
            box=box,
            approvals=mode.approvals,
            require_approval=mode.require_approval,
            access=mode.access,
            remote=mode.remote,
            mcp_url=settings.mcp_url,
            site_pages=own_pages,
            openai_apps_challenge=settings.openai_apps_challenge if remote else "",
        ),
    )
    mcp_app = server.streamable_http_app(stateless_http=True, json_response=True, host="0.0.0.0")

    auth = server.settings.auth
    assert auth is not None and auth.client_registration_options and auth.revocation_options
    metadata = build_metadata(
        auth.issuer_url, auth.service_documentation_url, auth.client_registration_options, auth.revocation_options
    )
    # RFC 9207 iss in authorization responses, and Client ID Metadata Documents with registration as the fallback.
    metadata.authorization_response_iss_parameter_supported = True
    metadata.client_id_metadata_document_supported = True
    # Claude comes as a public client (none, PKCE); ChatGPT signs a client assertion (private_key_jwt, RS256).
    client_auth_methods = list(
        dict.fromkeys(["none", "private_key_jwt", *(metadata.token_endpoint_auth_methods_supported or [])])
    )
    metadata.token_endpoint_auth_methods_supported = client_auth_methods
    metadata.token_endpoint_auth_signing_alg_values_supported = [SIGNING_ALG]
    metadata.revocation_endpoint_auth_methods_supported = client_auth_methods
    metadata.scopes_supported = SCOPES
    metadata_body = metadata.model_dump(mode="json", exclude_none=True)
    resource_body: dict[str, Any] = {
        "resource": settings.mcp_url,
        "authorization_servers": [settings.public_url],
        "scopes_supported": SCOPES,
        "bearer_methods_supported": ["header"],
        "resource_name": "IMAP Mail" if remote else "IMAP Mail MCP",
    }
    if remote:
        metadata_body["service_documentation"] = resource_body["resource_documentation"] = f"{settings.public_url}/"
    if "/privacy" in own_pages:
        metadata_body["op_policy_uri"] = resource_body["resource_policy_uri"] = f"{settings.public_url}/privacy"
    if "/terms" in own_pages:
        metadata_body["op_tos_uri"] = resource_body["resource_tos_uri"] = f"{settings.public_url}/terms"

    async def authorization_server_metadata(request: Request) -> JSONResponse:
        return JSONResponse(metadata_body, headers={"Cache-Control": "public, max-age=3600"})

    async def protected_resource_metadata(request: Request) -> JSONResponse:
        return JSONResponse(resource_body, headers={"Cache-Control": "public, max-age=3600"})

    async def every(seconds: float, name: str, job: Callable[[], object]) -> None:
        """Runs a blocking job in a worker thread every `seconds`; a failure is logged and the next round runs."""
        while True:
            await anyio.sleep(seconds)
            try:
                await anyio.to_thread.run_sync(job)
            except Exception:
                log.exception("%s failed", name)

    def remote_upkeep() -> Callable[[], object]:
        assert mode.remote_server is not None and mode.mailboxes is not None
        server_pool, mailboxes = mode.remote_server, mode.mailboxes
        rounds = 0

        def run() -> None:
            nonlocal rounds
            server_pool.close_idle()
            rounds += 1
            if rounds * POOL_SWEEP_SECONDS >= FORGET_UNUSED_SECONDS:
                rounds = 0
                closed = mailboxes.close_abandoned()
                if closed:
                    log.info("closed %d connection(s) whose tokens had all expired or been revoked", closed)
                forgotten = mailboxes.forget_unused()
                if forgotten:
                    log.info("deleted the servers of %d mailbox(es) no connection uses", forgotten)
                pruned = prune(store)
                if any((pruned.previews, pruned.tool_calls, pruned.connections, pruned.reports)):
                    log.info("retention: deleted %s", pruned)

        return run

    background: list[tuple[float, str, Callable[[], object]]] = []
    if mode.access is not None:
        # Notices an edited access file within seconds even when nobody calls, so a removed account's connections
        # end before the account could be put back.
        background.append((ACCESS_CHECK_SECONDS, "checking the access file", accounts.revoke_removed))
    if mode.remote_server is not None:
        background.append((POOL_SWEEP_SECONDS, "closing idle mail connections", remote_upkeep()))

    def prune_uploads() -> None:
        deleted = uploads.prune(time.time())
        if deleted:
            log.info("deleted %d uploaded file(s) past their time", deleted)

    background.append((UPLOAD_SWEEP_SECONDS, "deleting uploaded files", prune_uploads))

    @asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        try:
            async with anyio.create_task_group() as tasks, mcp_app.router.lifespan_context(mcp_app):
                for seconds, name, job in background:
                    tasks.start_soon(every, seconds, name, job)
                yield
                tasks.cancel_scope.cancel()
        finally:
            if mode.remote_server is not None:
                with contextlib.suppress(Exception):
                    await anyio.to_thread.run_sync(mode.remote_server.close_all)
            if http is None:
                with contextlib.suppress(Exception):
                    await client.aclose()
            store.close()

    app = Starlette(
        routes=[
            Route("/.well-known/oauth-authorization-server", authorization_server_metadata, methods=["GET"]),
            Route("/.well-known/oauth-protected-resource/mcp", protected_resource_metadata, methods=["GET"]),
            Route("/.well-known/oauth-protected-resource", protected_resource_metadata, methods=["GET"]),
            # The SDK's own endpoints, except: /token and /revoke also verify private_key_jwt (ChatGPT), and every
            # /authorize answer carries iss (RFC 9207), errors included, as the metadata promises.
            Route(
                AUTHORIZATION_PATH,
                _body_limited(_with_issuer(request_response(AuthorizationHandler(oauth).handle), issuer)),
                methods=["GET", "POST"],
            ),
            Route(TOKEN_PATH, _oauth_endpoint(TokenHandler(oauth, authenticator).handle), methods=["POST", "OPTIONS"]),
            Route(
                REVOCATION_PATH,
                _oauth_endpoint(RevocationHandler(oauth, authenticator).handle),
                methods=["POST", "OPTIONS"],
            ),
            *uploads.routes(),
            Mount("/", app=mcp_app),
        ],
        lifespan=lifespan,
    )
    app.state.accounts = accounts
    app.state.store = store
    app.state.access = mode.access
    app.state.remote_server = mode.remote_server
    app.state.mailboxes = mode.mailboxes
    app.state.uploads = uploads
    return app


def _body_limited(app: ASGIApp) -> ASGIApp:
    return RequestBodyLimitMiddleware(app, DEFAULT_MAX_REQUEST_BODY_SIZE)


def _oauth_endpoint(handler: Any) -> ASGIApp:
    """As the SDK serves its token and revocation endpoints: CORS for browser clients, a bounded body."""
    return CORSMiddleware(
        _body_limited(request_response(handler)),
        allow_origins="*",
        allow_methods=["POST", "OPTIONS"],
        allow_headers=[MCP_PROTOCOL_VERSION_HEADER],
    )


def _with_issuer(app: ASGIApp, issuer: str) -> ASGIApp:
    """Adds iss to the SDK's error redirects from /authorize (our own redirects already carry it)."""

    async def wrapped(scope: Any, receive: Any, send: Any) -> None:
        async def patched(message: Any) -> None:
            if message["type"] == "http.response.start" and message["status"] in (302, 303):
                headers = [
                    (name, _add_issuer(value.decode("latin-1"), issuer).encode("latin-1"))
                    if name.lower() == b"location"
                    else (name, value)
                    for name, value in message["headers"]
                ]
                message = {**message, "headers": headers}
            await send(message)

        await app(scope, receive, patched)

    return wrapped


def _add_issuer(location: str, issuer: str) -> str:
    parts = urlsplit(location)
    query = parse_qs(parts.query, keep_blank_values=True)
    if "error" not in query or "iss" in query:
        return location
    extra = urlencode({"iss": issuer})
    return urlunsplit(parts._replace(query=f"{parts.query}&{extra}" if parts.query else extra))
