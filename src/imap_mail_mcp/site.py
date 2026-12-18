"""Remote mode's page at the connector's root: what it does and how to add it to Claude or ChatGPT. Any instance
serves it; an operator replaces it, and adds pages such as a privacy policy, with MAILMCP_SITE_DIR (imap_mail_mcp.web).
No external assets, no cookies, no analytics.
"""

from html import escape
from pathlib import Path
from urllib.parse import quote, urlencode, urlsplit

from imap_mail_mcp.pages import page

NAME = "IMAP Mail"
# Set once the repository is public; None leaves the link out.
SOURCE_CODE_URL: str | None = None
EXAMPLE_QUESTIONS = (
    "What came into my mailbox in the last three days that needs my answer?",
    "Find the invoices I received last month and list the sender, amount and due date of each.",
    "Find the latest message from my accountant and draft a reply saying I will send the documents on Friday.",
)

SITE_STYLE = """
main.site{max-width:760px}
.site h1{font-size:clamp(36px,5vw,54px)}.site h2{font-size:22px;letter-spacing:-.02em;margin:48px 0 0;font-weight:650}
.site h3{font-size:17px;margin:28px 0 0;font-weight:650}
.site .lead{font-size:19px;color:var(--muted)}.site .small{font-size:14px;color:var(--muted)}
.site ul,.site ol{padding-left:22px;margin:14px 0 0}.site li{margin-top:8px;max-width:72ch}
.site a{color:var(--action)}.site a.button{color:#fff;text-decoration:none}
.actions{display:flex;flex-wrap:wrap;gap:12px;align-items:center;margin-top:28px}
.secondary{display:inline-flex;align-items:center;min-height:44px;padding:9px 16px;border:1px solid #aaa;border-radius:7px;background:#fff;color:var(--ink);font-size:14px;font-weight:600;cursor:pointer}
.secondary:hover{border-color:var(--ink)}
.url{display:flex;gap:8px;align-items:center;margin-top:10px;flex-wrap:wrap}
.url code{padding:10px 12px;border:1px solid var(--line);border-radius:6px;background:#fff;font-size:14px;word-break:break-all}
.site details{margin-top:28px;border-top:1px solid var(--line);padding-top:8px}.site summary{font-size:16px}
.questions a{display:block;padding:12px 16px;border:1px solid var(--line);border-radius:7px;background:#fff;color:var(--ink);text-decoration:none;margin-top:10px}
.questions a:hover{border-color:var(--ink)}
footer.site-footer{border-top:1px solid var(--line);margin-top:40px}
footer.site-footer nav{display:flex;flex-wrap:wrap;gap:8px 22px;padding:24px 0 48px;font-size:14px}
footer.site-footer a{color:var(--muted)}
"""

# Copy buttons: the clipboard API, else execCommand (blocked clipboard in some embeds and older browsers).
COPY_SCRIPT = """<script>
document.querySelectorAll("[data-copy]").forEach(function(button){button.addEventListener("click",function(){
var text=button.getAttribute("data-copy"),label=button.textContent;
function done(){button.textContent="Copied";setTimeout(function(){button.textContent=label},1800)}
function fallback(){var area=document.createElement("textarea");area.value=text;area.setAttribute("readonly","");
area.style.position="fixed";area.style.opacity="0";document.body.appendChild(area);area.select();
try{document.execCommand("copy");done()}catch(e){}document.body.removeChild(area)}
if(navigator.clipboard&&window.isSecureContext){navigator.clipboard.writeText(text).then(done,fallback)}else{fallback()}
})});
</script>"""


def _claude_url(base: str, mcp_url: str) -> str:
    query = urlencode(
        {"modal": "add-custom-connector", "connectorName": NAME, "connectorUrl": mcp_url}, quote_via=quote
    )
    return f"{base}?{query}"


def add_to_claude_url(mcp_url: str) -> str:
    """Opens Claude's "Add custom connector" dialog filled in."""
    return _claude_url("https://claude.ai/customize/connectors", mcp_url)


def owner_url(mcp_url: str) -> str:
    """The same dialog in organization settings: on Team and Enterprise only an owner adds connectors."""
    return _claude_url("https://claude.ai/admin-settings/connectors", mcp_url)


def question_url(question: str) -> str:
    return f"https://claude.ai/new?{urlencode({'q': question}, quote_via=quote)}"


def _footer() -> str:
    if not SOURCE_CODE_URL:
        return ""
    return (
        '<footer class="wrap site-footer"><nav aria-label="About">'
        f'<a href="{escape(SOURCE_CODE_URL)}">Source code</a></nav></footer>'
    )


def _site(title: str, body: str, *, script: str = "") -> str:
    return page(
        title,
        body,
        public=True,
        brand=NAME,
        style=SITE_STYLE,
        after=_footer() + script,
    ).replace("<main>", '<main class="site">', 1)


def home_page(mcp_url: str) -> str:
    claude, owner = add_to_claude_url(mcp_url), owner_url(mcp_url)
    url = escape(mcp_url)
    questions = "".join(
        f'<a href="{escape(question_url(question))}" target="_blank" rel="noopener">{escape(question)}</a>'
        for question in EXAMPLE_QUESTIONS
    )
    body = f"""<h1>Connect Claude and ChatGPT to your email</h1>
<p class="lead">Ask about your mail in plain words: find messages, read attachments, draft replies, and send or tidy up
after you confirm. Works with most mailboxes that have IMAP and SMTP.</p>
<div class="actions">
<a class="button" href="{escape(claude)}" target="_blank" rel="noopener">Add to Claude</a>
<button class="secondary" type="button" data-copy="{escape(owner)}">Copy link for your organization owner</button>
</div>
<p class="small">Opens claude.ai with the connector filled in; click Add, then Connect, and sign in with your mailbox's
address and password. The connector then also appears in the Claude desktop and mobile apps. On a Team or Enterprise
plan only an owner can add connectors: send them the copied link.</p>

<details><summary>Use ChatGPT instead</summary>
<p>Custom connectors work in ChatGPT Business, Enterprise and Edu workspaces, on ChatGPT on the web. On Business, an
admin or owner adds the connector for the workspace.</p>
<ol>
<li>Open <a href="https://chatgpt.com/plugins" target="_blank" rel="noopener">Plugins</a> in ChatGPT, click +, then
<strong>Add custom MCP server</strong>.</li>
<li>Name: <strong>{escape(NAME)}</strong>. Server URL:
<span class="url"><code>{url}</code><button class="secondary" type="button" data-copy="{url}">Copy</button></span></li>
<li>Choose OAuth for authentication, confirm the warning and click <strong>Create as a plugin</strong>.</li>
<li>In a chat, type @, pick {escape(NAME)} and sign in with your mailbox's address and password when asked.</li>
</ol>
</details>

<h2>Try asking</h2>
<div class="questions">{questions}</div>

<h2>How it works</h2>
<ul>
<li>You sign in with your e-mail address and its password, as when adding an account to a mail app. The mail servers
are found automatically; you can also enter them yourself.</li>
<li>Only your address, login name, server names and the password are stored, the password encrypted. No copy of
the mail it reads is kept: messages pass through to the AI app you connected only while it reads them. A message you
ask to send is held until it is sent or its preview expires.</li>
<li>Sending, moving, deleting and marking always show a preview first and happen only after you confirm.</li>
<li>Disconnect any time by removing the connector in Claude or ChatGPT, or by changing the mailbox's password.</li>
<li>Providers with two-step verification (Gmail, iCloud, Yahoo and others) need an app password, created in your
account settings at the provider.</li>
</ul>

<h2>Supported providers</h2>
<p>Any provider with IMAP and SMTP and a password or app password: hosting companies' mailboxes, Fastmail, Gmail and
Google Workspace, iCloud, Yahoo and others. Microsoft mailboxes (Outlook.com, Hotmail, Microsoft 365) are not
supported.</p>"""
    return _site("IMAP Mail: connect Claude and ChatGPT to your email", body, script=COPY_SCRIPT)


# Written in an operator's pages where the instance's host goes, e.g. in an "Add to Claude" link.
HOST_PLACEHOLDER = "__PUBLIC_HOST__"


def operator_pages(directory: Path, mcp_url: str) -> dict[str, str]:
    """An operator's own pages (MAILMCP_SITE_DIR): index.html at `/`, any other name.html at `/name`.

    Read once at start; a directory without index.html fails the start instead of serving the default page."""
    host = urlsplit(mcp_url).netloc
    found = {
        "/" if file.stem == "index" else f"/{file.stem}": file.read_text(encoding="utf-8").replace(
            HOST_PLACEHOLDER, host
        )
        for file in sorted(directory.glob("*.html"))
    }
    if "/" not in found:
        raise ValueError(f"MAILMCP_SITE_DIR {directory} has no index.html")
    return found
