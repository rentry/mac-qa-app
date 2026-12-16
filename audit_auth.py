"""
audit_auth.py — getting the audit into sites that need access.

Three independent, optional mechanisms, all limited to the audited site's own
host (www or not). Nothing here is ever sent to external links, CDNs, or
analytics.

1. Firewall header — a secret header (e.g. X-Audit-Token) that a Cloudflare
   or other WAF rule lets through. Works from any network.

2. Password pop-up (HTTP Basic Auth) — staging protection used by many hosts
   (WP Engine, Kinsta, Pantheon, .htpasswd). Sent as an Authorization header.

3. Browser login session — for sites with a login *page* (WordPress, Modern
   Campus, SSO). The user logs in once in a visible browser window (see
   login_window.py); the resulting cookies are reused for the whole audit.

When 2 or 3 is in use the crawler avoids admin and logout URLs (see
is_unsafe_when_logged_in) so it can't log itself out or click admin actions.
"""

import base64
import json
import re
from urllib.parse import urlparse

try:
    from requests.auth import AuthBase
except ImportError:
    AuthBase = object

_header_name = ""
_header_value = ""
_basic_auth = ""            # "Basic dXNlcjpwYXNz" or ""
_site_host = ""             # bare host, no www
_session_state = None       # Playwright storage_state dict, or None
_session_site = ""          # bare host the session was captured for


# ── Configuration ────────────────────────────────────────────────────────────

def _bare(url_or_host: str) -> str:
    # Keep the port: a different port is a different site to a browser.
    # Default ports are dropped so https://x and https://x:443 match.
    host = urlparse(url_or_host).netloc if "://" in url_or_host else url_or_host
    host = host.lower().rsplit("@", 1)[-1]
    for default in (":80", ":443"):
        host = host.removesuffix(default)
    return host.removeprefix("www.")


def configure(site_url: str, header_name: str = "", header_value: str = "",
              username: str = "", password: str = ""):
    """Set access for this audit. Empty values turn a mechanism off."""
    global _header_name, _header_value, _basic_auth, _site_host
    _site_host = _bare(site_url)
    _header_name = (header_name or "").strip()
    _header_value = (header_value or "").strip()
    if username or password:
        token = base64.b64encode(f"{username}:{password}".encode()).decode()
        _basic_auth = f"Basic {token}"
    else:
        _basic_auth = ""


def set_session(storage_state: dict | None, site_url: str = ""):
    """Store (or clear) a logged-in browser session captured for a site."""
    global _session_state, _session_site
    _session_state = storage_state
    _session_site = _bare(site_url) if storage_state else ""


def session_info() -> dict:
    """Summary for the GUI — never includes cookie values."""
    if not _session_state:
        return {"active": False}
    def _ours(c):
        dom = c.get("domain", "").lower().lstrip(".").removeprefix("www.")
        site = _session_site.split(":")[0]
        return dom == site or site.endswith("." + dom) or dom.endswith("." + site)
    cookies = [c for c in _session_state.get("cookies", []) if _ours(c)]
    return {"active": True, "site": _session_site, "cookies": len(cookies)}


def _session_applies() -> bool:
    return bool(_session_state) and _session_site == _site_host


# ── Queries ──────────────────────────────────────────────────────────────────

def header_enabled() -> bool:
    return bool(_header_name and _header_value and _site_host)


def logged_in() -> bool:
    """True when the audit runs with credentials (basic auth or session)."""
    return bool(_site_host) and (bool(_basic_auth) or _session_applies())


def enabled() -> bool:
    return header_enabled() or logged_in()


def is_site(url: str) -> bool:
    return bool(_site_host) and _bare(url) == _site_host


def _extra_headers() -> dict:
    h = {}
    if header_enabled():
        h[_header_name] = _header_value
    if _basic_auth:
        h["Authorization"] = _basic_auth
    return h


def _cookie_header(url: str) -> str:
    """Cookie header for a plain-HTTP request to the site, from the session."""
    if not _session_applies():
        return ""
    p = urlparse(url)
    host = p.netloc.lower().split(":")[0]
    path = p.path or "/"
    pairs = []
    for c in _session_state.get("cookies", []):
        dom = c.get("domain", "").lower()
        host_ok = host == dom.lstrip(".") or (dom.startswith(".") and host.endswith(dom))
        if host_ok and path.startswith(c.get("path", "/")) and \
                not (c.get("secure") and p.scheme != "https"):
            pairs.append(f"{c['name']}={c['value']}")
    return "; ".join(pairs)


# Paths a logged-in crawler must never request: logging out ends the session,
# and admin URLs can perform actions (trash, publish, delete) via plain links.
_UNSAFE_RE = re.compile(
    r"(/wp-admin\b|/wp-login\.php|/xmlrpc\.php|/wp-json/|"
    r"log-?out|sign-?out|/logoff\b|/admin(/|$)|/user/logout|"
    r"[?&](action|do)=)",
    re.IGNORECASE,
)


def is_unsafe_when_logged_in(url: str) -> bool:
    return logged_in() and is_site(url) and bool(_UNSAFE_RE.search(url))


# Login pages a session-expired request gets redirected to.
_LOGIN_PAGE_RE = re.compile(
    r"(/wp-login\.php|/login\b|/log-in\b|/signin\b|/sign-in\b|/sso\b|"
    r"/cas/login|/saml|/oauth|/authorize)", re.IGNORECASE)


def is_login_page(url: str) -> bool:
    p = urlparse(url)
    return bool(_LOGIN_PAGE_RE.search(p.path + "?" + p.query))


def looks_like_login_redirect(requested: str, final: str) -> bool:
    """True if a page request ended on a login page (session expired)."""
    if not logged_in() or requested == final:
        return False
    return bool(_LOGIN_PAGE_RE.search(urlparse(final).path + "?" + urlparse(final).query)) \
        and not _LOGIN_PAGE_RE.search(urlparse(requested).path)


# ── Integrations ─────────────────────────────────────────────────────────────

class SiteHeaderAuth(AuthBase):
    """requests auth hook: adds access headers and session cookies to
    same-site requests only, and strips them if a redirect leaves the site."""

    def __call__(self, r):
        if is_site(r.url):
            r.headers.update(_extra_headers())
            cookie = _cookie_header(r.url)
            if cookie:
                r.headers["Cookie"] = cookie
        else:
            for n in (_header_name, "Authorization", "Cookie"):
                if n:
                    r.headers.pop(n, None)
        r.register_hook("response", _strip_on_redirect)
        return r


def _strip_on_redirect(resp, *args, **kwargs):
    # requests re-sends the original headers on redirects; drop ours if the
    # redirect target isn't the audited site.
    if resp.is_redirect:
        target = resp.headers.get("Location", "")
        if target and "://" in target and not is_site(target):
            for n in (_header_name, "Authorization", "Cookie"):
                if n:
                    resp.request.headers.pop(n, None)
    return resp


def context_options() -> dict:
    """Extra kwargs for browser.new_context(): the logged-in session."""
    return {"storage_state": _session_state} if _session_applies() else {}


async def install(context):
    """Add access headers to same-site requests made by a Playwright context.
    (Session cookies are already in the context via context_options.)"""
    headers = _extra_headers()
    if not headers:
        return

    async def _route(route, request):
        if is_site(request.url):
            await route.continue_(headers={**request.headers, **headers})
        else:
            await route.continue_()

    await context.route("**/*", _route)


def lighthouse_allowed() -> bool:
    """Lighthouse can only add headers to *every* request a page makes
    (fonts, analytics, CDNs), so it would leak login credentials to third
    parties. It's skipped for logged-in audits; staging performance and SEO
    scores aren't meaningful anyway."""
    return not logged_in()


def lighthouse_flag() -> list[str]:
    if not header_enabled():
        return []
    return [f"--extra-headers={json.dumps({_header_name: _header_value})}"]


def describe() -> list[str]:
    lines = []
    if header_enabled():
        lines.append(f"Sending firewall header {_header_name} to {_site_host}")
    if _basic_auth:
        lines.append(f"Using password pop-up login for {_site_host}")
    if _session_applies():
        lines.append(f"Using saved browser login for {_site_host} "
                     f"({session_info().get('cookies', 0)} cookies)")
    elif _session_state and _session_site != _site_host:
        lines.append(f"Saved browser login is for {_session_site}, not "
                     f"{_site_host} — not used")
    if logged_in():
        lines.append("Logged-in audit: skipping admin and logout URLs; "
                     "Lighthouse is skipped (it can't keep credentials on this site)")
    return lines
