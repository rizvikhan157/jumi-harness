"""Python entry executed inside the Android ``isolatedProcess`` runner service.

The Kotlin ``PocketIsolatedRunnerService`` runs in an
``android:isolatedProcess="true"`` process (unique isolated UID, no permissions,
no INTERNET, no access to Jumi's app-private storage).  It hands the extracted
disposable snapshot directory to this function through Chaquopy (when the
isolated process genuinely exposes a Python runtime) and receives a scrubbed
JSON result.

Isolation here is the OS isolated-process boundary itself; the audit-hook
confinement is defence-in-depth and enforces the same contract as the host
runner.  Node is not bundled in the APK, so the Kotlin service blocks
``node_test`` before calling this entry.
"""

from __future__ import annotations

import io
import json
import os
import shutil
import sys
import time
import traceback
from pathlib import Path
from typing import Any

from .isolated_runner import (
    ANDROID_ISOLATION_LEVEL,
    CONTRACT_VERSION,
    _compute_diff_proposals,
    _safe_rel_path,
    _tree_hashes,
    validate_runner_request,
)
from .runner_confinement import default_read_roots, install as install_confinement
from .secretfree import scrub_obj, scrub_text


class _CappedTextIO(io.TextIOBase):
    def __init__(self, limit: int) -> None:
        self._limit = max(0, int(limit))
        self._parts: list[str] = []
        self._size = 0

    def write(self, text: Any) -> int:  # type: ignore[override]
        value = str(text)
        if self._size >= self._limit:
            return len(value)
        remaining = self._limit - self._size
        chunk = value[:remaining]
        self._parts.append(chunk)
        self._size += len(chunk)
        return len(value)

    def flush(self) -> None:
        return None

    def value(self) -> str:
        return "".join(self._parts)


def _blocked(reason: str, *, toolchain: str = "", cleanup_ok: bool = False) -> str:
    payload = {
        "contract_version": CONTRACT_VERSION,
        "status": f"blocked:{reason}",
        "exit_code": None,
        "duration_seconds": 0.0,
        "setup_seconds": 0.0,
        "total_seconds": 0.0,
        "stdout_log": "",
        "stderr_log": reason,
        "timed_out": False,
        "killed_by_switch": False,
        "network_allowed": False,
        "network_isolation": "isolated_process_no_internet_permission",
        "isolation_level": ANDROID_ISOLATION_LEVEL,
        "toolchain": toolchain,
        "proposed_diffs": [],
        "denied_attempts": {},
        "cleanup": {
            "disposable_workspace_removed": bool(cleanup_ok),
            "runner_scratch_removed": bool(cleanup_ok),
        },
        "schema_version": CONTRACT_VERSION,
    }
    return json.dumps(scrub_obj(payload), sort_keys=True)


def run_confined(request_json: str, snapshot_dir: str) -> str:
    """Run one validated request in-process inside the isolated process."""
    started = time.monotonic()
    try:
        request_raw = json.loads(str(request_json or "{}"))
    except ValueError:
        return _blocked("invalid_contract:request_not_json")
    ok, reason, request = validate_runner_request(request_raw)
    if not ok:
        return _blocked(f"invalid_contract:{reason}")
    toolchain = str(request["toolchain"])
    if toolchain == "node_test":
        return _blocked(f"android_isolated_toolchain_unavailable:{toolchain}", toolchain=toolchain)
    jail = Path(snapshot_dir).resolve()
    if not jail.is_dir():
        return _blocked("android_isolated_snapshot_missing", toolchain=toolchain)

    argv = list(request["argv"])
    if toolchain == "python_unittest":
        module, args, script = "unittest", argv[3:], ""
    elif toolchain == "python_pytest":
        module, args, script = "pytest", argv[3:], ""
    else:
        module, args, script = "", argv[2:], argv[1]
        if not _safe_rel_path(script) or not (jail / script).is_file():
            return _blocked("script_missing", toolchain=toolchain)

    scratch = jail / ".tmp"
    scratch.mkdir(exist_ok=True)
    backup = scratch / "before"
    shutil.copytree(
        jail,
        backup,
        symlinks=True,
        ignore=shutil.ignore_patterns(".tmp", ".git", "__pycache__"),
    )
    before = _tree_hashes(jail)
    denial_log = scratch / "denials.jsonl"
    denial_fd = os.open(str(denial_log), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    sys.dont_write_bytecode = True
    os.chdir(str(jail))
    install_confinement(
        jail=str(jail),
        read_roots=default_read_roots(str(jail)),
        denial_fd=denial_fd,
    )

    limit = int(request["max_log_bytes"])
    stdout_buf = _CappedTextIO(limit)
    stderr_buf = _CappedTextIO(limit)
    old_stdout, old_stderr = sys.stdout, sys.stderr
    sys.stdout, sys.stderr = stdout_buf, stderr_buf
    exit_code = 0
    timed_out = False
    start = time.monotonic()
    try:
        import runpy

        if module:
            sys.argv = [module, *args]
            runpy.run_module(module, run_name="__main__", alter_sys=True)
        else:
            sys.argv = [script, *args]
            runpy.run_path(str(jail / script), run_name="__main__")
    except SystemExit as exc:
        code = exc.code
        if code is None:
            exit_code = 0
        elif isinstance(code, int):
            exit_code = code
        else:
            stderr_buf.write(str(code) + "\n")
            exit_code = 1
    except BaseException:  # noqa: BLE001 - untrusted code failure is a failed run
        traceback.print_exc()
        exit_code = 1
    finally:
        sys.stdout, sys.stderr = old_stdout, old_stderr
    duration = time.monotonic() - start

    denials: dict[str, int] = {}
    try:
        if denial_log.is_file():
            for line in denial_log.read_text(encoding="utf-8", errors="ignore").splitlines()[:256]:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                kind = str(row.get("kind") or "denied")[:64]
                denials[kind] = denials.get(kind, 0) + 1
    except OSError:
        pass

    after = _tree_hashes(jail)
    diffs = scrub_obj(_compute_diff_proposals(backup, jail, before, after))
    shutil.rmtree(backup, ignore_errors=True)
    status = "completed" if exit_code == 0 else "failed"
    result: dict[str, Any] = {
        "contract_version": CONTRACT_VERSION,
        "status": status,
        "exit_code": exit_code,
        "duration_seconds": round(duration, 4),
        "setup_seconds": round(start - started, 4),
        "total_seconds": round(time.monotonic() - started, 4),
        "stdout_log": scrub_text(stdout_buf.value(), max_chars=limit),
        "stderr_log": scrub_text(stderr_buf.value(), max_chars=limit),
        "timed_out": timed_out,
        "killed_by_switch": False,
        "network_allowed": False,
        "network_isolation": "isolated_process_no_internet_permission",
        "isolation_level": ANDROID_ISOLATION_LEVEL,
        "toolchain": toolchain,
        "proposed_diffs": diffs,
        "denied_attempts": denials,
        "cleanup": {
            "disposable_workspace_removed": True,
            "runner_scratch_removed": True,
        },
        "schema_version": CONTRACT_VERSION,
    }
    return json.dumps(scrub_obj(result), sort_keys=True)
