"""Allowlisted project test discovery, receipts and limits for Pocket Runtime.

Only toolchains Jumi explicitly understands are ever run:

* Python projects with unittest or pytest test files
* Node.js projects whose ``package.json`` test script is a plain
  ``node --test ...`` / ``node <file>.js`` invocation (never a shell string)

Anything else -- Android Gradle, Docker, Windows, GPU/ML, unknown repos, a
project with no recognised tests, or a package.json script containing shell
metacharacters -- is BLOCKED with the exact reason.  Discovery runs ordinary
code; execution goes through the existing permission gate and the
``IsolatedWorkspaceRunner`` boundary (see ``isolated_runner.py``: host/CI runs a
separate process on a disposable copy; Android routes to the
``isolatedProcess`` service and fails closed with the exact reason if that
boundary or a toolchain is genuinely unavailable).
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .sandbox import ResourceLimits
from .secretfree import scrub_obj

SUPPORTED_TOOLCHAINS = ("python_unittest", "python_pytest", "node_test")
DEFAULT_TIMEOUT_SECONDS = 60
MAX_TIMEOUT_SECONDS = 120
MAX_LOG_BYTES = 32768

_SAFE_REL = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_./-]*$")
_SKIP_DIRS = frozenset({".git", "node_modules", "__pycache__", ".venv", "venv", ".tmp"})
_SHELL_METACHARS = re.compile(r"[;&|`$<>(){}\[\]\\\"'\n\r]")
_NODE_SCRIPT_FILE = re.compile(r"^node\s+([A-Za-z0-9_][A-Za-z0-9_./-]*\.(?:js|mjs|cjs))$")
_NODE_TEST = "node --test"


class BlockedRunError(RuntimeError):
    """A test step cannot proceed; the reason code is carried for the report."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason
        self.code = f"blocked:{reason}"


@dataclass(frozen=True)
class TestPlan:
    status: str  # "ready" | "blocked"
    reason: str
    toolchain: str
    command: tuple[str, ...] = ()
    targets: tuple[str, ...] = ()

    @property
    def ready(self) -> bool:
        return self.status == "ready" and bool(self.command)

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "reason": self.reason,
            "toolchain": self.toolchain,
            "command": list(self.command),
            "targets": list(self.targets),
        }

    @staticmethod
    def from_dict(data: dict[str, Any]) -> "TestPlan":
        return TestPlan(
            status=str(data.get("status") or "blocked"),
            reason=str(data.get("reason") or ""),
            toolchain=str(data.get("toolchain") or ""),
            command=tuple(str(c) for c in (data.get("command") or [])),
            targets=tuple(str(t) for t in (data.get("targets") or [])),
        )


def _blocked(reason: str, toolchain: str = "") -> TestPlan:
    return TestPlan(status="blocked", reason=reason, toolchain=toolchain)


def _safe_rel_path(path: str) -> bool:
    if not path or "\\" in path or path.startswith("/") or not _SAFE_REL.fullmatch(path):
        return False
    return all(part not in ("", ".", "..") for part in path.split("/"))


def _walk_python_test_files(workspace: Path) -> list[Path]:
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(workspace):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS)
        for name in sorted(filenames):
            if not name.endswith(".py"):
                continue
            if name.startswith("test_") or name.endswith("_test.py"):
                full = Path(dirpath) / name
                if full.is_file() and not full.is_symlink():
                    found.append(full)
    return found


def _pytest_configured(workspace: Path, test_files: list[Path]) -> bool:
    if (workspace / "conftest.py").is_file() or (workspace / "tests" / "conftest.py").is_file():
        return True
    if (workspace / "pytest.ini").is_file():
        return True
    for name in ("pyproject.toml", "tox.ini", "setup.cfg"):
        path = workspace / name
        if path.is_file():
            try:
                text = path.read_text(encoding="utf-8", errors="ignore")[:65536]
            except OSError:
                text = ""
            if "[tool.pytest" in text or "[pytest]" in text:
                return True
    for path in test_files:
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")[:65536]
        except OSError:
            continue
        if "import pytest" in text or "from pytest" in text:
            return True
    return False


def _python_plan(workspace: Path) -> TestPlan:
    files = _walk_python_test_files(workspace)
    if not files:
        return _blocked("no_supported_tests:python")
    python_exe = sys.executable or "python3"
    if importlib.util.find_spec("pytest") is not None and _pytest_configured(workspace, files):
        top: list[str] = []
        rels = [f.relative_to(workspace).as_posix() for f in files]
        if any(rel.startswith("tests/") for rel in rels):
            top.append("tests")
        for rel in rels:
            if "/" not in rel:
                top.append(rel)
            elif not rel.startswith("tests/"):
                # Include nested suites outside the conventional tests directory.
                # Passing the file avoids accidentally collecting unrelated trees.
                top.append(rel)
        if not top:
            top = ["tests"]
        targets = tuple(sorted(set(top)))
        return TestPlan(
            status="ready",
            reason="pytest",
            toolchain="python_pytest",
            command=(python_exe, "-m", "pytest", "-q", "-p", "no:cacheprovider", *targets),
            targets=targets,
        )
    parents = {f.parent.relative_to(workspace).as_posix() for f in files}
    if len(parents) == 1:
        start = next(iter(parents))
    elif all(p == "tests" or p.startswith("tests/") for p in parents):
        start = "tests"
    else:
        return _blocked("unittest_multiple_test_directories:install_pytest", "python_unittest")
    return TestPlan(
        status="ready",
        reason="unittest",
        toolchain="python_unittest",
        command=(python_exe, "-m", "unittest", "discover", "-s", start, "-p", "test_*.py"),
        targets=(start,),
    )


def _node_test_files(workspace: Path) -> list[str]:
    found: list[str] = []
    for dirpath, dirnames, filenames in os.walk(workspace):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS)
        for name in sorted(filenames):
            if re.search(r"\.(?:test|spec)\.(?:js|mjs|cjs)$", name):
                found.append((Path(dirpath) / name).relative_to(workspace).as_posix())
    return sorted(found)


def _node_plan(workspace: Path) -> TestPlan:
    pkg = workspace / "package.json"
    script: Any = None
    if pkg.is_file():
        try:
            data = json.loads(pkg.read_text(encoding="utf-8", errors="ignore")[:65536])
            scripts = data.get("scripts") if isinstance(data, dict) else None
            script = scripts.get("test") if isinstance(scripts, dict) else None
        except (OSError, ValueError):
            script = None
    if isinstance(script, str) and script.strip():
        raw = " ".join(script.strip().split())
        if _SHELL_METACHARS.search(raw):
            return _blocked("unsupported_test_script:shell_metacharacters", "node_test")
        if raw == _NODE_TEST or raw.startswith(_NODE_TEST + " "):
            parts = raw.split()
            args = parts[2:]
            for arg in args:
                if not _safe_rel_path(arg):
                    return _blocked("unsupported_test_script:invalid_node_test_args", "node_test")
            files = tuple(_node_test_files(workspace))
            return TestPlan(
                status="ready",
                reason="node --test",
                toolchain="node_test",
                command=("node", "--test", *args, *files) if not args else ("node", "--test", *args),
                targets=tuple(args) if args else files,
            )
        m = _NODE_SCRIPT_FILE.fullmatch(raw)
        if m:
            rel = m.group(1)
            if not _safe_rel_path(rel) or not (workspace / rel).is_file():
                return _blocked("unsupported_test_script:missing_node_script_file", "node_test")
            return TestPlan(
                status="ready",
                reason="node script",
                toolchain="node_test",
                command=("node", rel),
                targets=(rel,),
            )
        return _blocked("unsupported_test_script:not_allowlisted", "node_test")
    files = tuple(_node_test_files(workspace))
    if files:
        return TestPlan(
            status="ready",
            reason="node --test",
            toolchain="node_test",
            command=("node", "--test", *files),
            targets=files,
        )
    return _blocked("no_supported_tests:node", "node_test")


def discover_test_plan(workspace_path: Path, compatibility: Any) -> TestPlan:
    """Discover an allowlisted test command without executing anything."""
    workspace = Path(workspace_path).resolve()
    if not workspace.is_dir():
        return _blocked("workspace_missing")
    support_level = getattr(getattr(compatibility, "support_level", None), "value", "")
    category = getattr(getattr(compatibility, "category", None), "value", "")
    if support_level == "unsupported":
        return _blocked(f"unsupported_toolchain:{category or 'unknown'}")
    if category == "python":
        return _python_plan(workspace)
    if category == "react_vite_node":
        return _node_plan(workspace)
    if category == "static_web":
        return _blocked("no_supported_tests:static_web")
    if category == "wasm":
        return _blocked("unsupported_toolchain:wasm")
    return _blocked(f"unsupported_toolchain:{category or 'unknown'}")


def build_test_limits(timeout_seconds: int | None = None) -> ResourceLimits:
    if timeout_seconds is None:
        wall = float(DEFAULT_TIMEOUT_SECONDS)
    else:
        try:
            wall = float(max(1, min(MAX_TIMEOUT_SECONDS, int(timeout_seconds))))
        except (TypeError, ValueError):
            wall = float(DEFAULT_TIMEOUT_SECONDS)
    return ResourceLimits(
        max_cpu_seconds=int(max(10, min(MAX_TIMEOUT_SECONDS, wall))),
        max_memory_mb=256,
        max_wall_seconds=wall,
        max_log_bytes=MAX_LOG_BYTES,
    )


def workspace_fingerprint(index: dict[str, Any]) -> str:
    """Stable hash of indexed paths + mtimes, used to invalidate cached receipts."""
    files = index.get("files", {}) if isinstance(index, dict) else {}
    items = sorted(
        (str(path), int(((meta or {}).get("mtime_ns") or 0)))
        for path, meta in (files.items() if isinstance(files, dict) else [])
    )
    payload = json.dumps(items, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _run_dir(state_root: Path, job_id: str) -> Path:
    if not job_id or any(ch not in "0123456789abcdef-" for ch in job_id):
        raise ValueError("invalid_job_id")
    return Path(state_root).resolve() / job_id


def receipt_path(state_root: Path, job_id: str) -> Path:
    return _run_dir(state_root, job_id) / "result.json"


def read_receipt(state_root: Path, job_id: str) -> dict[str, Any] | None:
    path = receipt_path(state_root, job_id)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def write_receipt(
    state_root: Path,
    job_id: str,
    *,
    fingerprint: str,
    plan: TestPlan,
    result: dict[str, Any],
) -> dict[str, Any]:
    run_dir = _run_dir(state_root, job_id)
    run_dir.mkdir(parents=True, exist_ok=True)
    safe_result = scrub_obj(dict(result))
    receipt = {
        "job_id": job_id,
        "fingerprint": fingerprint,
        "plan": plan.as_dict(),
        "result": safe_result,
        "created_ts": time.time(),
    }
    payload = json.dumps(receipt, sort_keys=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp-receipt-", dir=str(run_dir))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, run_dir / "result.json")
    finally:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass
    (run_dir / "stdout.log").write_text(str(safe_result.get("stdout_log") or ""), encoding="utf-8")
    (run_dir / "stderr.log").write_text(str(safe_result.get("stderr_log") or ""), encoding="utf-8")
    return receipt
