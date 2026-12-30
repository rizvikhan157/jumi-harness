"""Whole-repo symbol rename / refactor with preview, approval and undo (30 Dec 2026).

Editor depth on top of the seated pieces - nothing is rebuilt:

  * symbol definitions + cross-file references come from the seated workspace
    index (`pocket_runtime/index.py`: `build_index` + `find_references`);
  * diffs are built and split into hunks with the seated diff engine
    (`pocket_runtime/hunks.py`: `build_unified_diff`, `parse_hunks`,
    `apply_hunks`, `public_hunks`) so the phone UI gets per-file / per-hunk
    approval cards;
  * checkpoints and one-tap undo reuse the seated `UndoStore`
    (`pocket_runtime/undo.py`), binding a pre-apply snapshot before any write.

Safety rules:
  * nothing is written while planning: the plan is a diff preview only;
  * an apply needs explicit per-file / per-hunk approval - an empty approval
    writes nothing (`approval_required`);
  * ambiguous definitions (same symbol defined more than once) or dynamic /
    reflective references (`getattr(`, `globals()`, `eval(`, `importlib`, a
    quoted symbol inside reflection, or occurrences in non-code config such as
    JSON/YAML) stop with `needs_confirmation` (`ambiguous_reference` /
    `dynamic_reference`) instead of blind-replacing;
  * every approved hunk is applied against the exact base hash (`stale_base`
    fails closed with zero writes);
  * the undo snapshot is recorded before writing; undo restores the preimage.
"""

from __future__ import annotations

import hashlib
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any

from .hunks import apply_hunks, build_unified_diff, parse_hunks, public_hunks
from .index import build_index, find_references, language_for
from .secretfree import scrub_text
from .undo import UndoStore

_SYMBOL_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,80}$")
_DYNAMIC_MARKERS = (
    "getattr(", "getattr (", "setattr(", "globals()", "locals()", "eval(",
    "exec(", "__import__(", "importlib", ".__dict__", "vars(",
)
_NON_CODE_SUFFIXES = (
    ".json", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".xml", ".md",
)
_TEST_PATH_RE = re.compile(
    r"(^|/)(test_[^/]*\.py|[^/]*_test\.(py|go|rb|js|ts|mjs|cjs)|"
    r"[^/]*Test\.(kt|java)|[^/]*\.(test|spec)\.[jt]sx?)$|(^|/)(tests?|__tests__)/"
)
_MAX_FILE_BYTES = 512 * 1024
_MAX_FILES = 200
_MAX_PREVIEW_CHARS = 60_000


def _symbol_regex(symbol: str) -> re.Pattern[str]:
    return re.compile(r"(?<![A-Za-z0-9_])" + re.escape(symbol) + r"(?![A-Za-z0-9_])")


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class RefactorService:
    """Rename/refactor planner + approver over one workspace root."""

    def __init__(
        self,
        workspaces_root: Any,
        *,
        undo_store: UndoStore | None = None,
        undo_root: Any = None,
        clock: Any = None,
    ) -> None:
        self._root = Path(str(workspaces_root))
        if undo_store is not None:
            self._undo = undo_store
        elif undo_root is not None:
            self._undo = UndoStore(Path(str(undo_root)))
        else:
            self._undo = None
        self._clock = clock or time.time
        self._plans: dict[str, dict[str, Any]] = {}

    # -- helpers -------------------------------------------------------------

    @staticmethod
    def _inside(root: Path, relative: str) -> Path | None:
        try:
            target = (root / relative).resolve()
            root_res = root.resolve()
        except (OSError, ValueError):
            return None
        if not target.is_relative_to(root_res):
            return None
        return target

    def _scan_non_code_mentions(self, root: Path, symbol: str) -> list[str]:
        pattern = _symbol_regex(symbol)
        hits: list[str] = []
        try:
            for path in sorted(root.rglob("*")):
                if not path.is_file() or path.is_symlink():
                    continue
                rel = path.relative_to(root).as_posix()
                if any(part in (".git", "node_modules", "__pycache__", ".venv")
                       for part in path.parts):
                    continue
                if not rel.lower().endswith(_NON_CODE_SUFFIXES):
                    continue
                try:
                    if path.stat().st_size > _MAX_FILE_BYTES:
                        continue
                    text = path.read_text(encoding="utf-8", errors="ignore")
                except OSError:
                    continue
                if pattern.search(text):
                    hits.append(rel)
                if len(hits) >= 20:
                    break
        except OSError:
            pass
        return hits

    @staticmethod
    def _dynamic_hits(text: str, symbol: str) -> list[str]:
        hits: list[str] = []
        line_re = _symbol_regex(symbol)
        quoted = re.compile(r"['\"]" + re.escape(symbol) + r"['\"]")
        for marker in _DYNAMIC_MARKERS:
            if marker in text:
                for line in text.splitlines():
                    if marker in line and (line_re.search(line) or quoted.search(line)):
                        hits.append(marker)
                        break
        if quoted.search(text):
            # A quoted symbol can be a reflection/config name; stop and ask.
            hits.append("quoted_reference")
        return sorted(set(hits))

    # -- plan ----------------------------------------------------------------

    def plan_rename(
        self,
        workspace_id: str,
        old_symbol: Any,
        new_symbol: Any,
        *,
        root: Any = None,
    ) -> dict[str, Any]:
        old = str(old_symbol or "").strip()
        new = str(new_symbol or "").strip()
        if not _SYMBOL_RE.match(old) or not _SYMBOL_RE.match(new):
            return {"ok": False, "status": "blocked", "reason": "invalid_symbol",
                    "files": [], "affected_tests": []}
        if old == new:
            return {"ok": False, "status": "blocked", "reason": "same_symbol",
                    "files": [], "affected_tests": []}
        workspace_root = Path(str(root)) if root is not None else self._root / str(workspace_id)
        if not workspace_root.is_dir():
            return {"ok": False, "status": "blocked", "reason": "workspace_missing",
                    "files": [], "affected_tests": []}

        index = build_index(workspace_root)
        refs = find_references(index, old)
        definitions = refs.get("definitions") or []
        if len(definitions) > 1:
            return {
                "ok": False,
                "status": "needs_confirmation",
                "reason": "ambiguous_reference",
                "detail": "ambiguous_definition",
                "definitions": definitions[:10],
                "files": [],
                "affected_tests": [],
            }

        pattern = _symbol_regex(old)
        candidates = list(index.get("paths") or [])
        files_out: list[dict[str, Any]] = []
        internal_hunks: dict[str, list[Any]] = {}
        total_occurrences = 0
        dynamic_reasons: list[str] = []
        affected_tests: set[str] = set()

        for rel in candidates[:_MAX_FILES]:
            rel = str(rel)
            if rel.lower().endswith(_NON_CODE_SUFFIXES) or language_for(rel) == "Other":
                # Non-code files (JSON/YAML/...) are handled by the
                # non-code mention scan below (stop & ask, never blind edit).
                continue
            path = self._inside(workspace_root, rel)
            if path is None or not path.is_file() or path.is_symlink():
                continue
            try:
                if path.stat().st_size > _MAX_FILE_BYTES:
                    continue
                old_text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            if "\x00" in old_text:
                continue
            matches = pattern.findall(old_text)
            if not matches:
                continue
            dyn = self._dynamic_hits(old_text, old)
            if dyn:
                dynamic_reasons.append(rel + ":" + ",".join(dyn))
                continue
            new_text = pattern.sub(new, old_text)
            diff = build_unified_diff(old_text, new_text, rel)
            hunks = parse_hunks(diff)
            if not hunks:
                continue
            total_occurrences += len(matches)
            internal_hunks[rel] = hunks
            affected = bool(_TEST_PATH_RE.search(rel))
            if affected:
                affected_tests.add(rel)
            files_out.append({
                "relative_path": rel,
                "old_sha256": _sha(old_text),
                "new_sha256": _sha(new_text),
                "occurrences": len(matches),
                "hunks": public_hunks(hunks),
                "diff": scrub_text(diff, max_chars=_MAX_PREVIEW_CHARS),
                "affected_test": affected,
            })

        if dynamic_reasons:
            return {
                "ok": False,
                "status": "needs_confirmation",
                "reason": "dynamic_reference",
                "detail": "reflective_or_quoted_reference",
                "hints": dynamic_reasons[:10],
                "files": [],
                "affected_tests": [],
            }
        non_code = self._scan_non_code_mentions(workspace_root, old)
        if non_code:
            return {
                "ok": False,
                "status": "needs_confirmation",
                "reason": "ambiguous_reference",
                "detail": "non_code_references",
                "non_code_files": non_code,
                "files": [],
                "affected_tests": [],
            }
        if total_occurrences == 0:
            return {"ok": False, "status": "blocked", "reason": "symbol_not_found",
                    "files": [], "affected_tests": []}

        plan_id = "rf-" + uuid.uuid4().hex[:10]
        plan = {
            "ok": True,
            "status": "preview",
            "plan_id": plan_id,
            "workspace_id": str(workspace_id),
            "workspace_root": str(workspace_root),
            "old_symbol": old,
            "new_symbol": new,
            "files": files_out,
            "affected_tests": sorted(affected_tests),
            "total_occurrences": total_occurrences,
            "applied": False,
            "created_ts": float(self._clock()),
        }
        self._plans[plan_id] = {
            "plan": plan,
            "root": workspace_root,
            "hunks": internal_hunks,
            "old": old,
            "new": new,
        }
        return plan

    # -- apply ---------------------------------------------------------------

    def apply_rename(
        self,
        plan_id: Any,
        *,
        approvals: Any = None,
        user_confirmed: bool = False,
    ) -> dict[str, Any]:
        record = self._plans.get(str(plan_id or ""))
        if record is None:
            return {"applied": False, "reason": "unknown_plan", "written": []}
        plan = record["plan"]
        if plan.get("applied"):
            return {"applied": False, "reason": "already_applied", "written": []}
        if user_confirmed is not True or not isinstance(approvals, dict) or not approvals:
            return {"applied": False, "reason": "approval_required", "written": []}
        if self._undo is None:
            return {"applied": False, "reason": "undo_store_unavailable", "written": []}

        root: Path = record["root"]
        old: str = record["old"]
        new: str = record["new"]
        pattern = _symbol_regex(old)
        plan_files = {entry["relative_path"]: entry for entry in plan["files"]}

        # Validate every requested approval and compute new contents first;
        # any problem aborts with zero writes.
        prepared: list[dict[str, Any]] = []
        for rel, selection in sorted(approvals.items()):
            entry = plan_files.get(str(rel))
            if entry is None:
                return {"applied": False, "reason": "unknown_file", "written": [],
                        "detail": str(rel)[:80]}
            path = self._inside(root, str(rel))
            if path is None or not path.is_file() or path.is_symlink():
                return {"applied": False, "reason": "file_missing", "written": [],
                        "detail": str(rel)[:80]}
            try:
                base_text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                return {"applied": False, "reason": "file_unreadable", "written": []}
            if _sha(base_text) != entry["old_sha256"]:
                return {"applied": False, "reason": "stale_base", "written": [],
                        "detail": str(rel)[:80]}
            hunks = record["hunks"].get(str(rel)) or []
            if isinstance(selection, str) and selection == "all":
                accepted = [h.index for h in hunks]
            elif isinstance(selection, (list, tuple)):
                accepted = []
                for value in selection:
                    if isinstance(value, bool) or not isinstance(value, int):
                        return {"applied": False, "reason": "bad_approval", "written": []}
                    if not any(h.index == value for h in hunks):
                        return {"applied": False, "reason": "bad_hunk_selection",
                                "written": []}
                    if value not in accepted:
                        accepted.append(value)
            else:
                return {"applied": False, "reason": "bad_approval", "written": []}
            if not accepted:
                continue
            try:
                new_text = apply_hunks(base_text, hunks, accepted)
            except Exception as exc:  # noqa: BLE001 - hunk engine fails closed
                return {"applied": False, "reason": "hunk_apply_failed",
                        "detail": type(exc).__name__, "written": []}
            if accepted == [h.index for h in hunks]:
                # Full-file approval must reproduce the planned rename exactly.
                expected = pattern.sub(new, base_text)
                if _sha(expected) != _sha(new_text):
                    return {"applied": False, "reason": "diff_mismatch", "written": []}
                new_text = expected
            prepared.append({
                "relative_path": str(rel),
                "path": path,
                "preimage_text": base_text,
                "post_text": new_text,
                "existed_before": True,
                "post_exists": True,
            })
        if not prepared:
            return {"applied": False, "reason": "approval_required", "written": []}

        # Checkpoint BEFORE any write through the seated UndoStore.
        try:
            undo_entry = self._undo.record(
                str(plan["workspace_id"]),
                [
                    {
                        "relative_path": item["relative_path"],
                        "existed_before": True,
                        "preimage_text": item["preimage_text"],
                        "post_exists": True,
                        "post_text": item["post_text"],
                    }
                    for item in prepared
                ],
                binding={"is_git": False, "branch": "", "head": ""},
                context={
                    "source": "rename_refactor",
                    "task_label": "rename %s -> %s" % (old, new),
                },
            )
        except ValueError as exc:
            reason = str(exc) or "undo_snapshot_failed"
            if reason == "invalid_workspace_id":
                return {"applied": False, "reason": "invalid_workspace_id",
                        "written": []}
            return {"applied": False, "reason": "undo_snapshot_failed",
                    "detail": reason[:80], "written": []}
        except Exception as exc:  # noqa: BLE001 - no snapshot = no write
            return {"applied": False, "reason": "undo_snapshot_failed",
                    "detail": type(exc).__name__, "written": []}
        undo_id = str(undo_entry.get("undo_id") or "")

        written: list[str] = []
        try:
            for item in prepared:
                tmp = item["path"].with_suffix(item["path"].suffix + ".tmp-rename")
                tmp.write_text(item["post_text"], encoding="utf-8")
                os.replace(tmp, item["path"])
                written.append(item["relative_path"])
        except OSError:
            # Roll back files written in this attempt from the snapshot text.
            for item in prepared:
                if item["relative_path"] in written:
                    try:
                        item["path"].write_text(item["preimage_text"], encoding="utf-8")
                    except OSError:
                        pass
            try:
                self._undo.mark(str(plan["workspace_id"]), undo_id, "failed")
            except Exception:  # noqa: BLE001
                pass
            return {"applied": False, "reason": "write_failed", "written": []}
        try:
            self._undo.mark(str(plan["workspace_id"]), undo_id, "applied")
        except Exception:  # noqa: BLE001 - status mark is best effort
            pass
        plan["applied"] = True
        plan["undo_id"] = undo_id
        return {
            "applied": True,
            "reason": "ok",
            "written": written,
            "undo_id": undo_id,
            "workspace_id": plan["workspace_id"],
            "affected_tests": plan["affected_tests"],
        }

    # -- undo ----------------------------------------------------------------

    def undo_rename(self, workspace_id: Any, undo_id: Any) -> dict[str, Any]:
        if self._undo is None:
            return {"ok": False, "reason": "undo_store_unavailable", "restored": []}
        try:
            entry = self._undo.load_entry(str(workspace_id), str(undo_id))
        except KeyError:
            return {"ok": False, "reason": "undo_not_found", "restored": []}
        if entry.get("status") == "undone":
            return {"ok": False, "reason": "already_undone", "restored": []}
        root = self._root / str(workspace_id)
        from_entry = entry.get("files") if isinstance(entry.get("files"), list) else []
        restored: list[str] = []
        for item in from_entry:
            rel = str((item or {}).get("relative_path") or "")
            path = self._inside(root, rel)
            if path is None:
                return {"ok": False, "reason": "path_escape", "restored": []}
            try:
                if item.get("existed_before"):
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(str(item.get("preimage_text") or ""), encoding="utf-8")
                    restored.append(rel)
                elif path.exists():
                    path.unlink()
                    restored.append(rel)
            except OSError:
                return {"ok": False, "reason": "undo_write_failed", "restored": restored}
        try:
            self._undo.mark(str(workspace_id), str(undo_id), "undone")
        except Exception:  # noqa: BLE001
            pass
        return {"ok": True, "reason": "ok", "restored": restored,
                "undo_id": str(undo_id)}
