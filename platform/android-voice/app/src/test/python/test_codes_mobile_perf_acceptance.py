"""Acceptance tests for #8 Mobile Performance (code-side, simulated pressure).

Pressure is simulated through fake providers / host state - no phone, no
benchmark, no ms or % claim.  Covers: profile -> caps mapping, pause with an
exact reason + recovery.py checkpoint, user-confirmed resume that runs once,
memory-pressure cap shrink with honest truncation flags, unknown signals ->
conservative profile, heavy serialization/deferral, bounded perf records,
light local tools unaffected, and the tool-surface readout.
"""

import threading
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[6]
import sys

sys.path.insert(0, str(REPO_ROOT / "platform/android-voice/app/src/main/python"))

from jumi_runtime.pocket_runtime import ide as ide_view  # noqa: E402
from jumi_runtime.pocket_runtime import index as index_module  # noqa: E402
from jumi_runtime.pocket_runtime import perf_budget  # noqa: E402
from jumi_runtime.pocket_runtime.perf_budget import (  # noqa: E402
    PROFILE_CONSERVATIVE,
    PROFILE_NORMAL,
    PROFILE_PAUSED,
    PROFILE_THROTTLED,
    REDUCED_CAPS,
    STANDARD_CAPS,
    CallablePressureProvider,
    PerfBudget,
    PerfRecordStore,
    PressureSignals,
)
from jumi_runtime.pocket_runtime.service import PocketRuntimeService  # noqa: E402


def _write(root: Path, files: dict[str, str]) -> Path:
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return root


def _py_repo(root: Path, *, extra_files: int = 0) -> Path:
    files = {
        "app.py": "def value():\n    return 2\n",
        "tests/test_app.py": (
            "import pytest\n\n"
            "def value():\n"
            "    return 2\n\n"
            "def test_value():\n"
            "    assert value() == 2\n"
        ),
    }
    for i in range(extra_files):
        files[f"src/mod{i:04d}.py"] = f"def mod_{i:04d}():\n    return {i}\n"
    return _write(root, files)


def _healthy(svc: PocketRuntimeService) -> dict:
    return svc.set_device_state(0, 90, False, memory_low=False, memory_avail_ratio=0.55)


def _passing_executor(calls: list[list[str]]):
    def run(argv, cwd, timeout, env):
        calls.append(list(argv))
        return {"exit_code": 0, "timed_out": False, "duration_seconds": 0.01, "output": b"ok\n"}

    return run


def _app(svc: PocketRuntimeService) -> tuple[str, list[list[str]]]:
    calls: list[list[str]] = []
    wid = svc.submit_local_snapshot(_py_repo(Path(svc.root).parent / "fixture_repo")).workspace_id
    return wid, calls


# --------------------------------------------------------------------------- #
# 1. Budget profiles and caps
# --------------------------------------------------------------------------- #


def test_normal_profile_keeps_full_caps():
    budget = PerfBudget()
    plan = budget.evaluate(
        {"source": "android_host", "thermal_status": 0, "battery_percent": 90,
         "charging": False, "memory_low": False, "memory_avail_ratio": 0.55}
    )
    assert plan.profile == PROFILE_NORMAL
    assert plan.pause_reason == ""
    assert plan.caps == STANDARD_CAPS
    assert plan.caps_reduced is False and plan.delay_seconds == 0.0
    assert STANDARD_CAPS["index_max_files"] == index_module.MAX_FILES
    assert STANDARD_CAPS["index_max_symbols_per_file"] == index_module.MAX_SYMBOLS_PER_FILE
    assert STANDARD_CAPS["index_max_references"] == index_module.MAX_REFERENCES
    assert STANDARD_CAPS["ide_save_bytes"] == ide_view.EDITOR_MAX_BYTES


@pytest.mark.parametrize(
    "signals, profile, reason",
    [
        ({"thermal_status": 4, "battery_percent": 80, "charging": True}, PROFILE_PAUSED, "thermal_critical"),
        ({"thermal_status": 5, "battery_percent": 80, "charging": True}, PROFILE_PAUSED, "thermal_emergency"),
        ({"thermal_status": 0, "battery_percent": 8, "charging": False}, PROFILE_PAUSED, "battery_low"),
        ({"thermal_status": 3, "battery_percent": 80, "charging": True}, PROFILE_THROTTLED, ""),
        ({"thermal_status": 0, "battery_percent": 15, "charging": False}, PROFILE_THROTTLED, ""),
        ({"thermal_status": 0, "battery_percent": 80, "charging": False,
          "memory_low": False, "memory_avail_ratio": 0.15}, PROFILE_THROTTLED, ""),
        ({"thermal_status": 0, "battery_percent": 80, "charging": False,
          "memory_low": True, "memory_avail_ratio": 0.4}, PROFILE_PAUSED, "memory_low"),
        ({"thermal_status": 0, "battery_percent": 80, "charging": False,
          "memory_low": False, "memory_avail_ratio": 0.05}, PROFILE_PAUSED, "memory_critical"),
    ],
)
def test_pressure_maps_to_profile(signals, profile, reason):
    plan = PerfBudget().evaluate({"source": "android_host", **signals})
    assert plan.profile == profile
    assert plan.pause_reason == reason
    if profile == PROFILE_THROTTLED:
        assert plan.caps == REDUCED_CAPS and plan.caps_reduced and plan.truncated_by_budget
        assert plan.caps["index_max_files"] < STANDARD_CAPS["index_max_files"]
        assert plan.caps["search_index_limit"] < STANDARD_CAPS["search_index_limit"]
        # Light local tool cap is untouched by pressure.
        assert plan.caps["ide_save_bytes"] == STANDARD_CAPS["ide_save_bytes"]
    if profile == PROFILE_PAUSED:
        assert plan.caps_reduced and plan.truncated_by_budget


def test_unknown_signals_are_conservative_never_zero_and_never_crash():
    budget = PerfBudget()
    for value in (None, {}, {"source": "unknown"}, {"source": "invalid_host_state"}, "bad", 42):
        plan = budget.evaluate(value)
        assert plan.profile == PROFILE_CONSERVATIVE
        assert plan.caps == STANDARD_CAPS
        assert plan.delay_seconds > 0  # paces heavy work instead of full speed
        shown = plan.as_dict()["signals"]
        assert shown["thermal_status"] == "unknown"
        assert shown["battery_percent"] == "unknown"
        assert shown["memory_low"] == "unknown"
        assert shown["memory_avail_ratio"] == "unknown"

    def boom():
        raise RuntimeError("provider down")

    signals = CallablePressureProvider(boom).read()
    assert signals == PressureSignals(source="unknown")
    assert signals.as_dict()["memory_avail_ratio"] == "unknown"


def test_provider_accepts_android_memory_bytes():
    signals = PressureSignals.from_value(
        {"source": "android_host", "thermal_status": 0, "battery_percent": 70, "charging": True,
         "memory_low": False, "memory_avail_bytes": 150, "memory_total_bytes": 1000}
    )
    assert signals.memory_avail_ratio == 0.15
    assert PerfBudget().evaluate(signals).profile == PROFILE_THROTTLED


# --------------------------------------------------------------------------- #
# 2. Service: pause + journal checkpoint + status readout
# --------------------------------------------------------------------------- #


def test_hot_phone_pauses_heavy_work_with_exact_reason_and_journal(tmp_path):
    svc = PocketRuntimeService(tmp_path / "state")
    wid = svc.submit_local_snapshot(_py_repo(tmp_path / "repo")).workspace_id
    svc.approve_inspection(wid, user_confirmed=True)
    reply = svc.set_device_state(4, 80, True, memory_low=False, memory_avail_ratio=0.5)
    assert reply["ok"] and reply["perf_profile"] == PROFILE_PAUSED
    assert reply["perf_pause_reason"] == "thermal_critical"

    calls: list[list[str]] = []
    record = svc.run_build_task(
        wid, "python_tests", user_confirmed=True, executor=_passing_executor(calls)
    )
    assert calls == []  # heavy work never executed while paused
    assert record["status"] == "paused" and record["ok"] is False
    assert record["paused_reason"] == "thermal_critical"
    assert record["recovery_task_id"]
    result = record["results"][0]
    assert result["status"] == "paused" and result["exit_code"] is None
    assert result["failure_class"] == ""
    assert svc.get_build_run(wid, record["run_id"])["status"] == "paused"

    journal = svc.recovery.load(record["recovery_task_id"])
    assert journal["kind"] == "perf_paused" and journal["status"] == "active"
    assert journal["detail"]["pause_reason"] == "thermal_critical"
    assert journal["detail"]["perf_kind"] == "build"

    status = svc.perf_status()
    assert status["profile"] == PROFILE_PAUSED and status["pressure"] == "known"
    assert status["pause_reason"] == "thermal_critical"
    assert status["signals"]["thermal_status"] == 4
    assert status["signals"]["memory_avail_ratio"] == 0.5
    assert any(t["task_id"] == record["recovery_task_id"] for t in status["paused_tasks"])
    assert status["last_record"]["outcome"] == "paused"
    assert status["last_record"]["profile"] == PROFILE_PAUSED

    stored = PerfRecordStore(svc.root / "_state" / "perf").list(limit=1)[0]
    assert stored["outcome"] == "paused" and stored["pause_reason"] == "thermal_critical"
    assert stored["duration_seconds"] == 0.0
    assert stored["signals_before"]["thermal_status"] == 4
    assert stored["pause_resume_events"][0]["event"] == "pause"
    assert stored["pause_resume_events"][0]["recovery_task_id"] == record["recovery_task_id"]

    # Test jobs take the same guard path: a real paused job (never executed)
    # with the exact reason, plus its own recovery checkpoint.
    tests = svc.run_tests(wid)
    assert tests["status"] == "paused" and tests["paused"] is True
    assert tests["job_state"] == "paused" and tests["job_id"]
    assert tests["reason"] == "thermal_critical"
    assert tests["recovery_task_id"]
    other = svc.recovery.load(tests["recovery_task_id"])
    assert other["kind"] == "perf_paused" and other["detail"]["perf_kind"] == "test"


def test_low_battery_pause_then_confirmed_resume_runs_once(tmp_path):
    svc = PocketRuntimeService(tmp_path / "state")
    calls: list[list[str]] = []
    wid = svc.submit_local_snapshot(_py_repo(tmp_path / "repo")).workspace_id
    svc.set_device_state(0, 8, False, memory_low=False, memory_avail_ratio=0.6)
    paused = svc.run_build_task(
        wid, "python_tests", user_confirmed=True, executor=_passing_executor(calls)
    )
    assert paused["status"] == "paused" and paused["paused_reason"] == "battery_low"
    assert calls == []
    journal_id = paused["recovery_task_id"]

    with pytest.raises(PermissionError):
        svc.recovery_resume(journal_id)
    resumed = svc.recovery_resume(journal_id, user_confirmed=True)
    assert resumed["resumed"] is True and resumed["status"] == "confirmed_resume"
    assert resumed["reason"] == "" and resumed["perf_task"] == "python_tests"

    ran = svc.run_build_task(
        wid, "python_tests", user_confirmed=True, executor=_passing_executor(calls)
    )
    assert calls  # user confirmation unblocked exactly this run
    assert ran["status"] == "passed"
    last = PerfRecordStore(svc.root / "_state" / "perf").list(limit=1)[0]
    assert last["resumed_by_user"] is True
    assert last["outcome"] == "passed" and last["profile"] == PROFILE_PAUSED
    assert any(e["event"] == "resume" and e["recovery_task_id"] == journal_id
               for e in last["pause_resume_events"])
    finished = svc.recovery.load(journal_id)
    assert finished["status"] == "completed"
    assert finished["detail"]["resumed"] is True and finished["resume_count"] == 1

    # The confirmation was consumed: pressure still low -> paused again.
    again = svc.run_build_task(
        wid, "python_tests", user_confirmed=True, executor=_passing_executor(calls)
    )
    assert again["status"] == "paused" and again["paused_reason"] == "battery_low"
    assert again["recovery_task_id"] != journal_id


def test_pause_resumes_when_pressure_clears(tmp_path):
    svc = PocketRuntimeService(tmp_path / "state")
    calls: list[list[str]] = []
    wid = svc.submit_local_snapshot(_py_repo(tmp_path / "repo")).workspace_id
    svc.set_device_state(4, 80, True, memory_low=False, memory_avail_ratio=0.6)
    paused = svc.run_build_task(
        wid, "python_tests", user_confirmed=True, executor=_passing_executor(calls)
    )
    assert paused["status"] == "paused"
    _healthy(svc)  # pressure clears
    ran = svc.run_build_task(
        wid, "python_tests", user_confirmed=True, executor=_passing_executor(calls)
    )
    assert ran["status"] == "passed" and calls
    last = PerfRecordStore(svc.root / "_state" / "perf").list(limit=1)[0]
    assert last["resumed_by_user"] is False and last["outcome"] == "passed"
    assert last["profile"] == PROFILE_NORMAL


# --------------------------------------------------------------------------- #
# 3. Memory pressure: caps shrink with honest truncation flags
# --------------------------------------------------------------------------- #


def test_memory_pressure_shrinks_index_and_search_caps_and_flags_truncation(tmp_path):
    svc = PocketRuntimeService(tmp_path / "state")
    wid = svc.submit_local_snapshot(_py_repo(tmp_path / "repo", extra_files=1300)).workspace_id
    svc.set_device_state(0, 85, False, memory_low=False, memory_avail_ratio=0.15)
    status = svc.perf_status()
    assert status["profile"] == PROFILE_THROTTLED and status["caps_reduced"] is True
    assert status["active_caps"]["index_max_files"] == REDUCED_CAPS["index_max_files"]

    rebuilt = svc.reindex_workspace(wid)
    assert rebuilt["status"] == "completed"
    assert rebuilt["budget_profile"] == PROFILE_THROTTLED
    assert rebuilt["budget_caps_reduced"] is True and rebuilt["budget_truncated"] is True
    assert rebuilt["truncated"] is True
    assert rebuilt["file_count"] == REDUCED_CAPS["index_max_files"]
    assert rebuilt["budget_caps"]["index_max_files"] == REDUCED_CAPS["index_max_files"]

    search = svc.search_index(wid, "mod", limit=200)
    assert search["effective_limit"] == REDUCED_CAPS["search_index_limit"]
    assert search["budget_capped"] is True and search["truncated_by_budget"] is True
    assert search["budget_profile"] == PROFILE_THROTTLED
    assert len(search["paths"]) <= REDUCED_CAPS["search_index_limit"]

    page = svc.search_code(wid, "mod_", limit=100)
    assert page["effective_limit"] == REDUCED_CAPS["search_code_page"]
    assert page["budget_capped"] is True and page["truncated_by_budget"] is True

    last = PerfRecordStore(svc.root / "_state" / "perf").list(limit=1)[0]
    assert last["kind"] == "index" and last["outcome"] == "completed"
    assert last["caps_reduced"] is True and last["profile"] == PROFILE_THROTTLED
    assert last["detail"]["budget_truncated"] is True

    # Healthy device: caps back to full, no budget truncation flags.
    _healthy(svc)
    full = svc.reindex_workspace(wid)
    assert full["status"] == "completed" and full["budget_profile"] == PROFILE_NORMAL
    assert full["budget_caps_reduced"] is False and full["budget_truncated"] is False
    assert full["truncated"] is False and full["file_count"] >= 1300
    wide = svc.search_index(wid, "mod", limit=200)
    assert wide["effective_limit"] == 200 and wide["budget_capped"] is False
    assert wide["truncated_by_budget"] is False
    wide_page = svc.search_code(wid, "mod_", limit=100)
    assert wide_page["effective_limit"] == 100 and wide_page["budget_capped"] is False
    assert wide_page["truncated_by_budget"] is False

    # Critical memory pauses the explicit index job too.
    svc.set_device_state(0, 85, False, memory_low=True, memory_avail_ratio=0.05)
    paused = svc.reindex_workspace(wid)
    assert paused["status"] == "paused" and paused["reason"] == "memory_low"
    assert paused["recovery_task_id"]


# --------------------------------------------------------------------------- #
# 4. Unknown signals: conservative default, no crash, honest records
# --------------------------------------------------------------------------- #


def test_unknown_signals_conservative_profile_and_honest_status(tmp_path):
    svc = PocketRuntimeService(tmp_path / "state")
    wid, calls = _app(svc)
    status = svc.perf_status()
    assert status["profile"] == PROFILE_CONSERVATIVE and status["pressure"] == "unknown"
    assert status["pause_reason"] == ""
    assert status["active_caps"] == STANDARD_CAPS
    assert status["signals"]["thermal_status"] == "unknown"
    assert status["signals"]["battery_percent"] == "unknown"
    assert status["signals"]["memory_low"] == "unknown"
    assert status["last_record"] is None
    assert status["honesty"] == "No diagnostics recorded"

    ran = svc.run_build_task(
        wid, "python_tests", user_confirmed=True, executor=_passing_executor(calls)
    )
    assert ran["status"] == "passed" and calls  # conservative still runs, not paused
    last = PerfRecordStore(svc.root / "_state" / "perf").list(limit=1)[0]
    assert last["profile"] == PROFILE_CONSERVATIVE
    for phase in ("signals_before", "signals_after"):
        assert last[phase]["thermal_status"] == "unknown"
        assert last[phase]["memory_avail_ratio"] == "unknown"
    assert last["duration_seconds"] >= 0.0
    assert svc.perf_status()["last_record"]["outcome"] == "passed"


def test_broken_device_state_provider_falls_back_to_conservative(tmp_path):
    def boom():
        raise RuntimeError("host bridge missing")

    svc = PocketRuntimeService(tmp_path / "state", device_state_provider=boom)
    status = svc.perf_status()
    assert status["profile"] == PROFILE_CONSERVATIVE
    assert status["signals"]["thermal_status"] == "unknown"
    bad = svc.set_device_state(99, 200, "yes")
    assert bad["ok"] is False and bad["reason"] == "invalid_device_state"


# --------------------------------------------------------------------------- #
# 5. Heavy serialization / deferral, light tools unaffected
# --------------------------------------------------------------------------- #


def test_heavy_jobs_are_serialized_and_second_one_is_deferred(tmp_path):
    svc = PocketRuntimeService(tmp_path / "state")
    wid, calls = _app(svc)
    _healthy(svc)
    holding = threading.Event()
    release = threading.Event()

    def hold_slot():
        svc._perf_heavy_lock.acquire()
        holding.set()
        release.wait(timeout=5)
        svc._perf_heavy_lock.release()

    thread = threading.Thread(target=hold_slot)
    thread.start()
    assert holding.wait(timeout=5)
    try:
        deferred = svc.run_build_task(
            wid, "python_tests", user_confirmed=True, executor=_passing_executor(calls)
        )
        assert deferred["status"] == "deferred"
        assert deferred["paused_reason"] == "heavy_busy"
        assert deferred["recovery_task_id"] == ""
        assert deferred["results"][0]["status"] == "deferred"
        assert calls == []
        last = PerfRecordStore(svc.root / "_state" / "perf").list(limit=1)[0]
        assert last["outcome"] == "deferred" and last["pause_reason"] == "heavy_busy"
    finally:
        release.set()
        thread.join(timeout=5)
    ran = svc.run_build_task(
        wid, "python_tests", user_confirmed=True, executor=_passing_executor(calls)
    )
    assert ran["status"] == "passed" and calls
    assert svc.perf_status()["active_heavy"] == ""


def test_light_local_tools_unaffected_while_paused(tmp_path):
    svc = PocketRuntimeService(tmp_path / "state")
    wid, _calls = _app(svc)
    svc.set_device_state(5, 80, True, memory_low=False, memory_avail_ratio=0.6)
    assert svc.perf_status()["profile"] == PROFILE_PAUSED
    assert "app.py" in svc.list_files(wid)
    text, sha = svc.read_file(wid, "app.py")
    assert "def value" in text and len(sha) == 64
    assert "app.py" in svc.search_files(wid, "return 2")
    fast = svc.fast_path().handle_text(f"files {wid}")
    assert fast.handled and fast.ok and fast.model_calls == 0
    assert fast.tool == "pocket_list_files" and "app.py" in fast.data["files"]
    # IDE save gate (#5) is unchanged by pressure.
    view = svc.ide_open(wid, "app.py")
    preview = svc.ide_save_preview(wid, "app.py", "def value():\n    return 3\n", view["sha256"])
    assert preview["status"] == "preview"
    assert REDUCED_CAPS["ide_save_bytes"] == STANDARD_CAPS["ide_save_bytes"] == ide_view.EDITOR_MAX_BYTES


# --------------------------------------------------------------------------- #
# 6. Records bounded, tool surface
# --------------------------------------------------------------------------- #


def test_perf_record_store_is_bounded(tmp_path):
    store = PerfRecordStore(tmp_path / "perf", max_records=3)
    budget = PerfBudget()
    plan = budget.evaluate({})
    for i in range(5):
        store.save(
            perf_budget.new_perf_record(
                record_id=f"{i:08x}",
                workspace_id="w" * 12,
                kind="build",
                task="python_tests",
                outcome="passed",
                duration_seconds=0.1 * i,
                signals_before={},
                signals_after={},
                plan=plan,
                events=[{"event": "none"}],
            )
        )
        time.sleep(0.01)
    assert store.count() == 3
    ids = [r["record_id"] for r in store.list(limit=10)]
    assert ids == ["00000004", "00000003", "00000002"]
    newest = store.load("00000004")
    assert newest["signals_before"]["thermal_status"] == "unknown"
    assert newest["signals_after"]["memory_low"] == "unknown"
    assert newest["caps"] == STANDARD_CAPS
    assert newest["profile"] == PROFILE_CONSERVATIVE
    with pytest.raises(ValueError):
        store.save({"record_id": "../escape"})


def test_tool_surface_exposes_perf_status_and_reindex(tmp_path):
    svc = PocketRuntimeService(tmp_path / "state")
    wid, _calls = _app(svc)
    executor = svc.tool_executor()
    status = executor.execute({"tool": "pocket_perf_status", "arguments": {}})
    assert status.ok
    assert status.result["profile"] == PROFILE_CONSERVATIVE
    assert status.result["active_caps"] == STANDARD_CAPS
    assert "pause_reason" in status.result
    rebuilt = executor.execute(
        {"tool": "pocket_reindex", "arguments": {"workspace_id": wid}}
    )
    assert rebuilt.ok and rebuilt.result["status"] == "completed"
