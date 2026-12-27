"""Isolated execution orchestration for Jumi Pocket Runtime.

Security invariant:
    PRoot is NOT a security sandbox. Never run untrusted code in the privileged Jumi process.

Execution is handed to :mod:`isolated_runner`, which owns the actual boundary:

* host/CI -> separate OS process on a disposable copy (rlimits, sanitized env,
  interpreter audit confinement, network namespace when available)
* Android -> ``android:isolatedProcess="true"`` service via the host-supplied
  Kotlin bridge (unique isolated UID, no permissions, no app-private access)

The old blanket ``blocked_android_no_kernel_isolated_runner`` gate is gone; if
the Android isolated boundary is genuinely unavailable the request fails closed
with ``android_isolated_runner_unavailable`` instead.  Nothing here pretends a
main-process subprocess is isolation.
"""

from __future__ import annotations

import math
import os
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from .isolated_runner import (
    ANDROID_ISOLATION_LEVEL,
    ANDROID_UNAVAILABLE_REASON,
    HOST_ISOLATION_LEVEL,
    execute_android_isolated,
    execute_host_isolated,
    infer_toolchain,
    isolation_report,
    runner_support_matrix,
    validate_runner_request,
)

PROOT_SECURITY_WARNING = (
    "PRoot uses ptrace() syscall translation and is NOT a security sandbox. "
    "Never execute untrusted repositories inside the privileged Jumi process."
)

_FORBIDDEN_WORKSPACE_NAMES = frozenset({"memory", "credentials", "keystore", "shared_prefs", "jumi_personal"})


@dataclass(frozen=True)
class ResourceLimits:
    max_cpu_seconds: int = 10
    max_memory_mb: int = 256
    max_wall_seconds: float = 15.0
    max_log_bytes: int = 32768


@dataclass(frozen=True)
class ExecutionRequest:
    workspace_path: Path
    command: tuple[str, ...]
    user_approved: bool = False
    allow_network: bool = False
    requires_dependency_download: bool = False
    dependency_download_approved: bool = False
    limits: ResourceLimits = field(default_factory=ResourceLimits)
    toolchain: str = ""


@dataclass(frozen=True)
class ExecutionResult:
    status: str
    exit_code: int | None
    stdout_log: str
    stderr_log: str
    duration_seconds: float
    killed_by_switch: bool = False
    timed_out: bool = False
    network_allowed: bool = False
    isolation_level: str = ""
    proposed_diffs: tuple[dict, ...] = ()
    denied_attempts: dict[str, int] = field(default_factory=dict)
    cleanup_ok: bool = True
    network_isolation: str = ""
    setup_seconds: float = 0.0
    toolchain: str = ""


def _is_android() -> bool:
    # ``sys`` is read through the module so tests can emulate the Android host
    # exactly as the earlier gate tests did.
    return bool(
        hasattr(sys, "getandroidapilevel")
        or (os.environ.get("ANDROID_ROOT") and os.environ.get("ANDROID_DATA"))
    )


class IsolatedWorkspaceRunner:
    """Routes approved commands through the genuine isolated runner boundary."""

    def __init__(self, app_private_workspaces_root: Path, *, runner_root: Path | None = None) -> None:
        self.root = app_private_workspaces_root.resolve()
        self._runner_root = Path(runner_root).resolve() if runner_root else None
        self._cancel_event = threading.Event()
        self._interrupt_event = threading.Event()
        self._active_proc: object | None = None
        self._lock = threading.Lock()

    def trigger_kill_switch(self) -> None:
        """Immediately terminate any active isolated runner process and signal the boundary."""
        self._cancel_event.set()
        with self._lock:
            proc = self._active_proc
            if proc is not None:
                try:
                    if getattr(proc, "poll", None) is not None and proc.poll() is None:
                        _kill_group(proc)
                except Exception:  # noqa: BLE001 - kill switch must never raise
                    try:
                        proc.kill()
                    except Exception:  # noqa: BLE001
                        pass
        try:
            from .isolated_runner import android_isolated_runner_boundary

            boundary = android_isolated_runner_boundary()
            if boundary is not None and hasattr(boundary, "kill"):
                boundary.kill()
        except Exception:  # noqa: BLE001
            pass

    def reset_kill_switch(self) -> None:
        self._cancel_event.clear()

    def cancel_active(self) -> None:
        """Stop the active run without tripping the persistent master kill switch."""
        self._interrupt_event.set()
        with self._lock:
            proc = self._active_proc
            if proc is not None:
                try:
                    if getattr(proc, "poll", None) is not None and proc.poll() is None:
                        _kill_group(proc)
                except Exception:  # noqa: BLE001
                    pass
        try:
            from .isolated_runner import android_isolated_runner_boundary

            boundary = android_isolated_runner_boundary()
            if boundary is not None and hasattr(boundary, "kill"):
                boundary.kill()
        except Exception:  # noqa: BLE001
            pass

    def _set_active_proc(self, proc: object | None) -> None:
        with self._lock:
            self._active_proc = proc

    def _validate_request(self, req: ExecutionRequest) -> tuple[bool, str]:
        if not req.user_approved:
            return False, "explicit_user_approval_required"
        if req.requires_dependency_download and not req.dependency_download_approved:
            return False, "dependency_download_requires_explicit_approval"
        if req.allow_network:
            return False, "network_denied_by_default"
        if not req.command:
            return False, "empty_command"

        ws = req.workspace_path.resolve()
        if not ws.is_relative_to(self.root):
            return False, "workspace_outside_isolated_root"
        if ws.name.lower() in _FORBIDDEN_WORKSPACE_NAMES:
            return False, "forbidden_privileged_directory"
        if not ws.is_dir():
            return False, "workspace_does_not_exist"
        return True, "ok"

    def _contract_payload(self, req: ExecutionRequest) -> dict[str, object]:
        ws = req.workspace_path.resolve()
        wall = float(req.limits.max_wall_seconds or 1.0)
        return {
            "snapshot_ref": ws.name,
            "toolchain": infer_toolchain(req.command, req.toolchain),
            "argv": [str(part) for part in req.command],
            "timeout_seconds": max(1, min(120, int(math.ceil(wall)))),
            "max_cpu_seconds": max(1, min(120, int(req.limits.max_cpu_seconds or 1))),
            "max_memory_mb": max(32, min(1024, int(req.limits.max_memory_mb or 256))),
            "max_log_bytes": max(1024, min(131072, int(req.limits.max_log_bytes or 32768))),
            "network_policy": "denied",
        }

    @staticmethod
    def _to_execution_result(raw: dict, *, default_toolchain: str = "") -> ExecutionResult:
        status = str(raw.get("status") or "failed")
        if status.startswith("blocked:"):
            status = "denied:" + status.split(":", 1)[1]
        cleanup = raw.get("cleanup") if isinstance(raw.get("cleanup"), dict) else {}
        cleanup_ok = bool(cleanup.get("disposable_workspace_removed", True))
        return ExecutionResult(
            status=status,
            exit_code=raw.get("exit_code"),
            stdout_log=str(raw.get("stdout_log") or ""),
            stderr_log=str(raw.get("stderr_log") or ""),
            duration_seconds=float(raw.get("duration_seconds") or 0.0),
            killed_by_switch=bool(raw.get("killed_by_switch", False)),
            timed_out=bool(raw.get("timed_out", False)),
            network_allowed=False,
            isolation_level=str(raw.get("isolation_level") or ""),
            proposed_diffs=tuple(raw.get("proposed_diffs") or ()),
            denied_attempts=dict(raw.get("denied_attempts") or {}),
            cleanup_ok=cleanup_ok,
            network_isolation=str(raw.get("network_isolation") or ""),
            setup_seconds=float(raw.get("setup_seconds") or 0.0),
            toolchain=str(raw.get("toolchain") or default_toolchain),
        )

    @staticmethod
    def _denied(reason: str, *, isolation_level: str = "") -> ExecutionResult:
        return ExecutionResult(
            status=f"denied:{reason}",
            exit_code=None,
            stdout_log="",
            stderr_log=reason,
            duration_seconds=0.0,
            network_allowed=False,
            isolation_level=isolation_level,
        )

    def run(self, req: ExecutionRequest) -> ExecutionResult:
        ok, reason = self._validate_request(req)
        if not ok:
            return self._denied(reason)

        if self._cancel_event.is_set():
            return ExecutionResult(
                status="killed_by_switch",
                exit_code=None,
                stdout_log="",
                stderr_log="Kill switch is active.",
                duration_seconds=0.0,
                killed_by_switch=True,
                network_allowed=False,
                isolation_level=ANDROID_ISOLATION_LEVEL if _is_android() else HOST_ISOLATION_LEVEL,
            )

        payload = self._contract_payload(req)
        # Validate before touching either platform so both share one contract.
        valid, contract_reason, _normalized = validate_runner_request(
            {**payload, "argv": list(payload["argv"])}
        )
        if not valid:
            return self._denied(
                f"invalid_contract:{contract_reason}",
                isolation_level=ANDROID_ISOLATION_LEVEL if _is_android() else HOST_ISOLATION_LEVEL,
            )

        if _is_android():
            raw = execute_android_isolated(payload, workspaces_root=self.root)
            return self._to_execution_result(raw, default_toolchain=str(payload["toolchain"]))

        self._interrupt_event.clear()
        try:
            raw = execute_host_isolated(
                self.root,
                payload,
                runner_root=self._runner_root,
                cancel_event=self._cancel_event,
                interrupt_event=self._interrupt_event,
                on_proc=self._set_active_proc,
            )
        finally:
            self._interrupt_event.clear()
        return self._to_execution_result(raw, default_toolchain=str(payload["toolchain"]))

    # -- introspection ----------------------------------------------------

    @staticmethod
    def isolation_report() -> dict:
        return isolation_report()

    @staticmethod
    def support_matrix(
        *,
        toolchain: str,
        discovery_status: str,
        discovery_reason: str,
    ) -> dict:
        platform = "android" if _is_android() else "host_ci"
        return runner_support_matrix(
            toolchain=toolchain,
            discovery_status=discovery_status,
            discovery_reason=discovery_reason,
            platform=platform,
        )


def _kill_group(proc: object) -> None:
    try:
        if os.name == "posix":
            os.killpg(os.getpgid(proc.pid), 9)  # type: ignore[attr-defined]
        else:
            proc.kill()  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001
        try:
            proc.kill()  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            pass


__all__ = [
    "ANDROID_ISOLATION_LEVEL",
    "ANDROID_UNAVAILABLE_REASON",
    "ExecutionRequest",
    "ExecutionResult",
    "HOST_ISOLATION_LEVEL",
    "IsolatedWorkspaceRunner",
    "PROOT_SECURITY_WARNING",
    "ResourceLimits",
]
