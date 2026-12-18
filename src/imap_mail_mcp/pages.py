"""The sign-in screen of the connection flow and its short messages; in remote mode also the product pages
(imap_mail_mcp.site).

In local mode the sign-in pages are all the internet sees, and apart from the product name in the header they say
nothing about what the service does (a public page would tell an attacker what sits here). No external assets: the
font is served by the connector.
"""

from datetime import datetime
from html import escape
from zoneinfo import ZoneInfo

from imap_mail_mcp.accounts import Connection
from imap_mail_mcp.net import REMOTE_PORTS, Kind
from imap_mail_mcp.remote import ServerFields

# The product name; directories refuse "MCP" in an app name.
BRAND = "IMAP Mail"
# Named only on the administrator's approval page, which opens from a signed link.
CONNECTOR_NAME = "IMAP Mail"

STYLE = """
@font-face{font-family:Manrope;src:url("/manrope.ttf") format("truetype");font-weight:200 800;font-display:swap}
:root{--ink:#242526;--muted:#575955;--line:#c9c9c1;--soft:#efefe9;--bg:#f7f6f0;--action:#284bc4}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.6 Manrope,system-ui,-apple-system,"Segoe UI",sans-serif}
button,input{font:inherit}button,input{-webkit-tap-highlight-color:transparent}
:focus-visible{outline:3px solid var(--ink);outline-offset:5px}::selection{background:#000;color:#fff}
.wrap{width:min(calc(100% - 112px),1280px);margin-inline:auto}
.mast{display:flex;align-items:center;min-height:90px;border-bottom:1px solid var(--line)}
.brand{font-size:23px;font-weight:750;letter-spacing:-1px;color:inherit;text-decoration:none}
main{max-width:820px;margin:auto;padding:60px 32px 100px;min-height:60vh}
h1,p{margin:0}h1{line-height:1.1;letter-spacing:-.045em;font-weight:650;text-wrap:balance}p{margin-top:16px;max-width:75ch}
.account-login{max-width:440px;margin:clamp(0px,4vw,52px) auto;padding:0 0 30px}.account-login h1{font-size:clamp(32px,4vw,42px)}
.account-login p{color:var(--muted)}.account-login form{margin-top:24px}
label{display:block;font-size:14px;font-weight:600}
input[type=email],input[type=password],input[type=text],select{width:100%;min-height:48px;padding:11px 12px;border:1px solid #aaa;border-radius:6px;margin:8px 0 20px;background:#fff;color:#000}
details{margin:0 0 20px}summary{min-height:44px;padding:8px 0;font-size:14px;font-weight:600;cursor:pointer}
.notice a{color:var(--action);font-weight:600}
.button{display:inline-flex;align-items:center;justify-content:center;min-height:48px;background:var(--action);color:#fff;border:1px solid var(--action);border-radius:7px;padding:11px 20px;font-weight:600;font-size:14px;line-height:1.4;cursor:pointer}
.button:hover{background:#19399e}.full{width:100%}
.notice{padding:14px 18px;border:1px solid #aaa;border-radius:7px;margin:20px 0;font-size:14px;background:var(--soft)}
.error{border-left:3px solid #000;font-weight:600}.account-login p.error{color:var(--ink)}
.text-button{display:inline-block;min-height:44px;padding:6px 0;border:0;background:transparent;color:var(--muted);text-decoration:underline;text-underline-offset:.24em;font-size:14px;cursor:pointer}
.account-login .cancel{margin-top:8px}
@media(max-width:820px){.wrap{width:calc(100% - 48px)}main{padding:36px 24px 64px}}
@media(max-width:660px){.wrap{width:calc(100% - 40px)}.mast{min-height:70px}.brand{font-size:21px}}
@media(max-width:480px){body{font-size:15px}main{padding:28px 20px 52px}}
@media(prefers-reduced-motion:reduce){*,*::before,*::after{animation:none!important;transition:none!important}}
"""


def page(title: str, body: str, *, public: bool = False, brand: str = BRAND, style: str = "", after: str = "") -> str:
    """`public`: a product page, indexed by search engines and with the icon; the rest stay out of search."""
    robots = "" if public else '<meta name="robots" content="noindex,nofollow">'
    icon = '<link rel="icon" href="/icon.svg" type="image/svg+xml"><link rel="icon" href="/favicon.ico" sizes="32x32">'
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">{robots}{icon if public else ""}
<title>{escape(title)}</title><style>{STYLE}{style}</style></head><body>
<header class="wrap mast">{f'<a class="brand" href="/">{escape(brand)}</a>' if public else f'<span class="brand">{escape(brand)}</span>'}</header>
<main>{body}</main>{after}
</body></html>"""


# The browser's IANA time zone, so the connection shows and writes times in it (validated on the server).
TIME_ZONE_FIELD = """<input type="hidden" name="time_zone" id="time_zone" value="">
<script>try{document.getElementById("time_zone").value=Intl.DateTimeFormat().resolvedOptions().timeZone||""}catch(e){}</script>"""


def login_page(*, request_id: str, csrf: str, email: str = "", error: str = "") -> str:
    alert = f'<p class="notice error" role="alert">{escape(error)}</p>' if error else ""
    body = f"""<section class="account-login" aria-labelledby="login-title">
<h1 id="login-title">Sign in</h1>{alert}
<form method="post" action="/sign-in" onsubmit="this.querySelector('button').disabled=true">
<input type="hidden" name="request" value="{escape(request_id)}"><input type="hidden" name="csrf" value="{escape(csrf)}">
{TIME_ZONE_FIELD}
<label for="email">E-mail</label>
<input id="email" name="email" type="email" autocomplete="username" value="{escape(email)}" required autofocus>
<label for="password">Password</label>
<input id="password" name="password" type="password" autocomplete="current-password" required>
<button class="button full" type="submit">Sign in</button></form>
<form class="cancel" method="post" action="/sign-in/cancel"><input type="hidden" name="request" value="{escape(request_id)}">
<input type="hidden" name="csrf" value="{escape(csrf)}"><button class="text-button" type="submit">Cancel</button></form>
</section>"""
    return page("Sign in", body)


def message_page(title: str, text: str, *, link: tuple[str, str] | None = None) -> str:
    after = f'<p><a class="button" href="{escape(link[1])}">{escape(link[0])}</a></p>' if link else ""
    return page(
        title,
        f'<section class="account-login"><h1>{escape(title)}</h1><p role="status">{escape(text)}</p>{after}</section>',
    )


def _ports(kind: Kind, chosen: int, name: str) -> str:
    options = "".join(
        f'<option value="{port}"{" selected" if port == chosen else ""}>{port} ({security.upper()})</option>'
        for port, security in REMOTE_PORTS[kind].items()
    )
    return f'<select id="{name}" name="{name}">{options}</select>'


def remote_login_page(
    *,
    request_id: str,
    csrf: str,
    email: str = "",
    error: str = "",
    fields: ServerFields | None = None,
    open_settings: bool = False,
    hint: tuple[str, str | None] | None = None,
) -> str:
    """Remote mode: any mailbox's address and password; the servers are found, or typed into the folded section."""
    alert = f'<p class="notice error" role="alert">{escape(error)}</p>' if error else ""
    if hint:
        text, url = hint
        more = (
            f' <a href="{escape(url)}" target="_blank" rel="noopener noreferrer">Create an app password</a>'
            if url
            else ""
        )
        alert += f'<p class="notice">{escape(text)}{more}</p>'
    shown = fields or ServerFields()
    settings = f"""<details{" open" if open_settings else ""}><summary>Server settings</summary>
<input type="hidden" name="settings_for" value="{escape(shown.domain)}">
<label for="imap_host">IMAP server</label>
<input id="imap_host" name="imap_host" type="text" value="{escape(shown.imap_host)}" placeholder="imap.example.com" autocomplete="off" autocapitalize="none" spellcheck="false">
<label for="imap_port">IMAP port</label>{_ports("imap", shown.imap_port, "imap_port")}
<label for="smtp_host">SMTP server</label>
<input id="smtp_host" name="smtp_host" type="text" value="{escape(shown.smtp_host)}" placeholder="smtp.example.com" autocomplete="off" autocapitalize="none" spellcheck="false">
<label for="smtp_port">SMTP port</label>{_ports("smtp", shown.smtp_port, "smtp_port")}
<label for="username">User name, if not the address</label>
<input id="username" name="username" type="text" value="{escape(shown.username)}" autocomplete="off" autocapitalize="none" spellcheck="false">
</details>"""
    body = f"""<section class="account-login" aria-labelledby="login-title">
<h1 id="login-title">Sign in</h1>
<p>Your mailbox's e-mail address and password, as when adding an account to a mail app.</p>{alert}
<form method="post" action="/sign-in" onsubmit="this.querySelector('button').disabled=true">
<input type="hidden" name="request" value="{escape(request_id)}"><input type="hidden" name="csrf" value="{escape(csrf)}">
{TIME_ZONE_FIELD}
<label for="email">E-mail</label>
<input id="email" name="email" type="email" autocomplete="username" value="{escape(email)}" required{"" if email else " autofocus"}>
<label for="password">Password</label>
<input id="password" name="password" type="password" autocomplete="current-password" required{" autofocus" if email else ""}>
{settings}
<button class="button full" type="submit">Sign in</button></form>
<form class="cancel" method="post" action="/sign-in/cancel"><input type="hidden" name="request" value="{escape(request_id)}">
<input type="hidden" name="csrf" value="{escape(csrf)}"><button class="text-button" type="submit">Cancel</button></form>
</section>"""
    return page("Sign in", body)


def approval_page(connection: Connection, *, grant_id: str, expires: str, signature: str, zone: ZoneInfo) -> str:
    """For the administrator: who signed in from where, with Approve and Reject; times in the service's zone."""
    grant = connection.grant
    when = datetime.fromtimestamp(grant.created_at, zone).strftime("%Y-%m-%d %H:%M %z")
    hidden = "".join(
        f'<input type="hidden" name="{name}" value="{escape(value)}">'
        for name, value in (("g", grant_id), ("e", expires), ("s", signature))
    )
    body = f"""<section class="account-login" aria-labelledby="approve-title">
<h1 id="approve-title">Approve this connection?</h1>
<p>The account <strong>{escape(grant.account)}</strong> is connecting {escape(CONNECTOR_NAME)} to {escape(connection.client)}.</p>
<p class="small">When: {escape(when)}<br>Browser IP address: {escape(connection.remote or "unknown")}<br>
Browser: {escape((connection.user_agent or "unknown")[:200])}</p>
<form method="post" action="/approve">{hidden}<input type="hidden" name="decision" value="approve">
<button class="button full" type="submit">Approve</button></form>
<form class="cancel" method="post" action="/approve">{hidden}<input type="hidden" name="decision" value="reject">
<button class="text-button" type="submit">Reject and close the connection</button></form>
</section>"""
    return page("Approval", body)
