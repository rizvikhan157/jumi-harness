"""Tests for Codes completion notifications (gap #4) + bounded 3-round loop with plan preview (gap #5).

Real temp repositories and the existing scripted model double only — no live
model is faked. Notifications are asserted on their persisted records (plain
words, dedupe, delivery state); the Android posting/permission/foreground
decisions are pinned by PocketCompletionSeatTest.kt on the Kotlin side.
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "main" / "python"))

from jumi_runtime.model import Proposal, ScriptedModel, UnconfiguredModel
from jumi_runtime.pocket_runtime.codeloop import (
    MAX_FIX_ROUNDS,
    MAX_TASK_MODEL_CALLS,
    MAX_TASK_ROUNDS,
    GenerationFailed,
    GenerationUnavailable,
)
from jumi_runtime.pocket_runtime.notify import (
    OUTCOME_DONE,
    OUTCOME_FAILED,
    OUTCOME_NEEDS_APPROVAL,
    completion_wording,
    notification_id,
)
from jumi_runtime.pocket_runtime.service import PocketRuntimeService

BASE_CALC = "def double(value):\n    return value * 3\n"
TEST_CALC = (
    "import unittest\n"
    "from app.calc import double\n"
    "class CalcTest(unittest.TestCase):\n"
    "    def test_double(self):\n"
    "        self.assertEqual(double(4), 8)\n"
)


def _write(root: Path, files: dict[str, str]) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return root


def _project(root: Path, *, body: str = BASE_CALC, rules: str = "", with_tests: bool = True) -> Path:
    files = {
        "README.md": "# demo\nsmall python project\n",
        "app/__init__.py": "",
        "app/calc.py": body,
    }
    if with_tests:
        files["tests/__init__.py"] = ""
        files["tests/test_calc.py"] = TEST_CALC
    if rules:
        files["AGENTS.md"] = rules
    return _write(root, files)


def _answer(tool: str, arguments: dict) -> Proposal:
    return Proposal(kind="answer", answer=json.dumps({"tool": tool, "arguments": arguments}))


def _patch(body: str, path: str = "app/calc.py") -> Proposal:
    return _answer("pocket_gen_propose_edit", {"relative_path": path, "replacement": body})


GOOD_CALC = "def double(value):\n    return value * 2\n"


def _wrong(returns: int) -> str:
    return f"def double(value):\n    return {returns}\n"


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.workspaces = self.root / "workspaces"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _svc(self, *, generator=None) -> PocketRuntimeService:
        return PocketRuntimeService(self.workspaces, generator=generator)

    def _import(self, svc: PocketRuntimeService, source: Path) -> str:
        return svc.submit_local_snapshot(source, source_label="fixture").workspace_id

    @staticmethod
    def _accept_all_hunks(svc: PocketRuntimeService, wid: str, patch_id: str) -> str:
        state = svc.hunk_review_state(wid, patch_id)
        for file_entry in state.get("files") or []:
            for hunk in file_entry.get("hunks") or []:
                svc.set_hunk_selection(wid, patch_id, str(hunk["id"]), "accepted")
        state = svc.hunk_review_state(wid, patch_id)
        return str(state.get("approval_digest") or "")

    def _apply_hunks(self, svc: PocketRuntimeService, wid: str, patch_id: str) -> dict:
        digest = self._accept_all_hunks(svc, wid, patch_id)
        return svc.approve_hunks(wid, patch_id, approval_digest=digest, user_confirmed=True)

    def _run_tests_approved(self, svc: PocketRuntimeService, wid: str, task_id: str) -> dict:
        svc.approve_inspection(wid, user_confirmed=True)
        return svc.run_tests(wid, task_id=task_id)

    def _start_plan_task(self, svc: PocketRuntimeService, wid: str, instruction: str) -> dict:
        plan = svc.plan_task(wid, instruction)
        return svc.approve_plan(wid, plan["plan_id"], user_confirmed=True)


class TestPlanPreview(_Base):
    def test_plan_cancel_does_nothing(self) -> None:
        src = _project(self.root / "src")
        model = ScriptedModel([_patch(GOOD_CALC)])
        svc = self._svc(generator=model)
        wid = self._import(svc, src)
        before = (self.workspaces / wid / "app/calc.py").read_text(encoding="utf-8")

        plan = svc.plan_task(wid, "make double return value * 2")
        self.assertEqual(plan["state"], "pending")
        self.assertEqual(plan["goal"], "make double return value * 2")
        self.assertIn("app/calc.py", plan["files"])
        self.assertEqual(len(plan["steps"]), 5)
        self.assertTrue(plan["test"]["ready"])
        self.assertIn("python", plan["test"]["toolchain"])
        self.assertTrue(plan["test"]["command"])
        text = plan["text"]
        self.assertIn("Plan", text)
        self.assertIn("Goal: make double return value * 2", text)
        self.assertIn("Files likely touched:", text)
        self.assertIn("  1. ", text)
        self.assertIn("  5. ", text)
        self.assertIn("Test that will run:", text)
        self.assertIn("Approve starts generation only", text)
        self.assertEqual(plan["round_limit"], MAX_TASK_ROUNDS)
        self.assertEqual(plan["fix_limit"], MAX_FIX_ROUNDS)
        self.assertEqual(plan["model_call_limit"], MAX_TASK_MODEL_CALLS)
        # Plan preview itself never calls the model, queues a notice or writes.
        self.assertEqual(model.seen, [])
        self.assertEqual(svc.pending_notifications(), [])
        self.assertEqual(svc.tasks.all_items(), [])
        self.assertEqual(svc.patches.all_items(), [])
        self.assertEqual(svc.jobs.by_workspace(wid), [])
        self.assertEqual((self.workspaces / wid / "app/calc.py").read_text(encoding="utf-8"), before)

        cancelled = svc.cancel_plan(wid, plan["plan_id"])
        self.assertEqual(cancelled["state"], "cancelled")
        self.assertFalse(cancelled["generated"])
        self.assertFalse(cancelled["written"])
        self.assertFalse(cancelled["tests_run"])
        # Cancel = zero generation, zero writes, zero tests.
        self.assertEqual(model.seen, [])
        self.assertEqual(svc.tasks.all_items(), [])
        self.assertEqual(svc.patches.all_items(), [])
        self.assertEqual(svc.jobs.by_workspace(wid), [])
        self.assertEqual(svc.pending_notifications(), [])
        self.assertEqual((self.workspaces / wid / "app/calc.py").read_text(encoding="utf-8"), before)
        # Cancelling twice is idempotent; approving a cancelled plan refuses.
        self.assertEqual(svc.cancel_plan(wid, plan["plan_id"])["state"], "cancelled")
        with self.assertRaises(RuntimeError) as ctx:
            svc.approve_plan(wid, plan["plan_id"], user_confirmed=True)
        self.assertEqual(str(ctx.exception), "plan_cancelled")
        self.assertEqual(model.seen, [])

    def test_plan_approve_starts_generation_only(self) -> None:
        src = _project(self.root / "src")
        model = ScriptedModel([_patch(GOOD_CALC)])
        svc = self._svc(generator=model)
        wid = self._import(svc, src)
        before = (self.workspaces / wid / "app/calc.py").read_text(encoding="utf-8")

        plan = svc.plan_task(wid, "make double return value * 2")
        with self.assertRaises(PermissionError):
            svc.approve_plan(wid, plan["plan_id"], user_confirmed=False)
        self.assertEqual(model.seen, [])
        self.assertEqual(svc.tasks.all_items(), [])

        reply = svc.approve_plan(wid, plan["plan_id"], user_confirmed=True)
        self.assertEqual(reply["status"], "patch_ready")
        self.assertEqual(reply["round_no"], 0)
        self.assertEqual(reply["plan_id"], plan["plan_id"])
        self.assertEqual(len(model.seen), 1)
        # Approve is not apply: the file is untouched and a diff is only previewed.
        self.assertEqual((self.workspaces / wid / "app/calc.py").read_text(encoding="utf-8"), before)
        self.assertFalse(reply["applied"])
        self.assertFalse(svc._require(wid).run_approved_by_user)
        self.assertIn("make double return value * 2", model.seen[0])

        # A double tap cannot generate twice.
        with self.assertRaises(RuntimeError) as ctx:
            svc.approve_plan(wid, plan["plan_id"], user_confirmed=True)
        self.assertEqual(str(ctx.exception), "plan_already_approved")
        self.assertEqual(len(model.seen), 1)
        with self.assertRaises(RuntimeError) as ctx:
            svc.cancel_plan(wid, plan["plan_id"])
        self.assertEqual(str(ctx.exception), "plan_already_approved")

        report = svc.report_task(wid, reply["task_id"])
        self.assertEqual(report["plan"]["goal"], "make double return value * 2")
        self.assertEqual(report["plan"]["plan_id"], plan["plan_id"])
        self.assertEqual(report["plan"]["state"], "approved")
        self.assertEqual(report["resume"]["state"], "awaiting_approval")
        self.assertEqual(report["resume"]["next_action"], "await_hunk_approval")
        self.assertEqual(report["resume"]["round"], 1)
        notices = svc.pending_notifications()
        self.assertEqual(len(notices), 1)
        self.assertEqual(notices[0]["outcome"], OUTCOME_NEEDS_APPROVAL)
        self.assertEqual(notices[0]["reason"], "awaiting_hunk_approval")

    def test_plan_and_generation_fail_closed_without_model_slot(self) -> None:
        src = _project(self.root / "src")
        svc = self._svc(generator=UnconfiguredModel())
        wid = self._import(svc, src)
        with self.assertRaises(GenerationUnavailable) as ctx:
            svc.plan_task(wid, "make double return 2")
        self.assertEqual(ctx.exception.code, "generation_unavailable")
        self.assertEqual(svc.plans.all_items(), [])
        self.assertEqual(svc.tasks.all_items(), [])
        self.assertEqual(svc.pending_notifications(), [])
        with self.assertRaises(GenerationUnavailable):
            svc.generate_patch(wid, "make double return 2")
        self.assertEqual(svc.patches.all_items(), [])
        blocked = svc.run_text_task("make double return 2", wid)
        self.assertEqual(blocked["status"], "blocked")
        self.assertEqual(blocked["reason"], "generation_unavailable")


class TestBoundedLoop(_Base):
    def test_fail_then_fix_passes_within_three_rounds_with_per_round_approval(self) -> None:
        src = _project(self.root / "src")
        model = ScriptedModel([_patch(_wrong(5)), _patch(_wrong(6)), _patch(GOOD_CALC)])
        svc = self._svc(generator=model)
        wid = self._import(svc, src)

        first = self._start_plan_task(svc, wid, "make double return 8 for 4")
        self.assertEqual(first["round_no"], 0)
        task_id = first["task_id"]

        # Round 1: own hunk approval, apply, real failing test.
        applied1 = self._apply_hunks(svc, wid, first["patch_id"])
        self.assertTrue(applied1["verified"])
        self.assertEqual(svc.read_file(wid, "app/calc.py")[0], _wrong(5))
        failed1 = self._run_tests_approved(svc, wid, task_id)
        self.assertEqual(failed1["status"], "failed", failed1)
        self.assertEqual(failed1["summary"]["label"], "Failed")
        self.assertIn("AssertionError", failed1["summary"]["one_line"])
        self.assertLessEqual(len(failed1["summary"]["one_line"]), 160)
        self.assertIsInstance(failed1["summary"]["details_bounded"], str)

        # Round 2 (fix 1 of 2).
        fix1 = svc.generate_fix(wid, task_id)
        self.assertEqual(fix1["round_no"], 1)
        self.assertEqual(fix1["kind"], "fix")
        self.assertIn("AssertionError", model.seen[-1])
        # Every round still needs its own hunk approval: nothing auto-applies.
        self.assertEqual(svc.read_file(wid, "app/calc.py")[0], _wrong(5))
        applied2 = self._apply_hunks(svc, wid, fix1["patch_id"])
        self.assertTrue(applied2["verified"])
        self.assertEqual(svc.read_file(wid, "app/calc.py")[0], _wrong(6))
        failed2 = self._run_tests_approved(svc, wid, task_id)
        self.assertEqual(failed2["status"], "failed", failed2)

        # Round 3 (fix 2 of 2) and final pass.
        fix2 = svc.generate_fix(wid, task_id)
        self.assertEqual(fix2["round_no"], 2)
        self.assertEqual(svc.read_file(wid, "app/calc.py")[0], _wrong(6))
        applied3 = self._apply_hunks(svc, wid, fix2["patch_id"])
        self.assertTrue(applied3["verified"])
        passed = self._run_tests_approved(svc, wid, task_id)
        self.assertEqual(passed["status"], "passed", passed)
        self.assertEqual(passed["summary"]["label"], "Passed")
        self.assertEqual(passed["summary"]["one_line"], "All project tests passed.")
        self.assertEqual(svc.read_file(wid, "app/calc.py")[0], GOOD_CALC)

        report = svc.report_task(wid, task_id)
        self.assertEqual(report["status"], "tests_passed")
        self.assertEqual(len(report["rounds"]), 3)
        self.assertEqual([r["kind"] for r in report["rounds"]], ["initial", "fix", "fix"])
        self.assertEqual(
            [r["status"] for r in report["rounds"]],
            ["tested_failed", "tested_failed", "tested_passed"],
        )
        self.assertEqual(report["final"]["outcome"], OUTCOME_DONE)
        self.assertEqual(report["final"]["reason"], "tests_passed")
        self.assertEqual(report["final"]["round"], 3)
        self.assertEqual(report["generation"]["model_calls"], 3)
        self.assertEqual(report["resume"]["state"], "final")
        self.assertEqual(report["resume"]["next_action"], "none")
        # The task is final: no further fix round can run.
        with self.assertRaises(GenerationFailed) as ctx:
            svc.generate_fix(wid, task_id)
        self.assertEqual(ctx.exception.code, "task_already_final")

        # Exactly one done notification pending; every answered preview notice
        # was superseded, and no failed notice exists for intermediate rounds.
        notices = svc.pending_notifications()
        self.assertEqual([n["outcome"] for n in notices], [OUTCOME_DONE])
        all_notices = svc.notifications.all_items()
        outcomes = [n["outcome"] for n in all_notices]
        self.assertEqual(outcomes.count(OUTCOME_DONE), 1)
        self.assertEqual(outcomes.count(OUTCOME_FAILED), 0)
        self.assertEqual(outcomes.count(OUTCOME_NEEDS_APPROVAL), 3)  # one per previewed round
        superseded = [n for n in all_notices if n["delivered_via"] == "superseded"]
        self.assertEqual(len(superseded), 3)
        done = notices[0]
        self.assertEqual(done["task_id"], task_id)
        self.assertEqual(done["workspace_id"], wid)
        self.assertEqual(done["result"], "done")
        self.assertEqual(done["body"], "Coding task done — tests passed.")

    def test_round_budget_exhausted_stops_with_honest_failed_state(self) -> None:
        src = _project(self.root / "src")
        model = ScriptedModel([_patch(_wrong(5)), _patch(_wrong(6)), _patch(_wrong(7))])
        svc = self._svc(generator=model)
        wid = self._import(svc, src)
        first = self._start_plan_task(svc, wid, "make double return 8 for 4")
        task_id = first["task_id"]
        self._apply_hunks(svc, wid, first["patch_id"])
        self.assertEqual(self._run_tests_approved(svc, wid, task_id)["status"], "failed")
        fix1 = svc.generate_fix(wid, task_id)
        self._apply_hunks(svc, wid, fix1["patch_id"])
        self.assertEqual(self._run_tests_approved(svc, wid, task_id)["status"], "failed")
        fix2 = svc.generate_fix(wid, task_id)
        self._apply_hunks(svc, wid, fix2["patch_id"])
        last = self._run_tests_approved(svc, wid, task_id)
        self.assertEqual(last["status"], "failed")
        self.assertEqual(len(model.seen), 3)

        report = svc.report_task(wid, task_id)
        self.assertEqual(report["status"], "tests_failed")
        self.assertEqual(report["final"]["outcome"], OUTCOME_FAILED)
        self.assertEqual(report["final"]["reason"], "round_budget_exhausted")
        self.assertEqual(report["final"]["round"], 3)
        self.assertEqual(report["rounds"][-1]["final_reason"], "round_budget_exhausted")
        self.assertEqual(report["resume"]["state"], "final")
        with self.assertRaises(GenerationFailed) as ctx:
            svc.generate_fix(wid, task_id)
        self.assertEqual(ctx.exception.code, "task_already_final")
        self.assertEqual(len(model.seen), 3)
        failed_notices = [n for n in svc.pending_notifications() if n["outcome"] == OUTCOME_FAILED]
        self.assertEqual(len(failed_notices), 1)
        notice = failed_notices[0]
        self.assertEqual(notice["reason"], "round_budget_exhausted")
        self.assertEqual(notice["result"], "failed")
        self.assertIn("after 3 rounds", notice["body"])
        self.assertEqual(notice["round"], 3)
        self.assertEqual(notice["round_limit"], 3)

    def test_identical_error_stops_early(self) -> None:
        src = _project(self.root / "src")
        # Round 2 is a different edit that produces the same failure line.
        same_failure_edit = "def double(value):\n    # still wrong\n    return 5\n"
        model = ScriptedModel([_patch(_wrong(5)), _patch(same_failure_edit)])
        svc = self._svc(generator=model)
        wid = self._import(svc, src)
        first = self._start_plan_task(svc, wid, "make double return 8 for 4")
        task_id = first["task_id"]
        self._apply_hunks(svc, wid, first["patch_id"])
        self.assertEqual(self._run_tests_approved(svc, wid, task_id)["status"], "failed")
        fix1 = svc.generate_fix(wid, task_id)
        self._apply_hunks(svc, wid, fix1["patch_id"])
        second = self._run_tests_approved(svc, wid, task_id)
        self.assertEqual(second["status"], "failed")

        report = svc.report_task(wid, task_id)
        self.assertEqual(len(report["rounds"]), 2)  # stopped after 2 of 3 rounds
        self.assertEqual(report["final"]["outcome"], OUTCOME_FAILED)
        self.assertEqual(report["final"]["reason"], "repeated_error")
        self.assertEqual(report["rounds"][0]["error_summary"], report["rounds"][1]["error_summary"])
        with self.assertRaises(GenerationFailed) as ctx:
            svc.generate_fix(wid, task_id)
        self.assertEqual(ctx.exception.code, "task_already_final")
        self.assertEqual(len(model.seen), 2)
        failed = [n for n in svc.pending_notifications() if n["outcome"] == OUTCOME_FAILED]
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0]["reason"], "repeated_error")
        self.assertIn("same failure", failed[0]["body"])

    def test_model_call_budget_stops_before_round_budget(self) -> None:
        src = _project(self.root / "src")
        noise = [Proposal(kind="answer", answer="not a tool call"), Proposal(kind="answer", answer="still not json")]
        # 4 model calls per round (2 invalid + 1 invalid + valid patch) = 12 = budget.
        script = [
            noise[0], noise[1], Proposal(kind="answer", answer="{broken"), _patch(_wrong(5)),
            noise[0], noise[1], Proposal(kind="answer", answer="{broken"), _patch(_wrong(6)),
            noise[0], noise[1], Proposal(kind="answer", answer="{broken"), _patch(_wrong(7)),
        ]
        model = ScriptedModel(script)
        svc = self._svc(generator=model)
        wid = self._import(svc, src)
        first = self._start_plan_task(svc, wid, "make double return 8 for 4")
        task_id = first["task_id"]
        self._apply_hunks(svc, wid, first["patch_id"])
        self.assertEqual(self._run_tests_approved(svc, wid, task_id)["status"], "failed")
        fix1 = svc.generate_fix(wid, task_id)
        self._apply_hunks(svc, wid, fix1["patch_id"])
        self.assertEqual(self._run_tests_approved(svc, wid, task_id)["status"], "failed")
        fix2 = svc.generate_fix(wid, task_id)
        self._apply_hunks(svc, wid, fix2["patch_id"])
        self.assertEqual(self._run_tests_approved(svc, wid, task_id)["status"], "failed")

        report = svc.report_task(wid, task_id)
        self.assertEqual(len(model.seen), MAX_TASK_MODEL_CALLS)
        self.assertEqual(report["generation"]["model_calls"], MAX_TASK_MODEL_CALLS)
        self.assertEqual(report["final"]["reason"], "model_call_budget_exhausted")
        failed = [n for n in svc.pending_notifications() if n["outcome"] == OUTCOME_FAILED]
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0]["reason"], "model_call_budget_exhausted")
        with self.assertRaises(GenerationFailed):
            svc.generate_fix(wid, task_id)
        self.assertEqual(len(model.seen), MAX_TASK_MODEL_CALLS)

    def test_stale_drift_blocks_apply_and_stops_honestly(self) -> None:
        src = _project(self.root / "src")
        model = ScriptedModel([_patch(GOOD_CALC)])
        svc = self._svc(generator=model)
        wid = self._import(svc, src)
        first = self._start_plan_task(svc, wid, "make double return value * 2")
        task_id = first["task_id"]
        digest = self._accept_all_hunks(svc, wid, first["patch_id"])
        external = "def double(value):\n    return value * 9\n"
        (self.workspaces / wid / "app/calc.py").write_text(external, encoding="utf-8")

        with self.assertRaises(RuntimeError) as ctx:
            svc.approve_hunks(wid, first["patch_id"], approval_digest=digest, user_confirmed=True)
        self.assertIn("edit_conflict", str(ctx.exception))
        self.assertEqual((self.workspaces / wid / "app/calc.py").read_text(encoding="utf-8"), external)
        report = svc.report_task(wid, task_id)
        self.assertEqual(report["status"], "stale")
        self.assertEqual(report["final"]["outcome"], OUTCOME_FAILED)
        self.assertTrue(report["final"]["reason"].startswith("stale_preview:"))
        self.assertEqual(report["rounds"][0]["status"], "stale")
        self.assertEqual(report["resume"]["state"], "final")
        self.assertEqual(report["resume"]["next_action"], "none")
        self.assertTrue(report["resume"]["reason"].startswith("stale_preview:"))
        failed = [n for n in svc.pending_notifications() if n["outcome"] == OUTCOME_FAILED]
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0]["reason"], "stale_preview")
        self.assertIn("files changed", failed[0]["body"])
        # The dead preview cannot be approved again; no fix round starts from it.
        with self.assertRaises(RuntimeError):
            svc.approve_hunks(wid, first["patch_id"], approval_digest=digest, user_confirmed=True)
        with self.assertRaises(GenerationFailed):
            svc.generate_fix(wid, task_id)

    def test_previous_round_digest_is_rejected_on_next_round(self) -> None:
        src = _project(self.root / "src")
        model = ScriptedModel([_patch(_wrong(5)), _patch(_wrong(6))])
        svc = self._svc(generator=model)
        wid = self._import(svc, src)
        first = self._start_plan_task(svc, wid, "make double return 8 for 4")
        task_id = first["task_id"]
        digest1 = self._accept_all_hunks(svc, wid, first["patch_id"])
        svc.approve_hunks(wid, first["patch_id"], approval_digest=digest1, user_confirmed=True)
        self.assertEqual(self._run_tests_approved(svc, wid, task_id)["status"], "failed")
        fix1 = svc.generate_fix(wid, task_id)
        # Accepting round-2 hunks gives a new digest; binding the apply to the
        # previous round's digest must fail stale with zero writes.
        digest2 = self._accept_all_hunks(svc, wid, fix1["patch_id"])
        self.assertNotEqual(digest1, digest2)
        with self.assertRaises(RuntimeError) as ctx:
            svc.approve_hunks(wid, fix1["patch_id"], approval_digest=digest1, user_confirmed=True)
        self.assertEqual(str(ctx.exception), "approval_digest_mismatch")
        self.assertEqual(svc.read_file(wid, "app/calc.py")[0], _wrong(5))
        self.assertEqual(svc.report_task(wid, task_id)["final"]["outcome"], OUTCOME_FAILED)

    def test_app_kill_mid_loop_resumes_correct_round_without_replay(self) -> None:
        src = _project(self.root / "src")
        model = ScriptedModel([_patch(_wrong(5)), _patch(GOOD_CALC)])
        svc = self._svc(generator=model)
        wid = self._import(svc, src)
        first = self._start_plan_task(svc, wid, "make double return 8 for 4")
        task_id = first["task_id"]
        self._apply_hunks(svc, wid, first["patch_id"])
        self.assertEqual(self._run_tests_approved(svc, wid, task_id)["status"], "failed")
        self.assertEqual(svc.undo_history(wid)["entry_count"], 1)

        # Simulated app kill: a fresh service instance over the same state dir.
        svc2 = self._svc(generator=model)
        state = svc2.resume_task(wid, task_id)
        self.assertEqual(state["state"], "ready_for_fix")
        self.assertEqual(state["next_action"], "fix")
        self.assertEqual(state["round"], 1)
        self.assertEqual(state["round_limit"], MAX_TASK_ROUNDS)
        self.assertEqual(state["rounds"][0]["status"], "tested_failed")

        fix1 = svc2.generate_fix(wid, task_id)
        self.assertEqual(fix1["round_no"], 1)
        # Kill again while the fix diff is waiting for hunk approval.
        svc3 = self._svc(generator=model)
        state = svc3.resume_task(wid, task_id)
        self.assertEqual(state["state"], "awaiting_approval")
        self.assertEqual(state["next_action"], "await_hunk_approval")
        self.assertEqual(state["patch_id"], fix1["patch_id"])
        self.assertEqual(state["round"], 2)
        # The completed round-1 apply is never repeated.
        with self.assertRaises(RuntimeError) as ctx:
            svc3.approve_hunks(wid, first["patch_id"], approval_digest="x" * 64, user_confirmed=True)
        self.assertEqual(str(ctx.exception), "patch_not_awaiting_approval")
        applied = self._apply_hunks(svc3, wid, fix1["patch_id"])
        self.assertTrue(applied["verified"])
        self.assertEqual(svc3.undo_history(wid)["entry_count"], 2)

        # Kill between apply and test: resume says run tests, not re-apply.
        svc4 = self._svc(generator=model)
        state = svc4.resume_task(wid, task_id)
        self.assertEqual(state["state"], "awaiting_tests")
        self.assertEqual(state["next_action"], "run_tests")
        self.assertEqual(state["patch_id"], fix1["patch_id"])
        self.assertEqual(svc4.undo_history(wid)["entry_count"], 2)

        # Fresh instance recovers the workspace for approval + test (no re-inspect by network).
        blocked = svc4.run_tests(wid, task_id=task_id)
        self.assertEqual(blocked["status"], "blocked")
        self.assertEqual(blocked["reason"], "explicit_user_approval_required_before_run")
        passed = self._run_tests_approved(svc4, wid, task_id)
        self.assertEqual(passed["status"], "passed", passed)
        self.assertEqual(svc4.undo_history(wid)["entry_count"], 2)  # tests never apply anything
        report = svc4.report_task(wid, task_id)
        self.assertEqual(report["final"]["outcome"], OUTCOME_DONE)
        done_before = [n for n in svc4.pending_notifications() if n["outcome"] == OUTCOME_DONE]
        self.assertEqual(len(done_before), 1)

        # A duplicate completion event (same test recorded again) dedupes.
        svc4._record_task_test(task_id, dict(svc4.tasks.load(task_id)["last_test"]))
        done_after = [n for n in svc4.pending_notifications() if n["outcome"] == OUTCOME_DONE]
        self.assertEqual(len(done_after), 1)
        # Resume of the final task never replays anything.
        state = svc4.resume_task(wid, task_id)
        self.assertEqual(state["state"], "final")
        self.assertEqual(state["next_action"], "none")

    def test_interrupted_generation_resumes_honestly(self) -> None:
        src = _project(self.root / "src")
        svc = self._svc(generator=ScriptedModel([]))
        wid = self._import(svc, src)
        task = {
            "task_id": "a1b2c3d4e5f6",
            "workspace_id": wid,
            "instruction": "make double return 2",
            "status": "generating",
            "fix_rounds": 0,
            "rounds": [],
            "current_round": 0,
            "final": None,
            "patch_ids": [],
            "test_job_ids": [],
            "last_test": None,
            "events": [],
            "metrics": {"generation_latency_ms": [], "test_durations_seconds": []},
            "created_ts": 1.0,
            "updated_ts": 1.0,
        }
        svc.tasks.save(task["task_id"], task)
        state = svc.resume_task(wid, task["task_id"])
        self.assertEqual(state["state"], "interrupted")
        self.assertEqual(state["next_action"], "generate")
        self.assertEqual(state["reason"], "interrupted_before_proposal")
        self.assertEqual(svc.pending_notifications(), [])
        saved = svc.tasks.load(task["task_id"])
        self.assertEqual(saved["status"], "interrupted")

    def test_project_rules_injected_every_round(self) -> None:
        src = _project(self.root / "src", rules="# AGENTS.md\nRULE-TOKEN: keep functions small and typed.\n")
        model = ScriptedModel([_patch(_wrong(5)), _patch(GOOD_CALC)])
        svc = self._svc(generator=model)
        wid = self._import(svc, src)
        first = self._start_plan_task(svc, wid, "make double return 8 for 4")
        task_id = first["task_id"]
        self._apply_hunks(svc, wid, first["patch_id"])
        self.assertEqual(self._run_tests_approved(svc, wid, task_id)["status"], "failed")
        fix1 = svc.generate_fix(wid, task_id)
        self.assertEqual(len(model.seen), 2)
        self.assertIn("RULE-TOKEN: keep functions small and typed.", model.seen[0])
        self.assertIn("RULE-TOKEN: keep functions small and typed.", model.seen[1])
        self.assertIn("Real test failure output", model.seen[1])
        self.assertEqual(svc.patches.load(fix1["patch_id"])["project_rules"].get("active"), True)

    def test_undo_snapshot_taken_before_each_round_apply(self) -> None:
        src = _project(self.root / "src")
        model = ScriptedModel([_patch(_wrong(5)), _patch(GOOD_CALC)])
        svc = self._svc(generator=model)
        wid = self._import(svc, src)
        first = self._start_plan_task(svc, wid, "make double return 8 for 4")
        task_id = first["task_id"]
        self._apply_hunks(svc, wid, first["patch_id"])
        history1 = svc.undo_history(wid)
        self.assertEqual(history1["entry_count"], 1)
        self.assertEqual(history1["entries"][0]["patch_id"], first["patch_id"])
        self.assertEqual(self._run_tests_approved(svc, wid, task_id)["status"], "failed")
        fix1 = svc.generate_fix(wid, task_id)
        self._apply_hunks(svc, wid, fix1["patch_id"])
        history2 = svc.undo_history(wid)
        self.assertEqual(history2["entry_count"], 2)
        self.assertEqual(history2["entries"][0]["patch_id"], fix1["patch_id"])
        # Undo newest round: restores the round-1 applied content.
        undone = svc.undo_apply(wid, history2["entries"][0]["undo_id"], user_confirmed=True)
        self.assertEqual(undone["status"], "undone")
        self.assertEqual(svc.read_file(wid, "app/calc.py")[0], _wrong(5))
        # Undo round 1: back to the original file.
        undone2 = svc.undo_apply(wid, history1["entries"][0]["undo_id"], user_confirmed=True)
        self.assertEqual(undone2["status"], "undone")
        self.assertEqual(svc.read_file(wid, "app/calc.py")[0], BASE_CALC)


class TestCompletionNotifications(_Base):
    def _passing_task(self, root: Path, instruction: str = "make double return value * 2"):
        src = _project(root / "src")
        model = ScriptedModel([_patch(GOOD_CALC)])
        svc = self._svc(generator=model)
        wid = self._import(svc, src)
        first = self._start_plan_task(svc, wid, instruction)
        task_id = first["task_id"]
        self._apply_hunks(svc, wid, first["patch_id"])
        passed = self._run_tests_approved(svc, wid, task_id)
        self.assertEqual(passed["status"], "passed", passed)
        return svc, wid, task_id

    def test_final_completion_posts_once_and_never_re_notifies_after_resume(self) -> None:
        svc, wid, task_id = self._passing_task(self.root)
        pending = svc.pending_notifications()
        done = [n for n in pending if n["outcome"] == OUTCOME_DONE]
        self.assertEqual(len(done), 1)
        notice = done[0]
        self.assertEqual(notice["status"], "pending")
        self.assertEqual(notice["notification_id"], notification_id(task_id, f"passed:{notice['patch_id']}"))
        self.assertEqual(len(notice["notification_id"]), 16)
        self.assertEqual(notice["title"], "Jumi Codes")
        self.assertEqual(notice["body"], "Coding task done — tests passed.")

        marked = svc.mark_notification_delivered(notice["notification_id"], via="posted")
        self.assertEqual(marked["status"], "delivered")
        self.assertEqual(marked["delivered_via"], "posted")
        self.assertFalse(marked["already_delivered"])
        self.assertGreater(marked["delivered_ts"], 0.0)
        self.assertNotIn(notice["notification_id"], [n["notification_id"] for n in svc.pending_notifications()])

        # App killed after delivery: a fresh service never lists it again.
        svc2 = self._svc(generator=UnconfiguredModel())
        self.assertEqual(svc2.pending_notifications(), [])
        again = svc2.mark_notification_delivered(notice["notification_id"], via="posted")
        self.assertTrue(again["already_delivered"])
        self.assertEqual(again["delivered_via"], "posted")
        self.assertEqual(svc2.pending_notifications(), [])

    def test_intermediate_states_post_no_final_notification(self) -> None:
        src = _project(self.root / "src")
        model = ScriptedModel([_patch(_wrong(5)), _patch(GOOD_CALC)])
        svc = self._svc(generator=model)
        wid = self._import(svc, src)
        first = self._start_plan_task(svc, wid, "make double return 8 for 4")
        task_id = first["task_id"]
        preview = svc.pending_notifications()
        self.assertEqual([n["outcome"] for n in preview], [OUTCOME_NEEDS_APPROVAL])  # preview only

        # Applying answers the preview: its pending notice is superseded, not left to fire later.
        self._apply_hunks(svc, wid, first["patch_id"])
        self.assertEqual(svc.pending_notifications(), [])
        settled = svc.notifications.load(preview[0]["notification_id"])
        self.assertEqual(settled["status"], "delivered")
        self.assertEqual(settled["delivered_via"], "superseded")

        # A failing test with rounds left is intermediate: no done/failed notice.
        self.assertEqual(self._run_tests_approved(svc, wid, task_id)["status"], "failed")
        self.assertEqual(svc.pending_notifications(), [])
        all_outcomes = [n["outcome"] for n in svc.notifications.all_items()]
        self.assertEqual(all_outcomes.count(OUTCOME_DONE), 0)
        self.assertEqual(all_outcomes.count(OUTCOME_FAILED), 0)

    def test_duplicate_preview_events_dedupe(self) -> None:
        src = _project(self.root / "src")
        model = ScriptedModel([_patch(GOOD_CALC)])
        svc = self._svc(generator=model)
        wid = self._import(svc, src)
        first = self._start_plan_task(svc, wid, "make double return value * 2")
        task = svc.tasks.load(first["task_id"])
        before = len(svc.pending_notifications())
        # Replaying the same completion event produces no second record.
        record, created = svc._record_notification(
            task, OUTCOME_NEEDS_APPROVAL, "awaiting_hunk_approval",
            event_key=f"preview:{first['patch_id']}", round_no=0, patch_id=first["patch_id"],
        )
        self.assertFalse(created)
        self.assertEqual(len(svc.pending_notifications()), before)
        self.assertEqual(record["notification_id"], svc.pending_notifications()[0]["notification_id"])

    def test_generation_error_records_one_failed_notice(self) -> None:
        class ExplodingModel:
            calls = 0

            def propose(self, prompt, tools):
                ExplodingModel.calls += 1
                raise RuntimeError("provider exploded with sk-SECRET-abc123")

        src = _project(self.root / "src")
        svc = self._svc(generator=ExplodingModel())
        wid = self._import(svc, src)
        with self.assertRaises(GenerationFailed):
            svc.generate_patch(wid, "make double return 2")
        notices = svc.pending_notifications()
        self.assertEqual(len(notices), 1)
        self.assertEqual(notices[0]["outcome"], OUTCOME_FAILED)
        self.assertEqual(notices[0]["result"], "failed")
        self.assertIn("failed", notices[0]["body"])
        self.assertNotIn("sk-SECRET", notices[0]["body"] + notices[0]["title"])
        report = svc.report_task(wid, svc.tasks.latest_for_workspace(wid)["task_id"])
        self.assertEqual(report["final"]["outcome"], OUTCOME_FAILED)

    def test_tests_blocked_without_runnable_command_records_one_failed_notice(self) -> None:
        src = _project(self.root / "src", with_tests=False)
        model = ScriptedModel([_patch("# demo\nnow documented\n", path="README.md")])
        svc = self._svc(generator=model)
        wid = self._import(svc, src)
        first = self._start_plan_task(svc, wid, "update the readme")
        task_id = first["task_id"]
        self._apply_hunks(svc, wid, first["patch_id"])
        reply = svc.run_tests(wid, task_id=task_id)
        self.assertEqual(reply["status"], "blocked")
        report = svc.report_task(wid, task_id)
        self.assertEqual(report["status"], "tests_blocked")
        self.assertEqual(report["final"]["outcome"], OUTCOME_FAILED)
        self.assertEqual(report["final"]["reason"], "tests_blocked")
        failed = [n for n in svc.pending_notifications() if n["outcome"] == OUTCOME_FAILED]
        self.assertEqual(len(failed), 1)
        self.assertIn("tests could not run", failed[0]["body"])

    def test_no_secret_diff_or_code_in_notification_text(self) -> None:
        secret = "sk-SUPER-SECRET-TOKEN-998877665544"
        src = _project(self.root / "src")
        model = ScriptedModel([_patch(GOOD_CALC)])
        svc = self._svc(generator=model)
        wid = self._import(svc, src)
        first = self._start_plan_task(svc, wid, f"use key {secret} and make double return value * 2")
        self._apply_hunks(svc, wid, first["patch_id"])
        self.assertEqual(self._run_tests_approved(svc, wid, first["task_id"])["status"], "passed")
        notices = svc.pending_notifications()
        self.assertGreaterEqual(len(notices), 1)
        for notice in notices:
            blob = f"{notice['title']} {notice['body']}"
            self.assertNotIn(secret, blob)
            self.assertNotIn("def double", blob)
            self.assertNotIn("+    return", blob)
            self.assertNotIn("diff", blob.lower())
            self.assertNotIn("@@", blob)
            self.assertNotIn("\n", notice["body"])
            self.assertNotIn("\r", notice["body"])
            self.assertLessEqual(len(notice["body"]), 160)
            self.assertEqual(notice["title"], "Jumi Codes")
        # The whole on-disk notification store holds no secret or diff text either.
        store = self.workspaces / "_state" / "notifications"
        for path in store.glob("*.json"):
            text = path.read_text(encoding="utf-8")
            self.assertNotIn(secret, text)
            self.assertNotIn("+    return", text)
            self.assertNotIn("@@ -", text)

    def test_wording_variants_are_plain(self) -> None:
        self.assertEqual(completion_wording(OUTCOME_DONE, "tests_passed")[1], "Coding task done — tests passed.")
        self.assertEqual(
            completion_wording(OUTCOME_NEEDS_APPROVAL, "awaiting_hunk_approval")[1],
            "Coding task needs your approval — a change set is ready to review.",
        )
        self.assertEqual(
            completion_wording(OUTCOME_FAILED, "generation_unavailable")[1],
            "Coding task failed — no model is available on this phone.",
        )
        self.assertEqual(completion_wording(OUTCOME_FAILED, "weird /tmp/secret.py code")[1], "Coding task failed.")
        title, body = completion_wording("anything", "")
        self.assertEqual(title, "Jumi Codes")
        self.assertEqual(body, "Coding task failed.")

    def test_mark_delivery_variants_and_rejections(self) -> None:
        svc, _wid, _task_id = self._passing_task(self.root)
        notice = next(n for n in svc.pending_notifications() if n["outcome"] == OUTCOME_DONE)
        with self.assertRaises(ValueError):
            svc.mark_notification_delivered(notice["notification_id"], via="made_up")
        with self.assertRaises(KeyError):
            svc.mark_notification_delivered("ffffffffffffffff", via="posted")
        suppressed = svc.mark_notification_delivered(notice["notification_id"], via="permission_denied")
        self.assertEqual(suppressed["status"], "delivered")
        self.assertEqual(suppressed["delivered_via"], "permission_denied")
        self.assertEqual([n for n in svc.pending_notifications() if n["outcome"] == OUTCOME_DONE], [])

    def test_foreground_and_disabled_marking_variants(self) -> None:
        svc, _wid, _task_id = self._passing_task(self.root)
        done = next(n for n in svc.pending_notifications() if n["outcome"] == OUTCOME_DONE)
        marked = svc.mark_notification_delivered(done["notification_id"], via="foreground_result")
        self.assertEqual(marked["delivered_via"], "foreground_result")
        self.assertTrue(marked["already_delivered"] is False)
        # Reset for the second variant on a second task in a fresh workspace root.
        svc2, _wid2, _task2 = self._passing_task(self.root / "second")
        done2 = next(n for n in svc2.pending_notifications() if n["outcome"] == OUTCOME_DONE)
        marked2 = svc2.mark_notification_delivered(done2["notification_id"], via="disabled")
        self.assertEqual(marked2["delivered_via"], "disabled")

    def test_stale_preview_notice_is_never_returned(self) -> None:
        src = _project(self.root / "src")
        model = ScriptedModel([_patch(GOOD_CALC)])
        svc = self._svc(generator=model)
        wid = self._import(svc, src)
        first = self._start_plan_task(svc, wid, "make double return value * 2")
        queued = [n for n in svc.pending_notifications() if n["reason"] == "awaiting_hunk_approval"]
        self.assertEqual(len(queued), 1)
        # Simulate a path that killed the preview without settling its notice
        # (e.g. a legacy/other writer marking the patch stale).
        patch = svc.patches.load(first["patch_id"])
        svc._mark_stale(first["patch_id"], patch)
        self.assertEqual(svc.pending_notifications(), [])
        stored = svc.notifications.load(queued[0]["notification_id"])
        self.assertEqual(stored["status"], "delivered")
        self.assertEqual(stored["delivered_via"], "superseded")

    def test_round_state_records_attempts_and_budget(self) -> None:
        src = _project(self.root / "src")
        model = ScriptedModel([_patch(_wrong(5)), _patch(GOOD_CALC)])
        svc = self._svc(generator=model)
        wid = self._import(svc, src)
        first = self._start_plan_task(svc, wid, "make double return 8 for 4")
        task_id = first["task_id"]
        self._apply_hunks(svc, wid, first["patch_id"])
        self.assertEqual(self._run_tests_approved(svc, wid, task_id)["status"], "failed")
        report = svc.report_task(wid, task_id)
        self.assertEqual(report["test_attempts"], 1)
        self.assertEqual(report["resume"]["test_attempts"], 1)
        self.assertEqual(report["resume"]["model_calls"], 1)
        self.assertEqual(report["resume"]["model_call_limit"], MAX_TASK_MODEL_CALLS)
        self.assertEqual(report["resume"]["rounds"][0]["error_summary"], "Tests failed: AssertionError: 5 != 8")
        self.assertEqual(report["rounds"][0]["model_calls"], 1)
        self.assertTrue(report["rounds"][0]["patch_id"])

    def test_run_approval_blocked_queues_needs_approval_notice(self) -> None:
        src = _project(self.root / "src")
        model = ScriptedModel([_patch(_wrong(5)), _patch(GOOD_CALC)])
        svc = self._svc(generator=model)
        wid = self._import(svc, src)
        first = self._start_plan_task(svc, wid, "make double return 8 for 4")
        task_id = first["task_id"]
        self._apply_hunks(svc, wid, first["patch_id"])
        blocked = svc.run_tests(wid, task_id=task_id)
        self.assertEqual(blocked["status"], "blocked")
        blocked_again = svc.run_tests(wid, task_id=task_id)
        self.assertEqual(blocked_again["status"], "blocked")
        notices = [n for n in svc.pending_notifications() if n["reason"] == "run_approval_required"]
        self.assertEqual(len(notices), 1)  # duplicate blocked events dedupe
        self.assertEqual(notices[0]["outcome"], OUTCOME_NEEDS_APPROVAL)
        self.assertEqual(notices[0]["patch_id"], first["patch_id"])


if __name__ == "__main__":
    unittest.main()
