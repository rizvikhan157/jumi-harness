"""Isolated runner boundary for untrusted cloned-project code.

Two platform boundaries are labelled separately and honestly:

* host/CI (``HOST_ISOLATION_LEVEL``): a separate OS process on a disposable
  copy of the project, address-space/CPU/wall limits, sanitized environment
  with no parent secrets, an interpreter audit-hook confinement (and the Node
  permission model + network guard for Node), and a network namespace when the
  host supports ``unshare -Urn``.  This is NOT a kernel namespace/VM sandbox:
  the process runs under the same UID as Jumi, so the filesystem/network
  denials are enforced by the interpreter/runtime + network namespace, not by
  a second UID.

* Android (``ANDROID_ISOLATION_LEVEL``): the request is handed to an
  ``android:isolatedProcess="true"`` service (Kotlin PocketIsolatedRunnerService)
  which Android runs under a unique isolated UID with no permissions of its
  own (no INTERNET) and no access to Jumi's app-private storage.  Data only
  crosses the boundary through Binder/ParcelFileDescriptor.  Toolchains the
  isolated process cannot genuinely host stay blocked with the exact reason.

Contract: a strictly validated request (snapshot reference, allowlisted argv,
timeout, resource limits, network policy) goes in; only scrubbed results
(exit state, duration, capped secret-free stdout/stderr, proposed diff
proposals) come out.  The real cloned workspace is never written during a
run; runner writes are returned as diff proposals and applied in Jumi only
through the existing approval gate.  The disposable copy and runner scratch
are deleted on finish/cancel/timeout/kill.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

from .secretfree import scrub_obj, scrub_text
from .tool_schema import ArgSpec, validate_strict_arguments

CONTRACT_VERSION = 1

HOST_ISOLATION_LEVEL = (
    "host_ci_separate_process_disposable_copy_rlimit_env_scrub_interpreter_audit"
)
ANDROID_ISOLATION_LEVEL = (
    "android_isolated_process_service_no_permissions_no_app_private_access"
)
ANDROID_UNAVAILABLE_REASON = "android_isolated_runner_unavailable"

# Kept for callers that assert the old reason is no longer produced.
LEGACY_ANDROID_BLOCK_REASON = "blocked_android_no_kernel_isolated_runner"

TOOLCHAINS = (
    "python_unittest",
    "python_pytest",
    "python_script",
    "node_test",
)
TEST_TOOLCHAINS = ("python_unittest", "python_pytest", "node_test")

DEFAULT_TIMEOUT_SECONDS = 60
MAX_TIMEOUT_SECONDS = 120
DEFAULT_MEMORY_MB = 512
MAX_LOG_BYTES = 32768
MAX_PROPOSED_DIFFS = 16
MAX_DIFF_CHARS = 65536
MAX_REPLACEMENT_CHARS = 128 * 1024

_SNAPSHOT_RE = re.compile(r"^[0-9a-f]{8,32}$")
_SHELL_METACHARS = re.compile(r"[;&|`$<>(){}\[\]\\\"'\n\r\x00]")
_SAFE_TOKEN = re.compile(r"^[A-Za-z0-9_./*:@+=-]+$")
_PYTHON_PROG = re.compile(r"^python(?:3(?:\.\d+)?)?$")
_REL_SCRIPT = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_./-]*\.(?:py|js|mjs|cjs)$")
_SKIP_DIRS = frozenset({".git", "__pycache__", ".tmp", ".runner"})
_SKIP_NAMES = frozenset({".tmp"})

RUNNER_ARG_SPECS: dict[str, ArgSpec] = {
    "snapshot_ref": ArgSpec("string", min_len=8, max_len=32, pattern=r"^[0-9a-f]{8,32}$"),
    "toolchain": ArgSpec("string", min_len=1, max_len=32, enum=TOOLCHAINS),
    "timeout_seconds": ArgSpec("integer", required=False, minimum=1, maximum=MAX_TIMEOUT_SECONDS),
    "max_cpu_seconds": ArgSpec("integer", required=False, minimum=1, maximum=MAX_TIMEOUT_SECONDS),
    "max_memory_mb": ArgSpec("integer", required=False, minimum=32, maximum=1024),
    "max_log_bytes": ArgSpec("integer", required=False, minimum=1024, maximum=131072),
    "network_policy": ArgSpec("string", required=False, min_len=1, max_len=16, enum=("denied",)),
}
_RUNNER_ALLOWED_KEYS = frozenset(RUNNER_ARG_SPECS) | frozenset({"argv"})

_PKG_DIR = Path(__file__).resolve().parent
_LAUNCHER_PATH = _PKG_DIR / "runner_launcher.py"
_NODE_GUARD_PATH = _PKG_DIR / "runner_node_guard.cjs"

_NETNS_PROBE: bool | None = None
_NODE_PERMISSION_PROBE: bool | None = None
_NODE_PERMISSION_FLAG: str | None = None
_NODE_TEST_ISOLATION_FLAG: bool | None = None
_ANDROID_BOUNDARY: Any = None
_ANDROID_WORKSPACES_ROOT: Path | None = None
_ANDROID_MAX_SNAPSHOT_BYTES = 64 * 1024 * 1024


# -- strict contract ---------------------------------------------------------


def _safe_rel_path(value: str) -> bool:
    if not value or "\\" in value or value.startswith("/") or not _SAFE_TOKEN.fullmatch(value):
        return False
    if any(part in ("", ".", "..") for part in value.split("/")):
        return False
    return True


def _program_allowed(program: str, toolchain: str) -> bool:
    base = os.path.basename(program)
    if toolchain.startswith("node"):
        return base == "node"
    if toolchain.startswith("python"):
        if _PYTHON_PROG.fullmatch(base):
            return True
        try:
            return os.path.realpath(program) == os.path.realpath(sys.executable or "")
        except OSError:
            return False
    return False


def _validate_argv(argv: Any, toolchain: str) -> tuple[bool, str]:
    if not isinstance(argv, list):
        return False, "argv_not_list"
    if not (1 <= len(argv) <= 64):
        return False, "argv_length"
    tokens: list[str] = []
    for item in argv:
        if type(item) is not str or not (1 <= len(item) <= 512):
            return False, "argv_item_invalid"
        if _SHELL_METACHARS.search(item) or any(ch.isspace() for ch in item):
            return False, "shell_metacharacters_rejected"
        if not _SAFE_TOKEN.fullmatch(item) and item != "-":
            return False, "argv_token_not_allowlisted"
        tokens.append(item)
    program, rest = tokens[0], tokens[1:]
    if not _program_allowed(program, toolchain):
        return False, "program_not_allowlisted"
    for token in rest:
        if token.startswith("/"):
            return False, "absolute_path_rejected"
        if token == ".." or "/../" in f"/{token}/" or token.endswith("/.."):
            return False, "path_traversal_rejected"

    if toolchain == "python_unittest":
        if len(rest) < 4 or rest[0] != "-m" or rest[1] != "unittest" or rest[2] != "discover":
            return False, "python_unittest_shape"
        for token in rest[3:]:
            if token.startswith("-"):
                if token not in ("-s", "-p", "-t", "-v", "-q", "-k", "-f"):
                    return False, "python_unittest_flag_not_allowlisted"
            elif not _safe_rel_path(token) and not re.fullmatch(r"test_[A-Za-z0-9_.*-]*\.py", token):
                return False, "python_unittest_target_not_allowlisted"
        return True, "ok"
    if toolchain == "python_pytest":
        if len(rest) < 2 or rest[0] != "-m" or rest[1] != "pytest":
            return False, "python_pytest_shape"
        for token in rest[2:]:
            if token.startswith("-"):
                if token not in ("-q", "-p", "no:cacheprovider", "-x", "-v", "--tb=short", "-k"):
                    if token not in ("no:cacheprovider",):
                        return False, "python_pytest_flag_not_allowlisted"
            elif not _safe_rel_path(token):
                return False, "python_pytest_target_not_allowlisted"
        return True, "ok"
    if toolchain == "python_script":
        if not rest:
            return False, "python_script_missing_script"
        script = rest[0]
        if script.startswith("-") or not _REL_SCRIPT.fullmatch(script) or not script.endswith(".py"):
            return False, "python_script_not_allowlisted"
        for token in rest[1:]:
            if token.startswith("-"):
                return False, "python_script_flags_not_allowlisted"
        return True, "ok"
    if toolchain == "node_test":
        if not rest:
            return False, "node_missing_args"
        if rest[0] == "--test":
            for token in rest[1:]:
                if token.startswith("-"):
                    if token not in ("--test-isolation=none", "--test-reporter=spec"):
                        return False, "node_test_flag_not_allowlisted"
                elif not _safe_rel_path(token):
                    return False, "node_test_target_not_allowlisted"
            return True, "ok"
        script = rest[0]
        if not _REL_SCRIPT.fullmatch(script) or not re.search(r"\.(?:js|mjs|cjs)$", script):
            return False, "node_script_not_allowlisted"
        for token in rest[1:]:
            if token.startswith("-"):
                return False, "node_script_flags_not_allowlisted"
        return True, "ok"
    return False, "toolchain_not_allowlisted"


def validate_runner_request(payload: Any) -> tuple[bool, str, dict[str, Any]]:
    """Strictly validate a runner request. Never mutates the input."""
    if not isinstance(payload, dict):
        return False, "request_not_object", {}
    unknown = set(payload) - _RUNNER_ALLOWED_KEYS
    if unknown:
        return False, "unknown_request_field", {}
    scalars = {k: v for k, v in payload.items() if k != "argv"}
    ok, reason, normalized = validate_strict_arguments(scalars, RUNNER_ARG_SPECS)
    if not ok:
        return False, reason, {}
    ok, reason = _validate_argv(payload.get("argv"), str(normalized["toolchain"]))
    if not ok:
        return False, reason, {}
    request = {
        "snapshot_ref": str(normalized["snapshot_ref"]),
        "toolchain": str(normalized["toolchain"]),
        "argv": [str(a) for a in payload["argv"]],
        "timeout_seconds": int(normalized.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS)),
        "max_cpu_seconds": int(
            normalized.get("max_cpu_seconds", normalized.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS))
        ),
        "max_memory_mb": int(normalized.get("max_memory_mb", DEFAULT_MEMORY_MB)),
        "max_log_bytes": int(normalized.get("max_log_bytes", MAX_LOG_BYTES)),
        "network_policy": str(normalized.get("network_policy", "denied")),
        "contract_version": CONTRACT_VERSION,
    }
    return True, "ok", request


def infer_toolchain(argv: tuple[str, ...] | list[str], hint: str = "") -> str:
    if hint in TOOLCHAINS:
        return hint
    tokens = [str(a) for a in (argv or ())]
    program = os.path.basename(tokens[0]) if tokens else ""
    if program == "node":
        return "node_test"
    if len(tokens) >= 3 and tokens[1] == "-m":
        if tokens[2] == "unittest":
            return "python_unittest"
        if tokens[2] == "pytest":
            return "python_pytest"
    if program.startswith("python"):
        return "python_script"
    return "python_script"


def builder_result_template(status: str, *, isolation_level: str) -> dict[str, Any]:
    return {
        "contract_version": CONTRACT_VERSION,
        "status": status,
        "exit_code": None,
        "duration_seconds": 0.0,
        "setup_seconds": 0.0,
        "total_seconds": 0.0,
        "stdout_log": "",
        "stderr_log": "",
        "timed_out": False,
        "killed_by_switch": False,
        "network_allowed": False,
        "network_isolation": "unknown",
        "isolation_level": isolation_level,
        "toolchain": "",
        "proposed_diffs": [],
        "denied_attempts": {},
        "cleanup": {"disposable_workspace_removed": True, "runner_scratch_removed": True},
        "schema_version": CONTRACT_VERSION,
    }


def denied_result(reason: str, *, isolation_level: str = "") -> dict[str, Any]:
    result = builder_result_template(f"denied:{reason}", isolation_level=isolation_level)
    result["stderr_log"] = reason
    return result


def runner_contract_cases() -> list[dict[str, Any]]:
    """Fixed accept/reject set for measuring the runner contract schema."""
    py = sys.executable or "python3"
    base = {"snapshot_ref": "abcdef123456", "timeout_seconds": 30}
    return [
        {
            "name": "valid_python_unittest",
            "request": {**base, "toolchain": "python_unittest", "argv": [py, "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py"]},
            "expect_accept": True,
        },
        {
            "name": "valid_python_pytest",
            "request": {**base, "toolchain": "python_pytest", "argv": [py, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests"]},
            "expect_accept": True,
        },
        {
            "name": "valid_python_script",
            "request": {**base, "toolchain": "python_script", "argv": [py, "app.py"]},
            "expect_accept": True,
        },
        {
            "name": "valid_node_test",
            "request": {**base, "toolchain": "node_test", "argv": ["node", "--test", "a.test.js"]},
            "expect_accept": True,
        },
        {
            "name": "valid_node_file",
            "request": {**base, "toolchain": "node_test", "argv": ["node", "a.test.js"]},
            "expect_accept": True,
        },
        {
            "name": "invalid_shell_string",
            "request": {**base, "toolchain": "python_script", "argv": ["bash", "-c", "ls"]},
            "expect_accept": False,
        },
        {
            "name": "invalid_shell_metachars",
            "request": {**base, "toolchain": "python_script", "argv": [py, "app.py;rm -rf /"]},
            "expect_accept": False,
        },
        {
            "name": "invalid_python_dash_c",
            "request": {**base, "toolchain": "python_script", "argv": [py, "-c", "print(1)"]},
            "expect_accept": False,
        },
        {
            "name": "invalid_node_dash_e",
            "request": {**base, "toolchain": "node_test", "argv": ["node", "-e", "1"]},
            "expect_accept": False,
        },
        {
            "name": "invalid_absolute_path_arg",
            "request": {**base, "toolchain": "python_script", "argv": [py, "/etc/passwd"]},
            "expect_accept": False,
        },
        {
            "name": "invalid_path_traversal",
            "request": {**base, "toolchain": "python_script", "argv": [py, "../app.py"]},
            "expect_accept": False,
        },
        {
            "name": "invalid_network_policy_allowed",
            "request": {**base, "toolchain": "python_script", "argv": [py, "app.py"], "network_policy": "allowed"},
            "expect_accept": False,
        },
        {
            "name": "invalid_unknown_field",
            "request": {**base, "toolchain": "python_script", "argv": [py, "app.py"], "shell": True},
            "expect_accept": False,
        },
        {
            "name": "invalid_snapshot_ref",
            "request": {**base, "snapshot_ref": "../escape", "toolchain": "python_script", "argv": [py, "app.py"]},
            "expect_accept": False,
        },
        {
            "name": "invalid_timeout_out_of_range",
            "request": {**base, "timeout_seconds": 999, "toolchain": "python_script", "argv": [py, "app.py"]},
            "expect_accept": False,
        },
        {
            "name": "invalid_bool_timeout",
            "request": {**base, "timeout_seconds": True, "toolchain": "python_script", "argv": [py, "app.py"]},
            "expect_accept": False,
        },
    ]


def run_runner_contract_correctness() -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    correct = 0
    for case in runner_contract_cases():
        ok, reason, _request = validate_runner_request(case["request"])
        expected = bool(case["expect_accept"])
        passed = ok == expected
        if passed:
            correct += 1
        rows.append(
            {
                "name": case["name"],
                "expected_accept": expected,
                "accepted": ok,
                "reason": reason,
                "correct": passed,
            }
        )
    total = len(rows)
    return {
        "total": total,
        "correct": correct,
        "correctness_rate": round(correct / total, 4) if total else 0.0,
        "cases": rows,
    }


# -- platform probes / reporting --------------------------------------------


def _netns_available() -> bool:
    global _NETNS_PROBE
    if _NETNS_PROBE is not None:
        return _NETNS_PROBE
    if os.name != "posix" or shutil.which("unshare") is None:
        _NETNS_PROBE = False
        return False
    try:
        probe = subprocess.run(
            ["unshare", "-Urn", "true"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=3,
            check=False,
        )
        _NETNS_PROBE = probe.returncode == 0
    except (OSError, subprocess.SubprocessError):
        _NETNS_PROBE = False
    return _NETNS_PROBE


def _reset_probes_for_tests() -> None:
    global _NETNS_PROBE, _NODE_PERMISSION_PROBE, _NODE_PERMISSION_FLAG, _NODE_TEST_ISOLATION_FLAG
    _NETNS_PROBE = None
    _NODE_PERMISSION_PROBE = None
    _NODE_PERMISSION_FLAG = None
    _NODE_TEST_ISOLATION_FLAG = None


def _node_binary() -> str | None:
    found = shutil.which("node")
    return found


def _node_permission_flag(node_bin: str) -> str | None:
    global _NODE_PERMISSION_PROBE, _NODE_PERMISSION_FLAG
    if _NODE_PERMISSION_PROBE is not None:
        return _NODE_PERMISSION_FLAG
    for flag in ("--permission", "--experimental-permission"):
        try:
            probe = subprocess.run(
                [node_bin, flag, "-e", "0"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                check=False,
            )
            if probe.returncode == 0:
                _NODE_PERMISSION_PROBE = True
                _NODE_PERMISSION_FLAG = flag
                return flag
        except (OSError, subprocess.SubprocessError):
            continue
    _NODE_PERMISSION_PROBE = False
    return None


def _node_permission_available(node_bin: str) -> bool:
    return _node_permission_flag(node_bin) is not None


def _node_test_isolation_supported(node_bin: str) -> bool:
    global _NODE_TEST_ISOLATION_FLAG
    if _NODE_TEST_ISOLATION_FLAG is not None:
        return _NODE_TEST_ISOLATION_FLAG
    try:
        probe = subprocess.run(
            [node_bin, "--help"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        _NODE_TEST_ISOLATION_FLAG = "test-isolation" in (probe.stdout or "")
    except (OSError, subprocess.SubprocessError):
        _NODE_TEST_ISOLATION_FLAG = False
    return _NODE_TEST_ISOLATION_FLAG


def install_android_isolated_runner(boundary: Any, workspaces_root: Path | None = None) -> bool:
    """Register the host-supplied Android isolated runner bridge (Kotlin)."""
    global _ANDROID_BOUNDARY, _ANDROID_WORKSPACES_ROOT
    if boundary is None or not (hasattr(boundary, "run") or hasattr(boundary, "execute")):
        return False
    _ANDROID_BOUNDARY = boundary
    _ANDROID_WORKSPACES_ROOT = Path(workspaces_root).resolve() if workspaces_root else None
    return True


def clear_android_isolated_runner() -> None:
    global _ANDROID_BOUNDARY, _ANDROID_WORKSPACES_ROOT
    _ANDROID_BOUNDARY = None
    _ANDROID_WORKSPACES_ROOT = None


def android_isolated_runner_boundary() -> Any:
    return _ANDROID_BOUNDARY


def _android_capabilities(boundary: Any) -> dict[str, Any]:
    if boundary is None:
        return {}
    for attr in ("capabilities", "capabilities_json"):
        fn = getattr(boundary, attr, None)
        if not callable(fn):
            continue
        try:
            raw = fn()
        except Exception:  # noqa: BLE001 - capability probe must fail closed
            return {}
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except ValueError:
                return {}
        if isinstance(raw, dict):
            return {str(k): v for k, v in raw.items()}
        try:
            return {str(k): _java_bool(v) for k, v in dict(raw).items()}
        except Exception:  # noqa: BLE001 - Java Map conversion may fail
            return {}
    return {}


def _java_bool(value: Any) -> Any:
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in ("true", "false"):
        return text == "true"
    return value


def _zip_workspace_snapshot(source: Path, dest_zip: Path) -> None:
    import zipfile

    total = 0
    with zipfile.ZipFile(dest_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for dirpath, dirnames, filenames in os.walk(source, followlinks=False):
            dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS)
            for name in sorted(filenames):
                if name in _SKIP_NAMES:
                    continue
                full = Path(dirpath) / name
                if full.is_symlink():
                    info = zipfile.ZipInfo(full.relative_to(source).as_posix())
                    info.create_system = 3
                    info.external_attr = (0o120777 << 16)
                    zf.writestr(info, os.readlink(full))
                    continue
                if not full.is_file():
                    continue
                size = full.stat().st_size
                total += size
                if total > _ANDROID_MAX_SNAPSHOT_BYTES:
                    raise ValueError("snapshot_too_large")
                zf.write(full, full.relative_to(source).as_posix())


def isolation_report() -> dict[str, Any]:
    android = _ANDROID_BOUNDARY
    caps: dict[str, Any] = _android_capabilities(android) if android is not None else {}
    return {
        "schema_version": CONTRACT_VERSION,
        "platforms": {
            "host_ci": {
                "isolation_level": HOST_ISOLATION_LEVEL,
                "separate_process": True,
                "disposable_copy": True,
                "kernel_namespace_sandbox": False,
                "network_namespace_available": _netns_available(),
                "note": (
                    "Separate process on a disposable copy with CPU/memory/wall limits, "
                    "sanitized env and interpreter audit confinement (Node permission model "
                    "for Node). Not a kernel namespace/VM sandbox (same UID as Jumi)."
                ),
            },
            "android": {
                "isolation_level": ANDROID_ISOLATION_LEVEL,
                "boundary": "android:isolatedProcess=true service",
                "boundary_installed": android is not None,
                "unique_uid_no_permissions": True,
                "no_internet_permission": True,
                "app_private_storage_access": False,
                "data_channel": "binder_parcel_file_descriptor",
                "capabilities": caps,
                "note": (
                    "Android runs the boundary under a unique isolated UID with no permissions "
                    "and no app-private storage; toolchains it cannot genuinely host stay "
                    "blocked with the exact reason."
                ),
            },
        },
        "support_matrix": {
            "host_ci": {
                "python_unittest": "runs_in_isolated_runner",
                "python_pytest": "runs_in_isolated_runner_when_pytest_installed_and_configured",
                "node_test": "runs_with_node_permission_model_when_supported",
                "static_web": "blocked:no_supported_tests:static_web",
                "testless": "blocked:no_supported_tests:<lang>",
                "android_gradle": "blocked:unsupported_toolchain:android_gradle",
                "docker_container": "blocked:unsupported_toolchain:docker_container",
                "windows_native": "blocked:unsupported_toolchain:windows_native",
                "gpu_heavy_ml": "blocked:unsupported_toolchain:gpu_heavy_ml",
                "unknown": "blocked:unsupported_toolchain:unknown",
            },
            "android": {
                "python_unittest": "runs_when_isolated_host_reports_python_runtime_else_blocked:android_isolated_toolchain_unavailable:python_unittest",
                "python_pytest": "runs_when_isolated_host_reports_python_runtime_else_blocked:android_isolated_toolchain_unavailable:python_pytest",
                "node_test": "blocked:android_isolated_toolchain_unavailable:node_test",
                "other": "blocked:unsupported_toolchain:<category>",
            },
        },
    }


def runner_support_matrix(
    *,
    toolchain: str,
    discovery_status: str,
    discovery_reason: str,
    platform: str = "host_ci",
) -> dict[str, Any]:
    """Per-project honest support matrix for a discovered test plan."""
    if discovery_status != "ready":
        return {
            "platform": platform,
            "toolchain": toolchain,
            "status": "blocked",
            "reason": discovery_reason or "no_supported_tests",
        }
    if platform == "android":
        boundary = _ANDROID_BOUNDARY
        caps: dict[str, Any] = _android_capabilities(boundary) if boundary is not None else {}
        hosted = caps.get(toolchain)
        if hosted is False or (hosted is None and toolchain == "node_test"):
            return {
                "platform": platform,
                "toolchain": toolchain,
                "status": "blocked",
                "reason": f"android_isolated_toolchain_unavailable:{toolchain}",
            }
        if boundary is None:
            return {
                "platform": platform,
                "toolchain": toolchain,
                "status": "blocked",
                "reason": ANDROID_UNAVAILABLE_REASON,
            }
        return {
            "platform": platform,
            "toolchain": toolchain,
            "status": "ready_via_android_isolated_process_service",
            "reason": "",
            "isolation_level": ANDROID_ISOLATION_LEVEL,
        }
    if toolchain == "node_test" and _node_binary() is None:
        return {
            "platform": platform,
            "toolchain": toolchain,
            "status": "blocked",
            "reason": "runner_toolchain_unavailable:node",
        }
    return {
        "platform": platform,
        "toolchain": toolchain,
        "status": "ready_via_host_isolated_runner",
        "reason": "",
        "isolation_level": HOST_ISOLATION_LEVEL,
    }


# -- filesystem helpers ------------------------------------------------------


def _tree_hashes(root: Path) -> dict[str, str]:
    """Hash regular files (symlinks not followed, scratch dirs skipped)."""
    out: dict[str, str] = {}
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS)
        for name in sorted(filenames):
            if name in _SKIP_NAMES:
                continue
            full = Path(dirpath) / name
            if full.is_symlink() or not full.is_file():
                continue
            rel = full.relative_to(root).as_posix()
            try:
                stat = full.stat()
                digest = hashlib.sha256()
                if stat.st_size > 8 * 1024 * 1024:
                    digest.update(f"large:{stat.st_size}".encode("utf-8"))
                else:
                    with full.open("rb") as fh:
                        for chunk in iter(lambda: fh.read(65536), b""):
                            digest.update(chunk)
                out[rel] = digest.hexdigest()
            except OSError:
                continue
    return out


def _read_text_bounded(path: Path, limit: int) -> tuple[str, bool]:
    try:
        if path.is_symlink() or not path.is_file():
            return "", False
        data = path.read_bytes()[:limit]
    except OSError:
        return "", False
    if b"\x00" in data:
        return "", False
    return data.decode("utf-8", errors="replace"), True


def _compute_diff_proposals(
    source_dir: Path,
    copy_dir: Path,
    before: dict[str, str],
    after: dict[str, str],
) -> list[dict[str, Any]]:
    proposals: list[dict[str, Any]] = []
    for rel in sorted(set(before) | set(after)):
        if len(proposals) >= MAX_PROPOSED_DIFFS:
            break
        old_sha = before.get(rel, "")
        new_sha = after.get(rel, "")
        if old_sha == new_sha:
            continue
        if not old_sha:
            change = "added"
        elif not new_sha:
            change = "deleted"
        else:
            change = "modified"
        old_text, old_ok = ("", True)
        new_text, new_ok = ("", True)
        if change != "added":
            old_text, old_ok = _read_text_bounded(source_dir / rel, MAX_REPLACEMENT_CHARS)
        if change != "deleted":
            new_text, new_ok = _read_text_bounded(copy_dir / rel, MAX_REPLACEMENT_CHARS)
        text_ok = old_ok and new_ok
        diff = ""
        if text_ok:
            diff = "".join(
                difflib.unified_diff(
                    old_text.splitlines(keepends=True),
                    new_text.splitlines(keepends=True),
                    fromfile=f"a/{rel}",
                    tofile=f"b/{rel}",
                )
            )[:MAX_DIFF_CHARS]
        apply_supported = change == "modified" and text_ok
        proposal: dict[str, Any] = {
            "relative_path": rel,
            "change": change,
            "old_sha256": old_sha,
            "new_sha256": new_sha,
            "diff": scrub_text(diff, max_chars=MAX_DIFF_CHARS),
            "replacement": scrub_text(new_text, max_chars=MAX_REPLACEMENT_CHARS)
            if change == "modified" and text_ok
            else None,
            "apply_supported": apply_supported,
            "reason": "" if apply_supported else (
                "binary_or_oversize" if not text_ok else f"{change}_file_requires_explicit_gate"
            ),
        }
        proposals.append(proposal)
    return proposals


def _sanitized_env(project_dir: Path) -> dict[str, str]:
    tmp_dir = project_dir / ".tmp"
    tmp_dir.mkdir(exist_ok=True)
    return {
        "HOME": str(project_dir),
        "TMPDIR": str(tmp_dir),
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "JUMI_POCKET_NETWORK": "DENIED",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONHASHSEED": "0",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
    }


def _preexec_limits(max_cpu_seconds: int, max_memory_mb: int, max_log_bytes: int, *, limit_as: bool) -> Any:
    def _apply() -> None:
        try:
            import resource

            resource.setrlimit(resource.RLIMIT_CPU, (max_cpu_seconds, max_cpu_seconds))
            if limit_as:
                mem_bytes = max_memory_mb * 1024 * 1024
                resource.setrlimit(resource.RLIMIT_AS, (mem_bytes, mem_bytes))
            fsize = max(8 * 1024 * 1024, max_log_bytes * 16)
            resource.setrlimit(resource.RLIMIT_FSIZE, (fsize, fsize))
        except (ImportError, ValueError, OSError):
            pass

    return _apply if os.name == "posix" else None


def _kill_process_group(proc: subprocess.Popen[bytes]) -> None:
    try:
        if os.name == "posix":
            os.killpg(os.getpgid(proc.pid), 9)
        else:
            proc.kill()
    except (OSError, ProcessLookupError):
        try:
            proc.kill()
        except OSError:
            pass


def _build_command(
    request: dict[str, Any], project_dir: Path, run_dir: Path
) -> tuple[bool, str, list[str], str, bool]:
    """Return (ok, reason, spawn_argv, network_isolation, limit_address_space)."""
    toolchain = request["toolchain"]
    argv = list(request["argv"])
    env_prefix: list[str] = []
    network_isolation = "interpreter_audit_denial"
    if _netns_available():
        env_prefix = ["unshare", "-Urn"]
        network_isolation = "network_namespace"
    if toolchain in ("python_unittest", "python_pytest", "python_script"):
        python_exe = sys.executable or shutil.which("python3")
        if not python_exe or not os.path.exists(python_exe):
            return False, "runner_toolchain_unavailable:python", [], network_isolation, True
        if toolchain == "python_script":
            config = {
                "jail": str(project_dir.resolve()),
                "module": "",
                "script": argv[1],
                "args": argv[2:],
                "denial_log": str(run_dir / "denials.jsonl"),
                "mode": "script",
            }
            # Python script mode is executed through the same launcher: the
            # launcher accepts only .py script mode when the module is empty.
        else:
            module = "unittest" if toolchain == "python_unittest" else "pytest"
            config = {
                "jail": str(project_dir.resolve()),
                "module": module,
                "args": argv[3:],
                "denial_log": str(run_dir / "denials.jsonl"),
                "mode": "module",
            }
        config_path = run_dir / "runner_config.json"
        config_path.write_text(json.dumps(config, sort_keys=True), encoding="utf-8")
        try:
            os.chmod(config_path, 0o600)
        except OSError:
            pass
        spawn = [*env_prefix, python_exe, "-I", "-B", str(_LAUNCHER_PATH), str(config_path)]
        return True, "ok", spawn, network_isolation, True

    # Node
    node_bin = _node_binary()
    if node_bin is None:
        return False, "runner_toolchain_unavailable:node", [], network_isolation, False
    permission_flag = _node_permission_flag(node_bin)
    if permission_flag is None:
        return False, "runner_confinement_unavailable:node_permission_model", [], network_isolation, False
    guard_dir = run_dir / "guard"
    guard_dir.mkdir(parents=True, exist_ok=True)
    guard_file = guard_dir / "runner_node_guard.cjs"
    shutil.copyfile(_NODE_GUARD_PATH, guard_file)
    node_args = argv[1:]
    if node_args and node_args[0] == "--test":
        if not _node_test_isolation_supported(node_bin):
            # Without --test-isolation=none the test runner spawns child
            # processes, which the closed permission model forbids; refuse
            # rather than weaken confinement.
            return False, "runner_confinement_unavailable:node_test_isolation", [], network_isolation, False
        rest = node_args[1:]
        if "--test-isolation=none" not in rest:
            rest = ["--test-isolation=none", *rest]
        node_args = ["--test", *rest]
    # Node runs untrusted test files in one process (no child_process), so the
    # permission model can stay closed for child_process and addons.
    spawn = [
        *env_prefix,
        node_bin,
        permission_flag,
        f"--allow-fs-read={project_dir.resolve()}",
        f"--allow-fs-write={project_dir.resolve()}",
        f"--allow-fs-read={guard_dir.resolve()}",
        "--require",
        str(guard_file.resolve()),
        *node_args,
    ]
    return True, "ok", spawn, network_isolation, False


# -- host/CI execution -------------------------------------------------------


def execute_host_isolated(
    workspaces_root: Path,
    payload: dict[str, Any],
    *,
    runner_root: Path | None = None,
    cancel_event: Any = None,
    interrupt_event: Any = None,
    on_proc: Any = None,
) -> dict[str, Any]:
    """Run one validated request on a disposable copy in a separate process."""
    ok, reason, request = validate_runner_request(payload)
    if not ok:
        return denied_result(f"invalid_contract:{reason}", isolation_level=HOST_ISOLATION_LEVEL)

    root = Path(workspaces_root).resolve()
    source = (root / request["snapshot_ref"]).resolve()
    if not source.is_relative_to(root) or source.name.lower() in {
        "memory",
        "credentials",
        "keystore",
        "shared_prefs",
        "jumi_personal",
    }:
        return denied_result("snapshot_outside_root", isolation_level=HOST_ISOLATION_LEVEL)
    if not source.is_dir():
        return denied_result("snapshot_missing", isolation_level=HOST_ISOLATION_LEVEL)

    scratch_root = Path(runner_root).resolve() if runner_root else (root / "_runner")
    scratch_root.mkdir(parents=True, exist_ok=True)
    run_id = uuid.uuid4().hex[:16]
    run_dir = scratch_root / run_id
    project_dir = run_dir / "project"
    result = builder_result_template("failed", isolation_level=HOST_ISOLATION_LEVEL)
    result["toolchain"] = request["toolchain"]
    started_total = time.monotonic()
    cleanup_ok = False
    try:
        setup_start = time.monotonic()
        run_dir.mkdir(parents=True, exist_ok=True)
        try:
            shutil.copytree(
                source,
                project_dir,
                symlinks=True,
                ignore=shutil.ignore_patterns(".git", "__pycache__", ".tmp"),
            )
        except (OSError, shutil.Error):
            return denied_result("snapshot_copy_failed", isolation_level=HOST_ISOLATION_LEVEL)
        # Disposable copy is the runner's own workspace; record pre-run hashes.
        before = _tree_hashes(project_dir)
        ok_cmd, cmd_reason, spawn_argv, net_isolation, limit_as = _build_command(
            request, project_dir, run_dir
        )
        result["network_isolation"] = net_isolation
        if not ok_cmd:
            result["status"] = f"blocked:{cmd_reason}"
            result["stderr_log"] = cmd_reason
            return result
        # For python_script, verify the script exists inside the copy.
        if request["toolchain"] == "python_script":
            script = request["argv"][1]
            target = (project_dir / script).resolve()
            if not _safe_rel_path(script) or not target.is_relative_to(project_dir.resolve()) or not target.is_file():
                return denied_result("script_missing", isolation_level=HOST_ISOLATION_LEVEL)
        result["setup_seconds"] = round(time.monotonic() - setup_start, 4)

        env = _sanitized_env(project_dir)
        stdout_path = run_dir / "stdout.raw"
        stderr_path = run_dir / "stderr.raw"
        preexec = _preexec_limits(
            request["max_cpu_seconds"],
            request["max_memory_mb"],
            request["max_log_bytes"],
            limit_as=limit_as,
        )
        timed_out = False
        killed = False
        exit_code: int | None = None
        start = time.monotonic()
        try:
            with stdout_path.open("wb") as out_fh, stderr_path.open("wb") as err_fh:
                proc = subprocess.Popen(
                    spawn_argv,
                    cwd=str(project_dir),
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=out_fh,
                    stderr=err_fh,
                    preexec_fn=preexec,
                    start_new_session=True,
                    close_fds=True,
                )
                if on_proc is not None:
                    try:
                        on_proc(proc)
                    except Exception:  # noqa: BLE001 - control callback best effort
                        pass
                deadline = start + float(request["timeout_seconds"])
                try:
                    while True:
                        rc = proc.poll()
                        if rc is not None:
                            exit_code = rc
                            break
                        if (cancel_event is not None and cancel_event.is_set()) or (
                            interrupt_event is not None and interrupt_event.is_set()
                        ):
                            killed = True
                            _kill_process_group(proc)
                            try:
                                exit_code = proc.wait(timeout=5)
                            except subprocess.TimeoutExpired:
                                exit_code = None
                            break
                        if time.monotonic() >= deadline:
                            timed_out = True
                            _kill_process_group(proc)
                            try:
                                exit_code = proc.wait(timeout=5)
                            except subprocess.TimeoutExpired:
                                exit_code = None
                            break
                        time.sleep(0.02)
                finally:
                    if on_proc is not None:
                        try:
                            on_proc(None)
                        except Exception:  # noqa: BLE001
                            pass
        except OSError as exc:
            result["status"] = "failed:command_not_available"
            result["stderr_log"] = scrub_text(str(exc)[:200], max_chars=4096)
            result["duration_seconds"] = round(time.monotonic() - start, 4)
            result["total_seconds"] = round(time.monotonic() - started_total, 4)
            return result

        if not timed_out and not killed:
            if (cancel_event is not None and cancel_event.is_set()) or (
                interrupt_event is not None and interrupt_event.is_set()
            ):
                killed = True
        result["duration_seconds"] = round(time.monotonic() - start, 4)
        limit = request["max_log_bytes"]
        raw_out = stdout_path.read_bytes()[:limit] if stdout_path.exists() else b""
        raw_err = stderr_path.read_bytes()[:limit] if stderr_path.exists() else b""
        result["stdout_log"] = scrub_text(raw_out.decode("utf-8", errors="replace"), max_chars=limit)
        result["stderr_log"] = scrub_text(raw_err.decode("utf-8", errors="replace"), max_chars=limit)
        result["exit_code"] = exit_code
        result["timed_out"] = timed_out
        result["killed_by_switch"] = killed
        result["network_allowed"] = False

        denials: dict[str, int] = {}
        denial_path = run_dir / "denials.jsonl"
        if denial_path.is_file():
            try:
                for line in denial_path.read_text(encoding="utf-8", errors="ignore").splitlines()[:256]:
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    kind = str(row.get("kind") or "denied")[:64]
                    denials[kind] = denials.get(kind, 0) + 1
            except OSError:
                pass
        if "network_denied_by_runner" in result["stderr_log"]:
            denials["network_denied"] = denials.get("network_denied", 0) + 1
        result["denied_attempts"] = denials

        if killed:
            result["status"] = "killed_by_switch"
        elif timed_out:
            result["status"] = "timed_out"
        elif exit_code == 0:
            result["status"] = "completed"
        else:
            result["status"] = "failed"

        if not killed:
            after = _tree_hashes(project_dir)
            result["proposed_diffs"] = scrub_obj(
                _compute_diff_proposals(source, project_dir, before, after)
            )
        result["total_seconds"] = round(time.monotonic() - started_total, 4)
        return result
    finally:
        try:
            shutil.rmtree(run_dir, ignore_errors=False)
        except OSError:
            shutil.rmtree(run_dir, ignore_errors=True)
        cleanup_ok = not run_dir.exists()
        scratch_removed = True
        if cleanup_ok:
            try:
                if scratch_root.is_dir() and not any(scratch_root.iterdir()):
                    os.rmdir(scratch_root)
            except OSError:
                pass
        if scratch_root.is_dir() and any(scratch_root.iterdir()):
            scratch_removed = False
        # ``result`` is returned after this finally block runs, so recording
        # the real cleanup outcome here is visible to the caller.
        if isinstance(result, dict):
            result["cleanup"] = {
                "disposable_workspace_removed": cleanup_ok,
                "runner_scratch_removed": scratch_removed,
            }


# -- Android boundary routing -------------------------------------------------


def execute_android_isolated(
    payload: dict[str, Any], *, workspaces_root: Path | None = None
) -> dict[str, Any]:
    """Route a validated request through the host-supplied Android boundary."""
    import shutil
    import tempfile

    boundary = _ANDROID_BOUNDARY
    if boundary is None:
        return denied_result(ANDROID_UNAVAILABLE_REASON, isolation_level=ANDROID_ISOLATION_LEVEL)
    ok, reason, request = validate_runner_request(payload)
    if not ok:
        return denied_result(f"invalid_contract:{reason}", isolation_level=ANDROID_ISOLATION_LEVEL)
    caps: dict[str, Any] = _android_capabilities(boundary)
    if caps.get(request["toolchain"]) is False:
        return denied_result(
            f"android_isolated_toolchain_unavailable:{request['toolchain']}",
            isolation_level=ANDROID_ISOLATION_LEVEL,
        )
    try:
        if hasattr(boundary, "run"):
            root = Path(workspaces_root).resolve() if workspaces_root else _ANDROID_WORKSPACES_ROOT
            if root is None:
                return denied_result(
                    "android_isolated_snapshot_root_unknown",
                    isolation_level=ANDROID_ISOLATION_LEVEL,
                )
            source = (root / request["snapshot_ref"]).resolve()
            if not source.is_relative_to(root) or not source.is_dir():
                return denied_result(
                    "snapshot_outside_root" if not source.is_relative_to(root) else "snapshot_missing",
                    isolation_level=ANDROID_ISOLATION_LEVEL,
                )
            transfer_dir = Path(tempfile.mkdtemp(prefix="jumi-android-transfer-"))
            snapshot_zip = transfer_dir / "snapshot.zip"
            try:
                try:
                    _zip_workspace_snapshot(source, snapshot_zip)
                except ValueError as exc:
                    return denied_result(str(exc), isolation_level=ANDROID_ISOLATION_LEVEL)
                raw = boundary.run(json.dumps(request, sort_keys=True), str(snapshot_zip))
            finally:
                shutil.rmtree(transfer_dir, ignore_errors=True)
        elif hasattr(boundary, "execute"):
            raw = boundary.execute(request)
        else:
            return denied_result(
                "android_isolated_runner_bad_boundary",
                isolation_level=ANDROID_ISOLATION_LEVEL,
            )
    except Exception as exc:  # noqa: BLE001 - boundary faults fail closed
        code = str(getattr(exc, "code", "") or type(exc).__name__)[:120]
        return denied_result(f"android_isolated_runner_failed:{code}", isolation_level=ANDROID_ISOLATION_LEVEL)
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return denied_result("android_isolated_runner_bad_reply", isolation_level=ANDROID_ISOLATION_LEVEL)
    if not isinstance(raw, dict):
        return denied_result("android_isolated_runner_bad_reply", isolation_level=ANDROID_ISOLATION_LEVEL)

    normalized = builder_result_template(
        str(raw.get("status") or "failed"), isolation_level=ANDROID_ISOLATION_LEVEL
    )
    normalized["isolation_level"] = ANDROID_ISOLATION_LEVEL
    for key in (
        "exit_code",
        "duration_seconds",
        "setup_seconds",
        "total_seconds",
        "timed_out",
        "killed_by_switch",
        "network_isolation",
        "toolchain",
    ):
        if key in raw:
            normalized[key] = raw[key]
    limit = int(request["max_log_bytes"])
    normalized["stdout_log"] = scrub_text(str(raw.get("stdout_log") or "")[:limit], max_chars=limit)
    normalized["stderr_log"] = scrub_text(str(raw.get("stderr_log") or "")[:limit], max_chars=limit)
    diffs = raw.get("proposed_diffs")
    normalized["proposed_diffs"] = scrub_obj(list(diffs)) if isinstance(diffs, list) else []
    denials = raw.get("denied_attempts")
    normalized["denied_attempts"] = dict(denials) if isinstance(denials, dict) else {}
    normalized["network_allowed"] = False
    cleanup = raw.get("cleanup")
    normalized["cleanup"] = (
        {
            "disposable_workspace_removed": bool(cleanup.get("disposable_workspace_removed", False)),
            "runner_scratch_removed": bool(cleanup.get("runner_scratch_removed", False)),
        }
        if isinstance(cleanup, dict)
        else {"disposable_workspace_removed": False, "runner_scratch_removed": False}
    )
    return scrub_obj(normalized)
