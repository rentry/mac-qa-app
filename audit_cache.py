"""
audit_cache.py — reuse audit results for pages that haven't changed.

Every run still crawls every page (that's how changes are detected). A page's
previous results are reused only when BOTH match the last run:

  fingerprint  — hash of the page's rendered markup, normalised so things
                 that change on every load (nonces, CSRF tokens, inline script
                 bodies, HTML comments) don't count as changes. Markup-only
                 fixes (alt text, ARIA, heading levels, labels) and stylesheet
                 version bumps (?ver=…) DO count, unlike a text-only hash.

  settings key — which checks ran, their thresholds, the axe-core version,
                 and the login mode. Changing any of these re-audits every page.

What's reused: Lighthouse scores, axe-core issues, and the SEO / readability /
content / performance findings. What's always fresh: the crawl, link status
checks (a link can break without the page changing), and everything computed
across pages (repeated-issue grouping, duplicates, broken internal pages).

Known blind spot: a CSS file edited in place without its URL changing (no
?ver= bump) isn't visible in the markup. Use "Re-audit every page" after
contrast or styling fixes on sites that don't version their stylesheets.

Stored per domain in the app's support folder; never contains page HTML or
credentials.
"""

import copy
import hashlib
import json
import re
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

CACHE_VERSION = 2          # bump when the cached record format or checks change
MAX_AGE_DAYS = 90          # entries older than this are ignored and pruned


def cache_dir() -> Path:
    mac = Path.home() / "Library" / "Application Support"
    base = mac if mac.exists() else Path.home() / ".local" / "share"
    d = base / "PinBallQA" / "cache"
    old = base / "AccessibilityAuditor" / "cache"
    if old.exists() and not d.exists():
        # Saved results from before the rename move with the app.
        d.parent.mkdir(parents=True, exist_ok=True)
        try:
            old.rename(d)
        except OSError:
            pass
    d.mkdir(parents=True, exist_ok=True)
    return d


def _domain(url: str) -> str:
    host = urlparse(url).netloc.lower().removeprefix("www.")
    return re.sub(r"[^a-z0-9.\-]", "_", host) or "site"


def cache_path(site_url: str) -> Path:
    return cache_dir() / f"{_domain(site_url)}.json"


# ── Fingerprint ──────────────────────────────────────────────────────────────

_SCRIPT_BODY = re.compile(r"(<script\b[^>]*>).*?(</script>)", re.I | re.S)
_COMMENT = re.compile(r"<!--.*?-->", re.S)
_VOLATILE_ATTR = re.compile(
    r'\s(?:nonce|data-nonce|data-csrf|data-token|data-timestamp|data-cache-key)'
    r'\s*=\s*("[^"]*"|\'[^\']*\'|[^\s>]+)', re.I)
_HIDDEN_TOKEN_INPUT = re.compile(
    r'<input\b[^>]*name\s*=\s*["\']?[^"\'>\s]*(?:nonce|csrf|token|_wp_http_referer)'
    r'[^>]*>', re.I)
_VOLATILE_PARAM = re.compile(
    r'([?&;](?:_wpnonce|nonce|_nonce|csrf|csrf_token|token|_t|cb|cachebust|timestamp)=)[^&"\'\s>]*',
    re.I)
_WS = re.compile(r"\s+")


def fingerprint(html: str) -> str:
    """Stable hash of a page's rendered markup."""
    if not html:
        return ""
    h = _SCRIPT_BODY.sub(r"\1\2", html)      # keep <script src>, drop inline bodies
    h = _COMMENT.sub("", h)                   # cache plugins stamp times in comments
    h = _HIDDEN_TOKEN_INPUT.sub("", h)
    h = _VOLATILE_ATTR.sub("", h)
    h = _VOLATILE_PARAM.sub(r"\1", h)
    h = _WS.sub(" ", h).strip()
    return hashlib.sha256(h.encode("utf-8", "replace")).hexdigest()


def settings_key(**settings) -> str:
    """Hash of everything that changes what an audit would report."""
    blob = json.dumps({"v": CACHE_VERSION, **settings}, sort_keys=True, default=str)
    return hashlib.sha256(blob.encode()).hexdigest()[:16]


# ── Store ────────────────────────────────────────────────────────────────────

class AuditCache:
    """One site's cache for one audit run. Thread-safe for concurrent audits."""

    def __init__(self, site_url: str, settings: str, enabled: bool = True):
        self.path = cache_path(site_url)
        self.settings = settings
        self.enabled = enabled
        self.lock = threading.Lock()
        self.entries: dict = {}
        self.hits = 0
        self.misses = 0
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if data.get("version") == CACHE_VERSION:
                self.entries = data.get("pages", {})
        except Exception:
            self.entries = {}

    def get(self, url: str, fp: str):
        """Cached record for url if its fingerprint and settings still match."""
        if not (self.enabled and fp):
            return None
        e = self.entries.get(url)
        fresh = e and (time.time() - e.get("saved_at", 0)) < MAX_AGE_DAYS * 86400
        if fresh and e.get("fingerprint") == fp and e.get("settings") == self.settings:
            with self.lock:
                self.hits += 1
            return copy.deepcopy(e["record"])
        with self.lock:
            self.misses += 1
        return None

    def put(self, url: str, fp: str, record: dict):
        if not fp:
            return
        with self.lock:
            self.entries[url] = {
                "fingerprint": fp,
                "settings": self.settings,
                "saved_at": time.time(),
                "record": copy.deepcopy(record),
            }

    def save(self):
        cutoff = time.time() - MAX_AGE_DAYS * 86400
        with self.lock:
            pages = {u: e for u, e in self.entries.items() if e.get("saved_at", 0) >= cutoff}
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"version": CACHE_VERSION, "pages": pages}),
                       encoding="utf-8")
        tmp.replace(self.path)


def clear(site_url: str) -> bool:
    p = cache_path(site_url)
    if p.exists():
        p.unlink()
        return True
    return False


def info(site_url: str) -> dict:
    p = cache_path(site_url)
    if not p.exists():
        return {"pages": 0}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        pages = data.get("pages", {})
        newest = max((e.get("saved_at", 0) for e in pages.values()), default=0)
        return {"pages": len(pages), "updated": newest}
    except Exception:
        return {"pages": 0}
