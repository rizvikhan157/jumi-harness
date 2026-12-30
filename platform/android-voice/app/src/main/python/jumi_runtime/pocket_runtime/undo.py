"""One-tap undo checkpoint state for Pocket Runtime applies (gap #3).

Before any apply (the new hunk path, the file-level patch path and a direct
edit) the preimage of every touched file is snapshotted here, inside the
existing app-private ``_state`` tree, so an undo survives an app kill.  The
snapshot is bounded (per file and per entry), workspace-confined by the
caller before it reaches this store, and only ever restored after the caller
re-verifies every current file hash and the branch/HEAD binding.

Jumi-style implementation written for this repository (pattern-only); no
third-party code is copied.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

UNDO_VERSION = 1
MAX_UNDO_ENTRIES = 40
MAX_UNDO_FILE_BYTES = 512 * 1024
MAX_UNDO_SNAPSHOT_BYTES = 4 * 1024 * 1024
MAX_TASK_LABEL_CHARS = 200
_STATUSES = ("pending", "applied", "undone", "aborted")
_ID_RE = re.compile(r"^[0-9a-f]{8,32}$")
_WORKSPACE_ID_RE = re.compile(r"^[0-9a-f-]{1,64}$")


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class UndoStore:
    """Per-workspace undo history persisted at ``_state/undo/<workspace>.json``."""

    def __init__(self, root_dir: Path) -> None:
        self.root = Path(root_dir).resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, workspace_id: str) -> Path:
        if not workspace_id or not _WORKSPACE_ID_RE.fullmatch(str(workspace_id)):
            raise ValueError("invalid_workspace_id")
        target = (self.root / f"{workspace_id}.json").resolve()
        if not target.is_relative_to(self.root):
            raise ValueError("invalid_workspace_id")
        return target

    def _load(self, workspace_id: str) -> dict[str, Any]:
        path = self._path(workspace_id)
        if not path.is_file():
            return {"version": UNDO_VERSION, "workspace_id": workspace_id, "entries": []}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"version": UNDO_VERSION, "workspace_id": workspace_id, "entries": []}
        if not isinstance(data, dict) or data.get("version") != UNDO_VERSION:
            return {"version": UNDO_VERSION, "workspace_id": workspace_id, "entries": []}
        entries = data.get("entries")
        if not isinstance(entries, list):
            entries = []
        return {"version": UNDO_VERSION, "workspace_id": workspace_id, "entries": entries}

    def _save(self, workspace_id: str, record: dict[str, Any]) -> None:
        path = self._path(workspace_id)
        payload = json.dumps(record, sort_keys=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".tmp-undo-", dir=str(self.root))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, path)
        finally:
            try:
                os.unlink(tmp_name)
            except FileNotFoundError:
                pass

    # -- writing -----------------------------------------------------------

    def record(
        self,
        workspace_id: str,
        files: list[dict[str, Any]],
        *,
        binding: dict[str, Any],
        context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Persist a pre-apply snapshot and return the stored entry.

        Each item: ``relative_path``, ``existed_before`` (bool), ``preimage_text``
        (pre-apply UTF-8 content when it existed), ``post_exists`` (bool) and
        ``post_text`` (applied UTF-8 content when it still exists).
        """
        if not isinstance(files, list) or not files:
            raise ValueError("undo_snapshot_empty")
        ctx = dict(context or {})
        source = str(ctx.get("source") or "edit")[:32]
        task_label = str(ctx.get("task_label") or "").strip()[:MAX_TASK_LABEL_CHARS]
        total_bytes = 0
        entries: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in files:
            rel = str(item.get("relative_path") or "")
            if not rel or rel in seen:
                raise ValueError("undo_snapshot_invalid")
            seen.add(rel)
            existed = bool(item.get("existed_before"))
            post_exists = bool(item.get("post_exists"))
            pre_text = str(item.get("preimage_text") or "") if existed else ""
            post_text = str(item.get("post_text") or "") if post_exists else ""
            if len(pre_text.encode("utf-8")) > MAX_UNDO_FILE_BYTES:
                raise ValueError("undo_snapshot_file_too_large")
            total_bytes += len(pre_text.encode("utf-8"))
            if total_bytes > MAX_UNDO_SNAPSHOT_BYTES:
                raise ValueError("undo_snapshot_too_large")
            entries.append(
                {
                    "relative_path": rel,
                    "existed_before": existed,
                    "preimage_sha256": _sha(pre_text) if existed else "",
                    "preimage_text": pre_text,
                    "post_exists": post_exists,
                    "post_sha256": _sha(post_text) if post_exists else "",
                }
            )
        undo_id = uuid.uuid4().hex[:12]
        now = time.time()
        entry = {
            "undo_id": undo_id,
            "workspace_id": workspace_id,
            "source": source,
            "patch_id": str(ctx.get("patch_id") or ""),
            "task_id": str(ctx.get("task_id") or ""),
            "task_label": task_label,
            "created_ts": now,
            "applied_ts": 0.0,
            "undone_ts": 0.0,
            "status": "pending",
            "is_git": bool(binding.get("is_git")),
            "base_branch": str(binding.get("branch") or ""),
            "base_head": str(binding.get("head") or ""),
            "files": entries,
        }
        record = self._load(workspace_id)
        record["entries"].append(entry)
        if len(record["entries"]) > MAX_UNDO_ENTRIES:
            record["entries"] = record["entries"][-MAX_UNDO_ENTRIES:]
        self._save(workspace_id, record)
        return entry

    def mark(
        self,
        workspace_id: str,
        undo_id: str,
        status: str,
        *,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if status not in _STATUSES:
            raise ValueError("invalid_undo_status")
        record = self._load(workspace_id)
        for entry in record["entries"]:
            if entry.get("undo_id") == undo_id:
                entry["status"] = status
                if status == "applied":
                    entry["applied_ts"] = float((extra or {}).get("applied_ts") or time.time())
                if status == "undone":
                    entry["undone_ts"] = float((extra or {}).get("undone_ts") or time.time())
                self._save(workspace_id, record)
                return entry
        raise KeyError("unknown_undo_entry")

    # -- reading -----------------------------------------------------------

    def load_entry(self, workspace_id: str, undo_id: str) -> dict[str, Any]:
        if not undo_id or not _ID_RE.fullmatch(str(undo_id)):
            raise KeyError("unknown_undo_entry")
        record = self._load(workspace_id)
        for entry in record["entries"]:
            if entry.get("undo_id") == undo_id:
                return entry
        raise KeyError("unknown_undo_entry")

    def entries(self, workspace_id: str) -> list[dict[str, Any]]:
        """Newest first; aborted (cleanly rolled back) snapshots are hidden."""
        record = self._load(workspace_id)
        visible = [e for e in record["entries"] if e.get("status") in ("pending", "applied", "undone")]
        visible.sort(key=lambda e: (float(e.get("created_ts") or 0.0), str(e.get("undo_id") or "")), reverse=True)
        return visible


def public_entry(entry: dict[str, Any]) -> dict[str, Any]:
    """UI/bridge view of an undo entry: never includes preimage content."""
    files = [f for f in (entry.get("files") or []) if isinstance(f, dict)]
    restore = [str(f.get("relative_path") or "") for f in files if f.get("existed_before")]
    remove = [str(f.get("relative_path") or "") for f in files if not f.get("existed_before")]
    status = str(entry.get("status") or "")
    return {
        "undo_id": str(entry.get("undo_id") or ""),
        "workspace_id": str(entry.get("workspace_id") or ""),
        "source": str(entry.get("source") or ""),
        "patch_id": str(entry.get("patch_id") or ""),
        "task_id": str(entry.get("task_id") or ""),
        "task_label": str(entry.get("task_label") or ""),
        "status": status,
        "created_ts": float(entry.get("created_ts") or 0.0),
        "applied_ts": float(entry.get("applied_ts") or 0.0),
        "undone_ts": float(entry.get("undone_ts") or 0.0),
        "is_git": bool(entry.get("is_git")),
        "base_branch": str(entry.get("base_branch") or ""),
        "base_head": str(entry.get("base_head") or ""),
        "files": [
            {
                "relative_path": str(f.get("relative_path") or ""),
                "action": "restore" if f.get("existed_before") else "remove",
                "existed_before": bool(f.get("existed_before")),
                "post_exists": bool(f.get("post_exists")),
                "preimage_sha256": str(f.get("preimage_sha256") or ""),
                "post_sha256": str(f.get("post_sha256") or ""),
            }
            for f in files
        ],
        "restore_files": restore,
        "remove_files": remove,
        "can_undo": status == "applied",
    }
