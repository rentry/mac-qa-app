"""
audit_server.py — Flask backend for the Accessibility Audit GUI

Place this file in the same directory as your pa11y-scrape script (or point
SCRIPT_PATH below to the right location).  Then run:

    python audit_server.py

The server will start on http://localhost:5000 and the GUI (audit_gui.html)
will connect to it automatically.

Requirements:
    pip install flask flask-cors

Your existing requirements (playwright, requests, beautifulsoup4, pa11y,
lighthouse) must also be installed.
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
# once at startup so subprocesses can always find pa11y and lighthouse.

_EXTRA_PATHS = [
    "/opt/homebrew/bin",
    "/opt/homebrew/sbin",
    "/usr/local/bin",
    "/usr/local/sbin",
    "/usr/bin",
    "/bin",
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
_PA11Y      = _find_tool("pa11y")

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


# ── Inline copy of the core audit logic (adapted from pa11y-scrape-v1.py) ─────
# This keeps the server self-contained; you can also import from the original
# file if you prefer.

SKIP_EXTENSIONS = {
    ".pdf", ".jpg", ".jpeg", ".png", ".gif", ".svg",
    ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
    ".zip", ".rar", ".mp3", ".mp4", ".avi", ".mov",
}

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


def canonicalize(url: str) -> str:
    if not url:
        return ""
    p = urlparse(url)
    host = p.netloc.lower().removeprefix("www.")
    scheme = "https" if p.scheme in ("http", "https") else p.scheme
    # Strip trailing slash from path unless it's the root "/"
    path = p.path.rstrip("/") or "/"
    cleaned = p._replace(scheme=scheme, netloc=host, path=path, query="", fragment="")
    return urlunparse(cleaned)


def same_site(url1: str, url2: str, base: str) -> bool:
    try:
        h1 = urlparse(url1).netloc.lower().removeprefix("www.")
        h2 = urlparse(base).netloc.lower().removeprefix("www.")
        return h1 != "" and h1 == h2
    except Exception:
        return False


def should_skip(url: str) -> bool:
    p = urlparse(url)
    if p.scheme in ("tel", "mailto", "javascript"):
        return True
    _, ext = os.path.splitext(p.path.lower())
    return ext in SKIP_EXTENSIONS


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
    if found:
        _log(f"Discovered {len(found)} sitemap(s)")
    else:
        _log("No sitemap found — will crawl from homepage only")
    return found


def parse_sitemap(url: str, base_url: str, collected: set, parsed: set) -> set:
    url = canonicalize(url)
    if url in parsed:
        return collected
    parsed.add(url)
    try:
        r = _session.get(url, timeout=10)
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


async def crawl_site(base_url: str, max_pages: int) -> list[str]:
    """Crawl base_url and return discovered URLs.
    max_pages <= 0 means no limit.
    """
    _link_graph.clear()
    unlimited = max_pages <= 0
    visited: set[str] = set()
    parsed_sitemaps: set[str] = set()

    sms = discover_sitemaps(base_url)
    sitemap_urls: set[str] = set()
    for sm in sms:
        sitemap_urls = parse_sitemap(sm, base_url, sitemap_urls, parsed_sitemaps)

    if sitemap_urls:
        _log(f"Loaded {len(sitemap_urls)} URLs from sitemap(s)")
    else:
        _log("No sitemap URLs found — crawling from homepage only")

    limit_label = "unlimited" if unlimited else str(max_pages)

    if not PLAYWRIGHT_AVAILABLE:
        _log("WARNING: Playwright not available — skipping crawl, using sitemap URLs only")
        visited = sitemap_urls if sitemap_urls else {canonicalize(base_url)}
        return sorted(visited) if unlimited else sorted(visited)[:max_pages]

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        page = await browser.new_page()

        to_visit = list(sitemap_urls or {canonicalize(base_url)})
        if canonicalize(base_url) not in to_visit:
            to_visit.insert(0, canonicalize(base_url))

        while to_visit and (unlimited or len(visited) < max_pages):
            url = to_visit.pop(0)
            if url in visited or should_skip(url):
                continue
            visited.add(url)
            _log(f"Crawling ({len(visited)}/{limit_label}): {url}")

            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=30000)
                hrefs = await page.eval_on_selector_all(
                    "a[href]",
                    "els => els.map(e => e.getAttribute('href'))"
                )
                new_links = set()
                for href in hrefs or []:
                    if not href or href.startswith(("javascript:", "data:", "#")):
                        continue
                    abs_url = canonicalize(urljoin(url, href))
                    if same_site(abs_url, abs_url, base_url) and not should_skip(abs_url):
                        new_links.add(abs_url)
                        if abs_url != url:
                            _link_graph.setdefault(abs_url, set()).add(url)
                to_visit.extend(new_links - visited)
            except Exception as e:
                _log(f"Crawl error on {url}: {e}")

        await browser.close()

    _log(f"Crawl complete — {len(visited)} pages discovered")
    return sorted(visited) if unlimited else sorted(visited)[:max_pages]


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
    stdout, _, rc = await run_cmd(
        [_LIGHTHOUSE, url, "--quiet", "--chrome-flags=--headless",
         "--output=json", "--output-path=stdout"],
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


async def run_pa11y(url: str, report_dir: str):
    stdout, _, rc = await run_cmd([_PA11Y, url, "--reporter", "json"], timeout=180)
    issues = []
    if stdout:
        try:
            issues = json.loads(stdout)
        except Exception:
            pass

    report_path = ""
    Path(report_dir).mkdir(parents=True, exist_ok=True)
    parsed = urlparse(url)
    safe = (parsed.netloc + "_" + (parsed.path.strip("/").replace("/", "_") or "root")).replace(":", "_")
    report_path = os.path.join(report_dir, safe + ".html")

    stdout_html, _, _ = await run_cmd([_PA11Y, url, "--reporter", "html"], timeout=180)
    if stdout_html:
        try:
            with open(report_path, "w", encoding="utf-8") as f:
                f.write(stdout_html)
        except Exception as e:
            _log(f"Failed to write HTML report: {e}")

    return issues, report_path


FIELDNAMES = [
    "url", "scope", "pages_affected", "group_id",
    "source", "issue_type", "issue_code", "issue_message",
    "issue_selector", "issue_context",
    "performance", "accessibility_score", "best_practices", "seo_score",
    "response_time_ms", "word_count", "reading_grade", "pa11y_report",
]

GROUP_FIELDNAMES = [
    "group_id", "scope", "scope_label", "pages_affected", "pct_of_pages",
    "source", "issue_type", "issue_code", "issue_message",
    "issue_selector", "issue_context", "example_url", "affected_urls",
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


async def audit_all_async(urls: list[str], concurrency: int, report_dir: str,
                          output_csv: str, rate_limit_delay: float = 0.0,
                          use_lighthouse: bool = True, use_pa11y: bool = True,
                          use_broken_links: bool = False, check_external_links: bool = False,
                          use_seo: bool = False, use_content_quality: bool = False,
                          use_anomalies: bool = False, use_performance: bool = False,
                          thin_threshold: int = 50, slow_threshold_ms: int = 3000,
                          group_min_pages: int = 3):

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
    use_page_auditor = PAGE_AUDITOR_AVAILABLE and (use_pa11y or need_content or use_performance)
    browser_pool = _pa_mod.BrowserPool() if use_page_auditor else None

    async def audit_one(url: str):
        async with semaphore:
            tools = []
            if use_lighthouse:      tools.append("Lighthouse")
            if use_pa11y:           tools.append("axe/pa11y")
            if use_broken_links:    tools.append("links")
            if use_seo:             tools.append("SEO")
            if use_content_quality: tools.append("content")
            if use_anomalies:       tools.append("anomalies")
            if use_performance:     tools.append("perf")
            _log(f"Auditing: {url} ({', '.join(tools) or 'dry'})")

            issues, report_path = [], ""
            soup, html, status_code, resp_time_ms = None, None, None, None
            title, final_url, redirected = "", url, False

            if use_page_auditor:
                browser = await browser_pool.get_browser()
                page_result = await _pa_mod.audit_page(
                    url=url,
                    report_dir=report_dir,
                    browser=browser,
                    run_axe=use_pa11y,
                    need_content=(need_content or use_performance),
                )
                if use_pa11y:
                    issues      = page_result["issues"]
                    report_path = page_result["report_path"]
                soup          = page_result["soup"]
                html          = page_result["html"]
                status_code   = page_result["status_code"]
                resp_time_ms  = page_result["resp_time_ms"]
                title         = page_result.get("title", "")
                final_url     = page_result.get("final_url", url)
                redirected    = page_result.get("redirected", False)

            # ── Error pages: record once, skip every other check ─────────────
            # A 404 page's title, content and markup belong to the server's
            # error template. Auditing it produced "duplicate title: Page not
            # found", thin content, etc. on top of the real problem.
            is_error, reason = (False, "")
            if QA_AVAILABLE and use_page_auditor:
                is_error, reason = _qa.detect_error_page(status_code, title, soup)
            if is_error:
                error_pages[url] = reason
                _log(f"  ↳ {url} is an error page ({reason}) — skipping checks")
                pages[url] = {"base_row": _base_row(url, {}, resp_time_ms),
                              "issues": [], "findings": [], "report": ""}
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
            if QA_AVAILABLE:
                if soup is not None:
                    if use_broken_links:
                        qa_findings += await asyncio.get_running_loop().run_in_executor(
                            None, lambda: _qa.check_broken_links(
                                url, soup, base_url, check_external_links,
                                url_set, canon=canonicalize))
                    if use_anomalies:
                        qa_findings += _qa.check_anomalies(url, soup, html or "")
                    if use_seo:
                        qa_findings += _qa.check_seo_metadata(url, soup, all_titles, all_descs)
                    if use_content_quality:
                        qa_findings += _qa.check_content_quality(url, soup, thin_threshold)
                if use_performance:
                    qa_findings += _qa.check_performance(url, status_code, resp_time_ms, slow_threshold_ms)
                    if redirected and canonicalize(final_url) != canonicalize(url):
                        qa_findings.append(_qa._finding(
                            "performance", "redirected", "notice",
                            f"Redirects to {final_url}",
                            "Update links/sitemap to point at the final URL"))

            pages[url] = {"base_row": _base_row(url, scores, resp_time_ms, qa_findings),
                          "issues": issues, "findings": qa_findings,
                          "report": report_path}
            _audit_state["audited_urls"] += 1

            if rate_limit_delay > 0:
                await asyncio.sleep(rate_limit_delay)

    try:
        await asyncio.gather(*[audit_one(u) for u in urls])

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
                pages[ref]["findings"].append(_qa._finding(
                    "broken_links", f"http_{status}_internal", "error",
                    f"Broken link ({reason}): {bad_url}",
                    "Internal page returns an error"))
        else:
            # Not linked from any audited page (e.g. only listed in the
            # sitemap) — report it against itself.
            pages[bad_url]["findings"].append(_qa._finding(
                "broken_links", f"http_{status}_page", "error",
                f"Page returns an error ({reason})",
                "No audited page links here — check the sitemap"))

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
                         "issue_selector": "", "issue_context": "",
                         "pa11y_report": p["report"]})
            continue
        for issue in p["issues"]:
            rows.append({**base_row,
                "source":         "pa11y",
                "issue_type":     issue.get("type", ""),
                "issue_code":     issue.get("code", ""),
                "issue_message":  issue.get("message", ""),
                "issue_selector": issue.get("selector", ""),
                "issue_context":  issue.get("context", ""),
                "pa11y_report":   p["report"],
                "_html":          issue.get("html", "")})
        for f in p["findings"]:
            rows.append({**base_row,
                "source":         f["check"],
                "issue_type":     f["severity"],
                "issue_code":     f.get("code", f["check"]),
                "issue_message":  f["message"],
                "issue_selector": "",
                "issue_context":  f.get("detail", ""),
                "pa11y_report":   p["report"],
                "_force_group":   f.get("force_group", False)})

    # ── Group repeated issues ────────────────────────────────────────────────
    total_pages = len([u for u in pages if u not in error_pages])
    rows, groups = _grouping.group_rows(rows, total_pages, group_min_pages)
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
                              "pa11y_report": pages[url]["report"]})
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
                      report_dir: str, output_csv: str,
                      dry_run: bool = False, rate_limit_delay: float = 0.0,
                      use_lighthouse: bool = True, use_pa11y: bool = True,
                      use_broken_links: bool = False, check_external_links: bool = False,
                      use_seo: bool = False, use_content_quality: bool = False,
                      use_anomalies: bool = False, use_performance: bool = False,
                      thin_threshold: int = 50, slow_threshold_ms: int = 3000,
                      group_min_pages: int = 3):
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
                ("Lighthouse", use_lighthouse), ("pa11y", use_pa11y),
                ("links", use_broken_links), ("SEO", use_seo),
                ("content", use_content_quality), ("anomalies", use_anomalies),
                ("perf", use_performance),
            ] if on) or "no tools"
            _log(f"Starting{'  dry run' if dry_run else ' audit'} of {base_url} "
                 f"(max {limit_label} pages, concurrency {concurrency}, tools: {tools_label}){mode_label}")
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
                await audit_all_async(urls, concurrency, report_dir, output_csv,
                                      rate_limit_delay=rate_limit_delay,
                                      use_lighthouse=use_lighthouse,
                                      use_pa11y=use_pa11y,
                                      use_broken_links=use_broken_links,
                                      check_external_links=check_external_links,
                                      use_seo=use_seo,
                                      use_content_quality=use_content_quality,
                                      use_anomalies=use_anomalies,
                                      use_performance=use_performance,
                                      thin_threshold=thin_threshold,
                                      slow_threshold_ms=slow_threshold_ms,
                                      group_min_pages=group_min_pages)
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
        report_dir  = body.get("report_dir") or os.path.join(output_dir, "pa11y_reports")
        output_csv  = body.get("output_csv") or os.path.join(output_dir, "accessibility_audit.csv")
        dry_run          = bool(body.get("dry_run", False))
        rate_limit_delay = float(body.get("rate_limit_delay") or 0.0)
        use_lighthouse        = bool(body.get("use_lighthouse", True))
        use_pa11y             = bool(body.get("use_pa11y", True))
        use_broken_links      = bool(body.get("use_broken_links", False))
        check_external_links  = bool(body.get("check_external_links", False))
        use_seo               = bool(body.get("use_seo", False))
        use_content_quality   = bool(body.get("use_content_quality", False))
        use_anomalies         = bool(body.get("use_anomalies", False))
        use_performance       = bool(body.get("use_performance", False))
        thin_threshold        = int(body.get("thin_threshold") or 50)
        slow_threshold_ms     = int(body.get("slow_threshold_ms") or 3000)
        group_min_pages       = max(2, int(body.get("group_min_pages") or 3))

        _audit_state["running"] = True
        t = threading.Thread(
            target=_run_audit_thread,
            args=(base_url, max_pages, concurrency, report_dir, output_csv,
                  dry_run, rate_limit_delay, use_lighthouse, use_pa11y,
                  use_broken_links, check_external_links, use_seo,
                  use_content_quality, use_anomalies, use_performance,
                  thin_threshold, slow_threshold_ms, group_min_pages),
            daemon=True,
        )
        t.start()

    return jsonify({"status": "started"})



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
