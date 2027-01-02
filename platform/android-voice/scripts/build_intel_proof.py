#!/usr/bin/env python3
"""#3 Build Intelligence host proof (manual ``workflow_dispatch`` only).

Runs real Gradle tasks through Jumi's own ``build_intel.run_task`` path - via
``PocketRuntimeService.run_build_task(..., user_confirmed=True)`` - against a
DISPOSABLE COPY of this repository and writes the structured records (exit
code, duration, steps, failure class, bounded log tail, diagnostics) to
``--out``.

This script is NOT part of push CI and NOT part of the Python test suite:
Gradle needs the full Android toolchain and must never run inside the checkout
from tests.  ``--repo-root`` must therefore be a disposable copy; the script
never writes to it directly (the service imports its own snapshot under
``--state-dir``), it only mutates that snapshot for the compile-error run.

Runs:
  01 debug APK task            gradle_app_assemble_debug            -> passed
  02 lite APK task             gradle_app_assemble_debug_jumilite   -> passed
  03 deliberate compile error  gradle_app_assemble_debug            -> failed
                               build_failure + exact file:line diagnostic
                               cross-checked against the #1 index
  04 toolchain missing         gradle_app_assemble_debug (env-less)  -> not_run
                               toolchain_missing, never passed
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

DEBUG_TASK = "gradle_app_assemble_debug"
LITE_TASK = "gradle_app_assemble_debug_jumilite"
BROKEN_REL = "platform/android-voice/app/src/main/java/dev/jumi/voice/BanglishNormalizer.kt"
BROKEN_LINE = 'fun jumiBuildIntelProofProbe(): Int = "deliberate-proof-error"'
EMPTY_ENV = {"PATH": "", "JAVA_HOME": "", "ANDROID_HOME": "", "ANDROID_SDK_ROOT": "", "HOME": "/tmp"}


def _write_json(path: Path, payload: Any) -> None:
    path.write_text(json.dumps(payload, indent=2, sort_keys=True, default=str), encoding="utf-8")


def _summary(record: dict[str, Any]) -> dict[str, Any]:
    result = (record.get("results") or [{}])[0]
    return {
        "run_id": str(record.get("run_id") or ""),
        "status": str(record.get("status") or ""),
        "task": str(result.get("task") or ""),
        "kind": str(result.get("kind") or ""),
        "command": list(result.get("command") or []),
        "cwd": str(result.get("cwd") or ""),
        "exit_code": result.get("exit_code"),
        "duration_seconds": result.get("duration_seconds"),
        "timed_out": bool(result.get("timed_out")),
        "failure_class": str(result.get("failure_class") or ""),
        "reason": str(result.get("reason") or ""),
        "failed_gradle_task": str(result.get("failed_gradle_task") or ""),
        "missing_tools": list(result.get("missing_tools") or []),
        "diagnostic_count": int(result.get("diagnostic_count") or 0),
        "diagnostics": list(result.get("diagnostics") or [])[:25],
        "log_bytes": int(result.get("log_bytes") or 0),
        "log_truncated": bool(result.get("log_truncated")),
        "steps": [
            {
                "argv": list(step.get("argv") or []),
                "exit_code": step.get("exit_code"),
                "duration_seconds": step.get("duration_seconds"),
                "timed_out": bool(step.get("timed_out")),
                "spawn_error": str(step.get("spawn_error") or ""),
            }
            for step in (result.get("steps") or [])
        ],
    }


def _check(label: str, ok: bool, detail: str, failures: list[str]) -> None:
    print(f"PROOF_CHECK {label} {'ok' if ok else 'FAILED'} {detail}", flush=True)
    if not ok:
        failures.append(f"{label}: {detail}")


def _record_run(
    svc: Any, wid: str, out: Path, name: str, summary: dict[str, Any]
) -> None:
    _write_json(out / f"{name}.json", summary)
    print(
        "PROOF_RECORD "
        + json.dumps(
            {
                "record": name,
                "run_id": summary["run_id"],
                "task": summary["task"],
                "status": summary["status"],
                "exit_code": summary["exit_code"],
                "duration_seconds": summary["duration_seconds"],
                "failure_class": summary["failure_class"],
                "diagnostic_count": summary["diagnostic_count"],
                "missing_tools": summary["missing_tools"],
            },
            sort_keys=True,
        ),
        flush=True,
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo-root", required=True, help="disposable copy of the repository")
    parser.add_argument("--state-dir", required=True, help="service state root (disposable)")
    parser.add_argument("--out", required=True, help="directory for the structured records")
    args = parser.parse_args()

    code_root = Path(__file__).resolve().parents[1]  # platform/android-voice (checked-out code)
    sys.path.insert(0, str(code_root / "app" / "src" / "main" / "python"))
    from jumi_runtime.pocket_runtime.service import PocketRuntimeService  # noqa: E402

    repo_root = Path(args.repo_root).resolve()
    state_dir = Path(args.state_dir).resolve()
    out = Path(args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)

    failures: list[str] = []
    svc = PocketRuntimeService(state_dir)
    card = svc.submit_local_snapshot(repo_root, source_label="build-intel-proof")
    wid = card.workspace_id
    workspace = state_dir / wid
    print(f"PROOF_WORKSPACE id={wid} path={workspace}", flush=True)

    described = svc.detect_build(wid)
    by_name = {str(t.get("task") or ""): t for t in (described.get("tasks") or [])}
    for name in (DEBUG_TASK, LITE_TASK):
        task = by_name.get(name)
        ok = bool(task) and bool((task or {}).get("toolchain_status", {}).get("available"))
        detail = json.dumps(
            {
                "found": bool(task),
                "command": (task or {}).get("command"),
                "cwd": (task or {}).get("cwd"),
                "toolchain": (task or {}).get("toolchain_status"),
            },
            sort_keys=True,
        )
        _check(f"detect:{name}", ok, detail, failures)
    if failures:
        _write_json(out / "summary.json", {"ok": False, "failures": failures})
        return 2

    runs: dict[str, dict[str, Any]] = {}

    # 1. Debug APK through run_task (explicit user confirmation, planned timeout).
    record = svc.run_build_task(wid, DEBUG_TASK, user_confirmed=True)
    runs[DEBUG_TASK] = summary = _summary(record)
    _record_run(svc, wid, out, "01_debug_apk", summary)
    _check(
        "run1_debug_passed",
        summary["status"] == "passed" and summary["exit_code"] == 0,
        json.dumps({"status": summary["status"], "exit_code": summary["exit_code"], "failure_class": summary["failure_class"], "reason": summary["reason"]}, sort_keys=True),
        failures,
    )

    # 2. Lite APK (-PjumiLite=true) through run_task.
    record = svc.run_build_task(wid, LITE_TASK, user_confirmed=True)
    runs[LITE_TASK] = summary = _summary(record)
    _record_run(svc, wid, out, "02_lite_apk", summary)
    _check(
        "run2_lite_passed",
        summary["status"] == "passed" and summary["exit_code"] == 0,
        json.dumps({"status": summary["status"], "exit_code": summary["exit_code"], "failure_class": summary["failure_class"], "reason": summary["reason"]}, sort_keys=True),
        failures,
    )

    # 3. Deliberate compile error on the DISPOSABLE SNAPSHOT (never the checkout).
    broken_file = workspace / BROKEN_REL
    base = broken_file.read_text(encoding="utf-8").rstrip("\n") + "\n"
    injected_line = base.count("\n") + 1
    broken_file.write_text(base + BROKEN_LINE + "\n", encoding="utf-8")
    svc.workspace_index(wid, rebuild=True)
    print(f"PROOF_MUTATION file={BROKEN_REL} line={injected_line} text={BROKEN_LINE}", flush=True)
    record = svc.run_build_task(wid, DEBUG_TASK, user_confirmed=True)
    runs["broken_compile"] = summary = _summary(record)
    _record_run(svc, wid, out, "03_broken_compile", summary)
    diag_match = [
        d
        for d in summary["diagnostics"]
        if str(d.get("path") or "") == BROKEN_REL
        and int(d.get("line") or 0) == injected_line
        and bool(d.get("in_workspace"))
        and bool(d.get("in_index"))
    ]
    _check(
        "run3_failed_build_failure",
        summary["status"] == "failed" and summary["failure_class"] == "build_failure" and summary["exit_code"] not in (0, None),
        json.dumps({"status": summary["status"], "exit_code": summary["exit_code"], "failure_class": summary["failure_class"], "failed_gradle_task": summary["failed_gradle_task"]}, sort_keys=True),
        failures,
    )
    _check(
        "run3_diagnostic_exact_file_line_in_index",
        bool(diag_match),
        json.dumps({"expected": f"{BROKEN_REL}:{injected_line}", "first": (summary["diagnostics"] or [None])[0]}, sort_keys=True),
        failures,
    )

    # 4. Toolchain-missing honesty: empty environment -> not_run, never passed.
    record = svc.run_build_task(wid, DEBUG_TASK, user_confirmed=True, env=dict(EMPTY_ENV))
    runs["toolchain_missing"] = summary = _summary(record)
    _record_run(svc, wid, out, "04_toolchain_missing", summary)
    _check(
        "run4_toolchain_missing_not_run",
        summary["status"] == "not_run"
        and summary["failure_class"] == "toolchain_missing"
        and summary["missing_tools"] == ["java", "gradle", "android_sdk"]
        and summary["exit_code"] is None,
        json.dumps({"status": summary["status"], "failure_class": summary["failure_class"], "missing_tools": summary["missing_tools"], "exit_code": summary["exit_code"]}, sort_keys=True),
        failures,
    )

    summary_doc = {
        "ok": not failures,
        "failures": failures,
        "commit": os.environ.get("GITHUB_SHA", ""),
        "run_id": os.environ.get("GITHUB_RUN_ID", ""),
        "workspace_id": wid,
        "created_ts": time.time(),
        "injected_mutation": {"relative_path": BROKEN_REL, "line": injected_line, "text": BROKEN_LINE},
        "runs": runs,
    }
    _write_json(out / "summary.json", summary_doc)
    print(f"PROOF_RESULT ok={not failures} failures={len(failures)}", flush=True)
    return 0 if not failures else 1


if __name__ == "__main__":
    raise SystemExit(main())
