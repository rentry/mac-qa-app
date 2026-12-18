"""
wcag.py — which WCAG standard axe-core audits against, and how its findings
are labelled.

axe-core tags every rule with the WCAG version/level it belongs to
(wcag2a, wcag21aa, wcag22aa, …), the success criteria it tests (wcag143 =
1.4.3), or "best-practice" for rules that go beyond WCAG. The audit runs only
the rules for the chosen standard, plus best practices if switched on.

Default: WCAG 2.1 Level AA — the technical standard in the DOJ's ADA Title II
rule for state and local governments (28 CFR 35.200).
"""

import re

# key → (label, axe tags). Levels are cumulative: AA includes A.
STANDARDS = {
    "wcag21aa": ("WCAG 2.1 AA (ADA Title II)", ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa"]),
    "wcag22aa": ("WCAG 2.2 AA",                ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22a", "wcag22aa"]),
    "wcag20aa": ("WCAG 2.0 AA (Section 508)",  ["wcag2a", "wcag2aa"]),
    "wcag21a":  ("WCAG 2.1 A",                 ["wcag2a", "wcag21a"]),
}
DEFAULT_STANDARD = "wcag21aa"


def axe_tags(standard: str, best_practices: bool) -> list[str]:
    tags = list(STANDARDS.get(standard, STANDARDS[DEFAULT_STANDARD])[1])
    if best_practices:
        tags.append("best-practice")
    return tags


def label(standard: str) -> str:
    return STANDARDS.get(standard, STANDARDS[DEFAULT_STANDARD])[0]


# Success criterion names (WCAG 2.0 / 2.1 / 2.2, levels A–AAA).
SC_NAMES = {
    "1.1.1": "Non-text Content", "1.2.1": "Audio-only and Video-only (Prerecorded)",
    "1.2.2": "Captions (Prerecorded)", "1.2.3": "Audio Description or Media Alternative (Prerecorded)",
    "1.2.4": "Captions (Live)", "1.2.5": "Audio Description (Prerecorded)",
    "1.3.1": "Info and Relationships", "1.3.2": "Meaningful Sequence",
    "1.3.3": "Sensory Characteristics", "1.3.4": "Orientation",
    "1.3.5": "Identify Input Purpose", "1.4.1": "Use of Color", "1.4.2": "Audio Control",
    "1.4.3": "Contrast (Minimum)", "1.4.4": "Resize Text", "1.4.5": "Images of Text",
    "1.4.6": "Contrast (Enhanced)", "1.4.10": "Reflow", "1.4.11": "Non-text Contrast",
    "1.4.12": "Text Spacing", "1.4.13": "Content on Hover or Focus",
    "2.1.1": "Keyboard", "2.1.2": "No Keyboard Trap", "2.1.4": "Character Key Shortcuts",
    "2.2.1": "Timing Adjustable", "2.2.2": "Pause, Stop, Hide", "2.2.4": "Interruptions",
    "2.3.1": "Three Flashes or Below Threshold", "2.4.1": "Bypass Blocks",
    "2.4.2": "Page Titled", "2.4.3": "Focus Order", "2.4.4": "Link Purpose (In Context)",
    "2.4.5": "Multiple Ways", "2.4.6": "Headings and Labels", "2.4.7": "Focus Visible",
    "2.4.9": "Link Purpose (Link Only)", "2.4.11": "Focus Not Obscured (Minimum)",
    "2.5.1": "Pointer Gestures", "2.5.2": "Pointer Cancellation", "2.5.3": "Label in Name",
    "2.5.4": "Motion Actuation", "2.5.7": "Dragging Movements", "2.5.8": "Target Size (Minimum)",
    "3.1.1": "Language of Page", "3.1.2": "Language of Parts", "3.2.1": "On Focus",
    "3.2.2": "On Input", "3.2.3": "Consistent Navigation", "3.2.4": "Consistent Identification",
    "3.2.5": "Change on Request", "3.2.6": "Consistent Help", "3.3.1": "Error Identification",
    "3.3.2": "Labels or Instructions", "3.3.3": "Error Suggestion",
    "3.3.4": "Error Prevention (Legal, Financial, Data)", "3.3.7": "Redundant Entry",
    "3.3.8": "Accessible Authentication (Minimum)", "4.1.1": "Parsing",
    "4.1.2": "Name, Role, Value", "4.1.3": "Status Messages",
}

_SC_TAG = re.compile(r"^wcag(\d)(\d)(\d{1,2})$")
_LEVEL_TAGS = {
    "wcag2a": "A", "wcag21a": "A", "wcag22a": "A",
    "wcag2aa": "AA", "wcag21aa": "AA", "wcag22aa": "AA",
    "wcag2aaa": "AAA", "wcag21aaa": "AAA", "wcag22aaa": "AAA",
}


def describe(tags: list[str]) -> dict:
    """
    From an axe rule's tags:
      kind     — "wcag" or "best-practice"
      level    — "A" / "AA" / "AAA" / ""
      criteria — ["1.4.3", …]
      label    — "1.4.3 Contrast (Minimum) · AA" or "Best practice"
    """
    tags = tags or []
    criteria = []
    for t in tags:
        m = _SC_TAG.match(t)
        if m:
            criteria.append(f"{m.group(1)}.{m.group(2)}.{int(m.group(3))}")
    levels = [_LEVEL_TAGS[t] for t in tags if t in _LEVEL_TAGS]
    level = min(levels, key=len) if levels else ""   # A before AA before AAA

    if not levels and "best-practice" in tags:
        return {"kind": "best-practice", "level": "", "criteria": [], "label": "Best practice"}

    names = [f"{c} {SC_NAMES[c]}" if c in SC_NAMES else c for c in criteria]
    text = "; ".join(names) if names else "WCAG"
    return {"kind": "wcag", "level": level, "criteria": criteria,
            "label": f"{text} · {level}" if level else text}
