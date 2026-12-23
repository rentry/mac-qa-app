"""
audit_server.py — Flask backend for the Accessibility Audit GUI

Run:

    python audit_server.py

The server will start on http://localhost:5000 and the GUI (audit_gui.html)
will connect to it automatically.

Requirements:
    pip install flask flask-cors

Also needs playwright, requests and beautifulsoup4 (pip), plus axe-core
and lighthouse (npm, global).
"""

import asyncio
import queue
import csv
import io
import json
import os
import re
import threading
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import urljoin, urlparse, urlunparse

import requests as req_lib
from flask import Flask, Response, jsonify, request, send_from_directory
from flask_cors import CORS

try:
    import qa_checks as _qa
    QA_AVAILABLE = True
except ImportError:
    QA_AVAILABLE = False

import issue_grouping as _grouping
import audit_auth
import login_window
import audit_cache
import wcag

try:
    import page_auditor as _pa_mod
    PAGE_AUDITOR_AVAILABLE = True
except ImportError:
    PAGE_AUDITOR_AVAILABLE = False

# ── Try to import the audit internals; gracefully fall back for dry-run ────────
try:
    from bs4 import BeautifulSoup
    from playwright.async_api import async_playwright
    PLAYWRIGHT_AVAILABLE = True
except ImportError:
    PLAYWRIGHT_AVAILABLE = False

app = Flask(__name__)
# Only the GUI itself may call the API. An open CORS policy let any website
# open in the user's browser drive the local server.
CORS(app, origins=[
    "http://localhost:5000", "http://127.0.0.1:5000",
    "null",  # audit_gui.html opened directly from disk during development
])

# ── Folder picker queue ───────────────────────────────────────────────────────
# macOS requires UI dialogs to run on the main thread. Flask route handlers
# run on worker threads, so we use a request/response queue pair: the route
# posts a request, the main thread (which calls serve_forever below) picks
# it up, opens the dialog, and posts the result back.
_pick_request  = queue.Queue(maxsize=1)   # route → main thread
_pick_response = queue.Queue(maxsize=1)   # main thread → route

def run_folder_picker_if_requested():
    """Call this repeatedly from the main thread to service picker requests."""
    try:
        _pick_request.get_nowait()
    except queue.Empty:
        return
    # Use osascript (AppleScript) — opens the native Finder picker in the
    # foreground, fully movable, no tkinter positioning issues.
    try:
        import subprocess
        script = (
            'tell application "Finder"\n'
            '  activate\n'
            '  set chosen to choose folder with prompt "Choose output folder for audit results:"\n'
            '  return POSIX path of chosen\n'
            'end tell'
        )
        result = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True, text=True, timeout=120
        )
        path = result.stdout.strip().rstrip("/")
        _pick_response.put(path if path and result.returncode == 0 else "")
    except Exception:
        _pick_response.put("")

# ── Tool path resolution ───────────────────────────────────────────────────────
# When running as a frozen .app, macOS launches with a minimal PATH that
# excludes Homebrew. We build an enriched PATH and resolve tool locations
# once at startup so subprocesses can always find lighthouse.

_EXTRA_PATHS = [
    "/opt/homebrew/bin",
    "/opt/homebrew/sbin",
    "/usr/local/bin",
    "/usr/local/sbin",
    "/usr/bin",
    "/bin",
    os.path.expanduser("~/.npm-global/bin"),  # fallback npm prefix used by setup
]

def _build_env() -> dict:
    """Return os.environ with Homebrew paths prepended."""
    env = os.environ.copy()
    existing = env.get("PATH", "")
    extra = ":".join(p for p in _EXTRA_PATHS if p not in existing)
    env["PATH"] = extra + (":" + existing if existing else "")
    return env

def _find_tool(name: str) -> str:
    """Resolve a tool to its absolute path, checking Homebrew locations first."""
    import shutil
    for prefix in _EXTRA_PATHS:
        candidate = os.path.join(prefix, name)
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    enriched = _build_env()["PATH"]
    found = shutil.which(name, path=enriched)
    return found or name  # bare name as last resort — will fail with a clear error

# Resolved once at import time
_LIGHTHOUSE = _find_tool("lighthouse")

# ── Global state for the running audit ────────────────────────────────────────
_audit_state = {
    "running": False,
    "log": [],           # list of str — streamed to the UI
    "results": [],       # list of dicts — written when audit finishes
    "error": None,
    "done": False,
    "dry_run": False,    # True = crawl only, no auditing
    "total_urls": 0,
    "audited_urls": 0,
    "start_time": None,
}
_audit_lock = threading.Lock()


def _log(msg: str):
    ts = time.strftime("%H:%M:%S")
    line = f"[{ts}] {msg}"
    print(line)
    _audit_state["log"].append(line)


# ── Crawling and Lighthouse ───────────────────────────────────────────────────
# This keeps the server self-contained; you can also import from the original
# file if you prefer.

# Links with these extensions are files, not pages: never crawled or audited.
# (Broken-link checks still request them.) Anything else is also dropped if
# the server doesn't answer with HTML — see _is_html.
SKIP_EXTENSIONS = {
    # documents
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".odt", ".ods",
    ".odp", ".rtf", ".txt", ".csv", ".epub", ".key", ".pages", ".numbers",
    # images
    ".jpg", ".jpeg", ".png", ".gif", ".svg", ".webp", ".avif", ".ico", ".heic",
    ".bmp", ".tif", ".tiff",
    # audio / video
    ".mp3", ".m4a", ".wav", ".ogg", ".mp4", ".m4v", ".webm", ".avi", ".mov",
    # archives / installers
    ".zip", ".rar", ".7z", ".gz", ".tar", ".dmg", ".exe", ".pkg",
    # feeds, data, and assets
    ".xml", ".rss", ".atom", ".json", ".ics", ".css", ".js", ".map",
    ".woff", ".woff2", ".ttf", ".otf", ".eot",
}


def _is_html(content_type: str) -> bool:
    """True for HTML responses. A missing header is given the benefit of the doubt."""
    ct = (content_type or "").lower()
    return not ct or "html" in ct

_session = req_lib.Session()
_session.headers.update({
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/122.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Accept-Encoding": "gzip, deflate, br",
})
_session.auth = audit_auth.SiteHeaderAuth()


# The host the site actually lives on (e.g. "www.roguecc.edu"), set by
# crawl_site after following the homepage's redirects. URLs on the same site
# are normalised to this host so www/non-www variants count as one page.
#
# Previously every URL had "www." stripped. On sites where the bare domain
# doesn't resolve or doesn't redirect, the crawler then requested a host that
# didn't work — the homepage loaded no links and the sitemap couldn't be
# fetched, so only one page was "found".
_site_host: str = ""

BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/122.0.0.0 Safari/537.36"
)


def canonicalize(url: str) -> str:
    if not url:
        return ""
    p = urlparse(url)
    host = p.netloc.lower()
    if _site_host and host.removeprefix("www.") == _site_host.removeprefix("www."):
        host = _site_host
    scheme = "https" if p.scheme in ("http", "https") else p.scheme
    # Strip trailing slash from path unless it's the root "/"
    path = p.path.rstrip("/") or "/"
    cleaned = p._replace(scheme=scheme, netloc=host, path=path, query="", fragment="")
    return urlunparse(cleaned)


# When True, subdomains of the audited site (e.g. athletics.example.edu for
# www.example.edu) count as part of it: crawled, audited, and link-checked as
# internal. Off by default — subdomains are often separate systems run by
# other teams or vendors (athletics, catalog, library) and out of scope.
_include_subdomains: bool = False


def same_site(url1: str, url2: str, base: str) -> bool:
    try:
        h1 = urlparse(url1).netloc.lower().removeprefix("www.")
        h2 = urlparse(base).netloc.lower().removeprefix("www.")
        if not h1:
            return False
        return h1 == h2 or (_include_subdomains and h1.endswith("." + h2))
    except Exception:
        return False


def should_skip(url: str) -> bool:
    p = urlparse(url)
    if p.scheme in ("tel", "mailto", "javascript"):
        return True
    _, ext = os.path.splitext(p.path.lower())
    # Logged-in audits must never visit logout or admin URLs.
    return ext in SKIP_EXTENSIONS or audit_auth.is_unsafe_when_logged_in(url)


def looks_like_xml(text: str, ct: str | None) -> bool:
    t = text.lstrip().lower()
    c = (ct or "").lower()
    return "xml" in c or t.startswith("<?xml") or "<urlset" in t or "<sitemapindex" in t


def discover_sitemaps(base_url: str) -> list[str]:
    p = urlparse(base_url)
    host = p.netloc.lower()
    roots = []
    for h in ({host} | ({"www." + host} if not host.startswith("www.") else {host[4:]})):
        roots.append(urlunparse((p.scheme, h, "/", "", "", "")))

    found = []
    for root in roots:
        try:
            r = _session.get(urljoin(root, "robots.txt"), timeout=10)
            if r.status_code in (401, 403, 429, 503):
                _log(f"robots.txt on {root} returned HTTP {r.status_code} — "
                     f"the site may be blocking automated requests")
            if r.status_code == 200:
                for line in r.text.splitlines():
                    if line.lower().startswith("sitemap:"):
                        found.append(line.split(":", 1)[1].strip())
        except Exception:
            pass

    for root in roots:
        for c in ["wp-sitemap.xml", "sitemap_index.xml", "sitemap.xml", "sitemap-index.xml"]:
            test = urljoin(root, c)
            try:
                r = _session.get(test, timeout=10)
                if r.status_code == 200 and looks_like_xml(r.text, r.headers.get("Content-Type")):
                    found.append(test)
            except Exception:
                pass

    found = list(dict.fromkeys(found))
    if not found:
        _log("Could not reach robots.txt or a sitemap on "
             + " or ".join(urlparse(r).netloc for r in roots))
    if found:
        _log(f"Discovered {len(found)} sitemap(s)")
    else:
        _log("No sitemap found — will crawl from homepage only")
    return found


def parse_sitemap(url: str, base_url: str, collected: set, parsed: set) -> set:
    url = url.strip()
    if url in parsed:
        return collected
    parsed.add(url)
    try:
        r = _session.get(url, timeout=15)
        if r.status_code in (401, 403, 429, 503):
            _log(f"Sitemap {url} returned HTTP {r.status_code} — the site may be "
                 f"blocking automated requests")
            return collected
        r.raise_for_status()
        if not looks_like_xml(r.text, r.headers.get("Content-Type")):
            return collected
        root = ET.fromstring(r.text)
        ns = {"ns": "http://www.sitemaps.org/schemas/sitemap/0.9"}
        for sm in root.findall("ns:sitemap", ns):
            loc = sm.find("ns:loc", ns)
            if loc is not None:
                parse_sitemap(loc.text.strip(), base_url, collected, parsed)
        for u in root.findall("ns:url", ns):
            loc = u.find("ns:loc", ns)
            if loc is not None:
                cleaned = canonicalize(loc.text.strip())
                if same_site(cleaned, cleaned, base_url) and not should_skip(cleaned):
                    collected.add(cleaned)
    except Exception as e:
        _log(f"Error parsing sitemap {url}: {e}")
    return collected


# target URL → set of pages that link to it (filled by crawl_site). Used to
# report a broken internal page on the pages that link to it.
_link_graph: dict[str, set[str]] = {}

# url → markup fingerprint, taken during the crawl (see audit_cache).
_crawl_fp: dict[str, str] = {}

# Crawled URLs that redirected: url → (final URL, "offsite" | "internal").
# Off-site redirects (another domain, or a subdomain when subdomains are
# excluded) aren't audited; internal ones are audited once, at the final URL.
_crawl_redirects: dict[str, tuple[str, str]] = {}

# (source page, target URL) → where the link sits on the source page
# ("header", "navigation", "main content", "sidebar", "footer", "page body").
_link_where: dict[tuple[str, str], str] = {}


async def _fetch_text(page, url: str) -> tuple[int | None, str, str]:
    """
    Fetch a URL's raw text: plain HTTP first, then the real browser if that's
    blocked. Firewalls often reject non-browser clients (by TLS fingerprint,
    not just user agent), so robots.txt and sitemaps can be unreachable over
    plain HTTP while the browser loads them fine.
    Returns (status, text, content_type).
    """
    status, text, ctype = None, "", ""
    try:
        r = await asyncio.get_running_loop().run_in_executor(
            None, lambda: _session.get(url, timeout=15))
        status, text, ctype = r.status_code, r.text, r.headers.get("Content-Type", "")
        if status == 200:
            return status, text, ctype
    except Exception:
        pass
    try:
        resp = await page.goto(url, wait_until="domcontentloaded", timeout=30000)
        if resp:
            b_status = resp.status
            if b_status == 200 or status is None:
                return b_status, await resp.text(), resp.headers.get("content-type", "")
            if status in (401, 403, 429, 503):
                _log(f"{url}: blocked over plain HTTP ({status}) and in the browser ({b_status})")
    except Exception:
        pass
    return status, text, ctype


async def _discover_sitemaps_browser(page, site_root: str) -> list[str]:
    found = []
    st, txt, _ = await _fetch_text(page, urljoin(site_root, "robots.txt"))
    if st == 200:
        for line in txt.splitlines():
            if line.lower().startswith("sitemap:"):
                found.append(line.split(":", 1)[1].strip())
    if not found:
        for c in ["sitemap.xml", "sitemap_index.xml", "wp-sitemap.xml", "sitemap-index.xml"]:
            test = urljoin(site_root, c)
            st, txt, ct = await _fetch_text(page, test)
            if st == 200 and looks_like_xml(txt, ct):
                found.append(test)
                break
    found = list(dict.fromkeys(found))
    _log(f"Discovered {len(found)} sitemap(s)" if found
         else f"No sitemap found on {urlparse(site_root).netloc}")
    return found


async def _parse_sitemap_browser(page, url: str, site_root: str,
                                 collected: set, parsed: set, depth: int = 0) -> set:
    url = url.strip()
    if url in parsed or depth > 5:
        return collected
    parsed.add(url)
    st, txt, ct = await _fetch_text(page, url)
    if st != 200 or not looks_like_xml(txt, ct):
        _log(f"Could not read sitemap {url} (HTTP {st})")
        return collected
    try:
        root = ET.fromstring(txt.encode("utf-8") if isinstance(txt, str) else txt)
    except Exception as e:
        _log(f"Error parsing sitemap {url}: {e}")
        return collected
    ns = {"ns": "http://www.sitemaps.org/schemas/sitemap/0.9"}
    for sm in root.findall("ns:sitemap", ns):
        loc = sm.find("ns:loc", ns)
        if loc is not None and loc.text:
            await _parse_sitemap_browser(page, loc.text, site_root, collected, parsed, depth + 1)
    for u in root.findall("ns:url", ns):
        loc = u.find("ns:loc", ns)
        if loc is not None and loc.text:
            cleaned = canonicalize(loc.text.strip())
            if same_site(cleaned, cleaned, site_root) and not should_skip(cleaned):
                collected.add(cleaned)
    return collected


async def _resolve_site_host(page, base_url: str) -> str:
    """Load the homepage, follow redirects, and return the host it lands on."""
    for candidate in dict.fromkeys([base_url, canonicalize(base_url)]):
        try:
            resp = await page.goto(candidate, wait_until="domcontentloaded", timeout=30000)
            host = urlparse(page.url).netloc.lower()
            if host:
                status = resp.status if resp else "no response"
                _log(f"Homepage: {candidate} → {page.url} (HTTP {status})")
                return host
        except Exception as e:
            _log(f"Could not load {candidate}: {str(e).splitlines()[0][:160]}")
    return urlparse(base_url).netloc.lower()


async def crawl_site(base_url: str, max_pages: int) -> list[str]:
    """Crawl base_url and return discovered URLs.
    max_pages <= 0 means no limit.
    """
    global _site_host
    _link_graph.clear()
    _crawl_fp.clear()
    _crawl_redirects.clear()
    _link_where.clear()
    _site_host = ""
    unlimited = max_pages <= 0
    visited: set[str] = set()
    parsed_sitemaps: set[str] = set()
    limit_label = "unlimited" if unlimited else str(max_pages)

    if not PLAYWRIGHT_AVAILABLE:
        _site_host = urlparse(base_url).netloc.lower()
        sitemap_urls: set[str] = set()
        for sm in discover_sitemaps(base_url):
            sitemap_urls = parse_sitemap(sm, base_url, sitemap_urls, parsed_sitemaps)
        _log("WARNING: Playwright not available — skipping crawl, using sitemap URLs only")
        visited = sitemap_urls if sitemap_urls else {canonicalize(base_url)}
        return sorted(visited) if unlimited else sorted(visited)[:max_pages]

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        # A normal browser user agent. Headless Chromium's default UA contains
        # "HeadlessChrome", which many firewalls (Cloudflare, Akamai, etc.)
        # answer with a block or challenge page that has no links.
        context = await browser.new_context(user_agent=BROWSER_UA, locale="en-US",
                                            **audit_auth.context_options())
        await audit_auth.install(context)
        page = await context.new_page()

        # Work out which host the site really lives on before anything else.
        _site_host = await _resolve_site_host(page, base_url)
        home = canonicalize(base_url)
        site_root = urlunparse((urlparse(home).scheme, _site_host, "/", "", "", ""))

        sitemap_urls: set[str] = set()
        for sm in await _discover_sitemaps_browser(page, site_root):
            await _parse_sitemap_browser(page, sm, site_root, sitemap_urls, parsed_sitemaps)
        if sitemap_urls:
            _log(f"Loaded {len(sitemap_urls)} URLs from sitemap(s)")
        else:
            _log("No sitemap URLs found — crawling links from the homepage")

        non_pages: set[str] = set()   # URLs that turned out to be files, not HTML
        error_seen: set[str] = set()  # 4xx/5xx — still reported, but not counted
        order: list[str] = []         # crawl order, so a page limit is repeatable

        # Same order every run: homepage, then sitemap pages shallowest-first,
        # then links in the order they appear on each page (breadth-first).
        to_visit = sorted(sitemap_urls - {home},
                          key=lambda u: (urlparse(u).path.rstrip("/").count("/"), u))
        to_visit.insert(0, home)

        redirect_stubs: set[str] = set()   # URLs that only redirect elsewhere

        def _counted() -> int:
            # Files, error pages and redirects don't use up the page limit.
            return len(visited) - len(non_pages) - len(error_seen) - len(redirect_stubs)

        while to_visit and (unlimited or _counted() < max_pages):
            url = to_visit.pop(0)
            if url in visited or should_skip(url):
                continue
            visited.add(url)
            order.append(url)
            _log(f"Crawling ({_counted()}/{limit_label}): {url}")

            try:
                try:
                    resp = await page.goto(url, wait_until="domcontentloaded", timeout=30000)
                except Exception as e:
                    # Files the browser downloads instead of displaying
                    # (feeds, CSVs, archives) raise here — they aren't pages.
                    if "Download is starting" in str(e):
                        non_pages.add(url)
                        continue
                    raise
                ctype = resp.headers.get("content-type", "") if resp else ""
                if resp and resp.status < 400 and not _is_html(ctype):
                    non_pages.add(url)
                    _log(f"  ↳ not a web page ({ctype.split(';')[0]}) — skipped")
                    continue

                # Redirects. Off-site destinations (another domain, or a
                # subdomain when subdomains are excluded) are recorded but not
                # audited. Internal redirects are audited once, under the
                # final URL, so the same page isn't audited twice.
                landed = page.url
                final = canonicalize(landed)
                if final != url and not audit_auth.looks_like_login_redirect(url, landed):
                    redirect_stubs.add(url)
                    if not same_site(final, final, site_root):
                        _crawl_redirects[url] = (landed, "offsite")
                        _log(f"  ↳ redirects to {urlparse(landed).netloc} — not audited")
                        continue
                    _crawl_redirects[url] = (final, "internal")
                    if final in visited:
                        continue
                    visited.add(final)
                    order.append(final)
                    url = final

                # e.href is the browser-resolved address, which honours the
                # page's real location and any <base href>.
                link_js = """els => els.map(e => {
                        const r = e.closest('header,[role=banner]') ? 'header'
                          : e.closest('nav,[role=navigation]') ? 'navigation'
                          : e.closest('footer,[role=contentinfo]') ? 'footer'
                          : e.closest('aside,[role=complementary]') ? 'sidebar'
                          : e.closest('main,[role=main]') ? 'main content' : 'page body';
                        return [e.href || e.getAttribute('href'), r];
                    })"""
                hrefs = await page.eval_on_selector_all("a[href]", link_js)
                if not hrefs:
                    # Menus built by JavaScript may not exist yet at
                    # domcontentloaded; give the page a moment to finish.
                    try:
                        await page.wait_for_load_state("networkidle", timeout=10000)
                    except Exception:
                        pass
                    hrefs = await page.eval_on_selector_all("a[href]", link_js)

                # Resolve relative links against where the page actually ended
                # up, not the URL requested (they differ after a redirect).
                here = page.url
                if audit_auth.looks_like_login_redirect(url, here):
                    _log(f"WARNING: {url} redirected to a login page ({here}) — "
                         f"the saved login may have expired or this page needs "
                         f"a different account")
                    continue
                if resp and resp.status >= 400:
                    error_seen.add(url)
                new_links = {}   # dict keeps the links in page order
                for href, where in hrefs or []:
                    if not href or href.startswith(("javascript:", "data:", "#")):
                        continue
                    abs_url = canonicalize(urljoin(here, href))
                    if same_site(abs_url, abs_url, site_root) and not should_skip(abs_url):
                        new_links[abs_url] = None
                        if abs_url != url:
                            _link_graph.setdefault(abs_url, set()).add(url)
                            _link_where.setdefault((url, abs_url), where)
                queued = set(to_visit)
                to_visit.extend(u for u in new_links if u not in visited and u not in queued)

                # Fingerprint the page so unchanged pages can reuse last run's
                # audit. Let it finish loading first so the snapshot is stable.
                try:
                    await page.wait_for_load_state("load", timeout=10000)
                except Exception:
                    pass
                try:
                    _crawl_fp[url] = audit_cache.fingerprint(await page.content())
                except Exception:
                    pass

                if url == home and not audit_auth.logged_in() and \
                        audit_auth.is_login_page(here) and not audit_auth.is_login_page(url):
                    _log(f"WARNING: the homepage redirected to a login page ({here}). "
                         f"Open 'Site access' in the app and choose 'Log in with "
                         f"browser'. Without a login, only public pages are audited.")
                elif url == home and not new_links and resp and resp.status == 401:
                    _log("WARNING: the homepage asks for a username and password "
                         "(HTTP 401). Open 'Site access' in the app and choose "
                         "'Password pop-up'" + (" — the password entered was "
                         "not accepted" if audit_auth.logged_in() else "") + ".")
                elif url == home and not new_links:
                    status = resp.status if resp else "no response"
                    title = (await page.title())[:80]
                    _log(f"WARNING: the homepage returned HTTP {status} "
                         f"(title: \"{title}\") with no links to other pages on "
                         f"{_site_host}. If this is a block or challenge page, the "
                         f"site's firewall is stopping the audit. Ask the site's "
                         f"admin for a firewall rule and enter its header under "
                         f"'Firewall access' in the app (see README).")
            except Exception as e:
                _log(f"Crawl error on {url}: {str(e).splitlines()[0][:200]}")

        await browser.close()

    pages = [u for u in order if u not in non_pages and u not in redirect_stubs]
    offsite = sum(1 for _, kind in _crawl_redirects.values() if kind == "offsite")
    extra = f" ({len(non_pages)} non-page file(s) skipped)" if non_pages else ""
    if offsite:
        extra += f" ({offsite} link(s) redirect to other sites, not audited)"
    _log(f"Crawl complete — {len(pages)} pages discovered{extra}")
    return pages


async def run_cmd(cmd: list[str], timeout: int, retries: int = 3):
    enriched_env = _build_env()
    for attempt in range(1, retries + 1):
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=enriched_env,
            )
            try:
                stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.communicate()
                return None, "Timed out", 1
            rc = proc.returncode
            stdout_str = stdout.decode("utf-8", errors="replace")
            stderr_str  = stderr.decode("utf-8", errors="replace")
            if rc in (0, 2):
                return stdout_str, stderr_str, rc
            # For non-zero exit, still return stdout if it looks like JSON
            # (Lighthouse exits 1 with valid JSON on partial audit failures)
            if stdout_str.strip().startswith("{"):
                return stdout_str, stderr_str, rc
            _log(f"Command failed (attempt {attempt}/{retries}): {' '.join(cmd[:2])}")
        except Exception as e:
            _log(f"Subprocess error (attempt {attempt}): {e}")
        if attempt < retries:
            await asyncio.sleep(3 * attempt)
    return None, None, 1


async def run_lighthouse(url: str):
    if not audit_auth.lighthouse_allowed():
        return {}
    stdout, _, rc = await run_cmd(
        [_LIGHTHOUSE, url, "--quiet", "--chrome-flags=--headless",
         "--output=json", "--output-path=stdout", *audit_auth.lighthouse_flag()],
        timeout=240,
    )
    if stdout is None:
        return {}
    try:
        data = json.loads(stdout)
        cats = data.get("categories", {})
        return {
            "performance": round((cats.get("performance", {}).get("score") or 0) * 100),
            "accessibility": round((cats.get("accessibility", {}).get("score") or 0) * 100),
            "best_practices": round((cats.get("best-practices", {}).get("score") or 0) * 100),
            "seo": round((cats.get("seo", {}).get("score") or 0) * 100),
        }
    except Exception as e:
        snippet = (stdout or "")[:120].replace("\n", " ")
        _log(f"Lighthouse parse error: {e} | stdout: {snippet}")
        return {}


FIELDNAMES = [
    "url", "scope", "pages_affected", "group_id",
    "source", "issue_type", "issue_code", "wcag", "issue_message",
    "issue_selector", "issue_context",
    "performance", "accessibility_score", "best_practices", "seo_score",
    "response_time_ms", "word_count", "reading_grade",
    "wcag_standard", "axe_core_version",
]

GROUP_FIELDNAMES = [
    "group_id", "scope", "scope_label", "pages_affected", "pct_of_pages",
    "source", "issue_type", "issue_code", "wcag", "issue_message",
    "issue_selector", "issue_context", "example_url", "affected_urls",
    "wcag_standard", "axe_core_version",
]


def _write_csv(path: str, fieldnames: list[str], rows: list[dict]) -> str | None:
    """Write a CSV, falling back to other locations on permission errors."""
    candidates = [
        path,
        str(Path.home() / "Documents" / Path(path).name),
        str(Path.home() / Path(path).name),
        str(Path("/tmp") / Path(path).name),
    ]
    for candidate in candidates:
        try:
            Path(candidate).parent.mkdir(parents=True, exist_ok=True)
            with open(candidate, "w", newline="", encoding="utf-8-sig") as f:
                writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
                writer.writeheader()
                writer.writerows(rows)
            if candidate != path:
                _log(f"Note: saved to {candidate} (could not write to {path})")
            return candidate
        except (PermissionError, OSError) as e:
            _log(f"Cannot write to {candidate}: {e} — trying next location...")
    return None


async def audit_all_async(urls: list[str], concurrency: int,
                          output_csv: str, rate_limit_delay: float = 0.0,
                          use_lighthouse: bool = True, use_axe: bool = True,
                          use_broken_links: bool = False, check_external_links: bool = False,
                          use_seo: bool = False, use_content_quality: bool = False,
                          use_anomalies: bool = False, use_performance: bool = False,
                          thin_threshold: int = 50, slow_threshold_ms: int = 3000,
                          group_min_pages: int = 3, force_reaudit: bool = False,
                          wcag_standard: str = wcag.DEFAULT_STANDARD,
                          best_practices: bool = True):

    semaphore = asyncio.Semaphore(concurrency)
    # Lighthouse still needs its own Chrome; limit to 2 simultaneous
    lh_semaphore = asyncio.Semaphore(2)
    url_set = set(urls)
    base_url = urls[0] if urls else ""

    # Per-page results, assembled into rows after the whole site is done so
    # cross-page logic (duplicates, broken internal pages, grouping) can run.
    pages: dict[str, dict] = {}       # url → {"base_row", "issues", "findings", "report"}
    error_pages: dict[str, str] = {}  # url → reason ("HTTP 404", "Soft 404 …")
    all_titles: dict = {}
    all_descs:  dict = {}

    if QA_AVAILABLE:
        _qa.reset_link_cache()

    need_content = QA_AVAILABLE and any([
        use_broken_links, use_seo, use_content_quality, use_anomalies
    ])
    use_page_auditor = PAGE_AUDITOR_AVAILABLE and (use_axe or need_content or use_performance)
    browser_pool = _pa_mod.BrowserPool() if use_page_auditor else None

    # Recorded on every CSV row so results can be traced to the rule set used.
    axe_tags = wcag.axe_tags(wcag_standard, best_practices)
    standard_label = wcag.label(wcag_standard) + (" + best practices" if best_practices else "")
    axe_ver = ""
    if use_axe:
        if PAGE_AUDITOR_AVAILABLE and _pa_mod._get_axe_script():
            axe_ver = _pa_mod.axe_version() or "unknown"
            _log(f"Accessibility engine: axe-core {axe_ver}, checking "
                 f"{standard_label}")
        else:
            # Without this, a missing axe-core looked like a perfectly
            # accessible site: zero issues, no error.
            _log("WARNING: axe-core not found — accessibility checks will be "
                 "skipped. Install with:  npm install -g axe-core")

    # Results from the last run are reused for pages whose markup and audit
    # settings are unchanged (see audit_cache.py).
    cache = audit_cache.AuditCache(
        base_url,
        audit_cache.settings_key(
            lighthouse=use_lighthouse and audit_auth.lighthouse_allowed(),
            axe=use_axe, axe_version=axe_ver, axe_tags=axe_tags,
            links=use_broken_links,
            seo=use_seo, content=use_content_quality, anomalies=use_anomalies,
            performance=use_performance, thin=thin_threshold,
            slow=slow_threshold_ms, logged_in=audit_auth.logged_in(),
            # New placeholder phrases must re-check cached pages
            placeholders=_qa.LOREM_PATTERNS if QA_AVAILABLE else [],
        ),
        enabled=not force_reaudit,
    )
    if force_reaudit:
        _log("Re-auditing every page (saved results ignored)")

    async def audit_one(url: str):
        async with semaphore:
            tools = []
            if use_lighthouse:      tools.append("Lighthouse")
            if use_axe:             tools.append("axe-core")
            if use_broken_links:    tools.append("links")
            if use_seo:             tools.append("SEO")
            if use_content_quality: tools.append("content")
            if use_anomalies:       tools.append("anomalies")
            if use_performance:     tools.append("perf")
            fp = _crawl_fp.get(url, "")
            cached = cache.get(url, fp)
            if cached:
                _log(f"Unchanged, reusing last results: {url}")
                findings = cached["findings"]
                if use_seo:
                    for t in cached.get("titles", []):
                        all_titles.setdefault(t, []).append(url)
                    for d in cached.get("descs", []):
                        all_descs.setdefault(d, []).append(url)
                if use_broken_links and QA_AVAILABLE:
                    # Links can break without the page changing — always recheck.
                    findings += await asyncio.get_running_loop().run_in_executor(
                        None, lambda: _qa.check_links(
                            cached.get("links", []), base_url,
                            check_external_links, url_set, canon=canonicalize,
                            is_internal=lambda u: same_site(u, u, base_url)))
                pages[url] = {"base_row": cached["base_row"],
                              "issues": cached["issues"], "findings": findings}
                _audit_state["audited_urls"] += 1
                return

            _log(f"Auditing: {url} ({', '.join(tools) or 'dry'})")

            issues = []
            soup, html, status_code, resp_time_ms = None, None, None, None
            title, final_url, redirected = "", url, False

            if use_page_auditor:
                browser = await browser_pool.get_browser()
                page_result = await _pa_mod.audit_page(
                    url=url,
                    browser=browser,
                    run_axe=use_axe,
                    need_content=(need_content or use_performance),
                    axe_tags=axe_tags,
                )
                if page_result.get("axe_error"):
                    _log(f"  ↳ axe-core failed on {url}: {page_result['axe_error']}")
                if use_axe:
                    issues = page_result["issues"]
                soup          = page_result["soup"]
                html          = page_result["html"]
                status_code   = page_result["status_code"]
                resp_time_ms  = page_result["resp_time_ms"]
                title         = page_result.get("title", "")
                final_url     = page_result.get("final_url", url)
                redirected    = page_result.get("redirected", False)

            if final_url and not same_site(final_url, final_url, base_url):
                _crawl_redirects[url] = (final_url, "offsite")
                _log(f"  ↳ {url} redirected to {urlparse(final_url).netloc} — not audited")
                _audit_state["audited_urls"] += 1
                return

            # ── Error pages: record once, skip every other check ─────────────
            # A 404 page's title, content and markup belong to the server's
            # error template. Auditing it produced "duplicate title: Page not
            # found", thin content, etc. on top of the real problem.
            is_error, reason = (False, "")
            if use_page_auditor and audit_auth.looks_like_login_redirect(url, final_url):
                is_error, reason = True, "Redirected to login (session expired?)"
            elif QA_AVAILABLE and use_page_auditor:
                is_error, reason = _qa.detect_error_page(status_code, title, soup)
            if is_error:
                error_pages[url] = reason
                _log(f"  ↳ {url} is an error page ({reason}) — skipping checks")
                pages[url] = {"base_row": _base_row(url, {}, resp_time_ms),
                              "issues": [], "findings": []}
                _audit_state["audited_urls"] += 1
                if rate_limit_delay > 0:
                    await asyncio.sleep(rate_limit_delay)
                return

            # ── Lighthouse ────────────────────────────────────────────────────
            scores = {}
            if use_lighthouse:
                async with lh_semaphore:
                    scores = await run_lighthouse(url)

            # ── QA checks ─────────────────────────────────────────────────────
            qa_findings = []
            page_titles: dict = {}
            page_descs: dict = {}
            links = []
            if QA_AVAILABLE:
                if soup is not None:
                    if use_broken_links:
                        links = _qa.extract_links(final_url or url, soup)
                        qa_findings += await asyncio.get_running_loop().run_in_executor(
                            None, lambda: _qa.check_links(
                                links, base_url, check_external_links,
                                url_set, canon=canonicalize,
                                is_internal=lambda u: same_site(u, u, base_url)))
                    if use_anomalies:
                        qa_findings += _qa.check_anomalies(url, soup, html or "")
                    if use_seo:
                        qa_findings += _qa.check_seo_metadata(url, soup, page_titles, page_descs)
                        for t in page_titles:
                            all_titles.setdefault(t, []).append(url)
                        for d in page_descs:
                            all_descs.setdefault(d, []).append(url)
                    if use_content_quality:
                        qa_findings += _qa.check_content_quality(url, soup, thin_threshold)
                if use_performance:
                    qa_findings += _qa.check_performance(url, status_code, resp_time_ms, slow_threshold_ms)
                    if redirected and canonicalize(final_url) != canonicalize(url):
                        qa_findings.append(_qa._finding(
                            "performance", "redirected", "notice",
                            f"Redirects to {final_url}",
                            "Update links/sitemap to point at the final URL"))

            base_row = _base_row(url, scores, resp_time_ms, qa_findings)
            pages[url] = {"base_row": base_row,
                          "issues": issues, "findings": qa_findings}
            _audit_state["audited_urls"] += 1

            # Save for next run. Link findings aren't cached (they're rechecked
            # every run from the stored link list); cross-page findings are
            # added later and aren't part of this page's record.
            cache.put(url, fp, {
                "base_row": base_row,
                "issues":   issues,
                "findings": [f for f in qa_findings if f.get("check") != "broken_links"],
                "links":    links,
                "titles":   list(page_titles),
                "descs":    list(page_descs),
            })

            if rate_limit_delay > 0:
                await asyncio.sleep(rate_limit_delay)

    try:
        await asyncio.gather(*[audit_one(u) for u in urls])
        try:
            cache.save()
        except Exception as e:
            _log(f"Could not save audit cache: {e}")
        if cache.hits:
            _log(f"Reused saved results for {cache.hits} unchanged page(s); "
                 f"audited {len(urls) - cache.hits} new or changed page(s)")

        # ── Second opinion on failed external links ──────────────────────────
        if browser_pool and use_broken_links and check_external_links:
            await _verify_external_failures(pages, browser_pool)
    finally:
        if browser_pool:
            await browser_pool.close()

    # ── Broken internal pages → report on the pages that link to them ────────
    for bad_url, reason in error_pages.items():
        status = reason.split()[1] if reason.startswith("HTTP ") else "soft404"
        referrers = [r for r in sorted(_link_graph.get(bad_url, ()))
                     if r in pages and r not in error_pages]
        if referrers:
            for ref in referrers:
                where = _link_where.get((ref, bad_url), "")
                pages[ref]["findings"].append(_qa._finding(
                    "broken_links", f"http_{status}_internal", "error",
                    f"Broken link ({reason}): {bad_url}",
                    "Internal page returns an error" + (f" · in {where}" if where else "")))
        else:
            # Not linked from any audited page (e.g. only listed in the
            # sitemap) — report it against itself.
            pages[bad_url]["findings"].append(_qa._finding(
                "broken_links", f"http_{status}_page", "error",
                f"Page returns an error ({reason})",
                "No audited page links here — check the sitemap"))

    # ── Links that redirect → notices on the pages that link to them ─────────
    if use_broken_links and QA_AVAILABLE:
        for src, (dest, kind) in _crawl_redirects.items():
            referrers = [r for r in sorted(_link_graph.get(src, ()))
                         if r in pages and r not in error_pages]
            for ref in referrers:
                if kind == "offsite":
                    pages[ref]["findings"].append(_qa._finding(
                        "broken_links", "redirect_offsite", "notice",
                        f"Link leaves the site (not audited): {src} → {dest}",
                        "Redirects to another domain or subdomain. Turn on "
                        "'Include subdomains' to audit subdomains too."))
                else:
                    pages[ref]["findings"].append(_qa._finding(
                        "broken_links", "redirect_internal", "notice",
                        f"Link redirects: {src} → {dest}",
                        "Point the link straight at the final address"))

    # ── Duplicate titles / descriptions (whole-site view) ────────────────────
    if QA_AVAILABLE and use_seo:
        for u, fs in _qa.duplicate_metadata_findings(
                all_titles, all_descs, exclude=set(error_pages)).items():
            if u in pages:
                pages[u]["findings"].extend(fs)

    # ── Build rows ───────────────────────────────────────────────────────────
    rows = []
    for url in urls:
        p = pages.get(url)
        if not p:
            continue
        base_row = p["base_row"]
        if url in error_pages and not p["findings"]:
            continue  # already reported on the pages that link to it
        if not p["issues"] and not p["findings"]:
            rows.append({**base_row, "source": "", "issue_type": "none",
                         "issue_code": "", "issue_message": "",
                         "issue_selector": "", "issue_context": ""})
            continue
        for issue in p["issues"]:
            rows.append({**base_row,
                "source":         "axe",
                "issue_type":     issue.get("type", ""),
                "issue_code":     issue.get("code", ""),
                "issue_message":  issue.get("message", ""),
                "issue_selector": issue.get("selector", ""),
                "issue_context":  issue.get("context", ""),
                "wcag":           issue.get("wcag", ""),
                "axe_kind":       issue.get("kind", ""),
                "_html":          issue.get("html", "")})
        for f in p["findings"]:
            rows.append({**base_row,
                "source":         f["check"],
                "issue_type":     f["severity"],
                "issue_code":     f.get("code", f["check"]),
                "issue_message":  f["message"],
                "issue_selector": "",
                "issue_context":  f.get("detail", ""),
                "_force_group":   f.get("force_group", False)})

    # ── Group repeated issues ────────────────────────────────────────────────
    total_pages = len([u for u in pages if u not in error_pages])
    rows, groups = _grouping.group_rows(rows, total_pages, group_min_pages)
    for r in rows + groups:
        r["axe_core_version"] = axe_ver
        r["wcag_standard"] = standard_label if use_axe else ""
    n_grouped_rows = sum(1 for r in rows if r.get("group_id"))
    _log(f"Grouped {n_grouped_rows} rows into {len(groups)} repeated issue(s) "
         f"(threshold: {group_min_pages}+ pages)")

    # ── Write CSVs ───────────────────────────────────────────────────────────
    # <name>.csv           page-specific issues (repeated ones removed) — review this
    # <name>_repeated.csv  one row per repeated issue + the pages it's on
    # <name>_all.csv       every finding on every page, with scope columns
    stem = str(Path(output_csv).with_suffix(""))
    page_rows = [r for r in rows if not r.get("group_id")]
    # Pages whose only issues were grouped would otherwise vanish from the
    # page report; list them as clean-for-page-specific-issues.
    pages_in_page_rows = {r["url"] for r in page_rows}
    for url in urls:
        if url in pages and url not in pages_in_page_rows and url not in error_pages:
            page_rows.append({**pages[url]["base_row"], "scope": "",
                              "source": "", "issue_type": "none",
                              "issue_code": "", "issue_message":
                              "No page-specific issues (see repeated issues)",
                              "issue_selector": "", "issue_context": "",
                              "axe_core_version": axe_ver,
                              "wcag_standard": standard_label if use_axe else ""})
    page_rows.sort(key=lambda r: r["url"])

    group_rows_out = [{**g, "affected_urls": "\n".join(g["affected_urls"])} for g in groups]

    files = {
        "page":     _write_csv(output_csv, FIELDNAMES, page_rows),
        "repeated": _write_csv(stem + "_repeated.csv", GROUP_FIELDNAMES, group_rows_out),
        "all":      _write_csv(stem + "_all.csv", FIELDNAMES, rows),
    }

    _audit_state["results"] = rows
    _audit_state["groups"] = groups
    _audit_state["files"] = {k: v for k, v in files.items() if v}
    _audit_state["output_csv"] = files["page"] or ""
    _audit_state["error_pages"] = error_pages
    if files["page"]:
        _log(f"Done! {len(page_rows)} page-specific rows → {files['page']}")
        _log(f"      {len(groups)} repeated issues → {files['repeated']}")
        _log(f"      {len(rows)} total rows → {files['all']}")
    else:
        _log("ERROR: Could not write CSV to any location — check disk permissions")


def _base_row(url: str, scores: dict, resp_time_ms, qa_findings=()) -> dict:
    row = {
        "url":                 url,
        "performance":         scores.get("performance", ""),
        "accessibility_score": scores.get("accessibility", ""),
        "best_practices":      scores.get("best_practices", ""),
        "seo_score":           scores.get("seo", ""),
        "response_time_ms":    resp_time_ms or "",
        "word_count":          "",
        "reading_grade":       "",
    }
    for f in qa_findings:
        if f["check"] == "content_quality":
            m = re.search(r"Word count: (\d+)", f.get("detail", ""))
            if m: row["word_count"] = m.group(1)
            m = re.search(r"Grade ([\d.]+)", f["message"]) if f["message"].startswith("Reading level:") else None
            if m: row["reading_grade"] = m.group(1)
    return row


async def _verify_external_failures(pages: dict, browser_pool):
    """
    Re-check failed external links in a real browser. Sites like Bluesky,
    LinkedIn, Instagram and X often reject scripted requests (404/403/429/999)
    while serving real visitors fine.

      browser loads it OK            → drop the finding (false positive)
      browser also blocked (403/429…) → downgrade to a notice: "couldn't verify"
      browser gets 404/410/5xx        → keep the error
    """
    failed = {}
    for p in pages.values():
        for f in p["findings"]:
            if f.get("check") == "broken_links" and f.get("link_type") == "external":
                failed.setdefault(f["target"], []).append(f)
    if not failed:
        return

    _log(f"Verifying {len(failed)} failed external link(s) in a real browser…")
    browser = await browser_pool.get_browser()
    sem = asyncio.Semaphore(3)

    async def _one(target):
        async with sem:
            return target, await _pa_mod.verify_url(browser, target)

    results = dict(await asyncio.gather(*[_one(t) for t in failed]))

    false_pos, downgraded = 0, 0
    for target, status in results.items():
        for f in failed[target]:
            if status is not None and status < 400:
                f["_drop"] = True
            elif status in _qa.BOT_BLOCK_STATUSES or (
                    status is None and f.get("status") in _qa.BOT_BLOCK_STATUSES):
                f["severity"] = "notice"
                f["code"] = "unverified_external"
                f["message"] = f"Could not verify link (site blocks automated checks): {target}"
                f["detail"] = (f"Scripted check: {f.get('status') or 'no response'}; "
                               f"browser: {status or 'no response'}. Check manually.")
        if status is not None and status < 400:
            false_pos += 1
        elif status in _qa.BOT_BLOCK_STATUSES:
            downgraded += 1

    for p in pages.values():
        p["findings"] = [f for f in p["findings"] if not f.get("_drop")]
    _log(f"  ↳ {false_pos} false positive(s) removed, "
         f"{downgraded} marked 'could not verify'")


def _run_audit_thread(base_url: str, max_pages: int, concurrency: int,
                      output_csv: str,
                      dry_run: bool = False, rate_limit_delay: float = 0.0,
                      use_lighthouse: bool = True, use_axe: bool = True,
                      use_broken_links: bool = False, check_external_links: bool = False,
                      use_seo: bool = False, use_content_quality: bool = False,
                      use_anomalies: bool = False, use_performance: bool = False,
                      thin_threshold: int = 50, slow_threshold_ms: int = 3000,
                      group_min_pages: int = 3, force_reaudit: bool = False,
                      wcag_standard: str = wcag.DEFAULT_STANDARD,
                      best_practices: bool = True,
                      include_subdomains: bool = False):
    global _include_subdomains
    _include_subdomains = include_subdomains
    _audit_state["start_time"] = time.time()
    _audit_state["done"] = False
    _audit_state["error"] = None
    _audit_state["results"] = []
    _audit_state["log"] = []
    _audit_state["total_urls"] = 0
    _audit_state["audited_urls"] = 0
    _audit_state["dry_run"] = dry_run
    _audit_state["output_csv"] = ""  # filled in after write
    _audit_state["groups"] = []
    _audit_state["files"] = {}
    _audit_state["error_pages"] = {}

    async def _run():
        try:
            limit_label = "unlimited" if max_pages <= 0 else str(max_pages)
            mode_label = " [DRY RUN — crawl only, no auditing]" if dry_run else ""
            tools_label = " + ".join(t for t, on in [
                ("Lighthouse", use_lighthouse), ("axe-core", use_axe),
                ("links", use_broken_links), ("SEO", use_seo),
                ("content", use_content_quality), ("anomalies", use_anomalies),
                ("perf", use_performance),
            ] if on) or "no tools"
            _log(f"Starting{'  dry run' if dry_run else ' audit'} of {base_url} "
                 f"(max {limit_label} pages, concurrency {concurrency}, tools: {tools_label}){mode_label}")
            for line in audit_auth.describe():
                _log(line)
            if rate_limit_delay > 0 and not dry_run:
                _log(f"Rate limit delay: {rate_limit_delay}s between audits")

            urls = await crawl_site(base_url, max_pages)
            _audit_state["total_urls"] = len(urls)
            _log(f"Found {len(urls)} pages")

            if dry_run:
                # Just report the URLs — no auditing
                _log("Dry run complete. Pages that would be audited:")
                for u in urls:
                    _log(f"  {u}")
                _audit_state["results"] = [{"url": u} for u in urls]
            else:
                _log(f"Starting audits…")
                await audit_all_async(urls, concurrency, output_csv,
                                      rate_limit_delay=rate_limit_delay,
                                      use_lighthouse=use_lighthouse,
                                      use_axe=use_axe,
                                      use_broken_links=use_broken_links,
                                      check_external_links=check_external_links,
                                      use_seo=use_seo,
                                      use_content_quality=use_content_quality,
                                      use_anomalies=use_anomalies,
                                      use_performance=use_performance,
                                      thin_threshold=thin_threshold,
                                      slow_threshold_ms=slow_threshold_ms,
                                      group_min_pages=group_min_pages,
                                      force_reaudit=force_reaudit,
                                      wcag_standard=wcag_standard,
                                      best_practices=best_practices)
        except Exception as e:
            _audit_state["error"] = str(e)
            _log(f"ERROR: {e}")
        finally:
            _audit_state["running"] = False
            _audit_state["done"] = True

    asyncio.run(_run())


# ── API routes ─────────────────────────────────────────────────────────────────

@app.route("/api/status")
def status():
    elapsed = round(time.time() - _audit_state["start_time"]) if _audit_state["start_time"] else 0
    return jsonify({
        "running": _audit_state["running"],
        "done": _audit_state["done"],
        "error": _audit_state["error"],
        "dry_run": _audit_state["dry_run"],
        "total_urls": _audit_state["total_urls"],
        "audited_urls": _audit_state["audited_urls"],
        "elapsed_seconds": elapsed,
        "output_csv": _audit_state.get("output_csv", ""),
    })


@app.route("/api/log")
def get_log():
    return jsonify({"log": _audit_state["log"]})


@app.route("/api/results")
def get_results():
    return jsonify({
        "results":     _audit_state["results"],
        "groups":      _audit_state.get("groups", []),
        "files":       _audit_state.get("files", {}),
        "error_pages": _audit_state.get("error_pages", {}),
    })


@app.route("/api/start", methods=["POST"])
def start_audit():
    with _audit_lock:
        if _audit_state["running"]:
            return jsonify({"error": "An audit is already running"}), 409

        body = request.get_json(silent=True) or {}
        base_url = (body.get("url") or "").strip()
        if not base_url:
            return jsonify({"error": "No URL provided"}), 400
        if not base_url.startswith(("http://", "https://")):
            base_url = "https://" + base_url

        max_pages        = int(body.get("max_pages") or 0)
        concurrency      = int(body.get("concurrency") or 3)
        # output_dir is the user-chosen folder; derive paths from it
        output_dir  = body.get("output_dir") or str(Path.home() / "Desktop")
        output_dir  = output_dir.rstrip("/")
        output_csv  = body.get("output_csv") or os.path.join(output_dir, "qa_results.csv")
        dry_run          = bool(body.get("dry_run", False))
        rate_limit_delay = float(body.get("rate_limit_delay") or 0.0)
        use_lighthouse        = bool(body.get("use_lighthouse", False))
        use_axe               = bool(body.get("use_axe", True))
        use_broken_links      = bool(body.get("use_broken_links", False))
        check_external_links  = bool(body.get("check_external_links", False))
        use_seo               = bool(body.get("use_seo", False))
        use_content_quality   = bool(body.get("use_content_quality", False))
        use_anomalies         = bool(body.get("use_anomalies", False))
        use_performance       = bool(body.get("use_performance", False))
        thin_threshold        = int(body.get("thin_threshold") or 50)
        slow_threshold_ms     = int(body.get("slow_threshold_ms") or 3000)
        group_min_pages       = max(2, int(body.get("group_min_pages") or 3))
        force_reaudit         = bool(body.get("force_reaudit", False))
        include_subdomains    = bool(body.get("include_subdomains", False))
        wcag_standard         = body.get("wcag_standard") or wcag.DEFAULT_STANDARD
        if wcag_standard not in wcag.STANDARDS:
            wcag_standard = wcag.DEFAULT_STANDARD
        best_practices        = bool(body.get("best_practices", True))
        # Optional firewall token. Kept in memory for this audit only.
        audit_auth.configure(base_url,
                             header_name=body.get("auth_header_name", ""),
                             header_value=body.get("auth_header_value", ""),
                             username=body.get("auth_username", ""),
                             password=body.get("auth_password", ""))

        _audit_state["running"] = True
        t = threading.Thread(
            target=_run_audit_thread,
            args=(base_url, max_pages, concurrency, output_csv,
                  dry_run, rate_limit_delay, use_lighthouse, use_axe,
                  use_broken_links, check_external_links, use_seo,
                  use_content_quality, use_anomalies, use_performance,
                  thin_threshold, slow_threshold_ms, group_min_pages,
                  force_reaudit, wcag_standard, best_practices,
                  include_subdomains),
            daemon=True,
        )
        t.start()

    return jsonify({"status": "started"})



# ── Saved results (audit cache) ──────────────────────────────────────────────

def _site_from_request() -> str:
    url = (request.args.get("url") or (request.get_json(silent=True) or {}).get("url") or "").strip()
    if url and not url.startswith(("http://", "https://")):
        url = "https://" + url
    return url


@app.route("/api/cache/info")
def cache_info():
    url = _site_from_request()
    return jsonify(audit_cache.info(url) if url else {"pages": 0})


@app.route("/api/cache/clear", methods=["POST"])
def cache_clear():
    url = _site_from_request()
    if not url:
        return jsonify({"error": "Enter the site URL first"}), 400
    if _audit_state["running"]:
        return jsonify({"error": "Wait for the current audit to finish"}), 409
    audit_cache.clear(url)
    return jsonify(audit_cache.info(url))


# ── Browser login window ─────────────────────────────────────────────────────

@app.route("/api/login/open", methods=["POST"])
def login_open():
    url = ((request.get_json(force=True) or {}).get("url") or "").strip()
    if not url:
        return jsonify({"error": "Enter the site URL first"}), 400
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    if _audit_state["running"]:
        return jsonify({"error": "Wait for the current audit to finish"}), 409
    return jsonify(login_window.open_window(url))


@app.route("/api/login/finish", methods=["POST"])
def login_finish():
    return jsonify(login_window.finish())


@app.route("/api/login/cancel", methods=["POST"])
def login_cancel():
    return jsonify(login_window.cancel())


@app.route("/api/login/forget", methods=["POST"])
def login_forget():
    return jsonify(login_window.forget())


@app.route("/api/login/status")
def login_status():
    return jsonify(login_window.status())


@app.route("/api/browse-folder", methods=["POST"])
def browse_folder():
    """Request a folder picker from the main thread and wait for the result."""
    try:
        _pick_request.put_nowait("pick")
    except queue.Full:
        return jsonify({"path": None, "error": "Picker already open"})
    try:
        chosen = _pick_response.get(timeout=60)
        return jsonify({"path": chosen if chosen else None})
    except queue.Empty:
        return jsonify({"path": None, "error": "Timed out"})


@app.route("/api/default-output-dir")
def default_output_dir():
    """Return the default output directory (Desktop)."""
    desktop = str(Path.home() / "Desktop")
    return jsonify({"path": desktop})

@app.route("/api/download/csv")
def download_csv():
    # Only serve CSVs this server wrote in the current run. Previously any
    # path passed in ?file= was read and returned.
    kind = request.args.get("kind", "page")
    path = _audit_state.get("files", {}).get(kind)
    if not path or not os.path.exists(path):
        return jsonify({"error": "CSV not found"}), 404
    return send_from_directory(os.path.dirname(path), os.path.basename(path),
                               as_attachment=True, mimetype="text/csv")


if __name__ == "__main__":
    print("=" * 60)
    print("  Accessibility Audit Server")
    print("  Open audit_gui.html in your browser to use the GUI")
    print("  Running on http://localhost:5000")
    print("=" * 60)
    app.run(host="127.0.0.1", port=5000, debug=False)
