"""
page_auditor.py

Single-page auditor using a shared Playwright browser instance.
One Chrome tab per URL, reused for:
  - axe-core accessibility scan
  - Page content extraction for QA checks (replaces requests fetch)
  - Response time measurement
  - HTTP status detection

axe-core results are normalised to a flat issue format
so the rest of audit_server.py needs minimal changes.
"""

import asyncio
import json
import os
import re

import audit_auth
import wcag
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


# ── axe result → flat issue dicts ─────────────────────────────────────────────

def _axe_to_issues(axe_results: dict) -> list[dict]:
    """
    Convert axe-core results to flat issue dicts:
    { type, code, message, selector, context }
    """
    issues = []
    if not axe_results or "violations" not in axe_results:
        return issues

    # Map axe impact to error / warning / notice
    impact_map = {
        "critical": "error",
        "serious":  "error",
        "moderate": "warning",
        "minor":    "notice",
    }

    for violation in axe_results.get("violations", []):
        impact   = violation.get("impact", "minor")
        issue_type = impact_map.get(impact, "notice")
        req = wcag.describe(violation.get("tags", []))
        # Best practices go beyond WCAG, so they're never "Errors" — that
        # level is kept for failures of the chosen WCAG standard.
        if req["kind"] == "best-practice" and issue_type == "error":
            issue_type = "warning"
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
                "wcag":     req["label"],
                "kind":     req["kind"],
            })

    # Items axe couldn't decide automatically (e.g. contrast over a
    # background image) — a person needs to check them.
    for item in axe_results.get("incomplete", []):
        code    = item.get("id", "")
        req     = wcag.describe(item.get("tags", []))
        message = f"[Needs review] {item.get('help', '')}"
        help_url = item.get("helpUrl", "")
        if help_url:
            message = f"{message} ({help_url})"
        for node in item.get("nodes", []):
            node_html = (node.get("html") or "")[:300]
            summary = node.get("failureSummary", "")
            issues.append({
                "type":     "notice",
                "code":     code,
                "message":  message,
                "selector": ", ".join(node.get("target", [])),
                "context":  (summary + "\n" if summary else "") + "Element: " + node_html,
                "html":     node_html,
                "wcag":     req["label"],
                "kind":     "review",
            })

    return issues


def axe_version() -> str:
    """axe-core version from the loaded script's header, e.g. '4.10.2'."""
    script = _get_axe_script() or ""
    m = re.search(r"axe v?(\d+\.\d+\.\d+)", script[:500])
    return m.group(1) if m else ""


# ── Main audit function ────────────────────────────────────────────────────────

async def audit_page(
    url: str,
    browser,                    # Playwright Browser instance (shared)
    run_axe: bool = True,
    need_content: bool = False, # True if QA checks need HTML/soup
    axe_tags: list | None = None,  # rule tags to run, from wcag.axe_tags()
) -> dict:
    """
    Audit a single page using a shared Playwright browser.

    Returns:
    {
        "issues":        list of issue dicts (see _axe_to_issues),
        "status_code":   int or None,
        "resp_time_ms":  int or None,
        "soup":          BeautifulSoup or None,
        "html":          str or None,
    }
    """
    result = {
        "issues": [],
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
            ),
            **audit_auth.context_options(),
        )
        await audit_auth.install(context)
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
                tags = axe_tags or wcag.axe_tags(wcag.DEFAULT_STANDARD, True)
                axe_results = await page.evaluate("""async (tags) => {
                    return await axe.run(document, {
                        runOnly: { type: 'tag', values: tags },
                        resultTypes: ['violations', 'incomplete']
                    });
                }""", tags)
                result["issues"] = _axe_to_issues(axe_results)
            except Exception as e:
                # Non-fatal, but reported: a silent failure looks like a
                # page with no accessibility issues.
                result["axe_error"] = str(e).splitlines()[0][:200]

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
