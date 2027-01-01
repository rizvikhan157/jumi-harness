"""Web Design Reviewer: static, in-app review of user-provided HTML.

Original Jumi code behind the bundled `web-design-reviewer` skill (whose
text is adapted from github/awesome-copilot, MIT, Copyright GitHub, Inc.,
commit ea868734db309b254d2aad21a2e6bc04b71f2304 - see THIRD_PARTY_NOTICES.md
Appendix 6). The upstream skill drives a live browser through an external
browser-automation server fetched over the network at run time (an unpinned
network download). Nothing of that is seated here: no browser, no render,
no network, no download.

What this module honestly does: deterministic static checks over HTML text
the user provides in-app (pasted or read from the confined notes folder by
the agent). What it honestly does NOT do: render the page, measure layout,
capture screenshots or judge pixels. Those are reported as unavailable and
never scored - there is no invented visual score, only the factual count of
static checks that ran and passed.

Checks (all bounded, pure): document lang, responsive viewport meta, image
alt text, form input labels, link text, heading order, font-family count.
"""

from __future__ import annotations

import hashlib
import re
from html.parser import HTMLParser
from typing import Any

from .security import PermissionDenied

MAX_HTML_CHARS = 200_000
MAX_REPORT_CHARS = 6000
MAX_AUDITING_ROWS = 64

_UNAVAILABLE = (
    "live_browser_render",
    "screenshot_pixel_analysis",
    "responsive_viewport_screenshots",
)
_GENERIC_FONTS = frozenset({
    "inherit", "initial", "unset", "revert", "serif", "sans-serif",
    "monospace", "cursive", "fantasy", "system-ui", "-apple-system",
    "ui-serif", "ui-sans-serif", "ui-monospace", "ui-rounded",
})
_FONT_FAMILY_RE = re.compile(r"font-family\s*:\s*([^;}\"']+)", re.IGNORECASE)
_UNLABELLED_INPUT_TYPES = frozenset({"hidden", "submit", "button", "reset", "image"})


class _Collector(HTMLParser):
    """Collect only the facts the static checks need; never executes anything."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.html_lang = ""
        self.metas: list[dict[str, str]] = []
        self.images: list[dict[str, str]] = []
        self.label_targets: set[str] = set()
        self.inputs: list[dict[str, str]] = []
        self.anchors: list[tuple[dict[str, str], str]] = []
        self.headings: list[int] = []
        self.style_chunks: list[str] = []
        self._in_style = False
        self._anchor: dict[str, str] | None = None
        self._anchor_text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list) -> None:
        tag = tag.lower()
        table = {str(k).lower(): (v if isinstance(v, str) else "") for k, v in attrs}
        if table.get("style"):
            self.style_chunks.append(table["style"])
        if tag == "html":
            self.html_lang = table.get("lang", "").strip()
        elif tag == "meta":
            self.metas.append(table)
        elif tag == "img":
            self.images.append(table)
        elif tag == "label":
            target = table.get("for", "").strip()
            if target:
                self.label_targets.add(target)
        elif tag == "input":
            self.inputs.append(table)
        elif tag == "a":
            self._anchor = table
            self._anchor_text = []
        elif tag == "style":
            self._in_style = True
        elif len(tag) == 2 and tag[0] == "h" and tag[1].isdigit():
            self.headings.append(int(tag[1]))

    def handle_data(self, data: str) -> None:
        if self._in_style:
            self.style_chunks.append(data)
        if self._anchor is not None:
            self._anchor_text.append(data)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag == "style":
            self._in_style = False
        elif tag == "a" and self._anchor is not None:
            self.anchors.append((self._anchor, " ".join("".join(self._anchor_text).split())))
            self._anchor = None
            self._anchor_text = []


def _check(check_id: str, status: str, detail: str, fix: str = "") -> dict[str, str]:
    return {"id": check_id, "status": status, "detail": detail, "fix": fix}


def _font_families(chunks: list[str]) -> list[str]:
    seen: list[str] = []
    for chunk in chunks:
        for match in _FONT_FAMILY_RE.finditer(chunk):
            for raw_name in match.group(1).split(","):
                name = " ".join(raw_name.split()).strip().strip("\"'").lower()
                if not name or name in _GENERIC_FONTS or name.startswith("var("):
                    continue
                if name not in seen:
                    seen.append(name)
    return seen


def review_html(html: Any) -> dict[str, Any]:
    """Run the deterministic static checks. Fail-closed on bad input."""
    if not isinstance(html, str):
        raise PermissionDenied("html must be text")
    if "\x00" in html:
        raise PermissionDenied("html contains a NUL character")
    if not html.strip():
        raise PermissionDenied("html is empty")
    if len(html) > MAX_HTML_CHARS:
        raise PermissionDenied("html exceeds the review size limit")

    collector = _Collector()
    try:
        collector.feed(html)
        collector.close()
    except Exception:  # noqa: BLE001 - malformed markup still fails closed
        raise PermissionDenied("html could not be parsed") from None

    checks: list[dict[str, str]] = []

    if collector.html_lang:
        checks.append(_check("doc_lang", "pass", '<html lang="%s"> present.' % collector.html_lang[:24]))
    else:
        checks.append(_check(
            "doc_lang", "fail",
            "The <html> element has no lang attribute.",
            'Add lang="en" (or the page language) to the <html> element.',
        ))

    viewport_ok = False
    for meta in collector.metas:
        if meta.get("name", "").strip().lower() == "viewport":
            if "width=device-width" in meta.get("content", "").lower().replace(" ", ""):
                viewport_ok = True
                break
    if viewport_ok:
        checks.append(_check("viewport_meta", "pass", "Responsive viewport meta is present."))
    else:
        checks.append(_check(
            "viewport_meta", "fail",
            "No responsive viewport meta (width=device-width) was found.",
            'Add <meta name="viewport" content="width=device-width, initial-scale=1"> inside <head>.',
        ))

    missing_alt = [img for img in collector.images if "alt" not in img]
    if not collector.images:
        checks.append(_check("img_alt", "pass", "No <img> elements to check."))
    elif missing_alt:
        checks.append(_check(
            "img_alt", "fail",
            "%d of %d <img> element(s) have no alt attribute."
            % (len(missing_alt), len(collector.images)),
            'Add alt="short description" to each <img>, or alt="" when the image is purely decorative.',
        ))
    else:
        checks.append(_check("img_alt", "pass", "Every <img> carries an alt attribute."))

    unlabelled = []
    for field in collector.inputs:
        if field.get("type", "text").strip().lower() in _UNLABELLED_INPUT_TYPES:
            continue
        if field.get("aria-label", "").strip() or field.get("aria-labelledby", "").strip():
            continue
        field_id = field.get("id", "").strip()
        if field_id and field_id in collector.label_targets:
            continue
        unlabelled.append(field)
    if not unlabelled:
        checks.append(_check("form_labels", "pass", "Every form input has a label."))
    else:
        checks.append(_check(
            "form_labels", "fail",
            "%d form input(s) have no label or aria-label." % len(unlabelled),
            'Give each input an id and a matching <label for="...">, or an aria-label="...".',
        ))

    empty_links = [
        (attrs, text) for attrs, text in collector.anchors
        if attrs.get("href", "").strip()
        and not text
        and not attrs.get("aria-label", "").strip()
        and not attrs.get("title", "").strip()
    ]
    if not empty_links:
        checks.append(_check("link_text", "pass", "Every link has readable text."))
    else:
        checks.append(_check(
            "link_text", "fail",
            "%d link(s) have no readable text." % len(empty_links),
            'Add visible link text or aria-label="..." (icon-only links still need a name).',
        ))

    if not collector.headings:
        checks.append(_check("heading_order", "pass", "No heading elements to check."))
    elif collector.headings[0] != 1:
        checks.append(_check(
            "heading_order", "fail",
            "The first heading is h%d, not h1." % collector.headings[0],
            "Start the page with one <h1> and keep levels sequential.",
        ))
    else:
        jump = None
        previous = collector.headings[0]
        for level in collector.headings[1:]:
            if level > previous + 1:
                jump = (previous, level)
                break
            previous = level
        if jump is not None:
            checks.append(_check(
                "heading_order", "fail",
                "Heading level jumps from h%d to h%d." % jump,
                "Do not skip heading levels; use the next level down in order.",
            ))
        else:
            checks.append(_check("heading_order", "pass", "Heading levels start at h1 and do not skip."))

    families = _font_families(collector.style_chunks)
    if len(families) > 2:
        checks.append(_check(
            "font_families", "fail",
            "%d font families in CSS (%s)." % (len(families), ", ".join(families[:5])),
            "Limit the page to two font families (one for headings, one for body text).",
        ))
    else:
        checks.append(_check(
            "font_families", "pass",
            "%d font famil%s in CSS." % (len(families), "y" if len(families) == 1 else "ies"),
        ))

    passed = sum(1 for row in checks if row["status"] == "pass")
    failed = len(checks) - passed
    return {
        "basis": "static_checks_only",
        "render_checked": False,
        "render": "unavailable",
        "unavailable": list(_UNAVAILABLE),
        "chars": len(html),
        "checked": len(checks),
        "passed": passed,
        "failed": failed,
        "checks": checks,
    }


def format_report(result: dict[str, Any]) -> str:
    """Bounded plain-text report. No visual score is ever claimed."""
    lines = [
        "Web design review (static HTML checks only; live browser render is "
        "unavailable on this device, so layout and screenshot quality are "
        "not checked and not scored).",
        "HTML: %d chars. Static checks run: %d - %d passed, %d failed."
        % (int(result.get("chars", 0)), int(result.get("checked", 0)),
           int(result.get("passed", 0)), int(result.get("failed", 0))),
    ]
    for row in result.get("checks", []):
        line = "%s %s: %s" % (row["status"].upper(), row["id"], row["detail"])
        if row.get("fix"):
            line += " Fix: " + row["fix"]
        lines.append(line)
    lines.append(
        "Not checked (unavailable, not scored): live browser render, "
        "screenshot pixel analysis, responsive viewport screenshots."
    )
    report = "\n".join(lines)
    if len(report) > MAX_REPORT_CHARS:
        report = report[:MAX_REPORT_CHARS - 32].rstrip() + "\n(report truncated)"
    return report


class WebDesignReviewer:
    """Tool handler object: static review of user-provided HTML text.

    Registered as the gated `web_design_review_html` tool only when the host
    wires it (bridge). `review` is deterministic, so the registry verifier
    can independently re-derive the exact payload from the args.
    """

    def __init__(self) -> None:
        self._audit: list[dict[str, Any]] = []

    def audit(self) -> list[dict[str, Any]]:
        return [dict(row) for row in self._audit]

    def review(self, html: str) -> str:
        result = review_html(html)
        report = format_report(result)
        self._audit.append({
            "chars": result["chars"],
            "sha256": hashlib.sha256(html.encode("utf-8", errors="ignore")).hexdigest()[:12],
            "checked": result["checked"],
            "passed": result["passed"],
            "failed": result["failed"],
            "render_checked": False,
        })
        if len(self._audit) > MAX_AUDITING_ROWS:
            del self._audit[0]
        return report
