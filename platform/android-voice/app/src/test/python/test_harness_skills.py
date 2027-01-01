"""Jumi Harness skills tests (2026-12-30).

Covers the fixed 5-skill task without any phone/device claim:

  * the four seated bundled skills (verification-before-completion,
    diagnosing-bugs, skill-creator, ci-cd-and-automation) and the deferred
    web-design-reviewer record;
  * lazy load - the agent's initial context (index / prompt block and the
    Orchestrator prompt) carries only frontmatter name + description, never
    the SKILL.md body; the body loads only for a matching enabled skill;
  * off toggle - a disabled skill is not indexed, matched, loaded, or
    allowed by the shared SkillManifestGate, and the choice persists;
  * version + rollback - invalid updates and failed registrations/writes
    restore the previous working version with zero partial writes;
  * catalog install - separate catalog list, safety preview (license, pin,
    size, files read, commands, network), cancel installs nothing, explicit
    confirmation installs, invalid candidates rejected;
  * invalid SKILL.md rejection without breaking the working set;
  * Skill Creator behaviour - no foreign paths, init/validate/package in
    Jumi's own runtime (symlink rejection, excluded artifacts), save-skill-
    from-work offers "eta skill hishebe save korbo?" only after verified
    completion and saves only on explicit confirmation;
  * Verify Before Done wired into the existing ProofService flow -
    claim_done refuses a completion claim without fresh evidence;
  * CI workflow actions are pinned to the versions already proven in the
    repo, and the CI/CD skill text matches that workflow.

All checks are host/CI Python tests: no network, no subprocess, no device.
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
import time
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "main" / "python"))

from jumi_runtime.model import Proposal  # noqa: E402
from jumi_runtime.orchestrator import Orchestrator  # noqa: E402
from jumi_runtime.pocket_runtime.proof import ProofService  # noqa: E402
from jumi_runtime.providers import ScriptedProvider  # noqa: E402
from jumi_runtime.skill_bundles import (  # noqa: E402
    SkillBundleLibrary,
    confirm_save_from_work,
    init_skill,
    offer_save_from_work,
    package_skill,
    skill_sha256,
    validate_skill_dir,
    validate_skill_text,
)
from jumi_runtime.skill_manifest import SkillManifestGate  # noqa: E402
from jumi_runtime.skills import SkillRegistry  # noqa: E402

APP_PYTHON = Path(__file__).resolve().parents[2] / "main" / "python"
BUNDLED_DIR = APP_PYTHON / "jumi_runtime" / "bundled_skills"
SEATED = {
    "verification-before-completion",
    "diagnosing-bugs",
    "skill-creator",
    "ci-cd-and-automation",
    # 1 Jan 2027: the previously deferred web-design-reviewer is now seated
    # as a phone-only adaptation (no Playwright MCP / no network download).
    "web-design-reviewer",
}
COMMITS = {
    "verification-before-completion": "522986dabe61efd8bee711a6ffe30df679cf6195",
    "diagnosing-bugs": "558baad362af1352fb24c7998d758ba15ed8d581",
    "skill-creator": "719bc4d770751e89b8937629f83a2f87bcdef070",
    "ci-cd-and-automation": "abeb209c43eb9fff62ab078d48c16d8d11d6257c",
    "web-design-reviewer": "ea868734db309b254d2aad21a2e6bc04b71f2304",
}
# Historical name kept for the seated record's commit constant.
DEFERRED_COMMIT = "ea868734db309b254d2aad21a2e6bc04b71f2304"
BODY_MARKERS = {
    "verification-before-completion": "NO COMPLETION CLAIMS WITHOUT FRESH VERIFICATION EVIDENCE",
    "diagnosing-bugs": "Phone human-in-the-loop",
    "skill-creator": "Save a skill from work",
    "ci-cd-and-automation": "Jumi's real pipeline",
    "web-design-reviewer": "What changed from the upstream skill",
}


def _repo_root() -> Path:
    for parent in Path(__file__).resolve().parents:
        if (parent / "THIRD_PARTY_NOTICES.md").exists():
            return parent
    raise AssertionError("repo root with THIRD_PARTY_NOTICES.md not found")


def _text(
    name: str = "demo-skill",
    description: str = "Demo skill for tests. Use when testing demo skills",
    *,
    version: str = "1.0.0",
    license: str = "MIT",
    allowed_tools: str = "",
    body: str = "Do the demo thing.\nUnique marker DEMO-BODY-MARKER.",
) -> str:
    lines = ["---", "name: %s" % name, "description: %s" % description]
    if license:
        lines.append("license: %s" % license)
    if allowed_tools:
        lines.append("allowed-tools: %s" % allowed_tools)
    lines.append("metadata:")
    lines.append("  version: %s" % version)
    lines.append("---")
    return "\n".join(lines) + "\n\n" + body + "\n"


def _write_bundle(directory: Path, filename: str, text: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / filename
    path.write_text(text, encoding="utf-8")
    return path


def _catalog_entry(entry_id: str = "demo-catalog", name: str = "demo-catalog", **overrides) -> dict:
    entry = {
        "id": entry_id,
        "name": name,
        "version": "1.0.0",
        "description": "Catalog demo skill for tests. Use when testing catalog installs",
        "license": "MIT",
        "source_url": "https://github.com/rizvikhan157/jumi-harness",
        "pin": "68d56d20962467dc0152f1cf195517dfecd04fec",
        "files_read": ["SKILL.md"],
        "commands": [],
        "network": False,
        "skill_md": _text(name=name, body="Catalog body marker CATALOG-UNIQUE."),
    }
    entry.update(overrides)
    return entry


# ---------------------------------------------------------------------------
# Fixed 5 skills: seated set, attribution, adaptation boundaries
# ---------------------------------------------------------------------------


class TestSeatedBundledSkills(unittest.TestCase):
    def setUp(self) -> None:
        self.lib = SkillBundleLibrary()

    def test_fixed_four_seated_exactly(self) -> None:
        names = {entry["name"] for entry in self.lib.index()}
        self.assertEqual(names, SEATED)
        # 1 Jan 2027: web-design-reviewer is now seated (phone-only
        # adaptation; the Playwright MCP download stays out).
        self.assertIsNotNone(self.lib.get("web-design-reviewer"))
        status = self.lib.status()
        self.assertEqual(status["bundled"], 5)
        self.assertEqual(status["enabled"], 5)
        self.assertEqual(status["load_skipped"], 0)
        self.assertFalse(status["code_loading"])
        self.assertEqual(status["envelope"], "skill_md_text_only_bundled_and_catalog")

    def test_each_seated_skill_records_source_commit_license_and_holder(self) -> None:
        expected_holders = {
            "verification-before-completion": "Jesse Vincent",
            "diagnosing-bugs": "Matt Pocock",
            "skill-creator": "Anthropic, PBC",
            "ci-cd-and-automation": "Addy Osmani",
            "web-design-reviewer": "GitHub, Inc.",
        }
        for name, commit in COMMITS.items():
            entry = self.lib.get(name)
            self.assertIsNotNone(entry, name)
            self.assertEqual(entry["source_commit"], commit, name)
            self.assertTrue(entry["source_url"].startswith("https://github.com/"), name)
            self.assertIn(commit, entry["source_url"], name)
            self.assertEqual(entry["adaptation"], "adapted", name)
            self.assertIn(expected_holders[name], entry["copyright"], name)
            self.assertTrue(entry["license"], name)
        self.assertEqual(self.lib.get("skill-creator")["license"], "Apache-2.0")
        for name in SEATED - {"skill-creator"}:
            self.assertEqual(self.lib.get(name)["license"], "MIT")

    def test_skill_creator_has_no_foreign_paths_and_keeps_save_question(self) -> None:
        for path in sorted(BUNDLED_DIR.glob("*.md")):
            low = path.read_text(encoding="utf-8").lower()
            self.assertNotIn("/home/ubuntu", low, path.name)
            self.assertNotIn("user-skills", low, path.name)
            self.assertNotIn("my skills", low, path.name)
            self.assertNotIn("manus", low, path.name)
        creator = self.lib.load("skill-creator")["body"]
        self.assertIn("eta skill hishebe save korbo?", creator)
        self.assertIn("skills root", creator)
        self.assertIn("validate_skill_text", creator)
        self.assertIn("isolated runner", creator)

    def test_diagnosing_bugs_uses_jumi_gate_and_no_shell_script(self) -> None:
        body = self.lib.load("diagnosing-bugs")["body"]
        self.assertIn("permission gate", body)
        self.assertIn("isolated runner", body)
        self.assertIn("confirm button", body)
        self.assertNotIn(".sh", body)
        self.assertNotIn("curl ", body)
        self.assertNotIn("Playwright", body)
        self.assertNotIn("git push --force", body)

    def test_ci_cd_skill_matches_real_workflow_and_no_foreign_steps(self) -> None:
        body = self.lib.load("ci-cd-and-automation")["body"]
        low = body.lower()
        for forbidden in ("npm", "npx", "vercel", "playwright", "@v6"):
            self.assertNotIn(forbidden, low)
        self.assertIn(".github/workflows/android-build.yml", body)
        self.assertIn("python-test", body)
        self.assertIn("relay-test", body)
        self.assertIn("lite", body)
        self.assertIn("1.9.24", body)
        self.assertIn("pytest==8.3.4", body)
        for action in (
            "actions/checkout", "actions/setup-java", "actions/setup-python",
            "actions/setup-node", "gradle/actions/setup-gradle",
            "android-actions/setup-android", "actions/upload-artifact",
        ):
            self.assertIn(action, body)


# ---------------------------------------------------------------------------
# Progressive / lazy load
# ---------------------------------------------------------------------------


class TestLazyLoad(unittest.TestCase):
    def setUp(self) -> None:
        self.lib = SkillBundleLibrary()

    def test_initial_context_is_frontmatter_only(self) -> None:
        block = self.lib.prompt_block()
        index_json = json.dumps(self.lib.index())
        self.assertTrue(block)
        self.assertEqual([i["name"] for i in self.lib.index()], sorted(SEATED))
        for name in SEATED:
            entry = self.lib.get(name)
            self.assertIn(entry["description"], block)
            self.assertIn(name, block)
            marker = BODY_MARKERS[name]
            self.assertNotIn(marker, block, name)
            self.assertNotIn(marker, index_json, name)
        # The index carries only name/description/version/enabled.
        self.assertEqual(set(self.lib.index()[0].keys()),
                         {"name", "description", "version", "enabled"})

    def test_unrelated_task_loads_no_body(self) -> None:
        result = self.lib.context("hello what is the weather")
        self.assertEqual(result["matched"], [])
        self.assertEqual(result["loaded"], [])
        for marker in BODY_MARKERS.values():
            self.assertNotIn(marker, result["text"])

    def test_matching_task_loads_only_the_matching_body(self) -> None:
        result = self.lib.context("the tests pass now, done")
        self.assertIn("verification-before-completion", result["loaded"])
        self.assertIn(BODY_MARKERS["verification-before-completion"], result["text"])
        for other in ("diagnosing-bugs", "skill-creator", "ci-cd-and-automation"):
            self.assertNotIn(BODY_MARKERS[other], result["text"])
        self.assertEqual(
            self.lib.match("something is broken and failing"), ["diagnosing-bugs"]
        )
        self.assertEqual(
            self.lib.match("please create a new skill for this"), ["skill-creator"]
        )

    def test_load_by_name_returns_full_body(self) -> None:
        result = self.lib.load("verification-before-completion")
        self.assertTrue(result["ok"])
        self.assertIn(BODY_MARKERS["verification-before-completion"], result["body"])
        self.assertEqual(result["source_commit"], COMMITS["verification-before-completion"])
        missing = self.lib.load("does-not-exist")
        self.assertFalse(missing["ok"])
        self.assertEqual(missing["reason"], "unknown_skill")
        self.assertEqual(missing["body"], "")

    def test_orchestrator_prompt_has_description_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp) / "skills.json"
            provider = ScriptedProvider([Proposal(kind="answer", answer="hi")])
            orch = Orchestrator(provider=provider, skill_store_path=store)
            turn = orch.handle("hello")
            self.assertEqual(turn.spoken, "hi")
            prompt = provider.seen[0]
            self.assertIn("verification-before-completion", prompt)
            self.assertIn(self.lib.get("diagnosing-bugs")["description"], prompt)
            for marker in BODY_MARKERS.values():
                self.assertNotIn(marker, prompt)
            self.assertEqual(orch.harness_skills_status()["bundled"], 4)
            self.assertNotIn("NO COMPLETION CLAIMS", orch.harness_skills_prompt())


# ---------------------------------------------------------------------------
# Off toggle
# ---------------------------------------------------------------------------


class TestOffToggle(unittest.TestCase):
    def test_disabled_skill_is_never_listed_matched_loaded_and_persists(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp) / "skills.json"
            lib = SkillBundleLibrary(store_path=store)
            res = lib.set_enabled("diagnosing-bugs", False)
            self.assertTrue(res["ok"])
            self.assertFalse(res["skill"]["enabled"])
            self.assertNotIn("diagnosing-bugs", lib.prompt_block())
            index = {e["name"]: e for e in lib.index()}
            self.assertFalse(index["diagnosing-bugs"]["enabled"])
            self.assertEqual(lib.match("something is broken and failing"), [])
            loaded = lib.load("diagnosing-bugs")
            self.assertFalse(loaded["ok"])
            self.assertEqual(loaded["reason"], "skill_disabled")
            self.assertEqual(loaded["body"], "")
            ctx = lib.context("something is broken and failing")
            self.assertEqual(ctx["loaded"], [])
            self.assertNotIn(BODY_MARKERS["diagnosing-bugs"], ctx["text"])

            # persists across a new library instance on the same store
            again = SkillBundleLibrary(store_path=store)
            self.assertNotIn("diagnosing-bugs", again.prompt_block())
            self.assertFalse(again.get("diagnosing-bugs")["enabled"])
            self.assertEqual(again.load("diagnosing-bugs")["reason"], "skill_disabled")
            # other skills keep working
            self.assertIn("verification-before-completion", again.prompt_block())

            # re-enable brings it back
            self.assertTrue(again.set_enabled("diagnosing-bugs", True)["ok"])
            self.assertIn("diagnosing-bugs", again.prompt_block())
            self.assertTrue(again.load("diagnosing-bugs")["ok"])

    def test_bad_toggle_and_unknown_skill_fail_closed(self) -> None:
        lib = SkillBundleLibrary()
        self.assertFalse(lib.set_enabled("nope", False)["ok"])
        self.assertFalse(lib.set_enabled("diagnosing-bugs", "yes")["ok"])
        self.assertTrue(lib.get("diagnosing-bugs")["enabled"])

    def test_disabled_tool_bundle_is_denied_by_existing_manifest_gate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bundles = Path(tmp) / "bundles"
            _write_bundle(
                bundles,
                "tool-bundle.md",
                _text("tool-bundle", "Count words in text. Use when counting words",
                      allowed_tools="word_count"),
            )
            registry = SkillRegistry(["word_count"])
            lib = SkillBundleLibrary(
                bundled_dir=bundles, registry=registry, allowed_tools=["word_count"]
            )
            gate = SkillManifestGate(registry)
            self.assertTrue(gate.decide("tool_bundle", "word_count").allowed)
            self.assertTrue(lib.set_enabled("tool-bundle", False)["ok"])
            denied = gate.decide("tool_bundle", "word_count")
            self.assertFalse(denied.allowed)
            self.assertEqual(denied.decision, "deny")
            self.assertEqual(denied.reason_code, "skill_disabled")
            # persist + reload keeps the registry skill disabled too
            store = Path(tmp) / "skills.json"
            lib2 = SkillBundleLibrary(
                bundled_dir=bundles, registry=registry, allowed_tools=["word_count"],
                store_path=store,
            )
            lib2.set_enabled("tool-bundle", False)
            registry3 = SkillRegistry(["word_count"])
            lib3 = SkillBundleLibrary(
                bundled_dir=bundles, registry=registry3, allowed_tools=["word_count"],
                store_path=store,
            )
            gate3 = SkillManifestGate(registry3)
            self.assertFalse(gate3.decide("tool_bundle", "word_count").allowed)
            self.assertFalse(lib3.get("tool-bundle")["enabled"])


# ---------------------------------------------------------------------------
# Version + rollback
# ---------------------------------------------------------------------------


class TestVersionAndRollback(unittest.TestCase):
    def _lib(self, tmp: str) -> tuple[SkillBundleLibrary, Path]:
        store = Path(tmp) / "skills.json"
        lib = SkillBundleLibrary(store_path=store)
        self.assertTrue(lib.set_enabled("diagnosing-bugs", True)["ok"])
        return lib, store

    def test_valid_update_bumps_version_keeps_previous_and_rolls_back(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lib, store = self._lib(tmp)
            old = lib.get("diagnosing-bugs")
            new_text = _text(
                "diagnosing-bugs", "Diagnosis loop v1.1 update for tests",
                version="1.1.0", body="Updated diagnosis body NEW-VERSION-MARK.",
            )
            res = lib.update("diagnosing-bugs", new_text)
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["version"], "1.1.0")
            self.assertEqual(res["previous_version"], "1.0.0")
            self.assertTrue(lib.get("diagnosing-bugs")["has_previous"])
            self.assertIn("NEW-VERSION-MARK", lib.load("diagnosing-bugs")["body"])

            reloaded = SkillBundleLibrary(store_path=store)
            self.assertEqual(reloaded.get("diagnosing-bugs")["version"], "1.1.0")
            self.assertTrue(reloaded.get("diagnosing-bugs")["has_previous"])

            rolled = reloaded.rollback("diagnosing-bugs")
            self.assertTrue(rolled["ok"], rolled)
            self.assertEqual(rolled["version"], old["version"])
            self.assertEqual(reloaded.get("diagnosing-bugs")["sha256"], old["sha256"])
            self.assertNotIn("NEW-VERSION-MARK", reloaded.load("diagnosing-bugs")["body"])
            self.assertIn(BODY_MARKERS["diagnosing-bugs"],
                          reloaded.load("diagnosing-bugs")["body"])

    def test_invalid_updates_are_rejected_with_zero_writes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lib, store = self._lib(tmp)
            before_bytes = store.read_bytes()
            before = lib.get("diagnosing-bugs")
            bad_cases = [
                _text("diagnosing-bugs", "Bad <angle> brackets description", version="2.0.0"),
                _text("diagnosing-bugs", "x" * 1025, version="2.0.0"),
                _text("diagnosing-bugs", version="2.0.0", license="GPL-3.0"),
                _text("diagnosing-bugs", version="2.0.0").replace("metadata:", "surprise: 1\nmetadata:"),
                "no frontmatter at all",
                _text("other-name", "Name mismatch skill text", version="2.0.0"),
                _text("diagnosing-bugs", version="2.0.0", body=""),
                _text("diagnosing-bugs", version="2.0.0").replace("name: diagnosing-bugs", "name: Diagnosing_Bugs"),
            ]
            for text in bad_cases:
                res = lib.update("diagnosing-bugs", text)
                self.assertFalse(res["ok"], text[:60])
                self.assertEqual(lib.get("diagnosing-bugs")["sha256"], before["sha256"])
                self.assertEqual(lib.get("diagnosing-bugs")["version"], before["version"])
                self.assertEqual(store.read_bytes(), before_bytes)
                self.assertFalse(Path(str(store) + ".tmp").exists())
            same = lib.update(
                "diagnosing-bugs",
                (BUNDLED_DIR / "diagnosing_bugs.md").read_text(encoding="utf-8"),
            )
            self.assertFalse(same["ok"])
            self.assertEqual(same["reason"], "same_content")
            self.assertEqual(lib.get("diagnosing-bugs")["sha256"], before["sha256"])

    def test_failed_registration_rolls_back_update(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bundles = Path(tmp) / "bundles"
            _write_bundle(
                bundles, "plain.md",
                _text("plain-skill", "Plain text skill for rollback tests"),
            )
            store = Path(tmp) / "skills.json"
            registry = SkillRegistry([])  # allowlist empty: registration must fail
            lib = SkillBundleLibrary(
                bundled_dir=bundles, store_path=store, registry=registry,
                allowed_tools=None,  # validation skip so the failure is at registration
            )
            lib.set_enabled("plain-skill", True)
            before = lib.get("plain-skill")
            before_bytes = store.read_bytes()
            text = _text(
                "plain-skill", "Plain text skill with a tool claim",
                version="2.0.0", allowed_tools="word_count",
                body="Body that claims a non-allowlisted tool.",
            )
            res = lib.update("plain-skill", text)
            self.assertFalse(res["ok"])
            self.assertTrue(res["reason"].startswith("update_rolled_back"), res)
            self.assertEqual(lib.get("plain-skill")["version"], before["version"])
            self.assertEqual(lib.get("plain-skill")["sha256"], before["sha256"])
            self.assertEqual(store.read_bytes(), before_bytes)
            self.assertNotIn("claims a non-allowlisted", lib.load("plain-skill")["body"])

    def test_failed_store_write_rolls_back_with_no_partial_write(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lib, store = self._lib(tmp)
            before_bytes = store.read_bytes()
            before = lib.get("diagnosing-bugs")
            original_save = lib._save

            def failing_save() -> None:
                raise OSError("disk full")

            lib._save = failing_save  # type: ignore[method-assign]
            text = _text("diagnosing-bugs", "Valid looking update text", version="3.0.0",
                         body="WILL NOT LAND.")
            res = lib.update("diagnosing-bugs", text)
            lib._save = original_save  # type: ignore[method-assign]
            self.assertFalse(res["ok"])
            self.assertTrue(res["reason"].startswith("update_rolled_back"), res)
            self.assertEqual(lib.get("diagnosing-bugs")["version"], before["version"])
            self.assertEqual(lib.get("diagnosing-bugs")["sha256"], before["sha256"])
            self.assertFalse(lib.get("diagnosing-bugs")["has_previous"])
            self.assertEqual(store.read_bytes(), before_bytes)
            self.assertFalse(Path(str(store) + ".tmp").exists())

    def test_rollback_without_previous_fails_closed(self) -> None:
        lib = SkillBundleLibrary()
        res = lib.rollback("diagnosing-bugs")
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "no_previous_version")
        self.assertEqual(lib.get("diagnosing-bugs")["version"], "1.0.0")


# ---------------------------------------------------------------------------
# Catalog install
# ---------------------------------------------------------------------------


class TestCatalogInstall(unittest.TestCase):
    def test_default_catalog_is_separate_and_needs_install(self) -> None:
        lib = SkillBundleLibrary()
        catalog = lib.catalog()
        ids = [c["id"] for c in catalog]
        self.assertIn("release-notes-writer", ids)
        self.assertFalse(any(c["installed"] for c in catalog))
        self.assertNotIn("release-notes-writer", {e["name"] for e in lib.index()})
        self.assertEqual(lib.match("release notes for v2"), [])
        self.assertEqual(lib.status()["installed"], 0)

    def test_preview_shows_safety_fields_and_installs_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp) / "skills.json"
            lib = SkillBundleLibrary(store_path=store)
            preview = lib.preview_catalog_install("release-notes-writer")
            self.assertTrue(preview["ok"], preview)
            p = preview["preview"]
            self.assertEqual(p["license"], "MIT")
            self.assertEqual(p["pin"], "68d56d20962467dc0152f1cf195517dfecd04fec")
            self.assertGreater(p["size_bytes"], 0)
            self.assertEqual(p["files_read"], ["SKILL.md"])
            self.assertEqual(p["commands"], [])
            self.assertFalse(p["network"])
            self.assertTrue(p["requires_confirmation"])
            self.assertFalse(p["remote_code_executed"])
            self.assertEqual(p["manifest_sha256"], skill_sha256(p["manifest_sha256"]) and
                             preview["parsed"]["sha256"])
            self.assertFalse(store.exists())
            self.assertIsNone(lib.get("release-notes-writer"))

    def test_cancel_installs_nothing_and_confirm_installs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp) / "skills.json"
            lib = SkillBundleLibrary(store_path=store)
            cancelled = lib.install_catalog("release-notes-writer")
            self.assertEqual(cancelled["status"], "cancelled")
            self.assertFalse(cancelled["installed"])
            self.assertFalse(store.exists())
            self.assertIsNone(lib.get("release-notes-writer"))
            self.assertNotIn("release-notes-writer", {e["name"] for e in lib.index()})

            installed = lib.install_catalog("release-notes-writer", confirmed=True)
            self.assertEqual(installed["status"], "installed")
            self.assertTrue(installed["installed"])
            self.assertEqual(installed["skill"]["kind"], "catalog")
            self.assertTrue(installed["skill"]["enabled"])
            self.assertIn("release-notes-writer", {e["name"] for e in lib.index()})
            self.assertIn("release-notes-writer", lib.prompt_block())
            self.assertEqual(lib.match("release notes for v2"), ["release-notes-writer"])
            self.assertIn("Release Notes Writer", lib.load("release-notes-writer")["body"])
            self.assertTrue(store.exists())

            reloaded = SkillBundleLibrary(store_path=store)
            self.assertIsNotNone(reloaded.get("release-notes-writer"))
            self.assertEqual(reloaded.get("release-notes-writer")["kind"], "catalog")
            again = reloaded.install_catalog("release-notes-writer", confirmed=True)
            self.assertEqual(again["status"], "already_installed")
            self.assertFalse(again["installed"])
            self.assertTrue(reloaded.catalog()[0]["installed"])

    def test_invalid_catalog_candidates_are_rejected(self) -> None:
        bad_entries = [
            _catalog_entry("demo-catalog", license="GPL-3.0"),
            _catalog_entry("demo-catalog", commands=["rm -rf /"]),
            _catalog_entry("demo-catalog", pin=""),
            _catalog_entry("demo-catalog", pin="../escape"),
            _catalog_entry("demo-catalog", source_url="http://insecure.example/x"),
            _catalog_entry("demo-catalog", files_read=["../outside"]),
            _catalog_entry("demo-catalog", skill_md="not a skill"),
            _catalog_entry("demo-catalog", skill_md=_text(
                "demo-catalog", "Demo skill for tests. Use when testing demo skills",
                allowed_tools="seo_audit_url")),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp) / "skills.json"
            for entry in bad_entries:
                lib = SkillBundleLibrary(
                    store_path=store, catalog=[entry], allowed_tools=["word_count"]
                )
                preview = lib.preview_catalog_install("demo-catalog")
                self.assertFalse(preview["ok"], entry)
                self.assertTrue(preview["reasons"], entry)
                result = lib.install_catalog("demo-catalog", confirmed=True)
                self.assertEqual(result["status"], "rejected", entry)
                self.assertFalse(result["installed"])
                self.assertIsNone(lib.get("demo-catalog"))
                self.assertFalse(store.exists())
            lib = SkillBundleLibrary(catalog=[])
            self.assertEqual(lib.install_catalog("missing", confirmed=True)["status"], "rejected")

    def test_catalog_tool_skill_register_through_existing_gate(self) -> None:
        entry = _catalog_entry(
            "demo-tool", allowed_tools="word_count",
            skill_md=_text(
                "demo-tool", "Count words in text. Use when counting words",
                allowed_tools="word_count", body="Catalog tool body.",
            ),
        )
        with tempfile.TemporaryDirectory() as tmp:
            registry = SkillRegistry(["word_count"])
            lib = SkillBundleLibrary(
                store_path=Path(tmp) / "skills.json", catalog=[entry],
                registry=registry, allowed_tools=["word_count"],
            )
            preview = lib.preview_catalog_install("demo-tool")
            self.assertTrue(preview["ok"], preview)
            self.assertEqual(preview["preview"]["tools"], ["word_count"])
            result = lib.install_catalog("demo-tool", confirmed=True)
            self.assertTrue(result["installed"], result)
            gate = SkillManifestGate(registry)
            self.assertTrue(gate.decide("demo_tool", "word_count").allowed)
            # disabling through the same toggle denies in the shared gate
            lib.set_enabled("demo-tool", False)
            self.assertFalse(gate.decide("demo_tool", "word_count").allowed)


# ---------------------------------------------------------------------------
# Invalid SKILL.md / broken store / Skill Creator helpers
# ---------------------------------------------------------------------------


class TestSkillCreatorAndValidation(unittest.TestCase):
    def test_invalid_bundle_file_is_skipped_without_breaking_the_set(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bundles = Path(tmp) / "bundles"
            _write_bundle(bundles, "good.md", _text("good-skill", "Good skill for tests"))
            _write_bundle(bundles, "bad.md", "---\nname: Bad Name\ndescription: x\n---\nbody")
            _write_bundle(bundles, "broken.md", "no frontmatter")
            lib = SkillBundleLibrary(bundled_dir=bundles)
            self.assertEqual(lib.status()["bundled"], 1)
            self.assertEqual(lib.status()["load_skipped"], 2)
            self.assertTrue(lib.load("good-skill")["ok"])
            self.assertIsNone(lib.get("Bad Name"))

    def test_corrupt_store_keeps_bundled_defaults_and_refuses_writes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp) / "skills.json"
            store.write_text("{not json", encoding="utf-8")
            lib = SkillBundleLibrary(store_path=store)
            self.assertTrue(lib.status()["load_error"])
            self.assertEqual(lib.status()["bundled"], 5)
            self.assertTrue(lib.load("diagnosing-bugs")["ok"])
            res = lib.update("diagnosing-bugs", _text("diagnosing-bugs", version="2.0.0"))
            self.assertFalse(res["ok"])
            self.assertEqual(res["reason"], "skill_store_corrupt")
            self.assertEqual(store.read_text(encoding="utf-8"), "{not json")

    def test_validate_skill_text_quick_validate_rules(self) -> None:
        good = _text("sample-skill", "A valid sample skill for the test suite")
        errors, parsed = validate_skill_text(good)
        self.assertEqual(errors, [])
        self.assertEqual(parsed["name"], "sample-skill")
        rejected = [
            good.replace("name: sample-skill", "name: SampleSkill"),
            good.replace("name: sample-skill", "name: sample--skill"),
            good.replace("name: sample-skill", "name: -sample"),
            good.replace("description: A valid sample skill for the test suite", "description: a <b>"),
            good.replace("description: A valid sample skill for the test suite",
                         "description: " + "d" * 1025),
            good.replace("license: MIT", "license: GPL-3.0"),
            good.replace("name: sample-skill\n", ""),
            good.replace("description: A valid sample skill for the test suite\n", ""),
            good.replace("version: 1.0.0", "version: not-a-version"),
            good.replace("---\n", "---\ncode: rm -rf /\n", 1),
        ]
        for text in rejected:
            errors, parsed = validate_skill_text(text)
            self.assertTrue(errors, text[:80])
            self.assertIsNone(parsed)
        errors, _ = validate_skill_text(_text("sample-skill", "Valid skill", allowed_tools="word_count"),
                                        allowed_tools=["word_count"])
        self.assertEqual(errors, [])
        errors, _ = validate_skill_text(_text("sample-skill", "Valid skill", allowed_tools="seo_audit_url"),
                                        allowed_tools=["word_count"])
        self.assertIn("tool_not_available:seo_audit_url", errors)

    def test_init_skill_writes_valid_skill_in_jumi_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "skills-root"
            res = init_skill(root, "my-new-skill", "Helpful new skill for the test")
            self.assertTrue(res["ok"], res)
            skill_file = root / "my-new-skill" / "SKILL.md"
            self.assertTrue(skill_file.is_file())
            errors, parsed = validate_skill_dir(root / "my-new-skill")
            self.assertEqual(errors, [])
            self.assertEqual(parsed["name"], "my-new-skill")
            again = init_skill(root, "my-new-skill", "Second try should not overwrite")
            self.assertFalse(again["ok"])
            self.assertEqual(again["reasons"], ["skill_exists"])
            self.assertFalse(init_skill(root, "Bad Name", "nope")["ok"])

    def test_package_skill_validates_excludes_and_rejects_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "skills-root"
            self.assertTrue(init_skill(root, "pack-me", "Skill to package in tests")["ok"])
            skill_dir = root / "pack-me"
            (skill_dir / "references").mkdir()
            (skill_dir / "references" / "guide.md").write_text("guide", encoding="utf-8")
            (skill_dir / "evals").mkdir()
            (skill_dir / "evals" / "e.json").write_text("{}", encoding="utf-8")
            (skill_dir / "__pycache__").mkdir()
            (skill_dir / "__pycache__" / "x.pyc").write_bytes(b"\x00")
            (skill_dir / ".DS_Store").write_bytes(b"x")
            out = Path(tmp) / "out"
            res = package_skill(skill_dir, out)
            self.assertTrue(res["ok"], res)
            target = Path(res["path"])
            self.assertEqual(target.name, "pack-me.skill")
            with zipfile.ZipFile(target) as archive:
                names = archive.namelist()
            self.assertIn("pack-me/SKILL.md", names)
            self.assertIn("pack-me/references/guide.md", names)
            self.assertFalse(any("evals/" in n for n in names))
            self.assertFalse(any("__pycache__" in n or n.endswith(".pyc") for n in names))
            self.assertNotIn("pack-me/.DS_Store", names)

            # symlink rejected by validate + package
            (skill_dir / "link.md").symlink_to(skill_dir / "references" / "guide.md")
            errors, _ = validate_skill_dir(skill_dir)
            self.assertIn("symlink_rejected", errors)
            bad = package_skill(skill_dir, out)
            self.assertFalse(bad["ok"])
            self.assertIn("symlink_rejected", bad["reasons"])

    def test_skill_creator_module_has_no_shell_network_or_eval_paths(self) -> None:
        source = (APP_PYTHON / "jumi_runtime" / "skill_bundles.py").read_text(encoding="utf-8")
        for token in ("import subprocess", "subprocess.", "eval(", "exec(",
                      "urllib.request", "import socket", "os.system", "__import__"):
            self.assertNotIn(token, source, token)

    def test_save_skill_from_work_requires_verified_completion_and_confirmation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "skills-root"
            offer = offer_save_from_work(
                verified=False, name="flow-skill",
                description="Saves the tested flow", body="Step 1. Step 2.",
            )
            self.assertFalse(offer["pending"])
            self.assertEqual(offer["ask"], "")
            self.assertEqual(offer["reason"], "completion_not_verified")

            offer = offer_save_from_work(
                verified=True, name="flow-skill",
                description="Saves the tested flow", body="Step 1. Step 2.",
            )
            self.assertTrue(offer["pending"], offer)
            self.assertEqual(offer["ask"], "eta skill hishebe save korbo?")
            self.assertFalse((root / "flow-skill").exists())

            cancelled = confirm_save_from_work(offer, skills_root=root)
            self.assertFalse(cancelled["saved"])
            self.assertEqual(cancelled["reason"], "not_confirmed")
            self.assertFalse((root / "flow-skill").exists())

            saved = confirm_save_from_work(offer, user_confirmed=True, skills_root=root)
            self.assertTrue(saved["saved"], saved)
            self.assertTrue((root / "flow-skill" / "SKILL.md").is_file())
            errors, parsed = validate_skill_dir(root / "flow-skill")
            self.assertEqual(errors, [])
            self.assertEqual(parsed["name"], "flow-skill")
            # no pending offer / second save does not overwrite
            self.assertFalse(confirm_save_from_work({}, user_confirmed=True, skills_root=root)["saved"])
            again = confirm_save_from_work(offer, user_confirmed=True, skills_root=root)
            self.assertFalse(again["saved"])
            self.assertEqual(again["reason"], "skill_exists")


# ---------------------------------------------------------------------------
# Verify Before Done: wired into the existing proof flow
# ---------------------------------------------------------------------------


class _FakeAssessment:
    def __init__(self, path: Path) -> None:
        self.workspace_path = path


class _FakePocket:
    def __init__(self, workspace: Path, entry: str = "index.html") -> None:
        self.workspace = Path(workspace)
        self.entry = self.workspace / entry

    def _require(self, workspace_id: str) -> _FakeAssessment:
        return _FakeAssessment(self.workspace)

    def _preview_entry(self, path: Path) -> Path:
        return self.entry

    def _git_binding(self, workspace_id: str) -> dict:
        return {"is_git": False, "branch": "", "head": ""}

    def build_preview(self, workspace_id: str) -> dict:
        return {"status": "ready", "previewable": True}

    def undo_history(self, workspace_id: str) -> dict:
        return {"entries": [{"patch_id": "p1", "undo_id": "u1", "can_undo": True}]}

    def git_diff(self, workspace_id: str) -> str:
        return "+ fixed"


class _FakeDriver:
    def __init__(self) -> None:
        self.begins = 0
        self.phase = "before"

    def exchange(self, raw: str) -> str:
        msg = json.loads(raw)
        cmd = msg.get("cmd")
        if cmd == "begin":
            self.begins += 1
            self.phase = "before" if self.begins == 1 else "after"
            return json.dumps({"ok": True})
        if cmd == "step":
            ok = not (self.phase == "before" and msg.get("action") == "expect_text")
            return json.dumps({"ok": ok, "reason": "ok" if ok else "text_missing"})
        if cmd == "snapshot":
            return json.dumps({
                "ok": True, "dom_text": "clicked 1", "console": [],
                "screenshot_b64": "", "url": "http://127.0.0.1/",
            })
        return json.dumps({"ok": cmd == "end"})


_STEPS = [
    {"action": "click", "text": "Add one"},
    {"action": "expect_text", "text": "clicked 1"},
]


def _make_service(tmp: str, content: str = "<p>bug</p>"):
    ws_id = "abc12345"
    workspace = Path(tmp) / "workspaces" / ws_id
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "index.html").write_text(content, encoding="utf-8")
    pocket = _FakePocket(workspace)
    service = ProofService(pocket, Path(tmp) / "proof", driver=_FakeDriver(),
                           clock=lambda: 1000.0)
    return service, ws_id, workspace


def _prove_task(tmp: str):
    service, ws_id, workspace = _make_service(tmp)
    started = service.start(ws_id, _STEPS)
    assert started["ok"] and started["state"] == "reproduced", started
    task_id = started["task_id"]
    (workspace / "index.html").write_text("<p>fixed</p>", encoding="utf-8")
    fixed = service.record_fix(task_id, "p1", "u1")
    assert fixed["ok"] and fixed["state"] == "fixed", fixed
    proven = service.prove(task_id)
    assert proven["ok"] and proven["state"] == "proven", proven
    return service, task_id, ws_id


class TestVerifyBeforeDoneProofGate(unittest.TestCase):
    def test_claim_done_refused_without_fresh_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service, ws_id, _workspace = _make_service(tmp)
            started = service.start(ws_id, _STEPS)
            self.assertTrue(started["ok"])
            refused = service.claim_done(started["task_id"])
            self.assertFalse(refused["ok"])
            self.assertFalse(refused["claim_allowed"])
            self.assertEqual(refused["reason"], "completion_without_fresh_evidence")
            missing = service.claim_done("pf-000000000000")
            self.assertFalse(missing["ok"])
            self.assertEqual(missing["reason"], "proof_not_found")

    def test_claim_done_allowed_after_prove_with_fresh_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service, task_id, _ws_id = _prove_task(tmp)
            ok = service.claim_done(task_id)
            self.assertTrue(ok["ok"], ok)
            self.assertTrue(ok["claim_allowed"])
            self.assertIn("Verified", ok["wording"])
            fresh = {
                "kind": "test", "command": "pytest -q test_x.py",
                "exit_code": 0, "output_sha256": "a" * 64, "at": 1001.0,
            }
            with_evidence = service.claim_done(task_id, evidence=[fresh])
            self.assertTrue(with_evidence["ok"], with_evidence)

            bad_rows = [
                dict(fresh, exit_code=1),
                dict(fresh, exit_code=True),
                dict(fresh, at=999.0),
                dict(fresh, output_sha256=""),
                dict(fresh, output_sha256="z" * 64),
                dict(fresh, kind="vibes"),
                dict(fresh, command=""),
                {k: v for k, v in fresh.items() if k != "at"},
            ]
            for row in bad_rows:
                res = service.claim_done(task_id, evidence=[row])
                self.assertFalse(res["ok"], row)
                self.assertFalse(res["claim_allowed"], row)
                self.assertEqual(res["reason"], "completion_without_fresh_evidence")
            self.assertFalse(service.claim_done(task_id, evidence=[])["ok"])
            self.assertFalse(service.claim_done(task_id, evidence=[fresh] * 9)["ok"])

    def test_tampered_proof_blocks_completion_claim(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service, task_id, ws_id = _prove_task(tmp)
            artifact = Path(tmp) / "proof" / ws_id / task_id / "after.dom.txt"
            self.assertTrue(artifact.is_file())
            artifact.write_text("tampered", encoding="utf-8")
            res = service.claim_done(task_id)
            self.assertFalse(res["ok"])
            self.assertFalse(res["claim_allowed"])
            self.assertEqual(res["reason"], "proof_artifact_tampered")


# ---------------------------------------------------------------------------
# CI workflow pins + docs / notices records
# ---------------------------------------------------------------------------


class TestCiWorkflowAndRecords(unittest.TestCase):
    PINNED = {
        "actions/checkout@v4",
        "actions/setup-java@v4",
        "actions/setup-python@v5",
        "actions/setup-node@v4",
        "gradle/actions/setup-gradle@v4",
        "android-actions/setup-android@v3",
        "actions/upload-artifact@v4",
        "actions/download-artifact@v4",
    }

    def test_workflow_actions_are_pinned_to_proven_versions(self) -> None:
        root = _repo_root()
        workflow = (root / ".github/workflows/android-build.yml").read_text(encoding="utf-8")
        uses = re.findall(r"^\s*-?\s*uses:\s*(\S+)\s*$", workflow, flags=re.M)
        self.assertTrue(uses)
        self.assertEqual(set(uses), self.PINNED)
        for ref in uses:
            self.assertRegex(ref, r"^[^@\s]+@v\d+$")
            self.assertNotIn("@latest", ref)
            self.assertNotIn("@main", ref)
        body = SkillBundleLibrary().load("ci-cd-and-automation")["body"]
        for ref in self.PINNED:
            action, version = ref.split("@")
            self.assertIn(action, body)
            self.assertIn(version, body)

    def test_notices_inventory_audit_and_doc_records(self) -> None:
        root = _repo_root()
        notices_bytes = (root / "THIRD_PARTY_NOTICES.md").read_bytes()
        asset_bytes = (root / "platform/android-voice/app/src/main/assets/third_party_notices.md").read_bytes()
        self.assertEqual(notices_bytes, asset_bytes)
        notices = notices_bytes.decode("utf-8")
        for commit in COMMITS.values():
            self.assertIn(commit, notices)
        self.assertIn(DEFERRED_COMMIT, notices)
        self.assertIn("web-design-reviewer", notices)
        # 1 Jan 2027: seated (MIT terms + GitHub, Inc. attribution kept);
        # the record still notes the Playwright MCP download was not added.
        self.assertIn("web_design_reviewer.md", notices)
        self.assertIn("Playwright MCP", notices)
        for holder in ("Jesse Vincent", "Matt Pocock", "Anthropic, PBC", "Addy Osmani",
                       "GitHub, Inc."):
            self.assertIn(holder, notices)
        self.assertIn("Apache License", notices)
        self.assertIn("MIT license terms", notices)

        inventory = (root / "docs/DEPENDENCY_LICENSE_INVENTORY.md").read_text(encoding="utf-8")
        for commit in COMMITS.values():
            self.assertIn(commit, inventory)
        self.assertIn(DEFERRED_COMMIT, inventory)
        self.assertIn(hashlib.sha256(notices_bytes).hexdigest(), inventory)

        audit = (root / "docs/OPEN_SOURCE_REUSE_AUDIT.md").read_text(encoding="utf-8")
        self.assertIn("Harness skills", audit)
        for commit in list(COMMITS.values()) + [DEFERRED_COMMIT]:
            self.assertIn(commit, audit)
        self.assertIn("DEFERRED", audit)

        doc = (root / "docs/HARNESS_SKILLS.md").read_text(encoding="utf-8")
        for phrase in ("lazy", "Off toggle", "rollback", "Catalog install",
                       "eta skill hishebe save korbo?", "deferred"):
            self.assertIn(phrase, doc)

        proof_doc = (root / "docs/PROOF_SOHO_FIX.md").read_text(encoding="utf-8")
        self.assertIn("claim_done", proof_doc)
        self.assertIn("Verify Before Done", proof_doc)

        sbom = json.loads((root / "docs/SBOM.json").read_text(encoding="utf-8"))
        self.assertEqual(sbom["component_count"], len(sbom["components"]))
        names = {c.get("name", "").lower() for c in sbom["components"]}
        self.assertFalse(any("verification-before-completion" in n for n in names))
        self.assertFalse(any("web-design-reviewer" in n for n in names))


if __name__ == "__main__":
    unittest.main()
