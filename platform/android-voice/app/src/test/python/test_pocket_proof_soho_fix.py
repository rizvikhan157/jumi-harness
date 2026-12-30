"""proof-soho-fix tests (Codes web apps, 30 Dec 2026).

Owner formula: the agent must not only say "the bug is fixed" - it must show
it working on the screen. These tests drive the real flow over real temp
repositories and a REAL live preview: a static web app is served on
127.0.0.1 and driven by headless Chrome through the DevTools protocol
(proof_web_driver.mjs) - real clicks, real console errors, real PNG
screenshots.

Covered:
  * a synthetic web bug is reproduced with a BEFORE artifact (screenshot +
    console + page text), fixed through the seated plan preview / hunk
    approval flow, and shown working in an AFTER artifact from the same
    live interaction;
  * an unapproved change is not committed or pushed, and one-tap undo
    restores the hash-verified preimage;
  * a missing preview / driver fails closed as proof-unavailable;
  * branch/HEAD drift or artifact tamper produces zero writes;
  * a bug that does not reproduce stops with no fix claim;
  * artifacts stay confined per task, size-bounded and secret-free.

No device/Pixel claim. No Chrome -> the live tests skip unless
JUMI_REQUIRE_CHROME=1 (set in CI, where the runner ships Chrome).
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "main" / "python"))

from jumi_runtime.model import Proposal, ScriptedModel  # noqa: E402
from jumi_runtime.pocket_runtime.proof import (  # noqa: E402
    MAX_ARTIFACT_BYTES,
    MAX_TASK_ARTIFACT_BYTES,
    NodeChromeWebDriver,
    ProofService,
)
from jumi_runtime.pocket_runtime.service import PocketRuntimeService  # noqa: E402

APP = Path(__file__).resolve().parents[3]

BUGGY_HTML = """<!doctype html>
<html><head><meta charset="utf-8"><title>Counter</title></head>
<body>
<h1 id="title">Counter</h1>
<button id="inc">Add one</button>
<p id="count">0</p>
<p id="status">idle</p>
<script>
document.getElementById('inc').addEventListener('click', function () {
  var count = document.getElementById('count');
  count.textContent = String(Number(count.textContent) + 1);
  document.getElementById('statuz').textContent = 'clicked 1';
});
</script>
</body></html>
"""

FIXED_HTML = BUGGY_HTML.replace("getElementById('statuz')", "getElementById('status')")

STEPS = [
    {"action": "click", "text": "Add one"},
    {"action": "expect_text", "text": "clicked 1"},
]


def _tool(tool: str, arguments: dict) -> Proposal:
    return Proposal(kind="answer", answer=json.dumps({"tool": tool, "arguments": arguments}))


def _write(root: Path, files: dict[str, str]) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return root


def _git(cwd: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_AUTHOR_NAME": "Tester",
        "GIT_AUTHOR_EMAIL": "tester@example.com",
        "GIT_COMMITTER_NAME": "Tester",
        "GIT_COMMITTER_EMAIL": "tester@example.com",
    }
    proc = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, env=env)
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr[:300]}")
    return proc.stdout.strip()


def _init_git(workspace: Path) -> str:
    _git(workspace, "init", "-q", "--initial-branch=main")
    _git(workspace, "add", "-A")
    _git(workspace, "commit", "-q", "-m", "base")
    return _git(workspace, "rev-parse", "HEAD")


def _chrome_available() -> bool:
    driver = NodeChromeWebDriver()
    try:
        reply = json.loads(driver.exchange(json.dumps({"cmd": "ping"})))
        return bool(reply.get("chrome"))
    except Exception:  # noqa: BLE001
        return False
    finally:
        driver.close()


def _require_chrome() -> bool:
    available = _chrome_available()
    if available:
        return True
    if os.environ.get("JUMI_REQUIRE_CHROME") == "1":
        raise AssertionError("live preview proof requires Chrome on this runner")
    return False


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.workspaces = self.root / "workspaces"
        self.proof_root = self.root / "proof"
        self._driver = NodeChromeWebDriver()
        self.svc = PocketRuntimeService(self.workspaces)

    def tearDown(self) -> None:
        self._driver.close()
        self._tmp.cleanup()

    def _web_workspace(self, html: str = BUGGY_HTML, *, git: bool = True) -> tuple[str, Path]:
        src = _write(self.root / "src", {"index.html": html, "readme.txt": "counter demo\n"})
        wid = self.svc.submit_local_snapshot(src, source_label="web-fixture").workspace_id
        ws = self.workspaces / wid
        if git:
            _init_git(ws)
        return wid, ws

    def _proof(self, driver=None) -> ProofService:
        return ProofService(self.svc, self.proof_root, driver=driver)

    def _fix_via_seated_flow(self, proof: ProofService, wid: str, task_id: str) -> dict:
        """Plan preview -> approve -> hunk review/approval (the seated flow)."""
        model = ScriptedModel([
            _tool("pocket_gen_propose_edits", {
                "edits_json": json.dumps([
                    {"relative_path": "index.html", "replacement": FIXED_HTML,
                     "explanation": "fix the status element id"},
                ]),
                "explanation": "fix status id",
            }),
        ])
        self.svc.generation = type(self.svc.generation)(model)
        plan = self.svc.plan_task(wid, "fix the counter status update")
        self.assertEqual(plan["state"], "pending")
        reply = self.svc.approve_plan(wid, plan["plan_id"], user_confirmed=True)
        patch_id = str(reply["patch_id"])
        review = self.svc.hunk_review_state(wid, patch_id)
        for file_entry in review["files"]:
            for hunk in file_entry["hunks"]:
                self.svc.set_hunk_selection(wid, patch_id, hunk["id"], "accepted")
        review = self.svc.hunk_review_state(wid, patch_id)
        self.assertTrue(review["can_apply"])
        applied = self.svc.approve_hunks(
            wid, patch_id, approval_digest=review["approval_digest"], user_confirmed=True
        )
        self.assertEqual(applied["status"], "applied")
        recorded = proof.record_fix(task_id, patch_id)
        self.assertTrue(recorded["ok"], recorded)
        self.assertEqual(recorded["state"], "fixed")
        self.assertTrue(recorded["undo_id"])
        return applied


class TestLiveProofFlow(_Base):
    def test_synthetic_web_bug_before_after_live_and_undo(self) -> None:
        if not _require_chrome():
            self.skipTest("Chrome not installed on this host")
        wid, ws = self._web_workspace()
        base_head = _git(ws, "rev-parse", "HEAD")
        proof = self._proof(self._driver)

        # 1. Reproduce on the live preview: BEFORE proof bound to task + HEAD.
        started = proof.start(wid, STEPS, base_head=base_head,
                              instruction="fix counter status")
        self.assertTrue(started["ok"], started)
        self.assertEqual(started["state"], "reproduced")
        self.assertEqual(started["base_head"], base_head)
        self.assertTrue(started["before_failed"])
        task_id = started["task_id"]
        task_dir = self.proof_root / wid / task_id
        names = sorted(p.name for p in task_dir.iterdir())
        self.assertEqual(names, ["before.console.txt", "before.dom.txt",
                                 "before.screenshot.png", "manifest.json"])

        # Real console excerpt shows the actual JS exception.
        console = (task_dir / "before.console.txt").read_text(encoding="utf-8")
        self.assertIn("TypeError", console)
        self.assertIn("Cannot set properties of null", console)
        # Real page text: the count moved, the status text never appeared.
        dom = (task_dir / "before.dom.txt").read_text(encoding="utf-8")
        self.assertIn("Counter", dom)
        self.assertIn("Add one", dom)
        self.assertNotIn("clicked 1", dom)
        # Real PNG screenshot (not a placeholder).
        png = (task_dir / "before.screenshot.png").read_bytes()
        self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertGreater(len(png), 500)
        self.assertLessEqual(len(png), MAX_ARTIFACT_BYTES)
        # Bound in the manifest to the task and base HEAD.
        manifest = json.loads((task_dir / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["task_id"], task_id)
        self.assertEqual(manifest["base_head"], base_head)
        self.assertEqual(manifest["steps_digest"], _digest_of(STEPS))
        self.assertIn("expect_text 'clicked 1': failed (text_not_found)",
                      started["before_text"])

        # 2. Fix through the seated plan / hunk flow (no parallel system).
        self._fix_via_seated_flow(proof, wid, task_id)
        self.assertIn("clicked 1", (ws / "index.html").read_text(encoding="utf-8"))

        # 3. Prove: same steps, same live preview, AFTER artifact.
        proven = proof.prove(task_id)
        self.assertTrue(proven["ok"], proven)
        self.assertEqual(proven["state"], "proven")
        self.assertFalse(proven["after_failed"])
        self.assertIn("after.screenshot.png", proven["after_artifacts"])
        dom_after = (task_dir / "after.dom.txt").read_text(encoding="utf-8")
        self.assertIn("clicked 1", dom_after)
        console_after = (task_dir / "after.console.txt").read_text(encoding="utf-8")
        self.assertNotIn("TypeError", console_after)
        png_after = (task_dir / "after.screenshot.png").read_bytes()
        self.assertTrue(png_after.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertNotEqual(png_after, png)  # the screen really changed
        self.assertIn("ok", proven["after_text"])
        # Both artifacts stay confined inside the task folder.
        for path in task_dir.iterdir():
            self.assertTrue(path.resolve().is_relative_to(task_dir.resolve()))

        # Unapproved push: refused, zero writes (nothing committed), then undo.
        refused = proof.ship(task_id, user_confirmed=False)
        self.assertFalse(refused["ok"])
        self.assertEqual(refused["reason"], "explicit_push_approval_required")
        self.assertFalse(refused["pushed"])
        self.assertEqual(_git(ws, "rev-parse", "HEAD"), base_head)
        self.assertIn("index.html", _git(ws, "status", "--porcelain"))

        # One-tap undo through the seated hash-verified undo path.
        denied = proof.undo(task_id, user_confirmed=False)
        self.assertFalse(denied["ok"])
        self.assertEqual(denied["reason"], "explicit_undo_approval_required")
        self.assertIn("clicked 1", (ws / "index.html").read_text(encoding="utf-8"))
        undone = proof.undo(task_id, user_confirmed=True)
        self.assertTrue(undone["ok"], undone)
        self.assertEqual(undone["state"], "undone")
        self.assertEqual((ws / "index.html").read_text(encoding="utf-8"), BUGGY_HTML)
        self.assertEqual(_git(ws, "rev-parse", "HEAD"), base_head)
        # Nothing left to ship after undo.
        self.assertEqual(proof.ship(task_id, user_confirmed=True)["reason"],
                         "proof_not_complete")

    def test_bug_that_does_not_reproduce_stops_without_fix_claim(self) -> None:
        if not _require_chrome():
            self.skipTest("Chrome not installed on this host")
        wid, ws = self._web_workspace(FIXED_HTML)
        proof = self._proof(self._driver)
        out = proof.start(wid, STEPS)
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "bug_not_reproduced")
        self.assertEqual(out["state"], "not_reproduced")
        self.assertFalse(out["before_failed"])
        # The non-reproduction is still recorded honestly, and no fix is accepted.
        self.assertIn("before.dom.txt", out["before_artifacts"])
        blocked = proof.record_fix(out["task_id"], "some-patch")
        self.assertFalse(blocked["ok"])
        self.assertEqual(blocked["reason"], "proof_not_reproduced")
        self.assertEqual((ws / "index.html").read_text(encoding="utf-8"), FIXED_HTML)
        self.assertEqual(_git(ws, "status", "--porcelain"), "")


class TestFailClosed(_Base):
    def test_missing_preview_fails_closed_as_proof_unavailable(self) -> None:
        # A python workspace has no web preview at all.
        src = _write(self.root / "pysrc", {"app.py": "print('hi')\n"})
        wid = self.svc.submit_local_snapshot(src, source_label="py").workspace_id
        proof = self._proof(self._driver)
        out = proof.start(wid, STEPS)
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "proof_unavailable")
        self.assertEqual(out["state"], "proof_unavailable")
        self.assertEqual(out["before_artifacts"], "")
        self.assertFalse((self.proof_root / wid).exists())

    def test_missing_driver_or_dead_driver_fails_closed(self) -> None:
        wid, ws = self._web_workspace()
        before = (ws / "index.html").read_bytes()

        class _DeadDriver:
            def exchange(self, request):  # noqa: ARG002
                return json.dumps({"ok": False, "reason": "chrome_unavailable"})

        for driver in (None, _DeadDriver()):
            proof = self._proof(driver)
            out = proof.start(wid, STEPS)
            self.assertFalse(out["ok"])
            self.assertEqual(out["reason"], "proof_unavailable")
            self.assertEqual(out["before_artifacts"], "")
        self.assertEqual((ws / "index.html").read_bytes(), before)
        self.assertEqual(_git(ws, "status", "--porcelain"), "")

    def test_bad_steps_and_bad_base_head_are_refused_before_any_run(self) -> None:
        wid, _ws = self._web_workspace()
        proof = self._proof(self._driver)
        for steps, reason in (
            ([], "bad_steps"),
            ([{"action": "eval", "text": "1+1"}], "unknown_step_action"),
            ([{"action": "click", "text": ""}], "bad_step"),
            ([{"action": "click_selector", "selector": "a{color:red}"}], "bad_selector"),
            ([{"action": "click", "text": "x"}] * 12, "too_many_steps"),
        ):
            out = proof.start(wid, steps)
            self.assertFalse(out["ok"])
            self.assertEqual(out["reason"], reason)
        out = proof.start(wid, STEPS, base_head="not-a-sha")
        self.assertEqual(out["reason"], "bad_base_head")
        out = proof.start(wid, STEPS, base_head="0" * 40)
        self.assertEqual(out["reason"], "proof_head_drift")


class TestDriftAndTamper(_Base):
    def test_head_drift_before_fix_produces_zero_writes(self) -> None:
        if not _require_chrome():
            self.skipTest("Chrome not installed on this host")
        wid, ws = self._web_workspace()
        base_head = _git(ws, "rev-parse", "HEAD")
        proof = self._proof(self._driver)
        started = proof.start(wid, STEPS, base_head=base_head)
        self.assertEqual(started["state"], "reproduced")

        # Someone commits to the workspace behind the proof's back.
        (ws / "readme.txt").write_text("moved on\n", encoding="utf-8")
        _git(ws, "add", "-A")
        _git(ws, "commit", "-q", "-m", "drift")
        drifted_head = _git(ws, "rev-parse", "HEAD")
        self.assertNotEqual(drifted_head, base_head)

        # The fix path refuses with zero writes: the patch cannot even be bound.
        model = ScriptedModel([
            _tool("pocket_gen_propose_edits", {
                "edits_json": json.dumps([
                    {"relative_path": "index.html", "replacement": FIXED_HTML,
                     "explanation": "fix"},
                ]),
                "explanation": "fix",
            }),
        ])
        self.svc.generation = type(self.svc.generation)(model)
        reply = self.svc.generate_patch(wid, "fix the counter status update")
        patch_id = str(reply["patch_id"])
        review = self.svc.hunk_review_state(wid, patch_id)
        self.assertEqual(review["status"], "previewed")
        before_repo = _git(ws, "status", "--porcelain")
        bound = proof.record_fix(started["task_id"], patch_id)
        self.assertFalse(bound["ok"])
        self.assertEqual(bound["reason"], "proof_head_drift")
        self.assertEqual(_git(ws, "status", "--porcelain"), before_repo)
        self.assertEqual(_git(ws, "rev-parse", "HEAD"), drifted_head)

    def test_artifact_tamper_and_post_proof_drift_produce_zero_writes(self) -> None:
        if not _require_chrome():
            self.skipTest("Chrome not installed on this host")
        wid, ws = self._web_workspace()
        base_head = _git(ws, "rev-parse", "HEAD")
        proof = self._proof(self._driver)
        started = proof.start(wid, STEPS, base_head=base_head)
        task_id = started["task_id"]
        self._fix_via_seated_flow(proof, wid, task_id)

        # Tamper with the BEFORE artifact before proving: fail closed.
        console_path = self.proof_root / wid / task_id / "before.console.txt"
        console_path.write_text("clean", encoding="utf-8")
        tampered = proof.prove(task_id)
        self.assertFalse(tampered["ok"])
        self.assertEqual(tampered["reason"], "proof_artifact_tampered")
        self.assertEqual(tampered["state"], "refused")
        self.assertFalse(tampered["pushed"])

        # A fresh task proves cleanly, then the workspace drifts before ship.
        started2 = proof.start(wid, STEPS, base_head=base_head)
        # (the workspace is already fixed, so the bug no longer reproduces)
        self.assertEqual(started2["state"], "not_reproduced")

        wid3, ws3 = self._web_workspace()
        base3 = _git(ws3, "rev-parse", "HEAD")
        proof3 = self._proof(self._driver)
        s3 = proof3.start(wid3, STEPS, base_head=base3)
        self.assertEqual(s3["state"], "reproduced")
        self._fix_via_seated_flow(proof3, wid3, s3["task_id"])
        proven = proof3.prove(s3["task_id"])
        self.assertTrue(proven["ok"], proven)
        # Drift after proof: a commit lands before ship -> zero writes.
        (ws3 / "readme.txt").write_text("drift\n", encoding="utf-8")
        _git(ws3, "add", "-A")
        _git(ws3, "commit", "-q", "-m", "drift after proof")
        head_after_drift = _git(ws3, "rev-parse", "HEAD")
        status_after_drift = _git(ws3, "status", "--porcelain")
        shipped = proof3.ship(s3["task_id"], user_confirmed=True)
        self.assertFalse(shipped["ok"])
        self.assertEqual(shipped["reason"], "proof_head_drift")
        self.assertFalse(shipped["pushed"])
        self.assertEqual(_git(ws3, "rev-parse", "HEAD"), head_after_drift)
        self.assertEqual(_git(ws3, "status", "--porcelain"), status_after_drift)
        self.assertEqual(proof3.status(s3["task_id"])["state"], "proven")

        # Manifest tamper after proof: ship refuses with zero writes.
        wid4, ws4 = self._web_workspace()
        base4 = _git(ws4, "rev-parse", "HEAD")
        proof4 = self._proof(self._driver)
        s4 = proof4.start(wid4, STEPS, base_head=base4)
        self._fix_via_seated_flow(proof4, wid4, s4["task_id"])
        self.assertTrue(proof4.prove(s4["task_id"])["ok"])
        manifest_path = self.proof_root / wid4 / s4["task_id"] / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["artifacts"]["after.dom.txt"]["sha256"] = "0" * 64
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        ship4 = proof4.ship(s4["task_id"], user_confirmed=True)
        self.assertFalse(ship4["ok"])
        self.assertEqual(ship4["reason"], "proof_artifact_tampered")
        self.assertEqual(_git(ws4, "rev-parse", "HEAD"), base4)
        self.assertIn("index.html", _git(ws4, "status", "--porcelain"))


class TestArtifactHygiene(_Base):
    def test_secret_in_page_text_refuses_artifacts(self) -> None:
        if not _require_chrome():
            self.skipTest("Chrome not installed on this host")
        token = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2"
        leaky = BUGGY_HTML.replace("<p id=\"status\">idle</p>",
                                   "<p id=\"status\">idle " + token + "</p>")
        wid, _ws = self._web_workspace(leaky)
        proof = self._proof(self._driver)
        out = proof.start(wid, STEPS)
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "proof_artifact_secret_refused")
        self.assertEqual(out["state"], "refused")
        self.assertEqual(out["before_artifacts"], "")
        leaked = [p for p in self.proof_root.rglob("*") if p.is_file()]
        self.assertEqual(leaked, [])
        self.assertNotIn(token, json.dumps(out))

    def test_artifacts_are_size_bounded_per_file_and_per_task(self) -> None:
        if not _require_chrome():
            self.skipTest("Chrome not installed on this host")
        huge = BUGGY_HTML.replace(
            "<h1 id=\"title\">Counter</h1>",
            "<h1 id=\"title\">Counter</h1><pre>" + ("x" * 60000) + "</pre>",
        )
        wid, ws = self._web_workspace(huge)
        proof = self._proof(self._driver)
        out = proof.start(wid, STEPS)
        self.assertTrue(out["ok"], out)
        task_dir = self.proof_root / wid / out["task_id"]
        total = 0
        for path in task_dir.iterdir():
            if path.name == "manifest.json":
                continue
            size = path.stat().st_size
            self.assertLessEqual(size, MAX_ARTIFACT_BYTES, path.name)
            total += size
        self.assertLessEqual(total, MAX_TASK_ARTIFACT_BYTES)
        manifest = json.loads((task_dir / "manifest.json").read_text(encoding="utf-8"))
        for role, meta in manifest["artifacts"].items():
            self.assertEqual(meta["bytes"], (task_dir / role).stat().st_size)
            self.assertEqual(meta["task_id"], out["task_id"])
            self.assertEqual(meta["workspace_id"], wid)
        dom = (task_dir / "before.dom.txt").read_text(encoding="utf-8")
        self.assertLessEqual(len(dom), 4000)
        # The workspace was never written to by the proof run itself.
        self.assertEqual(_git(ws, "status", "--porcelain"), "")


class TestBridgeAndSourceContracts(unittest.TestCase):
    def test_bridge_proof_surface_is_flat_and_never_raises(self):
        from jumi_runtime import android_bridge as bridge

        status = bridge.pocket_proof_status("pf-missing")
        self.assertFalse(status["ok"])
        self.assertEqual(status["reason"], "proof_not_found")
        for value in status.values():
            self.assertIsInstance(value, (str, int, bool)), type(value)
        bad = bridge.pocket_proof_start("missing-ws", "[not json")
        self.assertFalse(bad["ok"])
        for key in ("ok", "reason", "task_id", "state", "before_artifacts",
                    "after_artifacts", "pushed"):
            self.assertIn(key, bad)
        self.assertEqual(bridge.pocket_proof_verify("pf-missing")["reason"],
                         "proof_not_found")
        self.assertEqual(bridge.pocket_proof_ship("pf-missing", True)["reason"],
                         "proof_not_found")
        self.assertEqual(bridge.pocket_proof_undo("pf-missing", True)["reason"],
                         "proof_not_found")
        self.assertEqual(bridge.pocket_proof_fix("pf-missing", "p")["reason"],
                         "proof_not_found")
        art = bridge.pocket_proof_artifact("pf-missing", "before.dom.txt")
        self.assertFalse(art["ok"])
        self.assertEqual(art["bytes"], 0)
        self.assertFalse(bridge.configure_proof_driver(None))
        self.assertFalse(bridge.configure_proof_driver(object()))

    def test_android_driver_and_transport_source_contracts(self):
        driver_path = APP / "src/main/java/dev/jumi/voice/pocketruntime/PocketProofWebDriver.kt"
        self.assertTrue(driver_path.is_file())
        driver = driver_path.read_text(encoding="utf-8")
        for token in (
            "class PocketProofWebDriver",
            "fun exchange(requestJson: String): String",
            "javaScriptEnabled = true",
            "127.0.0.1",
            "shouldInterceptRequest",
            "capturePicture",
            "driver_failed",
            "preview_start_failed",
            "element_not_found",
            "text_not_found",
            "screenshot_b64",
        ):
            self.assertIn(token, driver, token)
        transport = (APP / "src/main/java/dev/jumi/voice/ChaquopyVoiceTransport.kt").read_text(
            encoding="utf-8")
        self.assertIn('"configure_proof_driver"', transport)
        self.assertIn("PocketProofWebDriver", transport)
        # Python driver script stays in the shipped python folder.
        self.assertTrue(
            (APP / "src/main/python/jumi_runtime/pocket_runtime/proof_web_driver.mjs").is_file())

    def test_proof_driver_script_has_no_network_escape(self):
        script = (APP / "src/main/python/jumi_runtime/pocket_runtime/proof_web_driver.mjs").read_text(
            encoding="utf-8")
        for token in (
            "MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
            "listen(0, '127.0.0.1'",
            "chrome_unavailable",
            "Page.captureScreenshot",
            "Runtime.exceptionThrown",
            "expect_text",
            "click_selector",
        ):
            self.assertIn(token, script, token)


def _digest_of(steps: list[dict]) -> str:
    import hashlib

    payload = json.dumps(steps, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()
