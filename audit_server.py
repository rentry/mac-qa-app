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
CORS(app)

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


async def crawl_site(base_url: str, max_pages: int) -> list[str]:
    """Crawl base_url and return discovered URLs.
    max_pages <= 0 means no limit.
    """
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


async def audit_all_async(urls: list[str], concurrency: int, report_dir: str,
                          output_csv: str, rate_limit_delay: float = 0.0,
                          use_lighthouse: bool = True, use_pa11y: bool = True,
                          use_broken_links: bool = False, check_external_links: bool = False,
                          use_seo: bool = False, use_content_quality: bool = False,
                          use_anomalies: bool = False, use_performance: bool = False,
                          thin_threshold: int = 50, slow_threshold_ms: int = 3000):

    semaphore = asyncio.Semaphore(concurrency)
    # Lighthouse still needs its own Chrome; limit to 2 simultaneous
    lh_semaphore = asyncio.Semaphore(2)
    rows = []
    url_set = set(urls)

    # Shared state for duplicate detection across pages (SEO checks)
    all_titles: dict = {}
    all_descs:  dict = {}
    base_url = urls[0] if urls else ""

    # Determine if we need page content for QA checks
    need_content = QA_AVAILABLE and any([
        use_broken_links, use_seo, use_content_quality, use_anomalies
    ])
    # Use page_auditor (Playwright+axe) when pa11y or any content check is needed
    use_page_auditor = PAGE_AUDITOR_AVAILABLE and (use_pa11y or need_content or use_performance)

    # Shared browser instance for all page audits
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

            # ── Page audit via shared Playwright browser ──────────────────────
            issues, report_path = [], ""
            soup, html, status_code, resp_time_ms = None, None, None, None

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

            # ── Lighthouse (still its own Chrome, but throttled) ──────────────
            async def _run_lh():
                async with lh_semaphore:
                    return await run_lighthouse(url)

            lh_task = asyncio.create_task(_run_lh()) if use_lighthouse else None
            scores  = await lh_task if lh_task else {}

            # ── Run QA checks ─────────────────────────────────────────────────
            qa_findings = []
            if QA_AVAILABLE:
                if soup is not None:
                    if use_broken_links:
                        qa_findings += await asyncio.get_event_loop().run_in_executor(
                            None, lambda: _qa.check_broken_links(
                                url, soup, base_url, check_external_links, url_set))
                    if use_seo:
                        qa_findings += _qa.check_seo_metadata(url, soup, all_titles, all_descs)
                    if use_content_quality:
                        qa_findings += _qa.check_content_quality(url, soup, thin_threshold)
                    if use_anomalies:
                        qa_findings += _qa.check_anomalies(url, soup, html or "")
                if use_performance:
                    qa_findings += _qa.check_performance(url, status_code, resp_time_ms, slow_threshold_ms)

            _audit_state["audited_urls"] += 1

            # ── Build rows ────────────────────────────────────────────────────
            base_row = {
                "url":                url,
                "performance":        scores.get("performance", ""),
                "accessibility_score":scores.get("accessibility", ""),
                "best_practices":     scores.get("best_practices", ""),
                "seo_score":          scores.get("seo", ""),
                "response_time_ms":   resp_time_ms or "",
                "word_count":         "",
                "reading_grade":      "",
            }

            # Extract word count and reading grade from qa_findings for the base row
            for f in qa_findings:
                if f["check"] == "content_quality":
                    if "Word count:" in f["detail"]:
                        m = re.search(r"Word count: (\d+)", f["detail"])
                        if m: base_row["word_count"] = m.group(1)
                    if f["message"].startswith("Reading level:"):
                        m = re.search(r"Grade ([\d.]+)", f["message"])
                        if m: base_row["reading_grade"] = m.group(1)

            # pa11y issues
            if not issues and not qa_findings:
                rows.append({**base_row,
                    "source": "", "issue_type": "none",
                    "issue_code": "", "issue_message": "",
                    "issue_selector": "", "issue_context": "",
                    "pa11y_report": report_path})
            else:
                for issue in (issues or []):
                    rows.append({**base_row,
                        "source":        "pa11y",
                        "issue_type":    issue.get("type", ""),
                        "issue_code":    issue.get("code", ""),
                        "issue_message": issue.get("message", ""),
                        "issue_selector":issue.get("selector", ""),
                        "issue_context": issue.get("context", ""),
                        "pa11y_report":  report_path})
                for f in qa_findings:
                    rows.append({**base_row,
                        "source":        f["check"],
                        "issue_type":    f["severity"],
                        "issue_code":    f.get("code", f["check"]),
                        "issue_message": f["message"],
                        "issue_selector":"",
                        "issue_context": f.get("detail", ""),
                        "pa11y_report":  report_path})
                if not issues and qa_findings:
                    pass  # rows already appended above

            if rate_limit_delay > 0:
                await asyncio.sleep(rate_limit_delay)

    await asyncio.gather(*[audit_one(u) for u in urls])

    # Close the shared browser
    if browser_pool:
        await browser_pool.close()

    fieldnames = [
        "url", "source", "issue_type", "issue_code", "issue_message",
        "issue_selector", "issue_context",
        "performance", "accessibility_score", "best_practices", "seo_score",
        "response_time_ms", "word_count", "reading_grade", "pa11y_report",
    ]

    # Try the user-chosen path; fall back gracefully on permission errors
    csv_candidates = [
        output_csv,
        str(Path.home() / "Documents" / Path(output_csv).name),
        str(Path.home() / Path(output_csv).name),
        str(Path("/tmp") / Path(output_csv).name),
    ]
    written_path = None
    for candidate in csv_candidates:
        try:
            Path(candidate).parent.mkdir(parents=True, exist_ok=True)
            with open(candidate, "w", newline="", encoding="utf-8") as f:
                writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
                writer.writeheader()
                writer.writerows(rows)
            written_path = candidate
            break
        except (PermissionError, OSError) as e:
            _log(f"Cannot write to {candidate}: {e} — trying next location...")

    _audit_state["results"] = rows
    _audit_state["output_csv"] = written_path or ""
    if written_path:
        if written_path != output_csv:
            _log(f"Note: saved to {written_path} (could not write to {output_csv})")
        _log(f"Done! {len(rows)} rows written to {written_path}")
    else:
        _log("ERROR: Could not write CSV to any location — check disk permissions")


def _run_audit_thread(base_url: str, max_pages: int, concurrency: int,
                      report_dir: str, output_csv: str,
                      dry_run: bool = False, rate_limit_delay: float = 0.0,
                      use_lighthouse: bool = True, use_pa11y: bool = True,
                      use_broken_links: bool = False, check_external_links: bool = False,
                      use_seo: bool = False, use_content_quality: bool = False,
                      use_anomalies: bool = False, use_performance: bool = False,
                      thin_threshold: int = 50, slow_threshold_ms: int = 3000):
    _audit_state["start_time"] = time.time()
    _audit_state["done"] = False
    _audit_state["error"] = None
    _audit_state["results"] = []
    _audit_state["log"] = []
    _audit_state["total_urls"] = 0
    _audit_state["audited_urls"] = 0
    _audit_state["dry_run"] = dry_run
    _audit_state["output_csv"] = ""  # filled in after write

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
                                      slow_threshold_ms=slow_threshold_ms)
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
    return jsonify({"results": _audit_state["results"]})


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

        _audit_state["running"] = True
        t = threading.Thread(
            target=_run_audit_thread,
            args=(base_url, max_pages, concurrency, report_dir, output_csv,
                  dry_run, rate_limit_delay, use_lighthouse, use_pa11y,
                  use_broken_links, check_external_links, use_seo,
                  use_content_quality, use_anomalies, use_performance,
                  thin_threshold, slow_threshold_ms),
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
    output_csv = request.args.get("file", "accessibility_audit.csv")
    if not os.path.exists(output_csv):
        return jsonify({"error": "CSV not found"}), 404
    with open(output_csv, "r", encoding="utf-8") as f:
        content = f.read()
    return Response(
        content,
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename={os.path.basename(output_csv)}"},
    )


if __name__ == "__main__":
    print("=" * 60)
    print("  Accessibility Audit Server")
    print("  Open audit_gui.html in your browser to use the GUI")
    print("  Running on http://localhost:5000")
    print("=" * 60)
    app.run(host="0.0.0.0", port=5000, debug=False)
