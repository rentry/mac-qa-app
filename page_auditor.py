"""
page_auditor.py

Single-page auditor using a shared Playwright browser instance.
One Chrome tab per URL, reused for:
  - axe-core accessibility scan (replaces pa11y)
  - Page content extraction for QA checks (replaces requests fetch)
  - Response time measurement
  - HTTP status detection

axe-core results are normalised to match the old pa11y issue format
so the rest of audit_server.py needs minimal changes.
"""

import asyncio
import json
import os
import shutil
import time
from pathlib import Path

# ── Find axe-core script ───────────────────────────────────────────────────────
def _find_axe() -> str | None:
    """Return path to axe.min.js or axe.js, searching npm global locations."""
    candidates = [
        # npm global on Apple Silicon / Linux
        Path.home() / ".npm-global/lib/node_modules/axe-core/axe.min.js",
        Path.home() / ".npm-global/lib/node_modules/axe-core/axe.js",
        # npm global on macOS Intel / Homebrew
        Path("/usr/local/lib/node_modules/axe-core/axe.min.js"),
        Path("/usr/local/lib/node_modules/axe-core/axe.js"),
        Path("/opt/homebrew/lib/node_modules/axe-core/axe.min.js"),
        Path("/opt/homebrew/lib/node_modules/axe-core/axe.js"),
    ]
    for p in candidates:
        if p.exists():
            return str(p)
    # Fall back to node resolve
    try:
        import subprocess
        r = subprocess.run(
            ["node", "-e", "console.log(require.resolve('axe-core'))"],
            capture_output=True, text=True, timeout=10
        )
        path = r.stdout.strip()
        if path and Path(path).exists():
            return path
    except Exception:
        pass
    return None

_AXE_PATH = _find_axe()
_AXE_SCRIPT: str | None = None

def _get_axe_script() -> str | None:
    global _AXE_SCRIPT
    if _AXE_SCRIPT is not None:
        return _AXE_SCRIPT
    if _AXE_PATH:
        try:
            with open(_AXE_PATH, "r", encoding="utf-8") as f:
                _AXE_SCRIPT = f.read()
            return _AXE_SCRIPT
        except Exception:
            pass
    return None


# ── axe result → pa11y-style issue dicts ──────────────────────────────────────

def _axe_to_issues(axe_results: dict) -> list[dict]:
    """
    Convert axe-core results to the pa11y issue format:
    { type, code, message, selector, context }
    """
    issues = []
    if not axe_results or "violations" not in axe_results:
        return issues

    # Map axe impact to pa11y type
    impact_map = {
        "critical": "error",
        "serious":  "error",
        "moderate": "warning",
        "minor":    "notice",
    }

    for violation in axe_results.get("violations", []):
        impact   = violation.get("impact", "minor")
        issue_type = impact_map.get(impact, "notice")
        code     = violation.get("id", "")
        message  = violation.get("description", violation.get("help", ""))
        help_url = violation.get("helpUrl", "")
        if help_url:
            message = f"{message} ({help_url})"

        for node in violation.get("nodes", []):
            selector = ", ".join(node.get("target", []))
            # Build context from failureSummary or html snippet
            node_html = (node.get("html") or "")[:300]
            context = node.get("failureSummary", "")
            if node_html:
                context = (context + "\n" if context else "") + "Element: " + node_html

            issues.append({
                "type":     issue_type,
                "code":     code,
                "message":  message,
                "selector": selector,
                "context":  context,
                "html":     node_html,
            })

    # Also surface incomplete/needs-review as notices
    for item in axe_results.get("incomplete", []):
        code    = item.get("id", "")
        message = f"[Needs review] {item.get('help', '')}"
        for node in item.get("nodes", []):
            issues.append({
                "type":     "notice",
                "code":     code,
                "message":  message,
                "selector": ", ".join(node.get("target", [])),
                "context":  (node.get("html") or "")[:300],
                "html":     (node.get("html") or "")[:300],
            })

    return issues


# ── HTML report writer (replaces pa11y --reporter html) ───────────────────────

def _write_html_report(url: str, issues: list[dict],
                        axe_results: dict, report_path: str):
    """Write a simple HTML report for the page."""
    errors   = [i for i in issues if i["type"] == "error"]
    warnings = [i for i in issues if i["type"] == "warning"]
    notices  = [i for i in issues if i["type"] == "notice"]

    def rows(items, cls):
        if not items:
            return f'<p class="none">No {cls}s found.</p>'
        out = []
        for i in items:
            out.append(f"""
            <div class="issue {cls}">
              <div class="code">{i['code']}</div>
              <div class="msg">{i['message']}</div>
              {'<div class="sel">Selector: ' + i['selector'] + '</div>' if i['selector'] else ''}
              {'<div class="ctx">' + i['context'][:300] + '</div>' if i['context'] else ''}
            </div>""")
        return "".join(out)

    axe_ver = (axe_results or {}).get("testEngine", {}).get("version", "")
    html = f"""<!DOCTYPE html>
<html lang="en">
<head><meta charset="UTF-8">
<title>Accessibility Report — {url}</title>
<style>
  body {{ font-family: system-ui, sans-serif; max-width: 900px; margin: 2rem auto;
         padding: 0 1rem; color: #1a1a2e; background: #f8f9ff; }}
  h1   {{ font-size: 1.2rem; margin-bottom: .25rem; }}
  .meta {{ color: #666; font-size: .85rem; margin-bottom: 1.5rem; }}
  .summary {{ display: flex; gap: 1rem; margin-bottom: 1.5rem; }}
  .stat {{ padding: .5rem 1rem; border-radius: 8px; font-weight: 600; }}
  .stat.error   {{ background: #fee; color: #c00; }}
  .stat.warning {{ background: #fff3cd; color: #856404; }}
  .stat.notice  {{ background: #e8f4f8; color: #0c6c9a; }}
  h2   {{ margin: 1.5rem 0 .5rem; font-size: 1rem; border-bottom: 1px solid #ddd; padding-bottom: .3rem; }}
  .issue {{ background: #fff; border: 1px solid #e0e0e0; border-radius: 6px;
            padding: .75rem 1rem; margin-bottom: .5rem; }}
  .issue.error   {{ border-left: 4px solid #c00; }}
  .issue.warning {{ border-left: 4px solid #f0a500; }}
  .issue.notice  {{ border-left: 4px solid #0c6c9a; }}
  .code {{ font-family: monospace; font-size: .78rem; color: #666; margin-bottom: .25rem; }}
  .msg  {{ font-size: .88rem; margin-bottom: .25rem; }}
  .sel  {{ font-family: monospace; font-size: .75rem; color: #555; }}
  .ctx  {{ font-family: monospace; font-size: .72rem; color: #888;
           background: #f5f5f5; padding: .3rem; border-radius: 4px; margin-top: .25rem;
           white-space: pre-wrap; overflow-wrap: break-word; }}
  .none {{ color: #888; font-size: .88rem; }}
</style>
</head>
<body>
<h1>Accessibility Report</h1>
<div class="meta">
  URL: <a href="{url}">{url}</a><br>
  Audited with axe-core {axe_ver} via Playwright
</div>
<div class="summary">
  <span class="stat error">{len(errors)} error{'s' if len(errors)!=1 else ''}</span>
  <span class="stat warning">{len(warnings)} warning{'s' if len(warnings)!=1 else ''}</span>
  <span class="stat notice">{len(notices)} notice{'s' if len(notices)!=1 else ''}</span>
</div>
<h2>Errors</h2>{rows(errors, 'error')}
<h2>Warnings</h2>{rows(warnings, 'warning')}
<h2>Notices</h2>{rows(notices, 'notice')}
</body></html>"""

    try:
        Path(report_path).parent.mkdir(parents=True, exist_ok=True)
        with open(report_path, "w", encoding="utf-8") as f:
            f.write(html)
    except Exception:
        pass


# ── Main audit function ────────────────────────────────────────────────────────

async def audit_page(
    url: str,
    report_dir: str,
    browser,                    # Playwright Browser instance (shared)
    run_axe: bool = True,
    need_content: bool = False, # True if QA checks need HTML/soup
) -> dict:
    """
    Audit a single page using a shared Playwright browser.

    Returns:
    {
        "issues":        list of pa11y-format issue dicts,
        "report_path":   str path to HTML report,
        "status_code":   int or None,
        "resp_time_ms":  int or None,
        "soup":          BeautifulSoup or None,
        "html":          str or None,
    }
    """
    result = {
        "issues": [],
        "report_path": "",
        "status_code": None,
        "resp_time_ms": None,
        "soup": None,
        "html": None,
        "title": "",
        "final_url": url,
        "redirected": False,
    }

    axe_script = _get_axe_script() if run_axe else None

    try:
        context = await browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/122.0.0.0 Safari/537.36"
            )
        )
        page = await context.new_page()

        # page.goto() returns the response for the *final* document after any
        # redirects, so its status is the one that matters for "is this page
        # broken?". (The old response-event listener kept the first status it
        # saw, so a 301 → 404 chain was reported as a 301.)
        t0 = time.time()
        response = None
        try:
            response = await page.goto(url, wait_until="networkidle", timeout=30000)
        except Exception:
            # Fall back to domcontentloaded if networkidle times out
            try:
                response = await page.goto(url, wait_until="domcontentloaded", timeout=20000)
            except Exception:
                await context.close()
                return result

        result["resp_time_ms"] = int((time.time() - t0) * 1000)
        result["status_code"]  = response.status if response else 200
        result["final_url"]    = page.url
        try:
            result["redirected"] = bool(response and response.request.redirected_from)
        except Exception:
            pass
        try:
            result["title"] = (await page.title()) or ""
        except Exception:
            pass

        # Error pages (4xx/5xx) aren't worth auditing — their template, title
        # and content are the server's error page, not the site's. The server
        # records them once as a broken link instead.
        if result["status_code"] >= 400:
            await context.close()
            return result

        # ── Run axe-core ──────────────────────────────────────────────────────
        axe_results = None
        if run_axe and axe_script:
            try:
                await page.add_script_tag(content=axe_script)
                axe_results = await page.evaluate("""async () => {
                    return await axe.run(document, {
                        runOnly: { type: 'tag', values: ['wcag2a','wcag2aa','wcag21a','wcag21aa','best-practice'] }
                    });
                }""")
                result["issues"] = _axe_to_issues(axe_results)
            except Exception as e:
                pass  # axe failure is non-fatal

        # ── Extract HTML for QA checks ────────────────────────────────────────
        if need_content:
            try:
                html = await page.content()
                result["html"] = html
                try:
                    from bs4 import BeautifulSoup
                    result["soup"] = BeautifulSoup(html, "html.parser")
                except ImportError:
                    pass
            except Exception:
                pass

        # ── Write HTML report ─────────────────────────────────────────────────
        if run_axe:
            from urllib.parse import urlparse
            parsed = urlparse(url)
            safe = (parsed.netloc + "_" + (parsed.path.strip("/").replace("/", "_") or "root")).replace(":", "_")
            report_path = os.path.join(report_dir, safe + ".html")
            Path(report_dir).mkdir(parents=True, exist_ok=True)
            _write_html_report(url, result["issues"], axe_results or {}, report_path)
            result["report_path"] = report_path

        await context.close()

    except Exception as e:
        pass

    return result


# ── Link verification in a real browser ──────────────────────────────────────

async def verify_url(browser, url: str, timeout_ms: int = 20000):
    """
    Load `url` in a real Chromium tab and return its final HTTP status
    (or None if it couldn't be loaded at all).

    Used as a second opinion for external links that failed a plain HTTP
    check. Many sites — social networks especially — answer scripted
    HEAD/GET requests with 403/404/429/999 but serve real browsers fine.
    """
    context = None
    try:
        context = await browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/122.0.0.0 Safari/537.36"
            ),
            locale="en-US",
        )
        page = await context.new_page()
        response = await page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
        return response.status if response else None
    except Exception:
        return None
    finally:
        if context:
            try:
                await context.close()
            except Exception:
                pass


# ── Browser lifecycle helper ───────────────────────────────────────────────────

class BrowserPool:
    """
    Manages a single shared Playwright Chromium browser for the duration
    of an audit run. Thread-safe via asyncio.
    """
    def __init__(self):
        self._playwright = None
        self._browser = None
        self._lock = asyncio.Lock()

    async def get_browser(self):
        async with self._lock:
            if self._browser is None or not self._browser.is_connected():
                from playwright.async_api import async_playwright
                self._playwright = await async_playwright().start()
                self._browser = await self._playwright.chromium.launch(
                    headless=True,
                    args=[
                        "--no-sandbox",
                        "--disable-dev-shm-usage",
                        "--disable-gpu",
                        "--disable-extensions",
                    ]
                )
            return self._browser

    async def close(self):
        async with self._lock:
            if self._browser:
                try:
                    await self._browser.close()
                except Exception:
                    pass
                self._browser = None
            if self._playwright:
                try:
                    await self._playwright.stop()
                except Exception:
                    pass
                self._playwright = None
