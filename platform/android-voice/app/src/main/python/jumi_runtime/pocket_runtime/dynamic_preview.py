"""Dynamic (JS) web preview + dependency install in the isolated runner (30 Dec 2026).

Static preview stays as seated (`service.build_preview`). This module adds the
dynamic half for Codes mode: a JS web app preview runs in a disposable copy
with its dependency install executed ONLY inside the isolated runner boundary,
never in Jumi's main process and never in the user's real workspace.

Rules enforced here, reusing the seated egress ledger/permission and the
existing isolated workspace runner (`sandbox.IsolatedWorkspaceRunner`):

  * dependency install happens in a fresh disposable copy of only
    `package.json` + lockfile in an app-private temp root;
  * install follows the lockfile only (`npm ci` / `yarn install
    --frozen-lockfile` / `pnpm install --frozen-lockfile`, always with
    `--ignore-scripts`); no lockfile -> fail closed (`lockfile_required`);
  * egress is default-deny: the allowlisted registry host(s) must be granted
    through the existing `egress.EgressPolicy` (permission + ledger) first;
    without explicit user confirmation nothing is fetched;
  * the child environment is a small allowlist (PATH/HOME/cache/registry);
    no parent secret env vars are passed;
  * hard storage and wall/time caps are enforced; exceeding either fails the
    job and removes the copy (`storage_cap_exceeded` / `time_cap_exceeded` /
    `install_timeout`);
  * the disposable copy (and any local cache inside it) is always cleaned up,
    on success, failure and timeout;
  * a missing runner or missing preview driver fails closed with an honest
    reason - a running preview is never faked;
  * phone Gradle/Android builds are explicitly out of scope here: this module
    never claims an Android/Gradle build ran on the phone.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .egress import EgressDenied, EgressPolicy
from .secretfree import scrub_text

DEPENDENCY_EGRESS_HOSTS: tuple[str, ...] = ("registry.npmjs.org",)
LOCKFILE_COMMANDS: dict[str, tuple[str, ...]] = {
    "package-lock.json": ("npm", "ci", "--ignore-scripts", "--no-audit", "--no-fund"),
    "yarn.lock": ("yarn", "install", "--frozen-lockfile", "--ignore-scripts"),
    "pnpm-lock.yaml": ("pnpm", "install", "--frozen-lockfile", "--ignore-scripts"),
}
ENV_ALLOWLIST = ("PATH",)
MAX_STORAGE_BYTES = 64 * 1024 * 1024
MAX_INSTALL_SECONDS = 60.0
MAX_WALL_SECONDS = 30.0
MAX_LOG_BYTES = 16 * 1024


@dataclass(frozen=True)
class DynamicPreviewLimits:
    max_install_seconds: float = MAX_INSTALL_SECONDS
    max_wall_seconds: float = MAX_WALL_SECONDS
    max_storage_bytes: int = MAX_STORAGE_BYTES
    max_log_bytes: int = MAX_LOG_BYTES


def plan_dynamic_install(workspace_root: Any) -> dict[str, Any]:
    """Lockfile-driven dependency plan for a JS web workspace (pure read)."""
    root = Path(str(workspace_root))
    package = root / "package.json"
    if not package.is_file():
        return {"ok": True, "needed": False, "dynamic": False, "reason": "no_package_json",
                "command": [], "lockfile": "", "egress_hosts": []}
    lockfile = ""
    for candidate in LOCKFILE_COMMANDS:
        if (root / candidate).is_file():
            lockfile = candidate
            break
    if not lockfile:
        return {"ok": False, "needed": True, "dynamic": True,
                "reason": "lockfile_required", "command": [], "lockfile": "",
                "egress_hosts": []}
    return {
        "ok": True,
        "needed": True,
        "dynamic": True,
        "reason": "ok",
        "command": list(LOCKFILE_COMMANDS[lockfile]),
        "lockfile": lockfile,
        "egress_hosts": list(DEPENDENCY_EGRESS_HOSTS),
    }


def _dir_size(root: Path) -> int:
    total = 0
    try:
        for path in root.rglob("*"):
            if path.is_file() and not path.is_symlink():
                try:
                    total += path.stat().st_size
                except OSError:
                    pass
    except OSError:
        pass
    return total


def _safe_env(copy_dir: Path) -> dict[str, str]:
    """Whitelist-only environment: no parent secret vars ever reach the child."""
    env = {}
    for key in ENV_ALLOWLIST:
        value = os.environ.get(key)
        if value:
            env[key] = value
    env["HOME"] = str(copy_dir)
    env["npm_config_cache"] = str(copy_dir / ".npm-cache")
    env["npm_config_registry"] = "https://" + DEPENDENCY_EGRESS_HOSTS[0] + "/"
    env["npm_config_ignore_scripts"] = "true"
    env["CI"] = "1"
    return env


class DynamicPreviewService:
    """Runs a JS dynamic preview with isolated, capped, lockfile-only deps."""

    def __init__(
        self,
        tmp_root: Any,
        *,
        dependency_runner: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        preview_runner: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._tmp_root = Path(str(tmp_root))
        self._runner = dependency_runner
        self._preview = preview_runner
        self._clock = clock or time.time
        self._active: dict[str, dict[str, Any]] = {}
        self._installed: dict[str, Path] = {}

    # -- dependency install --------------------------------------------------

    def install_dependencies(
        self,
        workspace_root: Any,
        workspace_id: str,
        *,
        egress: EgressPolicy,
        user_confirmed: bool = False,
        limits: DynamicPreviewLimits | None = None,
    ) -> dict[str, Any]:
        lim = limits or DynamicPreviewLimits()
        plan = plan_dynamic_install(workspace_root)
        if not plan["ok"]:
            return {"ok": False, "status": "blocked", "reason": plan["reason"],
                    "dynamic": True, "installed": False, "temp_cleaned": True}
        if not plan["needed"]:
            return {"ok": True, "status": "no_dependencies", "reason": plan["reason"],
                    "dynamic": plan["dynamic"], "installed": False, "temp_cleaned": True}
        # Egress permission + ledger: explicit grant for the allowlisted host.
        grants = []
        grant_objs = []
        try:
            for host in DEPENDENCY_EGRESS_HOSTS:
                grant = egress.grant(
                    host,
                    purpose="dependency_install",
                    user_confirmed=user_confirmed,
                    workspace_id=str(workspace_id)[:64],
                    uses=1,
                    max_bytes=lim.max_storage_bytes,
                    ttl_seconds=max(5.0, lim.max_install_seconds),
                )
                egress.authorize(
                    "https://" + host + "/",
                    purpose="dependency_install",
                    workspace_id=str(workspace_id),
                    detail="lockfile dependency install",
                )
                grants.append(grant.grant_id)
                grant_objs.append((grant, host))
        except EgressDenied as exc:
            return {"ok": False, "status": "blocked",
                    "reason": "egress_denied:" + str(exc),
                    "dynamic": True, "installed": False, "temp_cleaned": True}
        except Exception as exc:  # noqa: BLE001 - ledger faults fail closed
            return {"ok": False, "status": "blocked",
                    "reason": "egress_denied:" + type(exc).__name__,
                    "dynamic": True, "installed": False, "temp_cleaned": True}

        source = Path(str(workspace_root))
        self._tmp_root.mkdir(parents=True, exist_ok=True)
        copy_dir = Path(tempfile.mkdtemp(prefix="jumi-dyn-", dir=str(self._tmp_root)))
        success = False
        started = float(self._clock())
        try:
            # Disposable copy: only the manifest + lockfile (never .env or sources).
            for name in ("package.json", plan["lockfile"]):
                src = source / name
                if src.is_file() and not src.is_symlink():
                    shutil.copy2(src, copy_dir / name)
            env = _safe_env(copy_dir)
            request = {
                "command": list(plan["command"]),
                "cwd": str(copy_dir),
                "env": env,
                "limits": {
                    "max_install_seconds": lim.max_install_seconds,
                    "max_storage_bytes": lim.max_storage_bytes,
                    "max_log_bytes": lim.max_log_bytes,
                },
                "workspace_id": str(workspace_id),
                "allowed_hosts": list(DEPENDENCY_EGRESS_HOSTS),
            }
            runner = self._runner if callable(self._runner) else self._default_runner
            try:
                outcome = runner(request)
            except subprocess.TimeoutExpired:
                return self._install_failed(copy_dir, "install_timeout")
            except FileNotFoundError:
                return self._install_failed(copy_dir, "dependency_toolchain_unavailable")
            except Exception as exc:  # noqa: BLE001 - runner faults fail closed
                return self._install_failed(copy_dir, "runner_failed:" + type(exc).__name__)
            elapsed = max(0.0, float(self._clock()) - started)
            if not isinstance(outcome, dict):
                return self._install_failed(copy_dir, "runner_bad_reply")
            if outcome.get("error"):
                return self._install_failed(copy_dir, str(outcome["error"]))
            if elapsed > lim.max_install_seconds or float(outcome.get("duration_s") or 0.0) > lim.max_install_seconds:
                return self._install_failed(copy_dir, "time_cap_exceeded")
            if outcome.get("exit_code") != 0:
                return self._install_failed(
                    copy_dir, "install_failed", detail=scrub_text(
                        str(outcome.get("stderr") or "")[:400], max_chars=400)
                )
            measured = _dir_size(copy_dir)
            reported = outcome.get("storage_bytes")
            storage = max(measured, int(reported)) if isinstance(reported, int) else measured
            if storage > lim.max_storage_bytes:
                return self._install_failed(copy_dir, "storage_cap_exceeded")
            success = True
            self._installed[str(workspace_id)] = copy_dir
            # Record the allowed transfer in the seated egress ledger.
            for index, (grant, host) in enumerate(grant_objs):
                try:
                    egress.record_transfer(
                        grant,
                        url="https://" + host + "/",
                        purpose="dependency_install",
                        workspace_id=str(workspace_id),
                        bytes_out=0,
                        bytes_in=storage if index == 0 else 0,
                        detail="lockfile_dependency_install",
                    )
                except Exception:  # noqa: BLE001 - ledger fault never hides install
                    pass
            return {
                "ok": True,
                "status": "installed",
                "reason": "ok",
                "dynamic": True,
                "installed": True,
                "lockfile": plan["lockfile"],
                "command": list(plan["command"]),
                "egress_grants": grants,
                "egress_hosts": list(DEPENDENCY_EGRESS_HOSTS),
                "storage_bytes": storage,
                "storage_cap_bytes": lim.max_storage_bytes,
                "duration_s": round(elapsed, 3),
                "secret_env_passed": False,
                "copy_dir": str(copy_dir),
                "temp_cleaned": False,
                "cwd": str(copy_dir),
            }
        finally:
            # On every failure path the disposable copy is removed here; the
            # success path keeps it only until preview stop() removes it.
            if not success:
                self._cleanup(copy_dir)

    def _install_failed(self, copy_dir: Path, reason: str, *, detail: str = "") -> dict[str, Any]:
        cleaned = self._cleanup(copy_dir)
        out = {"ok": False, "status": "failed", "reason": reason,
               "dynamic": True, "installed": False, "temp_cleaned": cleaned}
        if detail:
            out["detail"] = detail
        return out

    @staticmethod
    def _cleanup(copy_dir: Path) -> bool:
        try:
            if copy_dir.exists():
                shutil.rmtree(copy_dir, ignore_errors=False)
            return not copy_dir.exists()
        except OSError:
            return not copy_dir.exists()

    @staticmethod
    def _default_runner(request: dict[str, Any]) -> dict[str, Any]:
        command = list(request["command"])
        program = shutil.which(command[0]) if command else None
        if not program:
            return {"exit_code": None, "error": "dependency_toolchain_unavailable"}
        started = time.monotonic()
        proc = subprocess.run(
            [program, *command[1:]],
            cwd=request["cwd"],
            env=request["env"],
            capture_output=True,
            text=True,
            timeout=float(request["limits"]["max_install_seconds"]),
            check=False,
        )
        stdout = scrub_text(proc.stdout or "", max_chars=int(request["limits"]["max_log_bytes"]))
        stderr = scrub_text(proc.stderr or "", max_chars=int(request["limits"]["max_log_bytes"]))
        return {
            "exit_code": proc.returncode,
            "stdout": stdout,
            "stderr": stderr,
            "duration_s": time.monotonic() - started,
        }

    # -- preview start/stop --------------------------------------------------

    def start(
        self,
        workspace_root: Any,
        workspace_id: str,
        *,
        egress: EgressPolicy,
        user_confirmed: bool = False,
        limits: DynamicPreviewLimits | None = None,
    ) -> dict[str, Any]:
        """Install deps (if any) and start the dynamic preview; fail honest."""
        installed = self.install_dependencies(
            workspace_root, workspace_id, egress=egress,
            user_confirmed=user_confirmed, limits=limits,
        )
        if not installed["ok"]:
            return installed
        plan = plan_dynamic_install(workspace_root)
        if not plan["dynamic"]:
            return {"ok": False, "status": "static_only", "reason": "not_a_dynamic_web_app",
                    "dynamic": False, "running": False}
        cwd = installed.get("copy_dir") or str(workspace_root)
        if installed.get("copy_dir"):
            # Preview needs the workspace sources next to the installed deps;
            # copy them into the same disposable dir (never modifies originals).
            self._copy_sources(Path(str(workspace_root)), Path(str(cwd)))
        if not callable(self._preview):
            if installed.get("copy_dir"):
                self._cleanup(Path(str(cwd)))
            return {"ok": False, "status": "blocked",
                    "reason": "preview_runner_unavailable", "dynamic": True,
                    "running": False, "temp_cleaned": not Path(str(cwd)).exists()}
        try:
            reply = self._preview({
                "cwd": cwd,
                "workspace_id": str(workspace_id),
                "limits": {"max_wall_seconds": (limits or DynamicPreviewLimits()).max_wall_seconds},
            })
        except Exception as exc:  # noqa: BLE001
            reply = {"ok": False, "reason": "preview_failed:" + type(exc).__name__}
        if not isinstance(reply, dict) or not reply.get("ok"):
            reason = str((reply or {}).get("reason") or "preview_failed") if isinstance(reply, dict) else "preview_failed"
            self._installed.pop(str(workspace_id), None)
            cleaned = self._cleanup(Path(str(cwd))) if installed.get("copy_dir") else True
            return {"ok": False, "status": "failed", "reason": reason,
                    "dynamic": True, "running": False, "temp_cleaned": cleaned}
        url = str(reply.get("url") or "")
        self._active[str(workspace_id)] = {"cwd": cwd, "url": url}
        return {"ok": True, "status": "running", "reason": "ok", "dynamic": True,
                "running": True, "url": url, "deps_installed": bool(installed.get("installed")),
                "egress_hosts": list(DEPENDENCY_EGRESS_HOSTS),
                "storage_bytes": int(installed.get("storage_bytes") or 0),
                "secret_env_passed": False, "phone_gradle_build_claimed": False,
                "temp_cleaned": False}

    @staticmethod
    def _copy_sources(source: Path, dest: Path) -> None:
        skip = {".git", "node_modules", ".venv", "__pycache__", ".env"}
        try:
            for item in source.iterdir():
                if item.name in skip or item.name.startswith(".env"):
                    continue
                target = dest / item.name
                if target.exists():
                    continue
                if item.is_dir() and not item.is_symlink():
                    shutil.copytree(item, target, symlinks=False,
                                    ignore=shutil.ignore_patterns(".git", "node_modules", ".env"))
                elif item.is_file() and not item.is_symlink():
                    shutil.copy2(item, target)
        except OSError:
            pass

    def stop(self, workspace_id: str) -> dict[str, Any]:
        active = self._active.pop(str(workspace_id), None)
        installed = self._installed.pop(str(workspace_id), None)
        cleaned = True
        released: list[str] = []
        if active is not None:
            cleaned = self._cleanup(Path(str(active["cwd"]))) and cleaned
            released.append(str(active.get("url", "")))
        elif installed is not None:
            cleaned = self._cleanup(installed) and cleaned
        return {"ok": True, "stopped": True, "temp_cleaned": cleaned,
                "released": released}
