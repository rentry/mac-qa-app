"""
qa_checks.py — Additional QA checks for the audit server.

Each check receives a URL + pre-fetched BeautifulSoup/HTML and returns
a list of finding dicts with keys: check, severity, message, detail.

Severities: error | warning | notice | info
"""

import re
import time
from urllib.parse import urljoin, urlparse

# ── Readability — pure Python, no external dependency ────────────────────────
import re as _re

def _count_syllables(word):
    word = word.lower().strip('.,!?;:\'"- ')
    if not word:
        return 1
    word = _re.sub(r'e$', '', word)
    count = len(_re.findall(r'[aeiouy]+', word))
    return max(1, count)

def _flesch_kincaid_grade(text):
    sentences = max(1, len(_re.split(r'[.!?]+', text.strip())))
    words = _re.findall(r"[a-zA-Z']+", text)
    if not words:
        return 0.0
    syllables = sum(_count_syllables(w) for w in words)
    w, s, sy = len(words), sentences, syllables
    return round(0.39 * (w / s) + 11.8 * (sy / w) - 15.59, 1)

def _flesch_reading_ease(text):
    sentences = max(1, len(_re.split(r'[.!?]+', text.strip())))
    words = _re.findall(r"[a-zA-Z']+", text)
    if not words:
        return 0.0
    syllables = sum(_count_syllables(w) for w in words)
    w, s, sy = len(words), sentences, syllables
    return round(206.835 - 1.015 * (w / s) - 84.6 * (sy / w), 1)

TEXTSTAT_OK = True  # always available now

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
    return _session


def _finding(check: str, severity: str, message: str, detail: str = "") -> dict:
    return {"check": check, "severity": severity, "message": message, "detail": detail}


# ── Fetch page HTML ────────────────────────────────────────────────────────────

def fetch_page(url: str, timeout: int = 20):
    """
    Fetch a page and return (status_code, response_time_ms, soup, raw_html).
    Returns (None, None, None, None) on error.
    """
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


# ── Individual checks ──────────────────────────────────────────────────────────

def check_broken_links(url: str, soup, base_url: str,
                       check_external: bool = False,
                       visited_urls: set = None) -> list:
    """Check all <a href> links on the page for broken status."""
    if not soup or not REQUESTS_OK:
        return []

    findings = []
    seen = set()
    session = _get_session()

    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if not href or href.startswith(("#", "mailto:", "tel:", "javascript:")):
            continue

        abs_url = urljoin(url, href)
        parsed = urlparse(abs_url)
        if parsed.scheme not in ("http", "https"):
            continue

        # Deduplicate within this page
        norm = abs_url.split("#")[0]
        if norm in seen:
            continue
        seen.add(norm)

        is_internal = (
            parsed.netloc.lower().lstrip("www.") ==
            urlparse(base_url).netloc.lower().lstrip("www.")
        )

        # Skip external if not requested
        if not is_internal and not check_external:
            continue

        # Skip already-confirmed-live internal pages
        if is_internal and visited_urls and norm in visited_urls:
            continue

        try:
            resp = session.head(abs_url, timeout=10, allow_redirects=True)
            # Some servers reject HEAD; fall back to GET
            if resp.status_code in (405, 501):
                resp = session.get(abs_url, timeout=10, allow_redirects=True, stream=True)
                resp.close()
            code = resp.status_code
            if code >= 400:
                link_text = (a.get_text(strip=True) or href)[:80]
                findings.append(_finding(
                    "broken_links",
                    "error" if code >= 400 else "warning",
                    f"Broken link ({code}): {abs_url}",
                    f'Link text: "{link_text}"'
                ))
        except Exception as e:
            findings.append(_finding(
                "broken_links", "warning",
                f"Link unreachable: {abs_url}",
                str(e)[:120]
            ))

    return findings


def check_seo_metadata(url: str, soup, all_titles: dict, all_descs: dict) -> list:
    """Check title, meta description, H1, canonical, Open Graph tags."""
    if not soup:
        return []

    findings = []

    # ── Title ──
    title_tag = soup.find("title")
    title_text = title_tag.get_text(strip=True) if title_tag else ""
    if not title_text:
        findings.append(_finding("seo_metadata", "error", "Missing page title", ""))
    elif len(title_text) < 10:
        findings.append(_finding("seo_metadata", "warning",
            f"Page title too short ({len(title_text)} chars): '{title_text}'", ""))
    elif len(title_text) > 70:
        findings.append(_finding("seo_metadata", "warning",
            f"Page title too long ({len(title_text)} chars): '{title_text[:60]}...'", ""))

    # Duplicate title detection (all_titles is shared across pages)
    if title_text:
        if title_text in all_titles:
            findings.append(_finding("seo_metadata", "warning",
                f"Duplicate page title: '{title_text}'",
                f"Also used on: {all_titles[title_text]}"))
        else:
            all_titles[title_text] = url

    # ── Meta description ──
    desc_tag = soup.find("meta", attrs={"name": re.compile(r"^description$", re.I)})
    desc_text = (desc_tag.get("content") or "").strip() if desc_tag else ""
    if not desc_text:
        findings.append(_finding("seo_metadata", "warning", "Missing meta description", ""))
    elif len(desc_text) < 50:
        findings.append(_finding("seo_metadata", "notice",
            f"Meta description short ({len(desc_text)} chars)", desc_text[:120]))
    elif len(desc_text) > 160:
        findings.append(_finding("seo_metadata", "notice",
            f"Meta description long ({len(desc_text)} chars)", desc_text[:120] + "..."))

    if desc_text:
        if desc_text in all_descs:
            findings.append(_finding("seo_metadata", "warning",
                "Duplicate meta description",
                f"Also used on: {all_descs[desc_text]}"))
        else:
            all_descs[desc_text] = url

    # ── H1 ──
    h1s = soup.find_all("h1")
    if not h1s:
        findings.append(_finding("seo_metadata", "error", "Missing H1 tag", ""))
    elif len(h1s) > 1:
        h1_texts = [h.get_text(strip=True)[:60] for h in h1s]
        findings.append(_finding("seo_metadata", "warning",
            f"Multiple H1 tags ({len(h1s)})",
            " | ".join(h1_texts)))

    # ── Canonical ──
    canonical = soup.find("link", rel=re.compile(r"canonical", re.I))
    if not canonical:
        findings.append(_finding("seo_metadata", "notice",
            "No canonical tag found", ""))

    # ── Open Graph ──
    og_title = soup.find("meta", property="og:title")
    og_desc  = soup.find("meta", property="og:description")
    og_image = soup.find("meta", property="og:image")
    missing_og = [t for t, tag in [("og:title", og_title),
                                    ("og:description", og_desc),
                                    ("og:image", og_image)] if not tag]
    if missing_og:
        findings.append(_finding("seo_metadata", "notice",
            f"Missing Open Graph tags: {', '.join(missing_og)}", ""))

    return findings


def check_content_quality(url: str, soup,
                           thin_threshold: int = 50) -> list:
    """Check reading grade level and thin/missing content."""
    if not soup:
        return []

    findings = []

    # Extract main body text — strip nav, header, footer, scripts
    for tag in soup(["script", "style", "nav", "header", "footer",
                     "noscript", "aside", "form"]):
        tag.decompose()

    body = soup.find("body")
    text = body.get_text(separator=" ", strip=True) if body else ""
    text = re.sub(r"\s+", " ", text).strip()
    word_count = len(text.split()) if text else 0

    # ── Thin / missing content ──
    if word_count == 0:
        findings.append(_finding("content_quality", "error",
            "Page appears to have no body content", ""))
    elif word_count < thin_threshold:
        findings.append(_finding("content_quality", "warning",
            f"Thin content — only {word_count} words on page",
            f"Threshold: {thin_threshold} words"))

    # ── Reading grade level ──
    if TEXTSTAT_OK and word_count >= 20:
        try:
            grade = _flesch_kincaid_grade(text)
            ease  = _flesch_reading_ease(text)

            # Grade level label
            if grade <= 6:
                label = "Elementary"
            elif grade <= 8:
                label = "Middle school"
            elif grade <= 12:
                label = "High school"
            elif grade <= 16:
                label = "College"
            else:
                label = "Post-graduate"

            severity = "notice"
            if grade > 14:
                severity = "warning"

            findings.append(_finding("content_quality", severity,
                f"Reading level: Grade {grade:.1f} ({label})",
                f"Flesch ease score: {ease:.1f} | Word count: {word_count}"))
        except Exception:
            pass

    return findings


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
]
_LOREM_RE = re.compile("|".join(LOREM_PATTERNS), re.IGNORECASE)


def check_anomalies(url: str, soup, html: str = "") -> list:
    """Check for placeholder copy, mixed content, and other anomalies."""
    if not soup:
        return []

    findings = []

    # ── Placeholder / Lorem ipsum ──
    body = soup.find("body")
    body_text = body.get_text(separator=" ", strip=True) if body else ""
    matches = _LOREM_RE.findall(body_text)
    if matches:
        unique = list(dict.fromkeys(m.lower() for m in matches))
        findings.append(_finding("anomalies", "error",
            f"Placeholder copy detected ({len(matches)} instance{'s' if len(matches)>1 else ''})",
            f"Found: {', '.join(unique[:5])}"))

    # ── Images missing alt text ──
    imgs_no_alt = [
        img.get("src", "")[:80]
        for img in soup.find_all("img")
        if not img.get("alt") and not img.get("role") == "presentation"
    ]
    if imgs_no_alt:
        findings.append(_finding("anomalies", "warning",
            f"{len(imgs_no_alt)} image{'s' if len(imgs_no_alt)>1 else ''} missing alt text",
            "; ".join(imgs_no_alt[:3]) + ("..." if len(imgs_no_alt) > 3 else "")))

    # ── Mixed content (HTTP resources on HTTPS page) ──
    if url.startswith("https://") and html:
        mixed = re.findall(r'(?:src|href|action)=["\']http://[^"\']+', html)
        if mixed:
            findings.append(_finding("anomalies", "warning",
                f"Mixed content: {len(mixed)} HTTP resource{'s' if len(mixed)>1 else ''} on HTTPS page",
                "; ".join(m[:80] for m in mixed[:3])))

    # ── Empty or suspiciously short anchor text ──
    empty_links = [
        a.get("href", "")[:60]
        for a in soup.find_all("a", href=True)
        if not a.get_text(strip=True) and not a.find("img")
    ]
    if empty_links:
        findings.append(_finding("anomalies", "warning",
            f"{len(empty_links)} link{'s' if len(empty_links)>1 else ''} with no anchor text",
            "; ".join(empty_links[:3])))

    return findings


def check_performance(url: str, status_code: int,
                       response_time_ms: int,
                       slow_threshold_ms: int = 3000) -> list:
    """Check response time and HTTP status."""
    findings = []

    if status_code is None:
        findings.append(_finding("performance", "error",
            "Page did not respond", ""))
        return findings

    if status_code >= 500:
        findings.append(_finding("performance", "error",
            f"Server error: HTTP {status_code}", ""))
    elif status_code >= 400:
        findings.append(_finding("performance", "error",
            f"Client error: HTTP {status_code}", ""))
    elif status_code >= 300:
        findings.append(_finding("performance", "notice",
            f"Redirect: HTTP {status_code}", ""))

    if response_time_ms is not None:
        if response_time_ms > slow_threshold_ms:
            findings.append(_finding("performance", "warning",
                f"Slow response: {response_time_ms}ms",
                f"Threshold: {slow_threshold_ms}ms"))
        else:
            findings.append(_finding("performance", "info",
                f"Response time: {response_time_ms}ms", ""))

    return findings
