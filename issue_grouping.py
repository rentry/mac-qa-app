"""
issue_grouping.py — collapse issues that repeat across pages.

A problem in a shared header, footer, or page template shows up on every page
that uses it. Listing it once per page buries the page-specific findings, so
after an audit every finding gets a *signature* (what the issue is, ignoring
which page it was found on). Signatures found on enough pages become a single
"repeated issue" with the list of affected pages.

Scopes assigned to each finding:
  page      — specific to this page (or below the repeat threshold)
  section   — repeated, and every affected page sits in one URL section
              (e.g. all under /events/) → likely that section's template
  sitewide  — on ≥ SITEWIDE_FRACTION of audited pages → likely the global
              header/footer/layout
  repeated  — repeated across pages that don't share one section
"""

import hashlib
import re
from urllib.parse import urlparse

SITEWIDE_FRACTION = 0.8

# Per-page measurements that happen to share wording should never be merged.
NEVER_GROUP_CODES = {
    "reading_level", "thin_content", "no_content",
    "slow_response", "response_time", "redirected",
}

_COUNT_RE = re.compile(r"\s*\(\d+ instances?\)")


def signature(row: dict) -> str | None:
    """
    Return a stable key describing *what* the issue is, independent of the
    page it was found on. None means "never group this".
    """
    source = row.get("source") or ""
    code   = row.get("issue_code") or ""
    if not source or row.get("issue_type") in ("", "none"):
        return None
    if code in NEVER_GROUP_CODES:
        return None

    if source == "axe":
        # Same rule on the same element markup = same issue. axe's CSS
        # selectors aren't stable across pages (they shift when a page has
        # extra elements), so the element HTML is the better key.
        el = row.get("_html") or row.get("issue_selector", "")
        parts = (source, code, el)
    elif source == "anomalies":
        # Message includes a per-page count ("2 instances"); the detail
        # holds what was actually found (phrases, image srcs, hrefs).
        parts = (source, code, row.get("issue_context", ""))
    elif source == "broken_links":
        # The message holds the target URL; the link text can vary.
        parts = (source, code, row.get("issue_message", ""))
    else:
        parts = (source, code, row.get("issue_message", ""))
    return "\x1f".join(parts)


def _group_id(sig: str) -> str:
    return "G" + hashlib.sha1(sig.encode("utf-8")).hexdigest()[:8].upper()


def section_of(url: str) -> str:
    """First path segment, used as a rough 'template' bucket."""
    path = urlparse(url).path.strip("/")
    return "/" + path.split("/")[0] + "/" if path else "/"


def group_rows(rows: list[dict], total_pages: int,
               min_pages: int = 3) -> tuple[list[dict], list[dict]]:
    """
    Annotate `rows` in place with scope / group_id / pages_affected /
    scope_label, and return (rows, groups).

    `groups` has one dict per repeated issue, sorted most-widespread first.
    """
    # Never require more pages than exist; never group a single page.
    effective_min = max(2, min(min_pages, total_pages))

    # Pages per section, so section-level repeats can say "5 of 5 pages".
    pages_all = list(dict.fromkeys(r["url"] for r in rows))
    section_sizes: dict = {}
    for u in pages_all:
        section_sizes[section_of(u)] = section_sizes.get(section_of(u), 0) + 1

    by_sig: dict = {}
    for r in rows:
        sig = signature(r)
        r["_sig"] = sig
        if sig:
            by_sig.setdefault(sig, []).append(r)

    groups = []
    for sig, members in by_sig.items():
        urls = list(dict.fromkeys(m["url"] for m in members))
        forced = any(m.get("_force_group") for m in members)
        if len(urls) < (2 if forced else effective_min):
            continue

        n = len(urls)
        sections = {section_of(u) for u in urls}
        if forced:
            scope = "repeated"
            label = f"Shared by {n} pages"
        elif total_pages >= 3 and n >= SITEWIDE_FRACTION * total_pages:
            scope = "sitewide"
            label = (f"Site-wide: {n} of {total_pages} pages "
                     f"(likely global header, footer, or layout)")
        elif len(sections) == 1 and next(iter(sections)) != "/":
            sec = next(iter(sections))
            scope = "section"
            label = (f"Section template {sec}*: {n} of "
                     f"{section_sizes.get(sec, n)} pages in that section")
        else:
            scope = "repeated"
            label = f"Repeated on {n} of {total_pages} pages"

        gid = _group_id(sig)
        first = members[0]
        message = first.get("issue_message", "")
        if first.get("source") == "anomalies":
            message = _COUNT_RE.sub("", message)

        for m in members:
            m["scope"] = scope
            m["group_id"] = gid
            m["pages_affected"] = n
            m["scope_label"] = label

        groups.append({
            "group_id":       gid,
            "scope":          scope,
            "scope_label":    label,
            "pages_affected": n,
            "pct_of_pages":   round(100 * n / total_pages) if total_pages else 0,
            "source":         first.get("source", ""),
            "issue_type":     _worst(m.get("issue_type") for m in members),
            "issue_code":     first.get("issue_code", ""),
            "wcag":           first.get("wcag", ""),
            "axe_kind":       first.get("axe_kind", ""),
            "issue_message":  message,
            "issue_selector": first.get("issue_selector", ""),
            "issue_context":  first.get("issue_context", ""),
            "example_url":    urls[0],
            "affected_urls":  urls,
        })

    for r in rows:
        r.pop("_sig", None)
        r.pop("_force_group", None)
        r.pop("_html", None)
        r.setdefault("scope", "page" if r.get("issue_type") not in ("", "none") else "")
        r.setdefault("group_id", "")
        r.setdefault("pages_affected", 1 if r.get("scope") == "page" else "")
        r.setdefault("scope_label", "")

    scope_rank = {"sitewide": 0, "section": 1, "repeated": 2}
    sev_rank = {"error": 0, "warning": 1, "notice": 2}
    groups.sort(key=lambda g: (scope_rank.get(g["scope"], 9),
                               sev_rank.get(g["issue_type"], 9),
                               -g["pages_affected"], g["source"]))
    return rows, groups


def _worst(types) -> str:
    order = ["error", "warning", "notice", "info"]
    types = [t for t in types if t]
    for t in order:
        if t in types:
            return t
    return types[0] if types else ""
