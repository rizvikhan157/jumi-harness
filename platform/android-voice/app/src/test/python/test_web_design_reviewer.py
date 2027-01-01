"""Web Design Reviewer skill tests (1 Jan 2027).

Task: seat the previously deferred Web Design Reviewer skill into the
existing bundled-skills system (lazy load, off toggle, rollback, catalog
confirm), preserving its MIT license + GitHub, Inc. attribution. Score and
fixes come only from user-provided HTML/screenshot/files in-app; live
browser render is honest unavailable (never a fake score). MOCK-FIXTURE
tests only: no network, no browser, no render, no Playwright.
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2] / "main" / "python"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from jumi_runtime.orchestrator import Orchestrator  # noqa: E402
from jumi_runtime.policy import ALLOW, ROUTINE, ToolPolicyTable  # noqa: E402
from jumi_runtime.security import PermissionDenied, Status  # noqa: E402
from jumi_runtime.skill_bundles import (  # noqa: E402
    NETWORK_TOOLS,
    SkillBundleLibrary,
)
from jumi_runtime.skill_manifest import (  # noqa: E402
    SkillManifestGate,
    required_permission_for,
)
from jumi_runtime.skills import SkillRegistry  # noqa: E402
from jumi_runtime.tool_registry import build_typed_registry  # noqa: E402
from jumi_runtime.web_design_review import (  # noqa: E402
    MAX_HTML_CHARS,
    WebDesignReviewer,
    review_html,
)

COMMIT = "ea868734db309b254d2aad21a2e6bc04b71f2304"
BODY_MARKER = "What changed from the upstream skill"

GOOD_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Fixture page</title>
<style>
body { font-family: "Inter", sans-serif; }
h1 { font-family: Georgia, serif; }
</style>
</head>
<body>
<h1>Hello</h1>
<h2>Section</h2>
<img src="cat.png" alt="A cat on a chair">
<label for="email">Email</label><input id="email" type="email">
<a href="https://example.com/">Read more</a>
</body>
</html>
"""

BAD_HTML = """<!doctype html>
<html>
<head>
<meta charset="utf-8">
<title>Broken fixture</title>
<style>
body { font-family: Inter, sans-serif; }
h1 { font-family: Georgia, serif; }
p { font-family: "Comic Sans MS", cursive; font-family: Roboto, sans-serif; }
</style>
</head>
<body>
<h2>Starts at h2</h2>
<h4>Skipped a level</h4>
<img src="a.png">
<img src="b.png" alt="">
<input id="name" type="text">
<input type="hidden" name="csrf">
<a href="https://example.com/"></a>
<a href="https://example.com/b" aria-label="Named link"></a>
</body>
</html>
"""


# ---------------------------------------------------------------------
# Bundled-skill lifecycle: lazy load, off toggle, rollback, catalog-confirm
# ---------------------------------------------------------------------


def test_bundle_is_seated_with_license_and_attribution():
    lib = SkillBundleLibrary()
    entry = lib.get("web-design-reviewer")
    assert entry is not None
    assert entry["kind"] == "bundled" and entry["enabled"] is True
    assert entry["license"] == "MIT"
    assert entry["source_commit"] == COMMIT
    assert COMMIT in entry["source_url"]
    assert "GitHub, Inc." in entry["copyright"]
    assert entry["adaptation"] == "adapted"
    assert entry["tools"] == ["web_design_review_html"]
    assert entry["tools"][0] not in NETWORK_TOOLS
    assert lib.load("web-design-reviewer")["ok"] is True


def test_bundle_text_is_phone_only_and_never_claims_a_render():
    body = SkillBundleLibrary().load("web-design-reviewer")["body"]
    assert BODY_MARKER in body
    low = body.lower()
    for forbidden in ("npx", "@playwright/mcp", "browser_navigate", "mcpServers"):
        assert forbidden.lower() not in low, forbidden
    assert "not seated" in low  # the Playwright MCP download is explicitly out
    assert "live browser render: unavailable" in low
    assert "no visual score" in low or "not scored" in low
    assert "web_design_review_html" in body


def test_bundle_lazy_loads_and_matches_design_review_queries():
    lib = SkillBundleLibrary()
    index = lib.index()
    row = next(r for r in index if r["name"] == "web-design-reviewer")
    assert BODY_MARKER not in str(index)
    assert "static design checks" in row["description"].lower() or "review" in row["description"].lower()
    block = lib.prompt_block()
    assert "web-design-reviewer:" in block and BODY_MARKER not in block
    assert lib.match("review website design") == ["web-design-reviewer"]
    assert lib.match("plain unrelated question about cats") == []
    ctx = lib.context("check the UI for design problems")
    assert "web-design-reviewer" in ctx["loaded"]
    assert BODY_MARKER in ctx["text"]


def test_off_toggle_hides_and_gate_denies():
    registry = SkillRegistry(["web_design_review_html", "word_count"])
    with tempfile.TemporaryDirectory() as tmp:
        lib = SkillBundleLibrary(
            store_path=Path(tmp) / "skills.json",
            registry=registry,
            allowed_tools=["web_design_review_html", "word_count"],
        )
        gate = SkillManifestGate(registry)
        entry = lib.get("web-design-reviewer")
        assert entry is not None
        assert gate.decide("web_design_reviewer", "web_design_review_html").allowed is True

        off = lib.set_enabled("web-design-reviewer", False)
        assert off["ok"] is True and off["skill"]["enabled"] is False
        assert "web-design-reviewer" not in [r["name"] for r in lib.index() if r["enabled"]]
        assert "web-design-reviewer" not in lib.prompt_block()
        assert lib.match("review website design") == []
        assert lib.load("web-design-reviewer")["reason"] == "skill_disabled"
        denied = gate.decide("web_design_reviewer", "web_design_review_html")
        assert denied.allowed is False and denied.reason_code == "skill_disabled"

        # Persisted across a fresh library over the same store.
        reopened = SkillBundleLibrary(
            store_path=Path(tmp) / "skills.json",
            registry=registry,
            allowed_tools=["web_design_review_html", "word_count"],
        )
        assert reopened.get("web-design-reviewer")["enabled"] is False

        on = reopened.set_enabled("web-design-reviewer", True)
        assert on["ok"] is True
        gate2 = SkillManifestGate(registry)
        assert gate2.decide("web_design_reviewer", "web_design_review_html").allowed is True


def test_version_update_and_rollback_restore_working_bundle():
    with tempfile.TemporaryDirectory() as tmp:
        store = Path(tmp) / "skills.json"
        lib = SkillBundleLibrary(store_path=store)
        original = lib.load("web-design-reviewer")
        updated_text = (
            original["body"].replace("1.0.0", "1.1.0")
        )
        current = lib.get("web-design-reviewer")
        assert current["version"] == "1.0.0"

        # A valid update (same frontmatter name, new text + version) replaces it.
        fresh_text = (
            "---\nname: web-design-reviewer\ndescription: " + current["description"] +
            "\nlicense: MIT\nallowed-tools: web_design_review_html\nmetadata:\n"
            "  version: 1.1.0\n  source_url: " + current["source_url"] +
            "\n  source_commit: " + COMMIT + "\n  copyright: Copyright GitHub, Inc.\n"
            "  adaptation: adapted\n---\n\n# Web Design Reviewer v1.1\n\n"
            + BODY_MARKER + " (updated fixture body)\n"
        )
        res = lib.update("web-design-reviewer", fresh_text)
        assert res["ok"] is True and res["version"] == "1.1.0", res
        assert "v1.1" in lib.load("web-design-reviewer")["body"]

        # An invalid update is refused and leaves the working version alone.
        bad = lib.update("web-design-reviewer", fresh_text.replace("name: web-design-reviewer", "name: other-skill"))
        assert bad["ok"] is False
        assert "v1.1" in lib.load("web-design-reviewer")["body"]

        rolled = lib.rollback("web-design-reviewer")
        assert rolled["ok"] is True and rolled["version"] == "1.0.0", rolled
        body = lib.load("web-design-reviewer")["body"]
        assert "v1.1" not in body and BODY_MARKER in body
        assert lib.get("web-design-reviewer")["license"] == "MIT"
        assert lib.get("web-design-reviewer")["source_commit"] == COMMIT


def test_catalog_install_still_requires_confirmation_and_absent_from_catalog():
    lib = SkillBundleLibrary()
    assert all(row["name"] != "web-design-reviewer" for row in lib.catalog())
    # Bundled, not catalog: an unknown catalog id is rejected, nothing installs.
    res = lib.install_catalog("web-design-reviewer", confirmed=True)
    assert res["status"] == "rejected" and res["installed"] is False
    # Catalog-confirm rule for every catalog entry is unchanged.
    for row in lib.catalog():
        preview = lib.preview_catalog_install(row["id"])
        assert preview["preview"]["requires_confirmation"] is True
        cancelled = lib.install_catalog(row["id"])
        assert cancelled["status"] == "cancelled" and cancelled["installed"] is False
        assert lib.install_catalog(row["id"], confirmed=True)["status"] == "installed"


# ---------------------------------------------------------------------
# Static reviewer: mock HTML fixtures only, no render, no fake score
# ---------------------------------------------------------------------


def test_good_fixture_passes_every_static_check():
    result = review_html(GOOD_HTML)
    assert result["basis"] == "static_checks_only"
    assert result["render_checked"] is False and result["render"] == "unavailable"
    assert result["checked"] == 7 and result["passed"] == 7 and result["failed"] == 0
    assert all(row["status"] == "pass" for row in result["checks"])


def test_bad_fixture_reports_every_finding_with_a_fix():
    result = review_html(BAD_HTML)
    by_id = {row["id"]: row for row in result["checks"]}
    assert result["failed"] == 7, result
    assert by_id["doc_lang"]["status"] == "fail"
    assert by_id["viewport_meta"]["status"] == "fail"
    assert "alt" in by_id["img_alt"]["fix"]
    assert by_id["form_labels"]["status"] == "fail"
    assert "aria-label" in by_id["form_labels"]["fix"]
    # alt="" is a valid decorative image; only the alt-less <img> counts.
    assert "1 of 2" in by_id["img_alt"]["detail"]
    # hidden input is ignored; the labelled+aria links pass; only the empty link fails.
    assert by_id["link_text"]["status"] == "fail" and "1 link" in by_id["link_text"]["detail"]
    assert by_id["heading_order"]["status"] == "fail" and "h1" in by_id["heading_order"]["detail"]
    assert by_id["font_families"]["status"] == "fail"
    for row in result["checks"]:
        if row["status"] == "fail":
            assert row["fix"], row


def test_report_is_honest_about_unavailable_render_and_never_scores_visually():
    report = WebDesignReviewer().review(BAD_HTML)
    low = report.lower()
    assert "static html checks only" in low
    assert "live browser render is unavailable" in low
    assert "not checked and not scored" in low
    assert "live browser render, screenshot pixel analysis, responsive viewport screenshots." in low
    assert "/100" not in report and "%" not in report
    assert "7 failed" in report and "0 passed" in report


def test_reviewer_refuses_bad_input_and_is_deterministic():
    for bad in (None, 123, "", "   ", "a\x00b"):
        with pytest.raises(PermissionDenied):
            review_html(bad)
    with pytest.raises(PermissionDenied):
        review_html("x" * (MAX_HTML_CHARS + 1))
    reviewer = WebDesignReviewer()
    assert reviewer.review(GOOD_HTML) == reviewer.review(GOOD_HTML)
    rows = reviewer.audit()
    assert rows[-1]["render_checked"] is False
    assert rows[-1]["checked"] == 7 and rows[-1]["failed"] == 0
    # Audit rows carry a digest/length only, never the HTML text.
    assert "<h1>" not in str(rows)


def test_reviewer_module_has_no_browser_network_or_file_surface():
    source = (ROOT / "jumi_runtime" / "web_design_review.py").read_text(encoding="utf-8")
    for banned in ("urllib", "socket", "subprocess", "requests.", "open(", "playwright"):
        assert banned not in source.lower(), banned


# ---------------------------------------------------------------------
# Gated tool wiring through the orchestrator
# ---------------------------------------------------------------------


def test_tool_registered_only_when_reviewer_wired_and_is_verified():
    assert "web_design_review_html" not in build_typed_registry().names()
    plain = Orchestrator()
    assert "web_design_review_html" not in plain.registry.names()
    assert plain.harness_skills.get("web-design-reviewer") is None

    orch = Orchestrator(web_design_reviewer=WebDesignReviewer())
    assert "web_design_review_html" in orch.registry.names()
    spec = orch.registry.get("web_design_review_html")
    assert spec is not None and spec.risky is False
    assert "web_design_reviewer" in {s.name for s in orch.skills.all()}
    policy = ToolPolicyTable.builtin().get("web_design_review_html")
    assert policy.decision == ALLOW and policy.category == ROUTINE
    mapped, permission = required_permission_for("web_design_review_html")
    assert mapped is True and permission is None

    out = orch.execute_verified("web_design_review_html", {"html": GOOD_HTML})
    assert out.status == Status.SUCCEEDED and out.is_success, out
    assert "6 passed, 1 failed" not in out.payload and "7 passed, 0 failed" in out.payload

    blocked = orch.execute_verified("web_design_review_html", {})
    assert blocked.status is Status.BLOCKED, blocked

    # The verifier is deterministic: a forged payload is rejected.
    checker = orch.registry.verifiers()["web_design_review_html"]
    from jumi_runtime.security import Outcome

    good = checker({"html": GOOD_HTML}, Outcome(Status.SUCCEEDED, "ok", payload=out.payload))
    assert good.status == Status.SUCCEEDED
    forged = checker({"html": GOOD_HTML}, Outcome(Status.SUCCEEDED, "ok", payload="10/10 perfect"))
    assert forged.status == Status.FAILED


def test_gate_allows_reviewer_only_while_skill_enabled():
    orch = Orchestrator(web_design_reviewer=WebDesignReviewer())
    gate = orch.skill_gate
    assert gate.decide("web_design_reviewer", "web_design_review_html").allowed is True
    orch.harness_skills.set_enabled("web-design-reviewer", False)
    orch.skills = orch.skills  # same registry object the gate reads
    denied = orch._worst_skill_decision("web_design_review_html")
    assert denied is not None and denied.decision == "deny"
    assert orch.execute_verified("web_design_review_html", {"html": GOOD_HTML}).status is Status.BLOCKED
