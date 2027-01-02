"""Durable long-task recovery store (gap #7).

App-private JSON records under ``_state/recovery`` keeping only secret-free
task metadata (task kind/id/phase, timestamps, op hashes, undo id).  File
pre-images live in the existing undo store, never here.  Every write is atomic
(temp file + fsync + rename), versioned and checksummed; a corrupt, truncated
or checksum-mismatched record fails closed for that task only.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Any

from .secretfree import scrub_obj

SCHEMA_VERSION = 1
ACTIVE_STATUSES = ("active",)
FINISHED_STATUSES = ("completed", "cancelled")
_ALL_STATUSES = ("active", "completed", "cancelled")
_PHASES = ("pre_apply", "mid_apply", "post_apply", "pre_test", "completed")
_ID_RE = re.compile(r"^[0-9A-Za-z_-]{8,64}$")
DEFAULT_MAX_TASKS = 200
DEFAULT_MAX_AGE_SECONDS = 14 * 24 * 60 * 60


class RecoveryUnavailable(RuntimeError):
    """Corrupt / truncated / checksum-mismatch recovery state: fail closed."""

    def __init__(self, task_id: str, reason: str) -> None:
        super().__init__(f"recovery_unavailable:{reason}")
        self.task_id = task_id
        self.reason = reason


class RecoveryCrash(BaseException):
    """Simulated abrupt app kill raised from a recovery fault hook.

    ``BaseException`` so the normal apply/rollback handlers do not swallow it:
    the process is gone and the journal decides the next step on restart.
    """


def _canonical(payload: dict[str, Any]) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _checksum(record: dict[str, Any]) -> str:
    body = {k: v for k, v in record.items() if k != "checksum"}
    return hashlib.sha256(_canonical(body).encode("utf-8")).hexdigest()


def _validate_id(task_id: str) -> str:
    if not _ID_RE.fullmatch(str(task_id or "")):
        raise ValueError("invalid_recovery_task_id")
    return str(task_id)


class RecoveryStore:
    """One JSON file per task plus a per-task lock file."""

    def __init__(
        self,
        root: Path,
        *,
        max_tasks: int = DEFAULT_MAX_TASKS,
        max_age_seconds: float = DEFAULT_MAX_AGE_SECONDS,
    ) -> None:
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.max_tasks = max(1, int(max_tasks))
        self.max_age_seconds = float(max_age_seconds)

    def _path(self, task_id: str) -> Path:
        tid = _validate_id(task_id)
        target = (self.root / f"{tid}.json").resolve()
        if not target.is_relative_to(self.root):
            raise ValueError("invalid_recovery_task_id")
        return target

    def _lock_path(self, task_id: str) -> Path:
        tid = _validate_id(task_id)
        return (self.root / f"{tid}.lock").resolve()

    # -- writing -----------------------------------------------------------

    def _write_atomic(self, path: Path, text: str) -> None:
        fd, tmp_name = tempfile.mkstemp(prefix=".tmp-recovery-", dir=str(self.root))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, path)
            try:
                dir_fd = os.open(str(self.root), os.O_RDONLY)
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
            except OSError:
                pass
        finally:
            try:
                os.unlink(tmp_name)
            except FileNotFoundError:
                pass

    def write_task(
        self,
        *,
        kind: str,
        task_id: str,
        workspace_id: str,
        phase: str,
        detail: dict[str, Any] | None = None,
        ops: list[dict[str, Any]] | None = None,
        undo_id: str = "",
        status: str = "active",
        error: str = "",
    ) -> dict[str, Any]:
        _validate_id(task_id)
        if phase not in _PHASES:
            raise ValueError("invalid_recovery_phase")
        if status not in _ALL_STATUSES:
            raise ValueError("invalid_recovery_status")
        now = time.time()
        existing = None
        path = self._path(task_id)
        if path.is_file():
            try:
                existing = self.load(task_id)
            except RecoveryUnavailable:
                existing = None
        record: dict[str, Any] = {
            "schema": SCHEMA_VERSION,
            "task_id": str(task_id),
            "kind": str(kind),
            "workspace_id": str(workspace_id),
            "phase": str(phase),
            "status": str(status),
            "created_ts": float((existing or {}).get("created_ts") or now),
            "updated_ts": now,
            "detail": scrub_obj(dict(detail or {})),
            "ops": [
                {
                    "op_id": str(op.get("op_id") or ""),
                    "relative_path": str(op.get("relative_path") or ""),
                    "operation": str(op.get("operation") or "write"),
                    "old_sha256": str(op.get("old_sha256") or ""),
                    "new_sha256": str(op.get("new_sha256") or ""),
                }
                for op in (ops or [])
                if isinstance(op, dict)
            ],
            "undo_id": str(undo_id or ""),
            "error": str(scrub_obj(str(error or ""))),
            "resume_count": int((existing or {}).get("resume_count") or 0),
        }
        record["checksum"] = _checksum(record)
        self._write_atomic(path, json.dumps(record, sort_keys=True))
        return record

    def update(self, task_id: str, **changes: Any) -> dict[str, Any]:
        record = self.load(task_id)
        if "phase" in changes:
            if changes["phase"] not in _PHASES:
                raise ValueError("invalid_recovery_phase")
            record["phase"] = changes["phase"]
        if "status" in changes:
            if changes["status"] not in _ALL_STATUSES:
                raise ValueError("invalid_recovery_status")
            record["status"] = changes["status"]
        if "error" in changes:
            record["error"] = str(scrub_obj(str(changes["error"] or "")))
        if "detail" in changes and isinstance(changes["detail"], dict):
            merged = dict(record.get("detail") or {})
            merged.update(scrub_obj(changes["detail"]))
            record["detail"] = merged
        if "bump_resume" in changes and changes["bump_resume"]:
            record["resume_count"] = int(record.get("resume_count") or 0) + 1
        record["updated_ts"] = time.time()
        record["checksum"] = _checksum(record)
        self._write_atomic(self._path(task_id), json.dumps(record, sort_keys=True))
        return record

    def finish(self, task_id: str, status: str, *, detail: dict[str, Any] | None = None) -> dict[str, Any]:
        if status not in FINISHED_STATUSES:
            raise ValueError("invalid_finish_status")
        return self.update(task_id, status=status, phase="completed", detail=detail or {})

    # -- reading -----------------------------------------------------------

    def load(self, task_id: str) -> dict[str, Any]:
        path = self._path(task_id)
        if not path.is_file():
            raise RecoveryUnavailable(str(task_id), "missing")
        try:
            raw = path.read_text(encoding="utf-8")
            record = json.loads(raw)
        except (OSError, ValueError) as exc:
            raise RecoveryUnavailable(str(task_id), "corrupt") from exc
        if not isinstance(record, dict):
            raise RecoveryUnavailable(str(task_id), "corrupt")
        if record.get("schema") != SCHEMA_VERSION:
            raise RecoveryUnavailable(str(task_id), "schema_unsupported")
        checksum = str(record.get("checksum") or "")
        if not checksum or checksum != _checksum(record):
            raise RecoveryUnavailable(str(task_id), "checksum_mismatch")
        if record.get("phase") not in _PHASES or record.get("status") not in _ALL_STATUSES:
            raise RecoveryUnavailable(str(task_id), "invalid_state")
        return record

    def scan(self) -> list[dict[str, Any]]:
        """List every stored task without ever resuming or modifying anything."""
        out: list[dict[str, Any]] = []
        for path in sorted(self.root.glob("*.json")):
            task_id = path.stem
            try:
                record = self.load(task_id)
            except RecoveryUnavailable as exc:
                out.append(
                    {
                        "task_id": task_id,
                        "kind": "",
                        "workspace_id": "",
                        "phase": "",
                        "status": "unavailable",
                        "resumable": False,
                        "unavailable": True,
                        "reason": exc.reason,
                        "last_error": "",
                        "created_ts": 0.0,
                        "updated_ts": 0.0,
                        "detail": {},
                        "op_count": 0,
                    }
                )
                continue
            out.append(
                {
                    "task_id": str(record["task_id"]),
                    "kind": str(record.get("kind") or ""),
                    "workspace_id": str(record.get("workspace_id") or ""),
                    "phase": str(record.get("phase") or ""),
                    "status": str(record.get("status") or ""),
                    "resumable": record.get("status") == "active",
                    "unavailable": False,
                    "reason": "",
                    "last_error": str(record.get("error") or ""),
                    "created_ts": float(record.get("created_ts") or 0.0),
                    "updated_ts": float(record.get("updated_ts") or 0.0),
                    "detail": dict(record.get("detail") or {}),
                    "op_count": len(record.get("ops") or []),
                }
            )
        out.sort(key=lambda item: (item["updated_ts"], item["task_id"]), reverse=True)
        return out

    # -- per-task resume lock ---------------------------------------------

    def acquire_lock(self, task_id: str) -> bool:
        lock_path = self._lock_path(task_id)
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            return False
        except OSError:
            return False
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(f"{os.getpid()} {time.time():.3f}\n")
                fh.flush()
                os.fsync(fh.fileno())
        except OSError:
            pass
        return True

    def release_lock(self, task_id: str) -> None:
        try:
            self._lock_path(task_id).unlink()
        except (FileNotFoundError, OSError):
            pass

    def has_lock(self, task_id: str) -> bool:
        return self._lock_path(task_id).exists()

    # -- retention ---------------------------------------------------------

    def prune(self, *, now: float | None = None) -> dict[str, Any]:
        """Bounded caps: prune only completed/cancelled/expired journals, oldest
        first; an active task is never pruned.  Explicit flags say what was cap
        driven."""
        current = float(now if now is not None else time.time())
        entries: list[tuple[float, str, dict[str, Any] | None]] = []
        for path in sorted(self.root.glob("*.json")):
            task_id = path.stem
            try:
                loaded: dict[str, Any] | None = self.load(task_id)
            except RecoveryUnavailable:
                loaded = None  # corrupt journals are never silently deleted
            updated = float((loaded or {}).get("updated_ts") or path.stat().st_mtime)
            entries.append((updated, task_id, loaded))
        active = [item for item in entries if item[2] is not None and item[2].get("status") == "active"]
        finished = sorted(
            [item for item in entries if item[2] is not None and item[2].get("status") != "active"]
        )
        expired = [item for item in finished if current - item[0] > self.max_age_seconds]
        pruned: list[str] = []
        kept_active = [item[1] for item in active]
        capacity_flags: list[str] = []
        for _ts, task_id, _rec in expired:
            try:
                self._path(task_id).unlink()
                pruned.append(task_id)
            except OSError:
                continue
        remaining_finished = [item for item in finished if item[1] not in pruned]
        remaining_finished.sort(key=lambda item: item[0])
        kept_finished = len(remaining_finished)
        if len(active) + kept_finished > self.max_tasks:
            capacity_flags.append("max_tasks_cap")
            for _ts, task_id, _rec in remaining_finished:
                if len(active) + kept_finished <= self.max_tasks:
                    break
                try:
                    self._path(task_id).unlink()
                    pruned.append(task_id)
                    kept_finished -= 1
                except OSError:
                    continue
        truncated = len(active) + kept_finished > self.max_tasks
        return {
            "pruned": pruned,
            "pruned_count": len(pruned),
            "kept_active": kept_active,
            "active_count": len(active),
            "cap": self.max_tasks,
            "age_cap_seconds": self.max_age_seconds,
            "expired_flag": bool(expired),
            "capacity_flag": bool(capacity_flags),
            "flags": capacity_flags + (["age_cap"] if expired else []),
            "truncated": truncated,
        }
