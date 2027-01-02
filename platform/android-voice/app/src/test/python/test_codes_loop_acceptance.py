"""Acceptance tests for #4 Autonomous Coding Loop (plan -> edit -> test -> fix -> verify).

Built on #1 code intelligence, #2 atomic multi-file apply and #3 build/test
intelligence, on synthetic fixture repositories:

* happy path: approved plan -> diff preview -> approved apply -> real test
  failure -> approved fix round -> real test pass -> verified report
* rounds exhausted: honest stop with no fake success
* stale approval mid-loop stops the loop with zero extra writes
* repeated identical error stops early with no extra model call
* toolchain missing stops before any success claim
* serializable/inspectable loop state that a fresh service instance can resume
"""

import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[6]
sys.path.insert(0, str(REPO_ROOT / "platform/android-voice/app/src/main/python"))

from jumi_runtime.model import Proposal, ScriptedModel  # noqa: E402
from jumi_runtime.pocket_runtime.build_intel import describe_project  # noqa: E402
from jumi_runtime.pocket_runtime.codeloop import GenerationFailed  # noqa: E402
from jumi_runtime.pocket_runtime.service import PocketRuntimeService  # noqa: E402


def _write(root: Path, files: dict[str, str]) -> Path:
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return root


def _unittest_project(root: Path, *, initial: int = 1) -> Path:
    return _write(
        root,
        {
            "README.md": "# demo\nvalue logic\n",
            "app/__init__.py": "",
            "app/logic.py": f"def value():\n    return {initial}\n",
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


def _pytest_project(root: Path, *, initial: int = 1) -> Path:
    return _write(
        root,
        {
            "app/__init__.py": "",
            "app/logic.py": f"def value():\n    return {initial}\n",
            "tests/test_logic.py": (
                "import pytest\n"
                "import sys\n"
                "from pathlib import Path\n"
                "sys.path.insert(0, str(Path(__file__).resolve().parents[1]))\n"
                "from app.logic import value\n\n"
                "def test_value():\n"
                "    assert value() == 2\n"
            ),
        },
    )


def _edit(relative_path: str, replacement: str) -> Proposal:
    return Proposal(
        kind="tool",
        tool="pocket_gen_propose_edit",
        args={"relative_path": relative_path, "replacement": replacement},
    )


def _logic(value: int) -> str:
    return f"def value():\n    return {value}\n"


def _service(root: Path, script: list[Proposal] | None = None) -> tuple[PocketRuntimeService, ScriptedModel]:
    model = ScriptedModel(script or [])
    svc = PocketRuntimeService(root / "state", generator=model)
    return svc, model


def _import_and_approve(svc: PocketRuntimeService, source: Path) -> str:
    wid = svc.submit_local_snapshot(source, source_label="fixture").workspace_id
    svc.approve_inspection(wid, user_confirmed=True)
    return wid


def _run_tests(svc: PocketRuntimeService, wid: str, task_id: str) -> dict:
    svc.approve_inspection(wid, user_confirmed=True)
    return svc.run_tests(wid, task_id=task_id)


def _read_workspace(svc: PocketRuntimeService, wid: str, rel: str) -> str:
    return svc._require(wid).workspace_path.joinpath(rel).read_text(encoding="utf-8")


# --------------------------------------------------------------------------- #
# Happy path: approved plan -> edit -> test fails -> fix -> test passes -> verified
# --------------------------------------------------------------------------- #


def test_happy_path_plan_edit_test_fail_fix_pass_verified(tmp_path):
    src = _unittest_project(tmp_path / "src", initial=1)
    svc, model = _service(tmp_path, [_edit("app/logic.py", _logic(3)), _edit("app/logic.py", _logic(2))])
    wid = _import_and_approve(svc, src)

    # --- Plan: explicit numbered preview from the #1 index, no writes yet.
    plan = svc.plan_task(wid, "make value() return 2")
    assert plan["state"] == "pending"
    assert plan["text"].startswith("Plan\n")
    assert "Goal: make value() return 2" in plan["text"]
    assert plan["files"][0] == "app/logic.py"
    assert plan["test"]["ready"] is True
    assert len(plan["steps"]) == 5
    assert "Approve starts generation only" in plan["text"]
    assert _read_workspace(svc, wid, "app/logic.py") == _logic(1)
    assert list(svc.patches._dir.glob("*.json")) if hasattr(svc.patches, "_dir") else True
    assert svc.report_task(wid)["status"] == "no_task"  # cancelling/not approving leaves zero tasks
    assert len(model.seen) == 0  # plan preview is read-only, no model call

    with pytest.raises(PermissionError):
        svc.approve_plan(wid, plan["plan_id"])

    # --- Approve the plan: first diff preview only (never applies).
    first = svc.approve_plan(wid, plan["plan_id"], user_confirmed=True)
    assert first["plan_id"] == plan["plan_id"] and first["plan_state"] == "approved"
    assert first["status"] == "patch_ready"
    assert first["applied"] is False
    assert "+    return 3" in first["diff_text"]
    assert _read_workspace(svc, wid, "app/logic.py") == _logic(1)
    assert len(model.seen) == 1
    task_id = first["task_id"]
    report = svc.report_task(wid, task_id)
    assert report["plan"]["plan_id"] == plan["plan_id"]

    # --- Approve the diff through #2's atomic apply + verification.
    with pytest.raises(PermissionError):
        svc.approve_patch(wid, first["patch_id"])
    applied = svc.approve_patch(wid, first["patch_id"], user_confirmed=True)
    assert applied["verified"] is True
    assert applied["postcondition"]["digest_matches"] is True
    assert applied["postcondition"]["content_sha_matches"] is True
    assert applied["postcondition"]["index_rebuilt"] is True
    assert _read_workspace(svc, wid, "app/logic.py") == _logic(3)

    # --- Test through #3's isolated runner; real failure is fed back.
    failed = _run_tests(svc, wid, task_id)
    assert failed["status"] == "failed"
    assert failed["exit_code"] not in (0, None)
    assert "AssertionError: 3 != 2" in failed["stderr_log"] + failed["stdout_log"]
    assert "AssertionError: 3 != 2" in failed["summary"]["one_line"]
    state = svc.resume_task(wid, task_id)
    assert state["state"] == "ready_for_fix" and state["next_action"] == "fix"

    # --- Fix round 1: new diff preview bound to the current file bytes.
    fix = svc.generate_fix(wid, task_id)
    assert fix["kind"] == "fix" and fix["round_no"] == 1
    assert fix["status"] == "fix_patch_ready"
    assert fix["patch_id"] != first["patch_id"]
    assert "AssertionError: 3 != 2" in model.seen[-1]  # real diagnostics fed back
    assert _read_workspace(svc, wid, "app/logic.py") == _logic(3)  # not applied yet

    fixed = svc.approve_patch(wid, fix["patch_id"], user_confirmed=True)
    assert fixed["verified"] is True
    assert _read_workspace(svc, wid, "app/logic.py") == _logic(2)

    passed = _run_tests(svc, wid, task_id)
    assert passed["status"] == "passed"
    assert passed["exit_code"] == 0

    # --- Verify: success only because postcondition AND real tests passed.
    report = svc.report_task(wid, task_id)
    assert report["status"] == "tests_passed"
    assert report["final"]["outcome"] == "done"
    assert report["final"]["reason"] == "tests_passed"
    assert report["tests"]["status"] == "passed" and report["tests"]["exit_code"] == 0
    assert report["fix_rounds"] == 1 and report["fix_limit"] == 2
    assert report["generation"]["model_calls"] == 2
    assert report["resume"]["state"] == "final" and report["resume"]["next_action"] == "none"
    assert report["plan"]["plan_id"] == plan["plan_id"]
    stages = [row["stage"] for row in report["passed"]]
    assert stages.count("apply_initial") == 1 and stages.count("apply_fix") == 1
    assert "test" in stages
    assert any(row["stage"] == "test" for row in report["failed"])


# --------------------------------------------------------------------------- #
# Rounds exhausted: honest stop, no fake success
# --------------------------------------------------------------------------- #


def test_rounds_exhausted_stops_honestly_without_success(tmp_path):
    src = _unittest_project(tmp_path / "src", initial=1)
    svc, model = _service(
        tmp_path,
        [_edit("app/logic.py", _logic(3)), _edit("app/logic.py", _logic(4)), _edit("app/logic.py", _logic(5))],
    )
    wid = _import_and_approve(svc, src)
    first = svc.generate_patch(wid, "make value() return 2")
    task_id = first["task_id"]
    assert svc.approve_patch(wid, first["patch_id"], user_confirmed=True)["verified"]
    assert _run_tests(svc, wid, task_id)["status"] == "failed"

    for expected_round, value in ((1, 4), (2, 5)):
        fix = svc.generate_fix(wid, task_id)
        assert fix["round_no"] == expected_round
        assert svc.approve_patch(wid, fix["patch_id"], user_confirmed=True)["verified"]
        failed = _run_tests(svc, wid, task_id)
        assert failed["status"] == "failed"
        assert f"AssertionError: {value} != 2" in failed["stdout_log"] + failed["stderr_log"]
        # distinct real errors: never a repeated_error early stop here
        final = svc.report_task(wid, task_id)["final"]
        assert (final or {}).get("reason") != "repeated_error"
        if expected_round == 1:
            assert final is None  # round cap not reached: the loop stays resumable

    report = svc.report_task(wid, task_id)
    assert report["status"] == "tests_failed"
    assert report["final"]["outcome"] == "failed"
    assert report["final"]["reason"] == "round_budget_exhausted"
    assert report["tests"]["status"] == "failed"
    assert report["fix_rounds"] == 2
    assert report["resume"]["state"] == "final" and report["resume"]["next_action"] == "none"
    assert report["generation"]["model_calls"] == 3
    assert _read_workspace(svc, wid, "app/logic.py") == _logic(5)  # still wrong: never claimed done
    # no further fix round can be requested: the cap is not silently raised
    with pytest.raises(GenerationFailed) as ctx:
        svc.generate_fix(wid, task_id)
    assert ctx.value.code == "task_already_final"
    assert svc.tasks.load(task_id)["round_limit"] == 3
    assert model._i == 3


# --------------------------------------------------------------------------- #
# Repeated identical error: early stop, no extra model call
# --------------------------------------------------------------------------- #


def test_repeated_same_error_stops_early_without_extra_call(tmp_path):
    src = _pytest_project(tmp_path / "src", initial=1)
    svc, model = _service(
        tmp_path,
        [_edit("app/logic.py", _logic(3)), _edit("app/logic.py", _logic(4)), _edit("app/logic.py", _logic(5))],
    )
    wid = _import_and_approve(svc, src)
    first = svc.generate_patch(wid, "make value() return 2")
    task_id = first["task_id"]
    assert svc.approve_patch(wid, first["patch_id"], user_confirmed=True)["verified"]
    assert _run_tests(svc, wid, task_id)["status"] == "failed"

    fix = svc.generate_fix(wid, task_id)
    assert fix["round_no"] == 1
    assert svc.approve_patch(wid, fix["patch_id"], user_confirmed=True)["verified"]
    second_fail = _run_tests(svc, wid, task_id)
    assert second_fail["status"] == "failed"

    report = svc.report_task(wid, task_id)
    assert report["final"]["outcome"] == "failed"
    assert report["final"]["reason"] == "repeated_error"
    assert report["status"] != "tests_passed"
    assert report["fix_rounds"] == 1
    # round 2 was never requested: the third scripted proposal was not consumed
    assert model._i == 2
    with pytest.raises(GenerationFailed) as ctx:
        svc.generate_fix(wid, task_id)
    assert ctx.value.code == "task_already_final"
    assert _read_workspace(svc, wid, "app/logic.py") == _logic(4)


# --------------------------------------------------------------------------- #
# Stale approval mid-loop: stop with zero extra writes
# --------------------------------------------------------------------------- #


def test_stale_approval_mid_loop_stops_with_zero_extra_writes(tmp_path):
    src = _unittest_project(tmp_path / "src", initial=1)
    svc, model = _service(tmp_path, [_edit("app/logic.py", _logic(3)), _edit("app/logic.py", _logic(2))])
    wid = _import_and_approve(svc, src)
    root = svc._require(wid).workspace_path

    first = svc.generate_patch(wid, "make value() return 2")
    task_id = first["task_id"]
    assert svc.approve_patch(wid, first["patch_id"], user_confirmed=True)["verified"]
    assert _run_tests(svc, wid, task_id)["status"] == "failed"
    fix = svc.generate_fix(wid, task_id)
    assert fix["status"] == "fix_patch_ready"

    # Someone else changes the file after the fix preview.
    external = _logic(99)
    (root / "app/logic.py").write_text(external, encoding="utf-8")
    undo_entries_before = len(svc.undo.entries(wid))
    patch_files_before = sorted(p.name for p in (tmp_path / "state" / "_state" / "patches").glob("*.json"))

    with pytest.raises(RuntimeError, match="edit_conflict_file_changed_since_preview:app/logic.py"):
        svc.approve_patch(wid, fix["patch_id"], user_confirmed=True)

    # Zero extra writes: the external content is intact and nothing was applied.
    assert (root / "app/logic.py").read_text(encoding="utf-8") == external
    assert len(svc.undo.entries(wid)) == undo_entries_before
    assert sorted(p.name for p in (tmp_path / "state" / "_state" / "patches").glob("*.json")) == patch_files_before
    stale_patch = svc.patches.load(fix["patch_id"])
    assert stale_patch["status"] == "stale"
    assert stale_patch["stale_files"] == ["app/logic.py"]
    assert stale_patch["stale_reason"] == "edit_conflict_file_changed_since_preview"

    report = svc.report_task(wid, task_id)
    assert report["final"]["outcome"] == "failed"
    assert report["final"]["reason"].startswith("stale_preview:edit_conflict_file_changed_since_preview")
    assert report["status"] == "stale"
    assert report["resume"]["state"] == "final" and report["resume"]["next_action"] == "none"
    with pytest.raises(GenerationFailed) as ctx:
        svc.generate_fix(wid, task_id)
    assert ctx.value.code == "task_already_final"
    # the loop stopped before the second edit could ever be proposed
    assert model._i == 2
    assert (root / "app/logic.py").read_text(encoding="utf-8") == external


# --------------------------------------------------------------------------- #
# Toolchain missing: stop before any success claim
# --------------------------------------------------------------------------- #


def _gradle_android_fixture(root: Path) -> Path:
    return _write(
        root,
        {
            "settings.gradle.kts": 'rootProject.name = "Demo"\ninclude(":app")\n',
            "build.gradle.kts": "plugins {}\n",
            "app/build.gradle.kts": (
                'plugins {\n    id("com.android.application")\n}\n'
                "android {\n    namespace = \"dev.demo\"\n    buildTypes {\n    }\n}\n"
            ),
            "app/src/main/java/dev/demo/Main.kt": "class Main\n",
            "app/src/test/java/dev/demo/MainTest.kt": "class MainTest\n",
        },
    )


def test_toolchain_missing_stops_before_any_success_claim(tmp_path):
    src = _gradle_android_fixture(tmp_path / "src")
    svc, model = _service(
        tmp_path,
        [_edit("app/src/main/java/dev/demo/Main.kt", "class Main\n// edited\n")],
    )
    wid = svc.submit_local_snapshot(src, source_label="android-fixture").workspace_id

    # #3 build intelligence sees the project and names the missing toolchain
    # (deterministic empty env: a host JVM/SDK cannot turn this into a run).
    described = describe_project(src, env={}, which=lambda *a, **k: None)
    assert described["status"] == "found" and described["build_system"] == "gradle"
    apk = next(t for t in described["tasks"] if t["task"] == "gradle_app_assemble_debug")
    assert apk["toolchain_status"]["missing_tools"] == ["java", "gradle", "android_sdk"]
    build_run = svc.run_build_task(
        wid, "gradle_app_assemble_debug", user_confirmed=True, env={"PATH": ""}
    )
    assert build_run["status"] == "not_run" and build_run["ok"] is False
    assert build_run["results"][0]["failure_class"] == "toolchain_missing"

    # #4 loop: plan preview reports the test step is blocked, never ready.
    plan = svc.plan_task(wid, "add a comment to Main.kt")
    assert plan["test"]["ready"] is False
    assert plan["test"]["reason"] == "unsupported_toolchain:android_gradle"
    first = svc.approve_plan(wid, plan["plan_id"], user_confirmed=True)
    assert first["status"] == "patch_ready"
    task_id = first["task_id"]
    applied = svc.approve_patch(wid, first["patch_id"], user_confirmed=True)
    assert applied["verified"] is True

    blocked = svc.run_tests(wid, task_id=task_id)
    assert blocked["status"] == "blocked"
    assert blocked["reason"] == "unsupported_toolchain:android_gradle"
    assert blocked["exit_code"] is None

    report = svc.report_task(wid, task_id)
    assert report["status"] != "tests_passed"
    assert report["final"]["outcome"] == "failed"
    assert report["final"]["reason"] == "tests_blocked"
    assert report["tests"]["status"] == "blocked"
    assert report["tests"]["exit_code"] is None
    assert any(row["stage"] == "test" for row in report["blocked"])
    assert report["passed"] == [
        {"stage": "generate_initial", "reason": ""},
        {"stage": "apply_initial", "reason": ""},
    ]
    assert svc.resume_task(wid, task_id)["next_action"] == "none"
    with pytest.raises(GenerationFailed):
        svc.generate_fix(wid, task_id)
    assert len(model.seen) == 1  # no fix generation was attempted for a blocked toolchain


# --------------------------------------------------------------------------- #
# Loop state is serializable / inspectable and resumable by a fresh instance
# --------------------------------------------------------------------------- #


def test_loop_state_is_serializable_and_inspectable_across_instances(tmp_path):
    src = _unittest_project(tmp_path / "src", initial=1)
    svc, _model = _service(tmp_path, [_edit("app/logic.py", _logic(3)), _edit("app/logic.py", _logic(2))])
    wid = _import_and_approve(svc, src)
    plan = svc.plan_task(wid, "make value() return 2")
    first = svc.approve_plan(wid, plan["plan_id"], user_confirmed=True)
    task_id = first["task_id"]
    assert svc.approve_patch(wid, first["patch_id"], user_confirmed=True)["verified"]
    failed = _run_tests(svc, wid, task_id)
    assert failed["status"] == "failed"

    # A fresh service over the same app-private state sees the same loop state.
    fresh = PocketRuntimeService(tmp_path / "state")
    state = fresh.resume_task(wid, task_id)
    assert state["state"] == "ready_for_fix"
    assert state["next_action"] == "fix"
    assert state["round"] == 1
    assert state["round_limit"] == 3
    assert state["fix_limit"] == 2
    assert state["plan"]["plan_id"] == plan["plan_id"]
    assert state["rounds"][-1]["status"] == "tested_failed"
    assert state["rounds"][-1]["patch_id"] == first["patch_id"]
    assert state["rounds"][-1]["test_status"] == "failed"
    assert "AssertionError: 3 != 2" in state["rounds"][-1]["error_summary"]
    assert state["test_summary"]["status"] == "failed"
    assert state["test_summary"]["diagnostics"]
    assert state["final"] is None
    # entire loop state is plain JSON
    encoded = json.dumps(state, sort_keys=True)
    assert json.loads(encoded)["task_id"] == task_id
