"""Tests for the Pocket Runtime generation + test + fix loop (phone flow).

Covers: strict generation tool schema + rejections/counters, index-first
relevant file reading, diff preview always before apply, approval gate,
confined edits + postcondition verification + reindex, background test job
(pause/resume/stop/take-control, app-kill resume without duplicate side
effects, timeout, thermal pacing), unsupported toolchain BLOCKED reasons,
secret-free logs, one bounded fix round from real failure output, honest
report, measurement extensions, bridge/Kotlin wiring, and the untouched
no-model fast path.
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "main" / "python"))

from jumi_runtime.model import Proposal, ScriptedModel, UnconfiguredModel
from jumi_runtime.on_device_llm import ModelManifest, OnDeviceLLM
from jumi_runtime.pocket_runtime.codeloop import (
    GenerationFailed,
    GenerationUnavailable,
    run_generation_schema_correctness,
)
from jumi_runtime.pocket_runtime.isolated_runner import (
    ANDROID_ISOLATION_LEVEL,
    HOST_ISOLATION_LEVEL,
    clear_android_isolated_runner,
    install_android_isolated_runner,
)
from jumi_runtime.pocket_runtime.jobs import JobControlError, SimulatedAppKill
from jumi_runtime.pocket_runtime.measure import (
    find_banned_claims,
    measure_generation_latency,
    measure_task_loop,
    measure_test_job_duration,
    run_generation_tool_correctness,
)
from jumi_runtime.pocket_runtime.service import PocketRuntimeService
from jumi_runtime.pocket_runtime.testrunner import BlockedRunError, discover_test_plan

REPO_ROOT = Path(__file__).resolve().parents[6]


def _write(root: Path, files: dict[str, str]) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return root


def _python_project(root: Path, *, calc_body: str, with_marker_test: bool = False) -> Path:
    files = {
        "README.md": "# demo\nsmall python project\n",
        "app/__init__.py": "",
        "app/calc.py": calc_body,
    }
    if with_marker_test:
        files["tests/__init__.py"] = ""
        files["tests/test_marker.py"] = (
            "import unittest\n"
            "from pathlib import Path\n"
            "class MarkerTest(unittest.TestCase):\n"
            "    def test_marker(self):\n"
            "        Path('runs.txt').open('a', encoding='utf-8').write('run\\n')\n"
            "        self.assertTrue(True)\n"
        )
    else:
        files["tests/__init__.py"] = ""
        files["tests/test_calc.py"] = (
            "import unittest\n"
            "from app.calc import double\n"
            "class CalcTest(unittest.TestCase):\n"
            "    def test_double(self):\n"
            "        self.assertEqual(double(4), 8)\n"
        )
    return _write(root, files)


def _tool_answer(tool: str, arguments: dict) -> Proposal:
    return Proposal(kind="answer", answer=json.dumps({"tool": tool, "arguments": arguments}))


class AlwaysPatchModel:
    """Deterministic test double: always proposes the same narrow edit."""

    def __init__(self, relative_path: str, replacement: str) -> None:
        self.relative_path = relative_path
        self.replacement = replacement
        self.seen: list[str] = []
        self.calls = 0

    def propose(self, prompt: str, tools: list[dict]) -> Proposal:
        self.seen.append(prompt)
        self.calls += 1
        return Proposal(
            kind="tool",
            tool="pocket_gen_propose_edit",
            args={"relative_path": self.relative_path, "replacement": self.replacement},
        )


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.workspaces = self.root / "workspaces"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _svc(self, *, generator=None, device_state_provider=None) -> PocketRuntimeService:
        return PocketRuntimeService(
            self.workspaces,
            generator=generator,
            device_state_provider=device_state_provider,
        )

    def _import(self, svc: PocketRuntimeService, source: Path) -> str:
        return svc.submit_local_snapshot(source, source_label="fixture").workspace_id


class TestGenerationLoop(_Base):
    def test_diff_before_apply_approval_gate_index_update_and_postcondition(self) -> None:
        src = _python_project(self.root / "src", calc_body="def double(value):\n    return value * 3\n")
        replacement = "def double(value):\n    return value * 2\n\ndef fresh_helper():\n    return 2\n"
        model = ScriptedModel(
            [
                _tool_answer(
                    "pocket_gen_plan",
                    {"summary": "make double return value*2", "targets_json": '["app/calc.py"]'},
                ),
                _tool_answer(
                    "pocket_gen_propose_edit",
                    {"relative_path": "app/calc.py", "replacement": replacement, "explanation": "fix"},
                ),
            ]
        )
        svc = self._svc(generator=model)
        wid = self._import(svc, src)

        # Banglish instruction is accepted verbatim.
        reply = svc.generate_patch(wid, "double function ta thik koro, value * 2 return koruk")
        self.assertEqual(reply["status"], "patch_ready")
        self.assertFalse(reply["applied"])
        self.assertIn("-    return value * 3", reply["diff_text"])
        self.assertIn("+    return value * 2", reply["diff_text"])
        self.assertEqual(len(reply["old_sha256"]), 64)
        self.assertEqual(len(reply["new_sha256"]), 64)
        # Relevant-file reading from the index happened before generation.
        first_prompt = model.seen[0]
        self.assertIn("app/calc.py", first_prompt)
        self.assertIn("return value * 3", first_prompt)
        self.assertIn("Instruction:", first_prompt)
        # Diff preview never modified the file.
        content, old_sha = svc.read_file(wid, "app/calc.py")
        self.assertEqual(content, "def double(value):\n    return value * 3\n")
        self.assertEqual(old_sha, reply["old_sha256"])
        symbols_before = {s["name"] for s in svc.index_summary(wid)["symbols"]}
        self.assertNotIn("fresh_helper", symbols_before)

        # Approval gate is in charge: no apply without explicit confirmation.
        with self.assertRaises(PermissionError):
            svc.approve_patch(wid, reply["patch_id"], user_confirmed=False)
        with self.assertRaises(KeyError):
            svc.approve_patch(wid, "ffffffffffff", user_confirmed=True)
        self.assertEqual(svc.read_file(wid, "app/calc.py")[0], "def double(value):\n    return value * 3\n")

        applied = svc.approve_patch(wid, reply["patch_id"], user_confirmed=True)
        self.assertEqual(applied["status"], "applied")
        self.assertTrue(applied["verified"])
        post = applied["postcondition"]
        self.assertTrue(post["digest_matches"])
        self.assertTrue(post["content_sha_matches"])
        self.assertTrue(post["index_rebuilt"])
        self.assertTrue(post["index_has_path"])
        # File changed only after approval, index re-read the new symbol.
        self.assertEqual(svc.read_file(wid, "app/calc.py")[0], replacement)
        self.assertIn("fresh_helper", {s["name"] for s in svc.index_summary(wid)["symbols"]})
        # Re-approving an applied patch fails closed.
        with self.assertRaises(RuntimeError):
            svc.approve_patch(wid, reply["patch_id"], user_confirmed=True)

    def test_stale_preview_is_rejected_before_apply(self) -> None:
        src = _python_project(self.root / "src", calc_body="def double(value):\n    return value * 3\n")
        model = AlwaysPatchModel("app/calc.py", "def double(value):\n    return value * 2\n")
        svc = self._svc(generator=model)
        wid = self._import(svc, src)
        reply = svc.generate_patch(wid, "fix double to value times 2")
        # Someone else edits the file after the preview.
        _, sha = svc.read_file(wid, "app/calc.py")
        svc.apply_edit(
            wid,
            "app/calc.py",
            "def double(value):\n    return value\n",
            expected_sha256=sha,
            user_confirmed=True,
        )
        with self.assertRaises(RuntimeError):
            svc.approve_patch(wid, reply["patch_id"], user_confirmed=True)
        self.assertEqual(svc.read_file(wid, "app/calc.py")[0], "def double(value):\n    return value\n")

    def test_generation_schema_rejections_are_counted_fail_closed(self) -> None:
        src = _python_project(self.root / "src", calc_body="def double(value):\n    return value * 3\n")
        model = ScriptedModel(
            [
                Proposal(kind="answer", answer="this is not json"),
                _tool_answer("pocket_apply_edit", {"workspace_id": "wf"}),
                Proposal(
                    kind="answer",
                    answer=json.dumps(
                        {
                            "tool": "pocket_gen_propose_edit",
                            "arguments": {"relative_path": "app/calc.py"},
                        }
                    ),
                ),
                _tool_answer("pocket_gen_answer", {"text": "cannot patch safely"}),
            ]
        )
        svc = self._svc(generator=model)
        wid = self._import(svc, src)
        with self.assertRaises(GenerationFailed) as ctx:
            svc.generate_patch(wid, "change the double function")
        self.assertEqual(ctx.exception.code, "no_patch_proposed")
        status = svc.generation_status()
        stats = status["tool_call_correctness"]
        self.assertEqual(stats["attempts"], 4)
        self.assertEqual(stats["rejected"], 3)
        self.assertEqual(stats["accepted"], 1)
        self.assertEqual(stats["executed_ok"], 1)
        self.assertIn("generation_not_json_tool_call", stats["rejection_reasons"])
        self.assertIn("unknown_tool", stats["rejection_reasons"])
        self.assertIn("missing_argument", stats["rejection_reasons"])
        self.assertEqual(svc.read_file(wid, "app/calc.py")[0], "def double(value):\n    return value * 3\n")
        self.assertEqual(svc.tasks.latest_for_workspace(wid)["status"], "no_patch_proposed")

    def test_generation_unavailable_fails_closed_never_fakes(self) -> None:
        src = _python_project(self.root / "src", calc_body="def double(value):\n    return value * 3\n")
        svc = self._svc()
        wid = self._import(svc, src)
        with self.assertRaises(GenerationUnavailable) as ctx:
            svc.generate_patch(wid, "fix double")
        self.assertEqual(ctx.exception.code, "generation_unavailable")
        self.assertFalse(svc.generation_status()["available"])

        svc_unconf = self._svc(generator=UnconfiguredModel())
        wid2 = self._import(svc_unconf, src)
        with self.assertRaises(GenerationUnavailable) as ctx2:
            svc_unconf.generate_patch(wid2, "fix double")
        self.assertEqual(ctx2.exception.code, "generation_unavailable")

        unloaded = OnDeviceLLM(ModelManifest("jumi-1", str(self.root / "missing.gguf"), "Q4_K_M", "NNAPI"))
        svc_slot = self._svc(generator=unloaded)
        wid3 = self._import(svc_slot, src)
        self.assertFalse(svc_slot.generation_status()["available"])
        with self.assertRaises(GenerationUnavailable) as ctx3:
            svc_slot.generate_patch(wid3, "fix double")
        self.assertEqual(ctx3.exception.code, "generation_slot_not_loaded")

        # The strict tool executor path is fail-closed too, with a reason code.
        outcome = svc.tool_executor().execute(
            {"tool": "pocket_generate_patch", "arguments": {"workspace_id": wid, "instruction": "fix"}}
        )
        self.assertFalse(outcome.ok)
        self.assertTrue(outcome.executed)
        self.assertEqual(outcome.reason, "generation_unavailable")

    def test_confined_workspace_rejects_escape_proposals(self) -> None:
        src = _python_project(self.root / "src", calc_body="def double(value):\n    return value * 3\n")
        model = ScriptedModel(
            [
                _tool_answer("pocket_gen_propose_edit", {"relative_path": "../escape.txt", "replacement": "x"}),
                _tool_answer("pocket_gen_answer", {"text": "no safe patch"}),
            ]
        )
        svc = self._svc(generator=model)
        wid = self._import(svc, src)
        with self.assertRaises(GenerationFailed):
            svc.generate_patch(wid, "write something")
        self.assertFalse((self.workspaces.parent / "escape.txt").exists())
        self.assertFalse((self.workspaces / "escape.txt").exists())
        stats = svc.generation_status()["tool_call_correctness"]
        self.assertGreaterEqual(stats["executed_failed"], 1)
        patches_dir = self.workspaces / "_state" / "patches"
        self.assertEqual(list(patches_dir.glob("*.json")) if patches_dir.exists() else [], [])


class TestBackgroundTestRunner(_Base):
    def _approved(self, svc: PocketRuntimeService, src: Path) -> str:
        wid = self._import(svc, src)
        svc.approve_inspection(wid, user_confirmed=True)
        return wid

    def test_python_unittest_job_runs_and_passes_via_isolated_runner(self) -> None:
        src = _python_project(self.root / "src", calc_body="def double(value):\n    return value * 2\n")
        svc = self._svc()
        wid = self._approved(svc, src)
        plan = svc.discover_tests(wid)
        self.assertEqual(plan["status"], "ready")
        self.assertIn(plan["toolchain"], ("python_unittest", "python_pytest"))
        reply = svc.run_tests(wid)
        self.assertEqual(reply["status"], "passed", reply)
        self.assertFalse(reply["blocked"])
        self.assertFalse(reply["network_allowed"])
        self.assertEqual(reply["job_state"], "completed")
        self.assertTrue(reply["job_id"])
        job = svc.jobs.get(reply["job_id"])
        self.assertEqual(job.kind, "test")
        self.assertEqual(job.state, "completed")
        run_dir = self.workspaces / "_state" / "testruns" / reply["job_id"]
        self.assertTrue((run_dir / "result.json").is_file())
        self.assertTrue((run_dir / "stdout.log").is_file())

    def test_run_requires_approval_gate(self) -> None:
        src = _python_project(self.root / "src", calc_body="def double(value):\n    return value * 2\n")
        svc = self._svc()
        wid = self._import(svc, src)
        reply = svc.run_tests(wid)
        self.assertEqual(reply["status"], "blocked")
        self.assertEqual(reply["reason"], "explicit_user_approval_required_before_run")
        self.assertEqual([j for j in svc.jobs.all_jobs() if j.kind == "test"], [])

    def test_pause_resume_take_control_and_thermal_pacing(self) -> None:
        src = _python_project(
            self.root / "src",
            calc_body="def double(value):\n    return value * 2\n",
            with_marker_test=True,
        )
        state = {"thermal": 4, "battery": 80, "charging": True}
        svc = self._svc(
            device_state_provider=lambda: {
                "thermal_status": state["thermal"],
                "battery_percent": state["battery"],
                "charging": state["charging"],
                "source": "android_host",
            }
        )
        wid = self._approved(svc, src)
        ws = svc._require(wid).workspace_path
        executions = {"n": 0}
        original_run = svc.runner.run

        def counting_run(req):
            executions["n"] += 1
            return original_run(req)

        svc.runner.run = counting_run  # type: ignore[method-assign]
        paused = svc.run_tests(wid)
        self.assertEqual(paused["status"], "paused")
        self.assertEqual(paused["job_state"], "paused")
        self.assertFalse((ws / "runs.txt").exists())  # paused before execution
        self.assertEqual(executions["n"], 0)

        state["thermal"] = 0
        resumed = svc.test_control(wid, "resume", job_id=paused["job_id"])
        self.assertEqual(resumed["job"]["state"], "completed")
        self.assertEqual(resumed["test"]["status"], "passed")
        self.assertEqual(executions["n"], 1)
        # The marker write happened in the disposable copy: the real cloned
        # workspace is unchanged and the write comes back as a diff proposal.
        self.assertFalse((ws / "runs.txt").exists())
        proposals = resumed["test"]["proposed_diffs"]
        self.assertTrue(
            any(p["relative_path"] == "runs.txt" and p["change"] == "added" for p in proposals),
            proposals,
        )
        self.assertEqual(resumed["test"]["isolation_level"], HOST_ISOLATION_LEVEL)
        self.assertFalse((self.workspaces / "_runner").exists())

        # take_control blocks auto-resume until released
        paused2 = svc.run_tests(wid)
        self.assertEqual(paused2["status"], "passed")  # not paused now; start a new paused job
        self.assertEqual(executions["n"], 2)
        state["thermal"] = 4
        paused3 = svc.run_tests(wid)
        self.assertEqual(paused3["status"], "paused")
        taken = svc.test_control(wid, "take_control", job_id=paused3["job_id"])
        self.assertEqual(taken["job"]["control"], "user")
        with self.assertRaises(JobControlError):
            svc.test_control(wid, "resume", job_id=paused3["job_id"])
        svc.jobs.release_control(paused3["job_id"])
        state["thermal"] = 0
        done = svc.test_control(wid, "resume", job_id=paused3["job_id"])
        self.assertEqual(done["test"]["status"], "passed")
        self.assertEqual(executions["n"], 3)
        # stop on a paused job is terminal and never executes
        state["thermal"] = 4
        paused4 = svc.run_tests(wid)
        stopped = svc.test_control(wid, "stop", job_id=paused4["job_id"])
        self.assertEqual(stopped["test"]["status"], "stopped")
        after_stop = svc.test_control(wid, "resume", job_id=paused4["job_id"])
        self.assertEqual(after_stop["job"]["state"], "stopped")
        self.assertEqual(executions["n"], 3)
        # Main cloned workspace never written by any run.
        self.assertFalse((ws / "runs.txt").exists())

    def test_app_kill_resume_does_not_duplicate_test_side_effects(self) -> None:
        src = _python_project(
            self.root / "src",
            calc_body="def double(value):\n    return value * 2\n",
            with_marker_test=True,
        )
        svc1 = self._svc()
        wid = self._approved(svc1, src)
        original = svc1._test_step_fns

        def kill_after_receipt(job_id: str):
            fns = original(job_id)
            run_fn = fns["run"]

            def killed(job):
                run_fn(job)  # executes tests + writes receipt
                raise SimulatedAppKill("android killed the app")

            fns["run"] = killed
            return fns

        executions = {"n": 0}

        def counting_run(svc):
            original = svc.runner.run

            def wrapped(req):
                executions["n"] += 1
                return original(req)

            svc.runner.run = wrapped  # type: ignore[method-assign]

        svc1._test_step_fns = kill_after_receipt  # type: ignore[method-assign]
        counting_run(svc1)
        with self.assertRaises(SimulatedAppKill):
            svc1.run_tests(wid)
        job = svc1.jobs.all_jobs()[-1]
        self.assertEqual(job.kind, "test")
        self.assertEqual(job.state, "running")
        self.assertEqual(job.completed_steps, ["discover"])
        ws = svc1._require(wid).workspace_path
        self.assertEqual(executions["n"], 1)
        self.assertFalse((ws / "runs.txt").exists())
        self.assertFalse((self.workspaces / "_runner").exists())

        # Fresh service instance over the same app-private directory (app restart).
        svc2 = self._svc()
        counting_run(svc2)
        resumed = svc2.resume_job(job.job_id)
        self.assertEqual(resumed["state"], "completed")
        final_job = svc2.jobs.get(job.job_id)
        self.assertEqual(final_job.state, "completed")
        self.assertEqual(final_job.completed_steps, ["discover", "run", "finalize"])
        self.assertTrue(final_job.step_results["run"].get("reused"))
        # The receipt written before the abrupt kill was reused: the runner was
        # not executed a second time and the main workspace was never written.
        self.assertEqual(executions["n"], 1)
        self.assertFalse((ws / "runs.txt").exists())
        reused_proposals = final_job.step_results["run"]["receipt"]["proposed_diffs"]
        self.assertTrue(
            any(p["relative_path"] == "runs.txt" and p["change"] == "added" for p in reused_proposals)
        )

    def test_timeout_is_reported_honestly(self) -> None:
        src = _write(
            self.root / "src",
            {
                "app/__init__.py": "",
                "tests/__init__.py": "",
                "tests/test_slow.py": (
                    "import time, unittest\n"
                    "class SlowTest(unittest.TestCase):\n"
                    "    def test_slow(self):\n"
                    "        time.sleep(5)\n"
                    "        self.assertTrue(True)\n"
                ),
            },
        )
        svc = self._svc()
        wid = self._approved(svc, src)
        reply = svc.run_tests(wid, timeout_seconds=1)
        self.assertEqual(reply["status"], "timed_out")
        self.assertTrue(reply["timed_out"])
        self.assertEqual(reply["job_state"], "failed")
        self.assertLess(reply["duration_seconds"], 4.0)
        self.assertFalse(reply["network_allowed"])
        job = svc.jobs.get(reply["job_id"])
        self.assertEqual(job.error, "timed_out")

    def test_per_agent_isolation(self) -> None:
        src = _python_project(self.root / "src", calc_body="def double(value):\n    return value * 2\n")
        svc = self._svc()
        wid = self._approved(svc, src)
        a = svc.run_tests(wid, agent_id="agent-a")
        b = svc.run_tests(wid, agent_id="agent-b")
        self.assertEqual(a["status"], "passed")
        self.assertEqual(b["status"], "passed")
        self.assertNotEqual(a["job_id"], b["job_id"])
        self.assertEqual(svc.jobs.get(a["job_id"]).meta["agent_id"], "agent-a")
        self.assertEqual(svc.jobs.get(b["job_id"]).meta["agent_id"], "agent-b")
        dirs = sorted(p.name for p in (self.workspaces / "_state" / "testruns").iterdir() if p.is_dir())
        self.assertIn(a["job_id"], dirs)
        self.assertIn(b["job_id"], dirs)
        controlled = svc.test_control(wid, "stop", job_id=a["job_id"])
        self.assertEqual(controlled["job"]["job_id"], a["job_id"])
        self.assertEqual(svc.jobs.get(b["job_id"]).state, "completed")

    def test_android_routes_to_isolated_process_boundary(self) -> None:
        src = _python_project(self.root / "src", calc_body="def double(value):\n    return value * 2\n")
        svc = self._svc()
        wid = self._approved(svc, src)
        had = hasattr(sys, "getandroidapilevel")
        old = getattr(sys, "getandroidapilevel", None)
        clear_android_isolated_runner()
        sys.getandroidapilevel = lambda: 34  # type: ignore[attr-defined]
        try:
            # No isolatedProcess boundary wired: fail closed with an honest,
            # specific reason (the old blanket kernel-runner block is gone).
            reply = svc.run_tests(wid)
            self.assertEqual(reply["status"], "blocked")
            self.assertTrue(reply["blocked"])
            self.assertEqual(reply["reason"], "android_isolated_runner_unavailable")
            self.assertNotEqual(reply["reason"], "blocked_android_no_kernel_isolated_runner")

            # A host-supplied Android isolated runner boundary receives the job;
            # this process never executes the project tests itself.
            seen: list[dict] = []

            class _Boundary:
                def capabilities(self):
                    return {"python_unittest": True, "python_pytest": True, "node_test": False}

                def execute(self, request: dict):
                    seen.append(dict(request))
                    return {
                        "status": "completed",
                        "exit_code": 0,
                        "duration_seconds": 0.02,
                        "stdout_log": "isolated-process-test-ok",
                        "stderr_log": "",
                        "cleanup": {
                            "disposable_workspace_removed": True,
                            "runner_scratch_removed": True,
                        },
                    }

            self.assertTrue(install_android_isolated_runner(_Boundary()))
            routed = svc.run_tests(wid)
            self.assertEqual(routed["status"], "passed", routed)
            self.assertEqual(routed["isolation_level"], ANDROID_ISOLATION_LEVEL)
            self.assertEqual(len(seen), 1)
            self.assertEqual(seen[0]["snapshot_ref"], wid)
            self.assertEqual(seen[0]["network_policy"], "denied")

            # node_test is not genuinely hosted by the isolated host -> blocked.
            node = _write(
                self.root / "nodeblocked",
                {
                    "package.json": json.dumps({"name": "n", "scripts": {"test": "node --test"}}),
                    "a.test.js": "const test=require('node:test'); test('ok',()=>{});\n",
                },
            )
            nid = svc.submit_local_snapshot(node, source_label="node").workspace_id
            svc.approve_inspection(nid, user_confirmed=True)
            nreply = svc.run_tests(nid)
            self.assertEqual(nreply["status"], "blocked")
            self.assertEqual(nreply["reason"], "android_isolated_toolchain_unavailable:node_test")
            self.assertEqual(len(seen), 1)
        finally:
            clear_android_isolated_runner()
            if had:
                sys.getandroidapilevel = old  # type: ignore[attr-defined]
            else:
                delattr(sys, "getandroidapilevel")

    def test_unsupported_toolchains_and_scripts_are_blocked_with_reason(self) -> None:
        svc = self._svc()
        # Static web: supported category but no recognised tests.
        static = _write(self.root / "static", {"index.html": "<h1>hi</h1>\n"})
        wid = svc.submit_local_snapshot(static, source_label="static").workspace_id
        svc.approve_inspection(wid, user_confirmed=True)
        blocked = svc.run_tests(wid)
        self.assertEqual(blocked["status"], "blocked")
        self.assertEqual(blocked["reason"], "no_supported_tests:static_web")
        # Gradle is unsupported outright and cannot be approved.
        gradle = _write(
            self.root / "gradle",
            {"build.gradle.kts": "plugins {}\n", "settings.gradle.kts": "rootProject.name=\"x\"\n"},
        )
        gid = svc.submit_local_snapshot(gradle, source_label="gradle").workspace_id
        with self.assertRaises(ValueError):
            svc.approve_inspection(gid, user_confirmed=True)
        greply = svc.run_tests(gid)
        self.assertEqual(greply["status"], "blocked")
        self.assertEqual(greply["reason"], "unsupported_toolchain:android_gradle")
        # Docker unsupported.
        docker = _write(self.root / "docker", {"Dockerfile": "FROM scratch\n", "app.py": "print(1)\n"})
        did = svc.submit_local_snapshot(docker, source_label="docker").workspace_id
        dreply = svc.run_tests(did)
        self.assertEqual(dreply["status"], "blocked")
        self.assertEqual(dreply["reason"], "unsupported_toolchain:docker_container")
        # Node package.json test script with shell metacharacters is blocked.
        node = _write(
            self.root / "node",
            {
                "package.json": json.dumps({"name": "n", "scripts": {"test": "rm -rf / && node --test"}}),
                "index.js": "console.log(1)\n",
            },
        )
        nid = svc.submit_local_snapshot(node, source_label="node").workspace_id
        svc.approve_inspection(nid, user_confirmed=True)
        nreply = svc.run_tests(nid)
        self.assertEqual(nreply["status"], "blocked")
        self.assertEqual(nreply["reason"], "unsupported_test_script:shell_metacharacters")
        # Python project without any test files is blocked, never a fake pass.
        no_tests = _write(self.root / "notests", {"app.py": "print(1)\n"})
        pid = svc.submit_local_snapshot(no_tests, source_label="no-tests").workspace_id
        svc.approve_inspection(pid, user_confirmed=True)
        preply = svc.run_tests(pid)
        self.assertEqual(preply["status"], "blocked")
        self.assertEqual(preply["reason"], "no_supported_tests:python")
        self.assertEqual([j for j in svc.jobs.all_jobs() if j.kind == "test"], [])

    def test_node_allowlisted_discovery(self) -> None:
        node = _write(
            self.root / "node-ok",
            {
                "package.json": json.dumps({"name": "n", "scripts": {"test": "node --test"}}),
                "a.test.js": "const test=require('node:test'); test('ok', () => {});\n",
            },
        )
        from jumi_runtime.pocket_runtime.classifier import classify_repository

        plan = discover_test_plan(node, classify_repository(node))
        self.assertEqual(plan.status, "ready")
        self.assertEqual(plan.toolchain, "node_test")
        self.assertEqual(plan.command[:2], ("node", "--test"))
        self.assertIn("a.test.js", plan.command)

    def test_secret_free_logs_and_state(self) -> None:
        secret = "ghp_" + "A" * 32
        bearer = "sktest_" + "B" * 24
        src = _write(
            self.root / "src",
            {
                "app/__init__.py": "",
                "tests/__init__.py": "",
                "tests/test_secret.py": (
                    "import unittest\n"
                    "class SecretTest(unittest.TestCase):\n"
                    "    def test_prints(self):\n"
                    f"        print('token=' + {('ghp_' + 'A' * 32)!r})\n"
                    f"        print('Authorization: Bearer ' + {('sktest_' + 'B' * 24)!r})\n"
                    "        self.assertTrue(True)\n"
                ),
            },
        )
        svc = self._svc()
        wid = self._approved(svc, src)
        reply = svc.run_tests(wid)
        self.assertEqual(reply["status"], "passed", reply)
        self.assertIn("[REDACTED]", reply["stdout_log"])
        self.assertNotIn(secret, reply["stdout_log"])
        self.assertNotIn(bearer, reply["stdout_log"])
        state = self.workspaces / "_state"
        for path in state.rglob("*"):
            if path.is_file():
                text = path.read_bytes().decode("utf-8", errors="ignore")
                self.assertNotIn(secret, text, str(path))
                self.assertNotIn(bearer, text, str(path))


class TestFixLoopAndReport(_Base):
    def test_bounded_fix_rounds_from_real_failure_output(self) -> None:
        src = _write(
            self.root / "src",
            {
                "README.md": "# demo\nvalue logic\n",
                "app/__init__.py": "",
                "app/logic.py": "def value():\n    return 1\n",
                "tests/__init__.py": "",
                "tests/test_logic.py": (
                    "import unittest\n"
                    "from app.logic import value\n"
                    "class LogicTest(unittest.TestCase):\n"
                    "    def test_value(self):\n"
                    "        self.assertEqual(value(), 2)\n"
                ),
            },
        )
        model = ScriptedModel(
            [
                _tool_answer("pocket_gen_propose_edit", {"relative_path": "app/logic.py", "replacement": "def value():\n    return 3\n"}),
                _tool_answer("pocket_gen_propose_edit", {"relative_path": "app/logic.py", "replacement": "def value():\n    return 2\n"}),
            ]
        )
        svc = self._svc(generator=model)
        wid = self._import(svc, src)
        svc.approve_inspection(wid, user_confirmed=True)

        first = svc.generate_patch(wid, "make value return 2")
        self.assertEqual(first["status"], "patch_ready")
        applied = svc.approve_patch(wid, first["patch_id"], user_confirmed=True)
        self.assertTrue(applied["verified"])
        self.assertIsNone(applied["test"])  # approval gate: edit never silently runs tests
        task_id = first["task_id"]
        # An approved edit clears the previous run approval; the user must
        # explicitly approve running the modified project again.
        self.assertFalse(svc._require(wid).run_approved_by_user)
        blocked = svc.run_tests(wid, task_id=task_id)
        self.assertEqual(blocked["status"], "blocked")
        self.assertEqual(blocked["reason"], "explicit_user_approval_required_before_run")
        svc.approve_inspection(wid, user_confirmed=True)

        failed = svc.run_tests(wid, task_id=task_id)
        self.assertEqual(failed["status"], "failed", failed)
        self.assertIn("AssertionError", failed["stderr_log"] + failed["stdout_log"])

        fix = svc.generate_fix(wid, task_id)
        self.assertEqual(fix["kind"], "fix")
        self.assertEqual(fix["round_no"], 1)
        self.assertEqual(fix["status"], "fix_patch_ready")
        self.assertIn("+    return 2", fix["diff_text"])
        self.assertIn("AssertionError", model.seen[-1])  # real failure output fed back
        # Still not applied before approval.
        self.assertEqual(svc.read_file(wid, "app/logic.py")[0], "def value():\n    return 3\n")
        # A second fix cannot be requested while the first fix patch is still
        # waiting for its own hunk approval (no round auto-applies).
        with self.assertRaises(GenerationFailed) as ctx:
            svc.generate_fix(wid, task_id)
        self.assertEqual(ctx.exception.code, "fix_patch_already_pending")

        fixed = svc.approve_patch(wid, fix["patch_id"], user_confirmed=True)
        self.assertTrue(fixed["verified"])
        self.assertIsNone(fixed["test"])
        self.assertEqual(svc.read_file(wid, "app/logic.py")[0], "def value():\n    return 2\n")
        # Re-run verification only after the fresh explicit run approval.
        svc.approve_inspection(wid, user_confirmed=True)
        rerun = svc.run_tests(wid, task_id=task_id)
        self.assertEqual(rerun["status"], "passed", rerun)

        report = svc.report_task(wid, task_id)
        self.assertEqual(report["status"], "tests_passed")
        self.assertEqual(report["fix_rounds"], 1)
        self.assertEqual(report["fix_limit"], 2)
        self.assertEqual(report["round_limit"], 3)
        self.assertEqual(report["final"]["outcome"], "done")
        self.assertEqual(report["tests"]["status"], "passed")
        passed_stages = [row["stage"] for row in report["passed"]]
        self.assertIn("generate_initial", passed_stages)
        self.assertIn("apply_initial", passed_stages)
        self.assertIn("apply_fix", passed_stages)
        self.assertIn("test", passed_stages)
        self.assertTrue(any(row["stage"] == "test" for row in report["failed"]))
        self.assertEqual(report["generation"]["model_calls"], 2)
        self.assertGreater(report["test_duration_seconds"], 0.0)

    def test_fix_requires_a_failing_test(self) -> None:
        src = _python_project(self.root / "src", calc_body="def double(value):\n    return value * 3\n")
        svc = self._svc(generator=AlwaysPatchModel("app/calc.py", "def double(value):\n    return value * 2\n"))
        wid = self._import(svc, src)
        first = svc.generate_patch(wid, "fix double")
        svc.approve_patch(wid, first["patch_id"], user_confirmed=True)
        with self.assertRaises(GenerationFailed) as ctx:
            svc.generate_fix(wid, first["task_id"])
        self.assertEqual(ctx.exception.code, "no_failing_test_to_fix")

    def test_report_after_blocked_tests_is_honest(self) -> None:
        src = _python_project(self.root / "src", calc_body="def double(value):\n    return value * 3\n")
        svc = self._svc(generator=AlwaysPatchModel("app/calc.py", "def double(value):\n    return value * 2\n"))
        wid = self._import(svc, src)
        # No run approval: tests stay blocked and the report says blocked.
        first = svc.generate_patch(wid, "fix double")
        svc.approve_patch(wid, first["patch_id"], user_confirmed=True)
        blocked = svc.run_tests(wid, task_id=first["task_id"])
        self.assertEqual(blocked["status"], "blocked")
        report = svc.report_task(wid, first["task_id"])
        self.assertEqual(report["status"], "tests_blocked")
        self.assertTrue(any(row["stage"] == "test" for row in report["blocked"]))
        self.assertIsNone(report["tests"]["exit_code"])


class TestMeasurementExtension(_Base):
    def test_generation_schema_correctness_and_blocked_labels(self) -> None:
        schema = run_generation_tool_correctness()
        self.assertEqual(schema["total"], 16)
        self.assertEqual(schema["correct"], 16)
        self.assertEqual(schema["correctness_rate"], 1.0)
        self.assertGreater(schema["executor_stats"]["rejected"], 0)

        src = _python_project(self.root / "src", calc_body="def double(value):\n    return value * 3\n")
        svc = self._svc()
        wid = self._import(svc, src)
        lat = measure_generation_latency(svc, wid)
        self.assertEqual(lat["status"], "blocked")
        self.assertEqual(lat["reason"], "generation_unavailable")
        loop = measure_task_loop(svc, wid)
        self.assertEqual(loop["generation_latency"]["status"], "blocked")
        self.assertEqual(loop["test_job"]["status"], "blocked")
        self.assertEqual(loop["status"], "estimate_only_unmeasured")
        self.assertIsNone(loop["measured_percent_points_per_task"])
        self.assertEqual(find_banned_claims(json.dumps(loop)), [])

    def test_task_loop_measurement_with_generation_and_test_job(self) -> None:
        src = _write(
            self.root / "src",
            {
                "README.md": "# demo\nvalue logic\n",
                "app/__init__.py": "",
                "app/logic.py": "def value():\n    return 2\n",
                "tests/__init__.py": "",
                "tests/test_logic.py": (
                    "import unittest\n"
                    "from app.logic import value\n"
                    "class LogicTest(unittest.TestCase):\n"
                    "    def test_value(self):\n"
                    "        self.assertEqual(value(), 2)\n"
                ),
            },
        )
        model = AlwaysPatchModel(
            "app/logic.py", "def value():\n    return 2\n\ndef extra():\n    return 1\n"
        )
        svc = self._svc(generator=model)
        wid = self._import(svc, src)
        svc.approve_inspection(wid, user_confirmed=True)

        lat = measure_generation_latency(svc, wid, iterations=1)
        self.assertEqual(lat["status"], "measured_host")
        self.assertEqual(lat["iterations"], 1)
        self.assertGreater(lat["median_ms"], 0.0)

        duration = measure_test_job_duration(svc, wid)
        self.assertEqual(duration["status"], "passed")
        self.assertEqual(duration["toolchain"], "python_unittest")
        self.assertGreaterEqual(duration["job_duration_seconds"], 0.0)
        self.assertFalse(duration["network_allowed"])

        # Without an explicit run-approval callback the post-edit test run is
        # blocked by the gate; with one, the full loop completes.
        blocked_loop = measure_task_loop(svc, wid, tasks=1)
        self.assertEqual(blocked_loop["completed_tasks"], 0)
        self.assertEqual(blocked_loop["test_job"]["status"], "blocked")
        self.assertEqual(blocked_loop["test_job"]["reason"], "explicit_user_approval_required_before_run")

        loop = measure_task_loop(
            svc,
            wid,
            tasks=1,
            run_approver=lambda: svc.approve_inspection(wid, user_confirmed=True),
        )
        self.assertEqual(loop["completed_tasks"], 1)
        self.assertEqual(loop["generation_latency"]["status"], "measured_host")
        self.assertGreater(loop["generation_latency"]["median_ms"], 0.0)
        self.assertEqual(loop["test_job"]["status"], "passed")
        self.assertGreater(loop["tool_call_correctness"]["attempts"], 0)
        self.assertEqual(loop["status"], "estimate_only_unmeasured")
        self.assertIsNone(loop["measured_percent_points_per_task"])
        self.assertGreaterEqual(loop["estimated_milliwatt_hours_per_task"], 0.0)
        self.assertEqual(find_banned_claims(json.dumps(loop)), [])


class TestFastPathUntouchedAndBridge(_Base):
    def test_fast_path_stays_model_free_and_instructions_escalate(self) -> None:
        from jumi_runtime.pocket_runtime.fastpath import FastPathDispatcher

        svc = self._svc(generator=AlwaysPatchModel("app/calc.py", "def double(value):\n    return value * 2\n"))
        wid = self._import(svc, _python_project(self.root / "src", calc_body="def double(value):\n    return value * 3\n"))
        escalations: list[str] = []
        dispatcher = FastPathDispatcher(svc.tool_executor(), escalate=escalations.append)
        for cmd in (f"files {wid}", f"read {wid} README.md", f"index {wid} double"):
            out = dispatcher.handle_text(cmd)
            self.assertTrue(out.handled, cmd)
            self.assertTrue(out.ok, out.reason)
            self.assertEqual(out.model_calls, 0)
        instruction = f"double function ta thik koro workspace {wid}"
        out = dispatcher.handle_text(instruction)
        self.assertFalse(out.handled)
        self.assertEqual(out.model_calls, 0)
        self.assertEqual(escalations, [instruction])

    def test_bridge_surface_for_generation_test_and_status(self) -> None:
        from jumi_runtime import android_bridge as bridge

        src = _python_project(
            self.root / "src", calc_body="def double(value):\n    return value * 3\n", with_marker_test=True
        )
        ok = bridge.configure_storage(
            str(self.root / "memory.db"), str(self.root / "vault.db"), "local", 500
        )
        self.assertTrue(ok)
        previous_model = bridge._MODEL
        try:
            hub = bridge._ensure_hub()
            hub.pocket._cloner = lambda _url, dest: _copy_into(src, dest)  # type: ignore[attr-defined]
            card = bridge.pocket_inspect("https://github.com/example/python-demo")
            self.assertTrue(card["ok"], card)
            wid = card["workspace_id"]

            # No model configured -> fail closed through the bridge.
            bridge.set_model(None)
            unavailable = bridge.pocket_generate_patch(wid, "fix code")
            self.assertFalse(unavailable["ok"])
            self.assertEqual(unavailable["reason"], "generation_unavailable")

            bridge.set_model(AlwaysPatchModel("app/calc.py", "def double(value):\n    return value * 2\n"))
            approved = bridge.pocket_approve_run(wid, True, False)
            self.assertTrue(approved["ok"], approved)
            gen = bridge.pocket_generate_patch(wid, "double return value times 2")
            self.assertTrue(gen["ok"], gen)
            self.assertEqual(gen["status"], "patch_ready")
            self.assertIn("+    return value * 2", gen["diff_text"])
            patch_id = gen["patch_id"]
            task_id = gen["task_id"]
            denied = bridge.pocket_approve_patch(wid, patch_id, False)
            self.assertFalse(denied["ok"])
            applied = bridge.pocket_approve_patch(wid, patch_id, True)
            self.assertTrue(applied["ok"], applied)
            self.assertTrue(json.loads(applied["files_json"])["verified"])

            # Applying an edit cleared the old run approval; the phone flow
            # requires the user to approve running the edited project again.
            reapproved = bridge.pocket_approve_run(wid, True, False)
            self.assertTrue(reapproved["ok"], reapproved)
            tests = bridge.pocket_run_tests(wid, "", "agent-1")
            self.assertTrue(tests["ok"], tests)
            self.assertEqual(tests["status"], "passed")
            self.assertEqual(tests["test_status"], "passed")
            status = bridge.pocket_task_status(wid, task_id)
            self.assertTrue(status["ok"], status)
            report = json.loads(status["files_json"])
            self.assertEqual(report["status"], "tests_passed")
            control = bridge.pocket_test_control(wid, "stop", tests["job_id"])
            self.assertTrue(control["ok"], control)
        finally:
            bridge.set_model(previous_model)
            try:
                bridge.close_storage()
            except Exception:  # noqa: BLE001
                pass


def _copy_into(src: Path, dest: Path) -> None:
    import shutil

    for item in src.rglob("*"):
        rel = item.relative_to(src)
        target = dest / rel
        if item.is_dir():
            target.mkdir(parents=True, exist_ok=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(item.read_bytes())


class TestKotlinAndDocsWiring(unittest.TestCase):
    def test_kotlin_layout_and_bridge_wire_generation_and_tests(self) -> None:
        root = REPO_ROOT / "platform/android-voice/app/src/main"
        core = (root / "java/dev/jumi/voice/JumiCoreBridge.kt").read_text(encoding="utf-8")
        for needle in (
            "fun pocketGeneratePatch(",
            "fun pocketApprovePatch(",
            "fun pocketRunTests(",
            "fun pocketTaskFix(",
            "fun pocketTaskStatus(",
            "fun pocketTestControl(",
            "val taskId: String",
            "val patchId: String",
            "val testStatus: String",
        ):
            self.assertIn(needle, core, needle)
        chaq = (root / "java/dev/jumi/voice/ChaquopyVoiceTransport.kt").read_text(encoding="utf-8")
        for fn in (
            "pocket_generate_patch",
            "pocket_approve_patch",
            "pocket_run_tests",
            "pocket_task_fix",
            "pocket_task_status",
            "pocket_test_control",
        ):
            self.assertIn(fn, chaq, fn)
        runtime = (root / "java/dev/jumi/voice/JumiRuntime.kt").read_text(encoding="utf-8")
        for fn in (
            "pocket_generate_patch",
            "pocket_approve_patch",
            "pocket_run_tests",
            "pocket_task_fix",
            "pocket_task_status",
            "pocket_test_control",
        ):
            self.assertIn(fn, runtime, fn)
        activity = (root / "java/dev/jumi/voice/pocketruntime/PocketRuntimeActivity.kt").read_text(encoding="utf-8")
        for needle in (
            "pocketPlanTask(",
            "pocketApprovePlan(",
            "pocketCancelPlan(",
            "pocketApprovePatch(",
            "pocketRunTests(",
            "pocketTaskFix(",
            "pocketTaskStatus(",
            "pocketTestControl(",
            "pocketResumeTask(",
            "pocketNotificationsPending(",
            "pocketMarkNotification(",
        ):
            self.assertIn(needle, activity, needle)
        layout = (root / "res/layout/activity_pocket_runtime.xml").read_text(encoding="utf-8")
        for widget in (
            "pocket_instruction_input",
            "pocket_generate_button",
            "pocket_approve_patch_button",
            "pocket_run_tests_button",
            "pocket_fix_button",
            "pocket_task_status_button",
            "pocket_stop_tests_button",
        ):
            self.assertIn(widget, layout, widget)
        bridge = (root / "python/jumi_runtime/android_bridge.py").read_text(encoding="utf-8")
        for fn in (
            "def pocket_generate_patch(",
            "def pocket_approve_patch(",
            "def pocket_run_tests(",
            "def pocket_task_fix(",
            "def pocket_task_status(",
            "def pocket_test_control(",
        ):
            self.assertIn(fn, bridge, fn)
        docs = (REPO_ROOT / "docs/POCKET_GENERATION_TESTS.md").read_text(encoding="utf-8")
        self.assertIn("estimate_only_unmeasured", docs)
        self.assertNotIn("blocked_android_no_kernel_isolated_runner", docs)
        self.assertIn("android_isolated_process_service_no_permissions_no_app_private_access", docs)
        runner_docs = (REPO_ROOT / "docs/ISOLATED_RUNNER.md").read_text(encoding="utf-8")
        self.assertIn("host_ci_separate_process_disposable_copy_rlimit_env_scrub_interpreter_audit", runner_docs)
        self.assertIn("android_isolated_process_service_no_permissions_no_app_private_access", runner_docs)


if __name__ == "__main__":
    unittest.main()
