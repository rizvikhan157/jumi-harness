"""Measurement harness for the Pocket Runtime on-phone git/fast-path work.

Measures, on the host that runs it:
1. first-response time for no-model fast-path operations,
2. strict tool-call correctness rate over a fixed accept/reject case set,
3. charge/energy per completed task -- measured only when a device battery
   meter is supplied, otherwise an explicitly labelled estimate from CPU time.

No comparison claim is made from these numbers.  Output is single-host
evidence; phone numbers must be measured on that phone.
"""

from __future__ import annotations

import platform
import statistics
import time
from pathlib import Path
from typing import Any, Callable

HONESTY_NOTE = (
    "Measured on the named host/device only. Values are single-device evidence, "
    "not a cross-device comparison; energy is labelled estimate_only_unmeasured "
    "unless a device battery meter supplied measured values."
)

BANNED_CLAIM_PHRASES = (
    "fastest",
    "number one",
    "world's fastest",
    "worlds fastest",
    "unbeatable",
    "best in the world",
    "#1 ",
    "no.1",
)


def find_banned_claims(text: str) -> list[str]:
    lowered = (text or "").lower()
    return [phrase for phrase in BANNED_CLAIM_PHRASES if phrase in lowered]


def _percentile(sorted_values: list[float], pct: float) -> float:
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return sorted_values[0]
    idx = min(len(sorted_values) - 1, max(0, int(round((pct / 100.0) * (len(sorted_values) - 1)))))
    return sorted_values[idx]


def _summarize_ms(samples: list[float]) -> dict[str, float]:
    ordered = sorted(samples)
    return {
        "min_ms": round(ordered[0], 4),
        "median_ms": round(statistics.median(ordered), 4),
        "p95_ms": round(_percentile(ordered, 95), 4),
        "max_ms": round(ordered[-1], 4),
    }


def _fast_ops(service: Any, workspace_id: str) -> dict[str, Callable[[], Any]]:
    return {
        "list_files": lambda: service.list_files(workspace_id),
        "read_file": lambda: service.read_file(workspace_id, "README.md"),
        "search_files": lambda: service.search_files(workspace_id, "hello"),
        "git_log": lambda: service.git_log(workspace_id, limit=10),
        "git_status": lambda: service.git_status(workspace_id),
        "git_diff": lambda: service.git_diff(workspace_id),
        "clone_state": lambda: service.clone_state(workspace_id),
        "index_search": lambda: service.search_index(workspace_id, "hello"),
    }


def measure_first_response(service: Any, workspace_id: str, *, iterations: int = 20) -> dict[str, Any]:
    """Time no-model fast-path operations through the strict tool executor."""

    dispatcher = service.fast_path()
    calls: dict[str, dict[str, Any]] = {
        "list_files": {"tool": "pocket_list_files", "arguments": {"workspace_id": workspace_id}},
        "read_file": {
            "tool": "pocket_read_file",
            "arguments": {"workspace_id": workspace_id, "relative_path": "README.md"},
        },
        "search_files": {
            "tool": "pocket_search_files",
            "arguments": {"workspace_id": workspace_id, "query": "hello"},
        },
        "git_log": {
            "tool": "pocket_git_log",
            "arguments": {"workspace_id": workspace_id, "limit": 10},
        },
        "git_status": {"tool": "pocket_git_status", "arguments": {"workspace_id": workspace_id}},
        "git_diff": {"tool": "pocket_git_diff", "arguments": {"workspace_id": workspace_id}},
        "index_search": {
            "tool": "pocket_index_search",
            "arguments": {"workspace_id": workspace_id, "query": "hello"},
        },
    }
    results: dict[str, dict[str, float]] = {}
    model_calls = 0
    for name, call in calls.items():
        samples: list[float] = []
        for _ in range(max(1, int(iterations))):
            start = time.perf_counter()
            outcome = dispatcher.handle_call(call)
            elapsed_ms = (time.perf_counter() - start) * 1000.0
            if not outcome.ok:
                raise RuntimeError(f"fast_path_op_failed:{name}:{outcome.reason}")
            samples.append(elapsed_ms)
        results[name] = _summarize_ms(samples)
    # Text-command path through the parser as well.
    text_samples: list[float] = []
    text_call = f"status {workspace_id}"
    for _ in range(max(1, int(iterations))):
        start = time.perf_counter()
        out = dispatcher.handle_text(text_call)
        text_samples.append((time.perf_counter() - start) * 1000.0)
        if not out.handled or not out.ok:
            raise RuntimeError(f"fast_path_text_failed:{out.reason}")
        model_calls += out.model_calls
    results["text_status_command"] = _summarize_ms(text_samples)
    medians = [v["median_ms"] for v in results.values()]
    return {
        "iterations": int(iterations),
        "ops": results,
        "overall_median_ms": round(statistics.median(medians), 4),
        "model_calls": model_calls,
        "note": "wall-clock on the host named in the report; no model call is made",
    }


def _correctness_cases(workspace_id: str) -> list[dict[str, Any]]:
    return [
        {
            "name": "valid_list_files",
            "call": {"tool": "pocket_list_files", "arguments": {"workspace_id": workspace_id}},
            "expect_accept": True,
            "expect_exec_ok": True,
        },
        {
            "name": "valid_read_file",
            "call": {
                "tool": "pocket_read_file",
                "arguments": {"workspace_id": workspace_id, "relative_path": "README.md"},
            },
            "expect_accept": True,
            "expect_exec_ok": True,
        },
        {
            "name": "valid_search_files",
            "call": {
                "tool": "pocket_search_files",
                "arguments": {"workspace_id": workspace_id, "query": "hello"},
            },
            "expect_accept": True,
            "expect_exec_ok": True,
        },
        {
            "name": "valid_git_log",
            "call": {
                "tool": "pocket_git_log",
                "arguments": {"workspace_id": workspace_id, "limit": 5},
            },
            "expect_accept": True,
            "expect_exec_ok": True,
        },
        {
            "name": "valid_git_status",
            "call": {"tool": "pocket_git_status", "arguments": {"workspace_id": workspace_id}},
            "expect_accept": True,
            "expect_exec_ok": True,
        },
        {
            "name": "valid_clone_state",
            "call": {"tool": "pocket_clone_state", "arguments": {"workspace_id": workspace_id}},
            "expect_accept": True,
            "expect_exec_ok": True,
        },
        {
            "name": "valid_index",
            "call": {"tool": "pocket_index", "arguments": {"workspace_id": workspace_id}},
            "expect_accept": True,
            "expect_exec_ok": True,
        },
        {
            "name": "valid_egress_ledger",
            "call": {"tool": "pocket_egress_ledger", "arguments": {}},
            "expect_accept": True,
            "expect_exec_ok": True,
        },
        {
            "name": "invalid_unknown_tool",
            "call": {"tool": "pocket_shell_exec", "arguments": {}},
            "expect_accept": False,
        },
        {
            "name": "invalid_unknown_argument",
            "call": {
                "tool": "pocket_list_files",
                "arguments": {"workspace_id": workspace_id, "shell": "ls"},
            },
            "expect_accept": False,
        },
        {
            "name": "invalid_missing_argument",
            "call": {"tool": "pocket_read_file", "arguments": {"workspace_id": workspace_id}},
            "expect_accept": False,
        },
        {
            "name": "invalid_wrong_type",
            "call": {
                "tool": "pocket_git_log",
                "arguments": {"workspace_id": workspace_id, "limit": "10"},
            },
            "expect_accept": False,
        },
        {
            "name": "invalid_bool_as_integer",
            "call": {
                "tool": "pocket_git_log",
                "arguments": {"workspace_id": workspace_id, "limit": True},
            },
            "expect_accept": False,
        },
        {
            "name": "invalid_out_of_range",
            "call": {
                "tool": "pocket_git_log",
                "arguments": {"workspace_id": workspace_id, "limit": 500},
            },
            "expect_accept": False,
        },
        {
            "name": "invalid_unknown_call_field",
            "call": {"tool": "pocket_git_status", "arguments": {"workspace_id": workspace_id}, "extra": 1},
            "expect_accept": False,
        },
        {
            "name": "invalid_arguments_not_object",
            "call": {"tool": "pocket_git_status", "arguments": ["workspace"]},
            "expect_accept": False,
        },
        {
            "name": "invalid_path_traversal_rejected_by_executor",
            "call": {
                "tool": "pocket_read_file",
                "arguments": {"workspace_id": workspace_id, "relative_path": "../escape.txt"},
            },
            "expect_accept": True,
            "expect_exec_ok": False,
        },
        {
            "name": "invalid_edit_without_confirmation",
            "call": {
                "tool": "pocket_apply_edit",
                "arguments": {
                    "workspace_id": workspace_id,
                    "relative_path": "README.md",
                    "replacement": "nope\n",
                    "expected_sha256": "0" * 64,
                    "user_confirmed": False,
                },
            },
            "expect_accept": True,
            "expect_exec_ok": False,
        },
        {
            "name": "invalid_grant_without_confirmation",
            "call": {
                "tool": "pocket_grant_network",
                "arguments": {
                    "workspace_id": workspace_id,
                    "url": "https://example.com/path",
                    "user_confirmed": False,
                },
            },
            "expect_accept": True,
            "expect_exec_ok": False,
        },
    ]


def run_tool_correctness(service: Any, workspace_id: str) -> dict[str, Any]:
    executor = service.tool_executor()
    rows: list[dict[str, Any]] = []
    correct = 0
    for case in _correctness_cases(workspace_id):
        outcome = executor.execute(case["call"])
        accepted = outcome.executed
        expected_accept = bool(case["expect_accept"])
        if expected_accept:
            expected_exec_ok = bool(case.get("expect_exec_ok", True))
            ok = accepted and outcome.ok == expected_exec_ok
        else:
            ok = not accepted
        if ok:
            correct += 1
        rows.append(
            {
                "name": case["name"],
                "expected_accept": expected_accept,
                "accepted": accepted,
                "exec_ok": outcome.ok,
                "reason": outcome.reason,
                "correct": ok,
            }
        )
    total = len(rows)
    return {
        "total": total,
        "correct": correct,
        "correctness_rate": round(correct / total, 4) if total else 0.0,
        "executor_stats": executor.stats(),
        "cases": rows,
    }


def measure_energy_per_task(
    service: Any,
    workspace_id: str,
    *,
    tasks: int = 10,
    battery_meter: Callable[[], float] | None = None,
    nominal_watts: float = 2.5,
) -> dict[str, Any]:
    """Run fast-path task bundles and report energy per completed task.

    ``battery_meter`` returns battery percent (or any monotonic charge unit a
    phone exposes).  Without one, only a clearly labelled estimate is given.
    """

    dispatcher = service.fast_path()
    ops = _fast_ops(service, workspace_id)
    completed = 0
    cpu_start = time.process_time()
    wall_start = time.perf_counter()
    before = battery_meter() if battery_meter is not None else None
    for _ in range(max(1, int(tasks))):
        for name, fn in ops.items():
            if name == "read_file":
                fn()
            else:
                fn()
        completed += 1
    wall_seconds = time.perf_counter() - wall_start
    cpu_seconds = time.process_time() - cpu_start
    after = battery_meter() if battery_meter is not None else None
    del dispatcher
    cpu_per_task = cpu_seconds / completed if completed else 0.0
    estimated_mwh_per_task = (cpu_per_task * nominal_watts) / 3.6
    result: dict[str, Any] = {
        "task_definition": "one bundle of 8 read-only fast-path ops (no model call)",
        "tasks_completed": completed,
        "wall_seconds_per_task": round(wall_seconds / completed, 6) if completed else 0.0,
        "cpu_seconds_per_task": round(cpu_per_task, 6),
        "assumption_nominal_watts": nominal_watts,
        "estimated_milliwatt_hours_per_task": round(estimated_mwh_per_task, 6),
        "measured_percent_points_per_task": None,
        "status": "estimate_only_unmeasured",
        "note": (
            "CPU-time-based estimate, not a battery measurement. "
            "Use a device battery meter for measured energy per task."
        ),
    }
    if battery_meter is not None and before is not None and after is not None and completed:
        # Meter semantics: battery percent (higher = more charge left).
        consumed = float(before) - float(after)
        result["measured_charge_delta"] = round(consumed, 6)
        result["measured_percent_points_per_task"] = round(consumed / completed, 6)
        result["status"] = "measured_host_meter" if consumed != 0 else "meter_reported_no_delta"
    return result


def measure_generation_latency(
    service: Any,
    workspace_id: str,
    *,
    instruction: str = "add a short docstring to the helper function",
    iterations: int = 1,
) -> dict[str, Any]:
    """Time the real generation loop (plan + index read + patch proposal)."""
    status = service.generation_status()
    if not status.get("available"):
        return {
            "status": "blocked",
            "reason": str(status.get("reason") or "generation_unavailable"),
            "iterations": 0,
            "samples_ms": [],
            "median_ms": None,
            "p95_ms": None,
        }
    samples: list[float] = []
    schema_rejections = 0
    for _ in range(max(1, int(iterations))):
        start = time.perf_counter()
        try:
            reply = service.generate_patch(workspace_id, instruction)
        except Exception as exc:  # noqa: BLE001 - honest failure, never a fake pass
            return {
                "status": "failed",
                "reason": str(getattr(exc, "code", "") or type(exc).__name__),
                "iterations": len(samples),
                "samples_ms": [round(s, 3) for s in samples],
                "median_ms": round(statistics.median(samples), 3) if samples else None,
                "p95_ms": round(_percentile(sorted(samples), 95), 3) if samples else None,
            }
        samples.append((time.perf_counter() - start) * 1000.0)
        schema_rejections += int(reply.get("schema_rejections") or 0)
    ordered = sorted(samples)
    return {
        "status": "measured_host",
        "reason": "",
        "iterations": len(samples),
        "samples_ms": [round(s, 3) for s in samples],
        "median_ms": round(statistics.median(ordered), 3),
        "p95_ms": round(_percentile(ordered, 95), 3),
        "schema_rejections": schema_rejections,
        "note": "wall-clock generation loop on the named host only; no cross-device claim",
    }


def measure_test_job_duration(
    service: Any,
    workspace_id: str,
    *,
    timeout_seconds: int | None = None,
) -> dict[str, Any]:
    """Run the background test job once and report its duration and honest status."""
    start = time.perf_counter()
    reply = service.run_tests(workspace_id, timeout_seconds=timeout_seconds)
    elapsed = time.perf_counter() - start
    return {
        "status": str(reply.get("status") or "failed"),
        "reason": str(reply.get("reason") or ""),
        "toolchain": str(reply.get("toolchain") or ""),
        "job_id": str(reply.get("job_id") or ""),
        "job_state": str(reply.get("job_state") or ""),
        "job_duration_seconds": round(float(reply.get("duration_seconds") or 0.0), 4),
        "wall_seconds": round(elapsed, 4),
        "timed_out": bool(reply.get("timed_out", False)),
        "network_allowed": False,
    }


def run_generation_tool_correctness() -> dict[str, Any]:
    from .codeloop import run_generation_schema_correctness

    return run_generation_schema_correctness()


def measure_task_loop(
    service: Any,
    workspace_id: str,
    *,
    instruction: str = "make the helper function return the fixed value",
    tasks: int = 1,
    battery_meter: Callable[[], float] | None = None,
    nominal_watts: float = 2.5,
    run_approver: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    """Measure one completed generation -> approve -> test task loop.

    Energy is labelled ``estimate_only_unmeasured`` unless a device battery
    meter supplied a measured charge delta.
    """
    generation = service.generation_status()
    base: dict[str, Any] = {
        "task_definition": "instruction -> index read -> generate patch -> approve/apply -> background test job",
        "tasks_requested": int(tasks),
        "completed_tasks": 0,
        "generation_latency": {
            "status": "blocked",
            "reason": str(generation.get("reason") or "generation_unavailable"),
            "samples_ms": [],
        },
        "tool_call_correctness": generation.get("tool_call_correctness") or {},
        "test_job": {"status": "blocked", "reason": "generation_unavailable", "job_duration_seconds": 0.0},
        "estimated_milliwatt_hours_per_task": 0.0,
        "measured_percent_points_per_task": None,
        "measured_charge_delta": None,
        "status": "estimate_only_unmeasured",
        "note": "Battery-time based estimate only; labelled estimate_only_unmeasured until a device meter supplies measured values.",
    }
    if not generation.get("available"):
        return base
    before = battery_meter() if battery_meter is not None else None
    cpu_start = time.process_time()
    wall_start = time.perf_counter()
    gen_samples: list[float] = []
    test_result: dict[str, Any] = {"status": "not_run", "reason": "", "job_duration_seconds": 0.0}
    completed = 0
    for _ in range(max(1, int(tasks))):
        start = time.perf_counter()
        try:
            reply = service.generate_patch(workspace_id, instruction)
        except Exception as exc:  # noqa: BLE001
            base["generation_latency"] = {
                "status": "failed",
                "reason": str(getattr(exc, "code", "") or type(exc).__name__),
                "samples_ms": gen_samples,
            }
            base["test_job"] = test_result
            return base
        gen_samples.append(round((time.perf_counter() - start) * 1000.0, 3))
        approval = service.approve_patch(workspace_id, reply["patch_id"], user_confirmed=True)
        if not approval.get("verified"):
            base["generation_latency"] = {"status": "measured_host", "reason": "", "samples_ms": gen_samples}
            base["test_job"] = {"status": "failed", "reason": "postcondition_unverified", "job_duration_seconds": 0.0}
            return base
        # The edit reset run approval by design; the caller may supply an
        # explicit run-approval callback (the driver acting as the user).
        assessment = getattr(service, "_require")(workspace_id)
        if not assessment.run_approved_by_user and run_approver is not None:
            run_approver()
        test_result = measure_test_job_duration(service, workspace_id)
        if test_result.get("status") in ("passed", "failed", "timed_out"):
            completed += 1
    wall_seconds = time.perf_counter() - wall_start
    cpu_seconds = time.process_time() - cpu_start
    after = battery_meter() if battery_meter is not None else None
    per_task_cpu = cpu_seconds / completed if completed else 0.0
    estimated_mwh = (per_task_cpu * nominal_watts) / 3.6
    base["generation_latency"] = {
        "status": "measured_host" if gen_samples else "blocked",
        "reason": "",
        "samples_ms": gen_samples,
        "median_ms": round(statistics.median(gen_samples), 3) if gen_samples else None,
    }
    base["tool_call_correctness"] = (service.generation_status() or {}).get("tool_call_correctness") or {}
    base["test_job"] = test_result
    base["completed_tasks"] = completed
    base["wall_seconds_per_task"] = round(wall_seconds / completed, 6) if completed else 0.0
    base["cpu_seconds_per_task"] = round(per_task_cpu, 6)
    base["assumption_nominal_watts"] = nominal_watts
    base["estimated_milliwatt_hours_per_task"] = round(estimated_mwh, 6)
    base["measured_percent_points_per_task"] = None
    base["status"] = "estimate_only_unmeasured"
    if battery_meter is not None and before is not None and after is not None and completed:
        consumed = float(before) - float(after)
        base["measured_charge_delta"] = round(consumed, 6)
        base["measured_percent_points_per_task"] = round(consumed / completed, 6)
        base["status"] = "measured_host_meter" if consumed != 0 else "meter_reported_no_delta"
    return base


def run_measurement(
    service: Any,
    workspace_id: str,
    *,
    iterations: int = 20,
    energy_tasks: int = 10,
    battery_meter: Callable[[], float] | None = None,
    nominal_watts: float = 2.5,
) -> dict[str, Any]:
    report = {
        "generated_ts": time.time(),
        "host": {
            "platform": platform.platform(),
            "python": platform.python_version(),
            "machine": platform.machine(),
        },
        "scope": "Pocket Runtime no-model fast path + strict tool schema + generation/test loop on one cloned workspace",
        "first_response_ms": measure_first_response(service, workspace_id, iterations=iterations),
        "tool_call_correctness": run_tool_correctness(service, workspace_id),
        "generation_tool_call_correctness": run_generation_tool_correctness(),
        "energy_per_completed_task": measure_energy_per_task(
            service,
            workspace_id,
            tasks=energy_tasks,
            battery_meter=battery_meter,
            nominal_watts=nominal_watts,
        ),
        "task_loop": measure_task_loop(
            service,
            workspace_id,
            tasks=1,
            battery_meter=None,
            nominal_watts=nominal_watts,
        ),
        "honesty": HONESTY_NOTE,
    }
    return report
