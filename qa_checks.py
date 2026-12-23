"""
qa_checks.py — QA checks for the audit server.

Each check returns a list of finding dicts with keys:
  check     — which check group produced this (e.g. "seo_metadata")
  code      — specific rule identifier (e.g. "missing_title")
  severity  — error | warning | notice | info
  message   — human-readable description
  detail    — extra context (selector, value, etc.)
"""

import re
import threading

import audit_auth
import time
from urllib.parse import urljoin, urlparse

try:
    import requests as req_lib
    REQUESTS_OK = True
except ImportError:
    REQUESTS_OK = False

try:
    from bs4 import BeautifulSoup
    BS4_OK = True
except ImportError:
    BS4_OK = False

# ── Pure-Python Flesch-Kincaid (no external dependency) ──────────────────────

def _count_syllables(word):
    word = word.lower().strip('.,!?;:\'"- ')
    if not word:
        return 1
    word = re.sub(r'e$', '', word)
    count = len(re.findall(r'[aeiouy]+', word))
    return max(1, count)

def _flesch_kincaid_grade(text):
    sentences = max(1, len(re.split(r'[.!?]+', text.strip())))
    words = re.findall(r"[a-zA-Z']+", text)
    if not words:
        return 0.0
    syllables = sum(_count_syllables(w) for w in words)
    w, s, sy = len(words), sentences, syllables
    return round(0.39 * (w / s) + 11.8 * (sy / w) - 15.59, 1)

def _flesch_reading_ease(text):
    sentences = max(1, len(re.split(r'[.!?]+', text.strip())))
    words = re.findall(r"[a-zA-Z']+", text)
    if not words:
        return 0.0
    syllables = sum(_count_syllables(w) for w in words)
    w, s, sy = len(words), sentences, syllables
    return round(206.835 - 1.015 * (w / s) - 84.6 * (sy / w), 1)

TEXTSTAT_OK = True  # always available — using built-in implementation

# ── Shared session ─────────────────────────────────────────────────────────────
_session = None

def _get_session():
    global _session
    if _session is None:
        import requests
        _session = requests.Session()
        _session.headers.update({
            "User-Agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/122.0.0.0 Safari/537.36"
            )
        })
        _session.auth = audit_auth.SiteHeaderAuth()
    return _session


def _finding(check: str, code: str, severity: str,
             message: str, detail: str = "", **extra) -> dict:
    f = {
        "check":    check,
        "code":     code,
        "severity": severity,
        "message":  message,
        "detail":   detail,
    }
    f.update(extra)
    return f


# ── Fetch page HTML ────────────────────────────────────────────────────────────

def fetch_page(url: str, timeout: int = 20):
    if not REQUESTS_OK or not BS4_OK:
        return None, None, None, None
    try:
        t0 = time.time()
        r = _get_session().get(url, timeout=timeout, allow_redirects=True)
        elapsed_ms = int((time.time() - t0) * 1000)
        soup = BeautifulSoup(r.text, "html.parser")
        return r.status_code, elapsed_ms, soup, r.text
    except Exception:
        return None, None, None, None


# ── Broken links ───────────────────────────────────────────────────────────────

# One status lookup per unique link per audit. Header/footer links appear on
# every page; without this cache each one was re-requested on every page.
_link_cache: dict = {}
_link_cache_lock = threading.Lock()

# Status codes that usually mean "this site blocks bots", not "this link is
# broken". Links returning these get a second check in a real browser.
BOT_BLOCK_STATUSES = {401, 403, 405, 406, 429, 451, 999,
                      520, 521, 522, 523, 524, 525, 526, 530}  # Cloudflare 52x


def reset_link_cache():
    with _link_cache_lock:
        _link_cache.clear()


def _check_link_status(abs_url: str):
    """Return (status_code | None, error_str | None) for a URL, cached."""
    with _link_cache_lock:
        if abs_url in _link_cache:
            return _link_cache[abs_url]

    session = _get_session()
    status, err = None, None
    try:
        resp = session.head(abs_url, timeout=10, allow_redirects=True)
        status = resp.status_code
        # Many servers (Bluesky, some CDNs, single-page apps) mishandle HEAD
        # and answer 404/403/405 even though GET works. Retry any HEAD
        # failure with a real GET before calling the link broken.
        if status >= 400:
            resp = session.get(abs_url, timeout=10, allow_redirects=True, stream=True)
            status = resp.status_code
            resp.close()
    except Exception as e:
        err = str(e)[:120]

    with _link_cache_lock:
        _link_cache[abs_url] = (status, err)
    return status, err


def extract_links(url: str, soup) -> list[dict]:
    """
    Every distinct http(s) <a href> on the page as [{"url", "text"}].
    Kept separate from the status check so cached pages (whose HTML isn't
    stored) can have their links re-checked on every run.
    """
    if not soup:
        return []
    # Relative links resolve against the page's <base href> when it has one.
    base_tag = soup.find("base", href=True)
    base = urljoin(url, base_tag["href"].strip()) if base_tag else url
    links, seen = [], set()
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if not href or href.startswith(("#", "mailto:", "tel:", "javascript:", "data:")):
            continue
        abs_url = urljoin(base, href)
        if urlparse(abs_url).scheme not in ("http", "https"):
            continue
        norm = abs_url.split("#")[0]
        if norm in seen:
            continue
        seen.add(norm)
        text = (a.get_text(strip=True) or a.get("aria-label") or href)[:80]
        links.append({"url": norm, "text": text, "where": _link_location(a)})
    return links


_LANDMARKS = {
    "header": "header", "nav": "navigation", "footer": "footer",
    "aside": "sidebar", "main": "main content",
}
_ROLE_LANDMARKS = {
    "banner": "header", "navigation": "navigation", "contentinfo": "footer",
    "complementary": "sidebar", "main": "main content",
}


def _link_location(a) -> str:
    """Nearest page region a link sits in, for triage ("footer" links are
    template fixes; "main content" links are editor fixes)."""
    for parent in a.parents:
        name = getattr(parent, "name", None)
        if not name:
            break
        role = (parent.get("role") or "").lower() if hasattr(parent, "get") else ""
        if role in _ROLE_LANDMARKS:
            return _ROLE_LANDMARKS[role]
        if name in _LANDMARKS:
            return _LANDMARKS[name]
    return "page body"


_FILE_KINDS = {
    ".pdf": "PDF", ".doc": "Word file", ".docx": "Word file", ".xls": "Excel file",
    ".xlsx": "Excel file", ".ppt": "PowerPoint file", ".pptx": "PowerPoint file",
    ".xml": "XML data file", ".json": "JSON data file", ".rss": "RSS feed",
    ".atom": "Atom feed", ".ics": "calendar file", ".csv": "CSV file",
    ".zip": "zip file", ".mp3": "audio file", ".mp4": "video file",
}


def _file_kind(url: str) -> str:
    path = urlparse(url).path.lower()
    for ext, kind in _FILE_KINDS.items():
        if path.endswith(ext):
            return kind
    return ""


def check_links(links: list[dict], base_url: str,
                check_external: bool = False,
                visited_urls: set = None,
                canon=None,
                is_internal=None) -> list:
    """
    Check the status of links from extract_links.

    Internal links that point at pages the crawler already visited are skipped
    here — the server knows those pages' real status and reports any that are
    broken (with the pages that link to them) after the audit.

    Findings carry extra keys used by the server's post-processing:
      target     — the absolute link URL
      link_type  — "internal" | "external"
      status     — HTTP status (or None if unreachable)
      link_text  — anchor text
    """
    if not REQUESTS_OK:
        return []

    findings = []
    base_host = urlparse(base_url).netloc.lower().removeprefix("www.")

    for link in links:
        norm, link_text = link["url"], link["text"]
        internal = (is_internal(norm) if is_internal else
                    urlparse(norm).netloc.lower().removeprefix("www.") == base_host)
        if not internal and not check_external:
            continue
        if audit_auth.is_unsafe_when_logged_in(norm):
            continue  # requesting a logout/admin link would end the session
        if internal and visited_urls:
            key = canon(norm) if canon else norm
            if key in visited_urls or norm in visited_urls:
                continue

        link_type = "internal" if internal else "external"
        where = link.get("where", "")
        kind = _file_kind(norm)
        context = f'Link text: "{link_text}"' + (f" · in {where}" if where else "")
        status, err = _check_link_status(norm)
        if status is not None and status >= 400:
            findings.append(_finding(
                "broken_links",
                f"http_{status}_{link_type}",
                "error",
                f"Broken link ({status}{', ' + kind if kind else ''}): {norm}",
                context,
                target=norm, link_type=link_type, status=status,
                link_text=link_text,
            ))
        elif status is None:
            findings.append(_finding(
                "broken_links",
                f"unreachable_{link_type}",
                "warning",
                f"Link unreachable: {norm}",
                context + (f" · {err}" if err else ""),
                target=norm, link_type=link_type, status=None,
                link_text=link_text,
            ))

    return findings


def check_broken_links(url: str, soup, base_url: str,
                       check_external: bool = False,
                       visited_urls: set = None,
                       canon=None) -> list:
    """Extract and check every <a href> on a page."""
    if not soup:
        return []
    return check_links(extract_links(url, soup), base_url,
                       check_external, visited_urls, canon)


# ── Error / soft-404 page detection ───────────────────────────────────────────

_SOFT_404_RE = re.compile(
    r"\b(404|page not found|page cannot be found|page could not be found|"
    r"not found|nothing (?:was )?found)\b",
    re.IGNORECASE,
)


def detect_error_page(status_code, title: str = "", soup=None):
    """
    Return (is_error, reason) for a page.

    Real 4xx/5xx statuses are errors. A 200 page whose <title> or <h1> reads
    like a "not found" page is flagged as a probable soft 404 — common on
    static hosts and SPAs that serve the 404 template with a 200.
    """
    if status_code is not None and status_code >= 400:
        return True, f"HTTP {status_code}"

    texts = [title or ""]
    if soup is not None:
        if not title:
            t = soup.find("title")
            if t:
                texts.append(t.get_text(strip=True))
        h1 = soup.find("h1")
        if h1:
            texts.append(h1.get_text(strip=True))
    for t in texts:
        if t and len(t) <= 120 and _SOFT_404_RE.search(t):
            return True, f'Soft 404 (status {status_code or 200}, page says "{t[:60]}")'
    return False, ""


# ── SEO & metadata ─────────────────────────────────────────────────────────────

def check_seo_metadata(url: str, soup,
                        all_titles: dict, all_descs: dict) -> list:
    if not soup:
        return []

    findings = []

    # Title
    title_tag  = soup.find("title")
    title_text = title_tag.get_text(strip=True) if title_tag else ""
    if not title_text:
        findings.append(_finding("seo_metadata", "missing_title",
            "error", "Missing page title"))
    elif len(title_text) < 10:
        findings.append(_finding("seo_metadata", "title_too_short",
            "warning",
            f"Page title too short ({len(title_text)} chars): '{title_text}'"))
    elif len(title_text) > 70:
        findings.append(_finding("seo_metadata", "title_too_long",
            "warning",
            f"Page title too long ({len(title_text)} chars): '{title_text[:60]}...'"))

    # Duplicates are worked out after the whole site is audited (see
    # duplicate_metadata_findings) so every page in a duplicate set is
    # flagged — not just the second and later ones that happened to finish
    # after the first.
    if title_text and all_titles is not None:
        all_titles.setdefault(title_text, []).append(url)

    # Meta description
    desc_tag  = soup.find("meta", attrs={"name": re.compile(r"^description$", re.I)})
    desc_text = (desc_tag.get("content") or "").strip() if desc_tag else ""
    if not desc_text:
        findings.append(_finding("seo_metadata", "missing_description",
            "warning", "Missing meta description"))
    elif len(desc_text) < 50:
        findings.append(_finding("seo_metadata", "description_too_short",
            "notice",
            f"Meta description short ({len(desc_text)} chars)", desc_text[:120]))
    elif len(desc_text) > 160:
        findings.append(_finding("seo_metadata", "description_too_long",
            "notice",
            f"Meta description long ({len(desc_text)} chars)",
            desc_text[:120] + "..."))

    if desc_text and all_descs is not None:
        all_descs.setdefault(desc_text, []).append(url)

    # H1
    h1s = soup.find_all("h1")
    if not h1s:
        findings.append(_finding("seo_metadata", "missing_h1",
            "error", "Missing H1 tag"))
    elif len(h1s) > 1:
        h1_texts = [h.get_text(strip=True)[:60] for h in h1s]
        findings.append(_finding("seo_metadata", "multiple_h1",
            "warning",
            f"Multiple H1 tags ({len(h1s)})",
            " | ".join(h1_texts)))

    # Canonical
    canonical = soup.find("link", rel=re.compile(r"canonical", re.I))
    if not canonical:
        findings.append(_finding("seo_metadata", "missing_canonical",
            "notice", "No canonical tag found"))

    # Open Graph
    og_title = soup.find("meta", property="og:title")
    og_desc  = soup.find("meta", property="og:description")
    og_image = soup.find("meta", property="og:image")
    missing_og = [t for t, tag in [
        ("og:title", og_title),
        ("og:description", og_desc),
        ("og:image", og_image),
    ] if not tag]
    if missing_og:
        findings.append(_finding("seo_metadata", "missing_og_tags",
            "notice",
            f"Missing Open Graph tags: {', '.join(missing_og)}"))

    return findings


def duplicate_metadata_findings(all_titles: dict, all_descs: dict,
                                exclude: set = frozenset()) -> dict:
    """
    Build duplicate-title / duplicate-description findings from the values
    collected by check_seo_metadata. Returns {url: [finding, ...]}.
    Pages in `exclude` (error pages) are ignored.
    """
    out: dict = {}
    for kind, values, code, label in (
        ("title", all_titles, "duplicate_title", "Duplicate page title"),
        ("desc",  all_descs,  "duplicate_description", "Duplicate meta description"),
    ):
        for text, urls in (values or {}).items():
            urls = [u for u in dict.fromkeys(urls) if u not in exclude]
            if len(urls) < 2:
                continue
            shown = text if len(text) <= 80 else text[:77] + "..."
            for u in urls:
                out.setdefault(u, []).append(_finding(
                    "seo_metadata", code, "warning",
                    f"{label}: '{shown}'",
                    f"Shared by {len(urls)} pages",
                    force_group=True,
                ))
    return out


# ── Content quality ────────────────────────────────────────────────────────────

def check_content_quality(url: str, soup,
                           thin_threshold: int = 50) -> list:
    if not soup:
        return []

    findings = []

    # Work on a copy: stripping nav/header/footer from the shared soup meant
    # the anomaly checks that ran afterwards never saw header/footer images
    # or links.
    soup = BeautifulSoup(str(soup), "html.parser")
    for tag in soup(["script", "style", "nav", "header", "footer",
                     "noscript", "aside", "form"]):
        tag.decompose()

    body = soup.find("body")
    text = body.get_text(separator=" ", strip=True) if body else ""
    text = re.sub(r"\s+", " ", text).strip()
    word_count = len(text.split()) if text else 0

    if word_count == 0:
        findings.append(_finding("content_quality", "no_content",
            "error", "Page appears to have no body content"))
    elif word_count < thin_threshold:
        findings.append(_finding("content_quality", "thin_content",
            "warning",
            f"Thin content — only {word_count} words on page",
            f"Threshold: {thin_threshold} words"))

    if TEXTSTAT_OK and word_count >= 20:
        try:
            grade = _flesch_kincaid_grade(text)
            ease  = _flesch_reading_ease(text)

            if grade <= 6:   label = "Elementary"
            elif grade <= 8: label = "Middle school"
            elif grade <= 12: label = "High school"
            elif grade <= 16: label = "College"
            else:             label = "Post-graduate"

            severity = "warning" if grade > 14 else "notice"

            findings.append(_finding("content_quality", "reading_level",
                severity,
                f"Reading level: Grade {grade:.1f} ({label})",
                f"Flesch ease score: {ease:.1f} | Word count: {word_count}"))
        except Exception:
            pass

    return findings


# ── Anomalies ──────────────────────────────────────────────────────────────────

LOREM_PATTERNS = [
    r"lorem\s+ipsum",
    r"dolor\s+sit\s+amet",
    r"consectetur\s+adipiscing",
    r"sed\s+do\s+eiusmod",
    r"ut\s+labore\s+et\s+dolore",
    r"placeholder\s+text",
    r"dummy\s+text",
    r"\[heading\]",
    r"\[subheading\]",
    r"\[copy\]",
    r"\[text\]",
    r"\[content\]",
    r"\[insert\b",
    r"your\s+text\s+here",
    r"coming\s+soon",
    r"under\s+construction",
    r"page\s+in\s+progress",

    # WordPress default content left from installation
    r"hello\s+world!",                              # default first post title
    r"this\s+is\s+your\s+first\s+post",
    r"\bsample\s+page\b",                         # default page title (not "sample pages")
    r"this\s+is\s+an\s+example\s+page",
    r"bike\s+messenger\s+by\s+day",                # sample page body
    r"xyz\s+doohickey\s+company",                   # sample page body
    r"a\s+wordpress\s+commenter",                   # default comment author
    r"hi,\s+this\s+is\s+a\s+comment",
    r"just\s+another\s+wordpress\s+site",          # default tagline (older installs)
    r"suggested\s+text:",                           # unedited privacy policy template

    # Modern Campus snippet scaffolding
    r"select\s+and\s+edit\s+or\s+delete",           # "Content after: select and edit or delete"
]
_LOREM_RE = re.compile("|".join(LOREM_PATTERNS), re.IGNORECASE)


def check_anomalies(url: str, soup, html: str = "") -> list:
    if not soup:
        return []

    findings = []

    body = soup.find("body")
    body_text = body.get_text(separator=" ", strip=True) if body else ""

    # Each anomaly is reported per item (phrase, image, link) rather than as
    # one count per page, so an item that lives in the shared header/footer
    # groups into one site-wide issue instead of inflating every page's count.

    # Placeholder / Lorem ipsum
    matches = _LOREM_RE.findall(body_text)
    if matches:
        counts: dict = {}
        for m in matches:
            k = re.sub(r"\s+", " ", m.lower())
            counts[k] = counts.get(k, 0) + 1
        for phrase, n in counts.items():
            findings.append(_finding("anomalies", "placeholder_copy",
                "error",
                f"Placeholder copy: '{phrase}' ({n} instance{'s' if n > 1 else ''})",
                f"Found: {phrase}"))

    # Images missing alt text (alt="" is valid for decorative images)
    seen_src = set()
    for img in soup.find_all("img"):
        if img.has_attr("alt") or img.get("role") in ("presentation", "none"):
            continue
        src = (img.get("src") or img.get("data-src") or "(no src)")[:120]
        if src in seen_src:
            continue
        seen_src.add(src)
        findings.append(_finding("anomalies", "missing_alt_text",
            "warning", f"Image missing alt attribute: {src}", f"Image: {src}"))

    # Mixed content: an HTTPS page that *loads* something over plain HTTP.
    # Only resources the page pulls in count — an ordinary <a href="http://…">
    # link to another site is navigation, not mixed content.
    if url.startswith("https://"):
        for res_url, what in _mixed_content(soup):
            # Scripts, styles, frames and form posts are blocked or warned on
            # by browsers (features break); images/media are upgraded or shown
            # without the padlock.
            active = what in ("script", "stylesheet", "iframe", "object", "form")
            findings.append(_finding(
                "anomalies",
                "insecure_form" if what == "form" else "mixed_content",
                "error" if active else "warning",
                (f"Form submits over insecure HTTP: {res_url}" if what == "form"
                 else f"Mixed content ({what} loaded over HTTP): {res_url}"),
                f"{what}: {res_url}"))

    # Empty anchor text (no text, no image, no accessible name)
    seen_href = set()
    for a in soup.find_all("a", href=True):
        if a.get_text(strip=True) or a.find(["img", "svg"]) or a.get("aria-label") or a.get("title"):
            continue
        href = a.get("href", "")[:120]
        if href in seen_href:
            continue
        seen_href.add(href)
        findings.append(_finding("anomalies", "empty_anchor",
            "warning", f"Link with no anchor text: {href}", f"Link: {href}"))

    return findings


_CSS_URL = re.compile(r"url\(\s*['\"]?(http://[^'\")\s]+)", re.I)


def _mixed_content(soup) -> list[tuple[str, str]]:
    """(url, kind) for every resource a page loads over plain HTTP."""
    found: dict = {}

    def add(u, kind):
        u = (u or "").strip()
        if u.lower().startswith("http://") and u not in found:
            found[u[:200]] = kind

    for tag in soup.find_all("script", src=True):
        add(tag["src"], "script")
    for tag in soup.find_all("link", href=True):
        rel = " ".join(tag.get("rel") or []).lower()
        if "stylesheet" in rel:
            add(tag["href"], "stylesheet")
        elif any(r in rel for r in ("icon", "preload", "manifest", "modulepreload")):
            add(tag["href"], "resource")
    for tag in soup.find_all(["iframe", "frame", "embed"], src=True):
        add(tag["src"], "iframe")
    for tag in soup.find_all("object", data=True):
        add(tag["data"], "object")
    for tag in soup.find_all(["img", "audio", "video", "source", "track", "input"]):
        add(tag.get("src"), "image" if tag.name in ("img", "input") else "media")
        for part in (tag.get("srcset") or "").split(","):
            add(part.strip().split(" ")[0], "image")
    for tag in soup.find_all("video", poster=True):
        add(tag["poster"], "image")
    for tag in soup.find_all("form", action=True):
        add(tag["action"], "form")
    # Background images etc. in <style> blocks and style="" attributes
    for tag in soup.find_all("style"):
        for u in _CSS_URL.findall(tag.get_text() or ""):
            add(u, "image")
    for tag in soup.find_all(style=True):
        for u in _CSS_URL.findall(tag["style"]):
            add(u, "image")

    return [(u, k) for u, k in found.items()]


# ── Performance ────────────────────────────────────────────────────────────────

def check_performance(url: str, status_code: int,
                       response_time_ms: int,
                       slow_threshold_ms: int = 3000) -> list:
    findings = []

    if status_code is None:
        findings.append(_finding("performance", "no_response",
            "error", "Page did not respond"))
        return findings

    if status_code >= 500:
        findings.append(_finding("performance", f"http_{status_code}",
            "error", f"Server error: HTTP {status_code}"))
    elif status_code >= 400:
        findings.append(_finding("performance", f"http_{status_code}",
            "error", f"Client error: HTTP {status_code}"))
    elif status_code >= 300:
        findings.append(_finding("performance", f"http_{status_code}",
            "notice", f"Redirect: HTTP {status_code}"))

    if response_time_ms is not None:
        if response_time_ms > slow_threshold_ms:
            findings.append(_finding("performance", "slow_response",
                "warning",
                f"Slow response: {response_time_ms}ms",
                f"Threshold: {slow_threshold_ms}ms"))
        # Normal response times are already in the ms column of every row;
        # a separate "info" row per page was just noise.

    return findings
