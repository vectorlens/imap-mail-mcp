"""Browser routes: the OAuth sign-in screen, the administrator's approval link, the font and a health check; in
remote mode also the product pages (imap_mail_mcp.site) and the icon.

Local mode signs in with an address of the domain checked against Dovecot; remote mode with any mailbox at any
provider (imap_mail_mcp.remote), with an optional "Server settings" section on the same form. Both send the browser's
time zone, which the connection then uses for every time it shows or writes."""

import logging
from collections.abc import Mapping
from dataclasses import dataclass, field
from importlib.resources import files
from typing import Any

import anyio
import anyio.to_thread
from mcp.server.auth.provider import AuthorizeError
from mcp.server.mcpserver import MCPServer
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response

from imap_mail_mcp import pages, site
from imap_mail_mcp.access import AccessFile
from imap_mail_mcp.accounts import OWN_MAILBOX, Accounts, LoginOutcome
from imap_mail_mcp.crypto import SecretBox
from imap_mail_mcp.edition import ApprovalFlow
from imap_mail_mcp.mail import close_quietly
from imap_mail_mcp.oauth import OAuthProvider, PendingAuthorization
from imap_mail_mcp.remote import APP_PASSWORDS, NOT_SUPPORTED, RemoteSignIn, SignInResult, fields_from_form

log = logging.getLogger(__name__)

ERRORS = {
    LoginOutcome.WRONG: "Wrong e-mail or password.",
    LoginOutcome.FOREIGN: "Wrong e-mail or password.",
    LoginOutcome.LIMITED: "Too many failed attempts. Try again in 15 minutes.",
    LoginOutcome.UNAVAILABLE: "Sign-in is unavailable right now. Try again in a moment.",
}
SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
    "font-src 'self'; img-src 'self' data:; form-action 'self' https: http://localhost:* http://127.0.0.1:*; frame-ancestors 'none'; base-uri 'none'",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "Cache-Control": "no-store",
}
FONT = (files("imap_mail_mcp") / "assets" / "manrope.ttf").read_bytes()
ICONS = {
    "/icon.svg": ("icon.svg", "image/svg+xml"),
    "/icon.png": ("icon.png", "image/png"),
    "/favicon.ico": ("favicon.ico", "image/x-icon"),
}
# The product pages change only with a release; directory reviewers and search engines may cache them.
PUBLIC_PAGE_HEADERS = SECURITY_HEADERS | {"Cache-Control": "public, max-age=3600"}


REMOTE_STATUS = {
    "invalid": 400,
    "limited": 429,
    "settings": 422,
    "wrong": 401,
    "access_off": 401,
    "unavailable": 503,
    "unsupported": 422,
}
SERVER_FIELDS = ("imap_host", "imap_port", "smtp_host", "smtp_port", "username", "settings_for")
APP_PASSWORD_HINT = (
    "Check the password. With two-step verification, many providers accept only an app password here, created in "
    "your account settings at the provider."
)


@dataclass(frozen=True)
class WebDeps:
    oauth: OAuthProvider
    accounts: Accounts
    box: SecretBox
    approvals: ApprovalFlow
    require_approval: bool
    # Local mode only.
    access: AccessFile | None = None
    # Remote mode only.
    remote: RemoteSignIn | None = None
    # Remote mode: the MCP URL the product page hands to Claude and ChatGPT, and the operator's own pages by path.
    mcp_url: str = ""
    site_pages: Mapping[str, str] = field(default_factory=dict)
    openai_apps_challenge: str = ""


def _html(content: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(content, status_code=status, headers=SECURITY_HEADERS)


def _public_html(content: str) -> HTMLResponse:
    return HTMLResponse(content, headers=PUBLIC_PAGE_HEADERS)


def _time_zone(form: Any) -> str | None:
    return str(form.get("time_zone", ""))[:64] or None


def _remote(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def register_routes(server: MCPServer, deps: WebDeps) -> None:
    accounts = deps.accounts

    def csrf(scope: str) -> str:
        return deps.box.sign(f"csrf:{scope}")

    def used_or_expired(request_id: str) -> Response:
        """The same form sent again (a double click, a password manager) or reopened after a sign-in that worked."""
        grant_id = deps.oauth.completed(request_id)
        if grant_id is None:
            return _html(pages.message_page("Link expired", "Start signing in again."), 400)
        grant = accounts.grant(grant_id)
        if grant is not None and not grant.approved:
            return _html(
                pages.message_page(
                    "Signed in",
                    "The connection is waiting for approval by an administrator. Ask them to approve it; "
                    "then it works without signing in again.",
                )
            )
        return _html(pages.message_page("Signed in", "You can close this tab and go back to the app."))

    @server.custom_route("/sign-in", methods=["GET"], include_in_schema=False)
    async def login_form(request: Request) -> Response:
        request_id = request.query_params.get("request", "")
        pending = deps.oauth.pending(request_id)
        if pending is None:
            return used_or_expired(request_id)
        if deps.remote is not None:
            return _html(pages.remote_login_page(request_id=request_id, csrf=csrf(f"login:{request_id}")))
        return _html(pages.login_page(request_id=request_id, csrf=csrf(f"login:{request_id}")))

    def remote_refused(request_id: str, email: str, result: SignInResult) -> Response:
        if result.status == "unsupported" and result.provider in NOT_SUPPORTED:
            title = NOT_SUPPORTED[result.provider][0]
            return _html(
                pages.message_page(title, result.error, link=("Use another address", f"/sign-in?request={request_id}")),
                REMOTE_STATUS["unsupported"],
            )
        hint: tuple[str, str | None] | None = None
        if result.status == "wrong":
            known = APP_PASSWORDS.get(result.provider) if result.provider else None
            hint = known or (APP_PASSWORD_HINT, None)
        return _html(
            pages.remote_login_page(
                request_id=request_id,
                csrf=csrf(f"login:{request_id}"),
                email=email,
                error=result.error,
                fields=result.fields,
                open_settings=result.open,
                hint=hint,
            ),
            REMOTE_STATUS[result.status],
        )

    async def remote_submit(
        request: Request, request_id: str, pending: PendingAuthorization, email: str, password: str, form: Any
    ) -> Response:
        assert deps.remote is not None
        fields = fields_from_form({name: str(form.get(name, "")) for name in SERVER_FIELDS})
        result = await deps.remote.sign_in(email, password, fields, _remote(request))
        if result.status != "ok" or result.account is None:
            return remote_refused(request_id, email, result)
        assert pending.client.client_id is not None
        kept = False
        try:
            grant = accounts.create_grant(
                result.account,
                pending.client.client_id,
                password,
                approved=True,
                approved_by=OWN_MAILBOX,
                remote=_remote(request),
                user_agent=request.headers.get("user-agent"),
                mailbox_id=result.mailbox_id,
                time_zone=_time_zone(form),
            )
            try:
                target = deps.oauth.approve(pending, grant.id)
            except AuthorizeError:
                accounts.revoke(grant.id, "authorization request reused")
                return used_or_expired(request_id)
            deps.remote.keep(grant.id, result.client)
            kept = True
        finally:
            if not kept:
                # The sign-in's logged-in connection serves no grant: log it out.
                with anyio.CancelScope(shield=True):
                    await anyio.to_thread.run_sync(close_quietly, result.client)
        log.info("%s connected client %s", result.account, pending.client.client_id)
        return RedirectResponse(target, status_code=303)

    @server.custom_route("/sign-in", methods=["POST"], include_in_schema=False)
    async def login_submit(request: Request) -> Response:
        form = await request.form()
        request_id = str(form.get("request", ""))
        if not deps.box.verify(f"csrf:login:{request_id}", str(form.get("csrf", ""))):
            return _html(pages.message_page("Form error", "Reload the page and try again."), 400)
        pending = deps.oauth.pending(request_id)
        if pending is None:
            return used_or_expired(request_id)
        email = str(form.get("email", ""))[:200]
        password = str(form.get("password", ""))[:500]
        if deps.remote is not None:
            return await remote_submit(request, request_id, pending, email, password, form)
        outcome, account = await accounts.sign_in(email, password, _remote(request))
        if outcome is not LoginOutcome.OK or account is None:
            error = ERRORS[outcome]
            status = 429 if outcome is LoginOutcome.LIMITED else 503 if outcome is LoginOutcome.UNAVAILABLE else 401
            return _html(
                pages.login_page(
                    request_id=request_id,
                    csrf=csrf(f"login:{request_id}"),
                    email=email,
                    error=error,
                ),
                status,
            )
        assert pending.client.client_id is not None
        user_agent = request.headers.get("user-agent")
        grant = accounts.create_grant(
            account,
            pending.client.client_id,
            password,
            # Approval guards what a password alone would open beyond Thunderbird: an account that sees only its
            # own mailbox gets nothing more through the connector.
            approved=not deps.require_approval or accounts.only_own_mailbox(account),
            approved_by=OWN_MAILBOX if deps.require_approval else "not required",
            remote=_remote(request),
            user_agent=user_agent,
            time_zone=_time_zone(form),
        )
        try:
            target = deps.oauth.approve(pending, grant.id)
        except AuthorizeError:
            accounts.revoke(grant.id, "authorization request reused")
            return used_or_expired(request_id)
        if not grant.approved:
            await deps.approvals.ask(grant, password, pending.client_label, _remote(request), user_agent)
        response = RedirectResponse(target, status_code=303)
        log.info("%s connected client %s", account, pending.client.client_id)
        return response

    @server.custom_route("/sign-in/cancel", methods=["POST"], include_in_schema=False)
    async def login_cancel(request: Request) -> Response:
        form = await request.form()
        request_id = str(form.get("request", ""))
        pending = deps.oauth.pending(request_id)
        if pending is None or not deps.box.verify(f"csrf:login:{request_id}", str(form.get("csrf", ""))):
            return _html(pages.message_page("Cancelled", "You can close this tab."))
        return RedirectResponse(deps.oauth.deny(pending), status_code=303)

    @server.custom_route("/manrope.ttf", methods=["GET"], include_in_schema=False)
    async def font(request: Request) -> Response:
        return Response(
            FONT,
            media_type="font/ttf",
            headers={"Cache-Control": "public, max-age=604800", "X-Content-Type-Options": "nosniff"},
        )

    @server.custom_route("/approve", methods=["GET", "POST"], include_in_schema=False)
    async def approve(request: Request) -> Response:
        """The administrator's link from the approval mail. Opening it only shows the connection; the buttons act."""
        values = await request.form() if request.method == "POST" else request.query_params
        grant_id, expires, signature = (str(values.get(name, "")) for name in ("g", "e", "s"))
        found = deps.approvals.check(grant_id, expires, signature)
        if found is None:
            return _html(
                pages.message_page(
                    "Invalid link",
                    "The link has expired or is incomplete.",
                ),
                400,
            )
        if found.revoked:
            return _html(
                pages.message_page("Connection closed", f"The connection of {found.grant.account} no longer works.")
            )
        if request.method == "GET":
            if found.grant.approved:
                return _html(pages.message_page("Approved", f"The connection of {found.grant.account} works."))
            return _html(
                pages.approval_page(
                    found, grant_id=grant_id, expires=expires, signature=signature, zone=accounts.default_zone
                )
            )
        if str(values.get("decision", "")) == "approve":
            accounts.approve(grant_id, "administrator (mail link)")
            return _html(pages.message_page("Approved", f"The connection of {found.grant.account} works from now on."))
        accounts.revoke(grant_id, "rejected by the administrator")
        return _html(
            pages.message_page(
                "Rejected",
                f"The connection of {found.grant.account} is closed. Change this mailbox's password if it was not its owner.",
            )
        )

    if deps.remote is not None:
        register_site(server, deps)

    @server.custom_route("/health", methods=["GET"], include_in_schema=False)
    async def health(request: Request) -> Response:
        if deps.access is None:
            return JSONResponse({"status": "ok", "mode": "remote"}, headers={"Cache-Control": "no-store"})
        status = deps.access.status
        return JSONResponse(
            {"status": "ok", "access_file": "ok" if status.error is None else "error"},
            headers={"Cache-Control": "no-store"},
        )


def register_site(server: MCPServer, deps: WebDeps) -> None:
    """Remote mode: the page at `/` (the operator's own, else the default one), the operator's other pages and the
    icon. Local mode keeps a bare root (404)."""
    served = {"/": site.home_page(deps.mcp_url), **deps.site_pages}
    for path, content in served.items():
        server.custom_route(path, methods=["GET"], include_in_schema=False)(_page(content))

    for path, (name, media_type) in ICONS.items():
        server.custom_route(path, methods=["GET"], include_in_schema=False)(_asset(name, media_type))

    if token := deps.openai_apps_challenge:

        async def openai_apps_challenge(request: Request) -> Response:
            return PlainTextResponse(token, headers={"X-Content-Type-Options": "nosniff"})

        server.custom_route("/.well-known/openai-apps-challenge", methods=["GET"], include_in_schema=False)(
            openai_apps_challenge
        )


def _page(content: str) -> Any:
    async def serve(request: Request) -> Response:
        return _public_html(content)

    return serve


def _asset(name: str, media_type: str) -> Any:
    content = (files("imap_mail_mcp") / "assets" / name).read_bytes()

    async def serve(request: Request) -> Response:
        return Response(
            content,
            media_type=media_type,
            headers={"Cache-Control": "public, max-age=86400", "X-Content-Type-Options": "nosniff"},
        )

    return serve
