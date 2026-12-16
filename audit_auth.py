"""
audit_auth.py — optional "audit token" header for sites behind a firewall.

Sites protected by Cloudflare (or similar) often block automated audits. The
site's admin can add a firewall rule that lets through requests carrying a
secret header, e.g.

    (any(http.request.headers["x-audit-token"][*] eq "the-secret"))
        → Skip: remaining custom rules, rate limiting, managed rules,
                Super Bot Fight Mode

Unlike an IP allowlist, this works from any network.

The header is only sent to the audited site's own host (www or not), never to
external links, CDNs, or analytics — except by Lighthouse, which can't be
limited per host (see lighthouse_flag).
"""

import json
from urllib.parse import urlparse

try:
    from requests.auth import AuthBase
except ImportError:  # requests is always bundled, but keep imports safe
    AuthBase = object

_header_name: str = ""
_header_value: str = ""
_site_host: str = ""


def configure(name: str, value: str, site_url: str):
    """Set (or clear, with empty name/value) the header for this audit."""
    global _header_name, _header_value, _site_host
    _header_name = (name or "").strip()
    _header_value = (value or "").strip()
    _site_host = urlparse(site_url).netloc.lower().removeprefix("www.")


def enabled() -> bool:
    return bool(_header_name and _header_value and _site_host)


def is_site(url: str) -> bool:
    host = urlparse(url).netloc.lower().removeprefix("www.")
    return bool(_site_host) and host == _site_host


def headers_for(url: str) -> dict:
    return {_header_name: _header_value} if enabled() and is_site(url) else {}


class SiteHeaderAuth(AuthBase):
    """requests auth hook: adds the header to same-site requests only.
    Also re-checks on redirects, so a redirect to another host drops it."""

    def __call__(self, r):
        if enabled():
            if is_site(r.url):
                r.headers[_header_name] = _header_value
            else:
                r.headers.pop(_header_name, None)
        return r


async def install(context):
    """Add the header to same-site requests made by a Playwright context."""
    if not enabled():
        return

    async def _route(route, request):
        if is_site(request.url):
            await route.continue_(headers={**request.headers, _header_name: _header_value})
        else:
            await route.continue_()

    await context.route("**/*", _route)


def lighthouse_flag() -> list[str]:
    """Lighthouse's --extra-headers applies to every request the page makes,
    including third-party resources; there's no per-host option."""
    if not enabled():
        return []
    return [f"--extra-headers={json.dumps({_header_name: _header_value})}"]


def describe() -> str:
    if not enabled():
        return ""
    return f"Sending audit header {_header_name} to {_site_host} requests"
