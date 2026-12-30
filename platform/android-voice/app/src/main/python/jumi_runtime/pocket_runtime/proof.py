"""proof-soho-fix: show the fix on the live screen, do not just claim it.

Owner formula (30 Dec 2026): the agent must not only say "the bug is fixed" -
it has to show it working on the screen itself. For Codes web apps this
module enforces one flow over the seated Pocket pieces (plan preview, hunk
approval, undo, push preview, permission gates) - no parallel system:

  1. REPRODUCE  run the workspace's web preview live, execute the failing
                steps, capture BEFORE proof (screenshot PNG + console excerpt
                + page text) bound to this task and the base HEAD.
                A bug that does not reproduce stops here: no fix claim.
  2. FIX        the seated flow only: plan preview -> approve plan ->
                generate patch -> hunk review/approval -> apply (undo
                snapshot). This module never edits a file itself.
  3. PROVE      rerun the same steps in the live preview of the patched
                workspace and capture AFTER proof on the same steps. A
                passing unit test alone is not proof; a static preview
                screenshot alone is not proof.
  4. SHIP       only with explicit user approval enforced in code
                (``user_confirmed=True``), with the before/after proof and
                diff attached. Without approval nothing is committed or
                pushed; one-tap undo restores the preimage through the
                seated hash-verified undo path.
  5. FAIL CLOSED when the preview, driver or live interaction is unavailable
                the task is labelled ``proof_unavailable`` and nothing is
                claimed. Screenshots, console output and "works" states are
                never invented.

Proof artifacts stay confined per task (``<root>/<workspace>/<task>/``),
size-bounded (per file and per task), scanned for secrets before they are
written, and hash-bound to a manifest so tampering is detected before any
push. Jumi-original stdlib code; no third-party code copied, no dependency
added.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from .gitguard import content_finding

PROOF_VERSION = 1
MAX_STEPS = 8
MAX_STEP_CHARS = 120
MAX_ARTIFACT_BYTES = 256 * 1024
MAX_TASK_ARTIFACT_BYTES = 1024 * 1024
MAX_DOM_CHARS = 4000
MAX_CONSOLE_CHARS = 1500
MAX_TASK_LABEL_CHARS = 120
MAX_ARTIFACT_FILES = 8

STEP_ACTIONS = ("click", "click_selector", "expect_text")
_STEP_TARGET_KEYS = {"click": "text", "expect_text": "text",
                     "click_selector": "selector"}
_SELECTOR_RE = re.compile(r"^[A-Za-z0-9_#.\[\]=\"'>:()\- ]{1,%d}$" % MAX_STEP_CHARS)
_WS_ID_RE = re.compile(r"^[0-9a-f-]{1,64}$")
_TASK_ID_RE = re.compile(r"^pf-[0-9a-f]{8,24}$")
_SAFE_FILE_RE = re.compile(r"^[a-z0-9_.-]{1,48}$")

_REASON_PREVIEW = "proof_unavailable"
_REASON_DRIFT = "proof_head_drift"
_REASON_TAMPER = "proof_artifact_tampered"
_REASON_SECRET = "proof_artifact_secret_refused"
_REASON_NOT_REPRODUCED = "bug_not_reproduced"
_REASON_NOT_VERIFIED = "fix_not_verified_in_live_preview"
_REASON_NOT_APPROVED = "explicit_push_approval_required"
# Verify Before Done (bundled harness skill): a completion claim needs fresh
# evidence. Enforced over this same proof flow - not a second verifier.
_REASON_NO_FRESH_EVIDENCE = "completion_without_fresh_evidence"
_DONE_STATES = ("proven", "pushed")
_EVIDENCE_KINDS = ("test", "build", "preview_proof", "lint", "typecheck")
_EVIDENCE_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
_MAX_EVIDENCE_ROWS = 8


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_text(text: str) -> str:
    return _sha256_bytes(text.encode("utf-8"))


def _clean_steps(steps: Any) -> tuple[list[dict[str, Any]], str]:
    if not isinstance(steps, (list, tuple)) or not steps:
        return [], "bad_steps"
    if len(steps) > MAX_STEPS:
        return [], "too_many_steps"
    cleaned: list[dict[str, Any]] = []
    for raw in steps:
        if not isinstance(raw, dict):
            return [], "bad_step"
        action = str(raw.get("action") or "").strip().lower()
        if action not in STEP_ACTIONS:
            return [], "unknown_step_action"
        key = _STEP_TARGET_KEYS[action]
        target = raw.get(key)
        if not isinstance(target, str):
            return [], "bad_step"
        target = target.strip()
        if not target or len(target) > MAX_STEP_CHARS or "\n" in target or "\x00" in target:
            return [], "bad_step"
        if action == "click_selector" and not _SELECTOR_RE.match(target):
            return [], "bad_selector"
        cleaned.append({"action": action, key: target})
    return cleaned, ""


def _steps_digest(steps: list[dict[str, Any]]) -> str:
    return _sha256_text(json.dumps(steps, sort_keys=True, separators=(",", ":")))


def _secret_hit(text: str) -> bool:
    if not text:
        return False
    diff_like = "\n".join("+ " + line for line in text.splitlines())
    return bool(content_finding(diff_like))


def _normalize_text(text: str) -> str:
    return " ".join(str(text or "").split())


class NodeChromeWebDriver:
    """Desktop/CI live-preview driver: Node harness driving headless Chrome.

    The on-device driver is the Android WebView object (PocketProofWebDriver)
    with the same ``exchange(json) -> json`` shape.
    """

    def __init__(self, script_path: Path | None = None, node_bin: str = "node",
                 timeout_s: float = 45.0) -> None:
        self._script = Path(script_path) if script_path else Path(__file__).with_name(
            "proof_web_driver.mjs")
        self._node = node_bin
        self._timeout = timeout_s
        self._proc: subprocess.Popen[str] | None = None
        self._lock = threading.Lock()
        self._stderr_tail = ""

    def _ensure(self) -> bool:
        if self._proc is not None and self._proc.poll() is None:
            return True
        if not self._script.is_file():
            return False
        try:
            self._proc = subprocess.Popen(
                [self._node, str(self._script)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=True, bufsize=1,
            )
        except OSError:
            self._proc = None
            return False
        return True

    def exchange(self, request: str) -> str:
        with self._lock:
            if not self._ensure():
                return json.dumps({"ok": False, "reason": "driver_unavailable"})
            proc = self._proc
            assert proc is not None and proc.stdin is not None and proc.stdout is not None
            try:
                proc.stdin.write(request.replace("\n", " ") + "\n")
                proc.stdin.flush()
                line = proc.stdout.readline()
            except (OSError, ValueError):
                return json.dumps({"ok": False, "reason": "driver_io_failed"})
            if not line:
                return json.dumps({"ok": False, "reason": "driver_no_reply"})
            return line.strip()

    def close(self) -> None:
        with self._lock:
            if self._proc is None:
                return
            try:
                if self._proc.poll() is None and self._proc.stdin is not None:
                    self._proc.stdin.close()
                self._proc.wait(timeout=5)
            except Exception:  # noqa: BLE001 - best effort cleanup
                try:
                    self._proc.kill()
                except Exception:  # noqa: BLE001
                    pass
            self._proc = None


class ProofService:
    """Enforced reproduce -> fix -> prove -> ship flow over Pocket Runtime."""

    def __init__(
        self,
        pocket: Any,
        artifact_root: Any,
        *,
        driver: Any = None,
        clock: Callable[[], float] | None = None,
        driver_factory: Callable[[], Any] | None = None,
    ) -> None:
        self._pocket = pocket
        self._root = Path(artifact_root)
        self._driver = driver
        self._driver_factory = driver_factory
        self._clock = clock or time.time
        self._lock = threading.RLock()
        self._tasks: dict[str, dict[str, Any]] = {}
        self._driver_live: Any = driver

    # -- driver ------------------------------------------------------------

    def configure_driver(self, driver: Any = None) -> bool:
        if driver is None:
            self._driver = None
            self._driver_live = None
            return False
        if not callable(getattr(driver, "exchange", None)):
            return False
        self._driver = driver
        self._driver_live = driver
        return True

    def _active_driver(self) -> Any:
        if self._driver_live is not None:
            return self._driver_live
        if self._driver_factory is not None:
            try:
                candidate = self._driver_factory()
            except Exception:  # noqa: BLE001 - no driver = proof unavailable
                candidate = None
            if candidate is not None and callable(getattr(candidate, "exchange", None)):
                self._driver_live = candidate
        return self._driver_live

    @staticmethod
    def _call_driver(driver: Any, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            raw = driver.exchange(json.dumps(payload))
            reply = json.loads(raw if isinstance(raw, str) else str(raw))
        except Exception:  # noqa: BLE001 - driver fault fails closed
            return {"ok": False, "reason": "driver_failed"}
        return reply if isinstance(reply, dict) else {"ok": False, "reason": "driver_bad_reply"}

    # -- workspace binding -------------------------------------------------

    def _binding(self, workspace_id: str) -> dict[str, Any]:
        """Current git head/branch and content digest for a workspace."""
        try:
            binding = self._pocket._git_binding(workspace_id)
        except Exception:  # noqa: BLE001
            binding = {"is_git": False, "branch": "", "head": ""}
        return {
            "is_git": bool(binding.get("is_git")),
            "branch": str(binding.get("branch") or ""),
            "head": str(binding.get("head") or ""),
        }

    def _workspace_path(self, workspace_id: str) -> Path | None:
        try:
            assessment = self._pocket._require(workspace_id)
        except Exception:  # noqa: BLE001
            return None
        path = getattr(assessment, "workspace_path", None)
        return Path(path) if path is not None else None

    def _entry_and_digest(self, workspace_id: str) -> tuple[str, Path | None, str]:
        path = self._workspace_path(workspace_id)
        if path is None:
            return "", None, ""
        try:
            entry = self._pocket._preview_entry(path)
        except Exception:  # noqa: BLE001
            entry = None
        if entry is None:
            return "", path, ""
        try:
            rel = entry.relative_to(path).as_posix()
            digest = _sha256_bytes(entry.read_bytes())
        except (OSError, ValueError):
            return "", path, ""
        return rel, path, digest

    def _drifted(self, task: dict[str, Any]) -> str:
        ws = task["workspace_id"]
        binding = self._binding(ws)
        if binding["is_git"]:
            if binding["head"] != task["base_head"]:
                return _REASON_DRIFT
            if binding["branch"] != task["base_branch"]:
                return _REASON_DRIFT
        _rel, _path, digest = self._entry_and_digest(ws)
        if task.get("expect_content_changed") is False and digest != task["base_digest"]:
            return _REASON_DRIFT
        if task.get("expect_content_changed") is True and digest == task["base_digest"]:
            return _REASON_DRIFT
        return ""

    # -- artifacts ---------------------------------------------------------

    def _task_dir(self, task: dict[str, Any]) -> Path:
        ws = str(task["workspace_id"])
        tid = str(task["task_id"])
        if not _WS_ID_RE.fullmatch(ws) or not _TASK_ID_RE.fullmatch(tid):
            raise ValueError("bad_proof_id")
        root = self._root.resolve()
        target = (root / ws / tid).resolve()
        if not target.is_relative_to(root):
            raise ValueError("bad_proof_id")
        target.mkdir(parents=True, exist_ok=True)
        return target

    def _write_artifacts(self, task: dict[str, Any], phase: str,
                         snapshot: dict[str, Any]) -> dict[str, Any]:
        """Store bounded, secret-free, hash-manifested proof artifacts."""
        dom_text = _normalize_text(snapshot.get("dom_text") or "")[:MAX_DOM_CHARS]
        console_lines = [str(x)[:240] for x in (snapshot.get("console") or [])][:40]
        console_text = "\n".join(console_lines)[:MAX_CONSOLE_CHARS]
        if _secret_hit(dom_text) or _secret_hit(console_text):
            return {"ok": False, "reason": _REASON_SECRET, "artifacts": {}}
        shot_b64 = str(snapshot.get("screenshot_b64") or "")
        shot: bytes | None = None
        shot_skipped = ""
        if shot_b64:
            try:
                shot = base64.b64decode(shot_b64, validate=True)
            except (ValueError, TypeError):
                shot = None
            if shot is not None and (len(shot) > MAX_ARTIFACT_BYTES
                                     or not shot.startswith(b"\x89PNG\r\n\x1a\n")):
                shot_skipped = "screenshot_too_large_or_invalid"
                shot = None
        else:
            shot_skipped = "screenshot_missing"
        payloads: list[tuple[str, bytes, str, str]] = []
        if shot is not None:
            payloads.append((f"{phase}.screenshot.png", shot, "screenshot", "image/png"))
        payloads.append((f"{phase}.dom.txt", dom_text.encode("utf-8"), "dom", "text/plain"))
        payloads.append((f"{phase}.console.txt", console_text.encode("utf-8"),
                         "console", "text/plain"))
        directory = self._task_dir(task)
        manifest_path = directory / "manifest.json"
        manifest = self._load_manifest(directory)
        used = sum(item["bytes"] for item in manifest.get("artifacts", {}).values())
        stored: dict[str, Any] = {}
        for filename, data, kind, mime in payloads:
            if not _SAFE_FILE_RE.fullmatch(filename):
                continue
            if len(data) > MAX_ARTIFACT_BYTES:
                shot_skipped = shot_skipped or f"{kind}_too_large"
                continue
            if used + len(data) > MAX_TASK_ARTIFACT_BYTES or \
                    len(manifest.get("artifacts", {})) >= MAX_ARTIFACT_FILES:
                shot_skipped = shot_skipped or "task_artifact_budget_reached"
                continue
            target = (directory / filename).resolve()
            if not target.is_relative_to(directory):
                continue
            target.write_bytes(data)
            digest = _sha256_bytes(data)
            used += len(data)
            stored[filename] = {
                "file": filename,
                "kind": kind,
                "mime": mime,
                "bytes": len(data),
                "sha256": digest,
                "phase": phase,
                "task_id": task["task_id"],
                "workspace_id": task["workspace_id"],
                "base_head": task["base_head"],
                "steps_digest": task["steps_digest"],
                "created_ts": float(self._clock()),
            }
            manifest.setdefault("artifacts", {})[filename] = stored[filename]
        manifest.update({
            "version": PROOF_VERSION,
            "task_id": task["task_id"],
            "workspace_id": task["workspace_id"],
            "base_head": task["base_head"],
            "base_branch": task["base_branch"],
            "steps_digest": task["steps_digest"],
            "updated_ts": float(self._clock()),
        })
        manifest_path.write_text(json.dumps(manifest, sort_keys=True), encoding="utf-8")
        result = {
            "ok": True,
            "reason": "ok",
            "artifacts": stored,
            "directories": str(directory),
        }
        if shot_skipped:
            result["screenshot_note"] = shot_skipped
        return result

    def _load_manifest(self, directory: Path) -> dict[str, Any]:
        path = directory / "manifest.json"
        if not path.is_file():
            return {"version": PROOF_VERSION, "artifacts": {}}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"version": PROOF_VERSION, "artifacts": {}}
        if not isinstance(data, dict) or data.get("version") != PROOF_VERSION:
            return {"version": PROOF_VERSION, "artifacts": {}}
        if not isinstance(data.get("artifacts"), dict):
            data["artifacts"] = {}
        return data

    def _artifacts_intact(self, task: dict[str, Any]) -> bool:
        try:
            directory = self._task_dir(task)
        except ValueError:
            return False
        manifest = self._load_manifest(directory)
        if manifest.get("steps_digest") != task["steps_digest"]:
            return False
        if manifest.get("base_head") != task["base_head"]:
            return False
        artifacts = manifest.get("artifacts") or {}
        if not artifacts:
            return False
        recorded = {
            **dict(task.get("before_artifacts") or {}),
            **dict(task.get("after_artifacts") or {}),
        }
        if not recorded:
            return False
        for role, meta in recorded.items():
            row = artifacts.get(role)
            if not isinstance(row, dict) or row.get("sha256") != meta.get("sha256"):
                return False
            target = directory / role
            if not target.is_file():
                return False
            try:
                if _sha256_bytes(target.read_bytes()) != row.get("sha256"):
                    return False
            except OSError:
                return False
        return True

    # -- live preview phases ------------------------------------------------

    def _run_phase(self, task: dict[str, Any], phase: str) -> dict[str, Any]:
        driver = self._active_driver()
        if driver is None:
            return {"ok": False, "reason": _REASON_PREVIEW}
        workspace = self._workspace_path(task["workspace_id"])
        if workspace is None:
            return {"ok": False, "reason": _REASON_PREVIEW}
        began = self._call_driver(driver, {
            "cmd": "begin", "workspace": str(workspace), "entry": task["entry"],
        })
        if not began.get("ok"):
            return {"ok": False, "reason": _REASON_PREVIEW,
                    "detail": str(began.get("reason") or "")[:64]}
        rows: list[dict[str, Any]] = []
        snapshot: dict[str, Any] = {}
        try:
            for step in task["steps"]:
                reply = self._call_driver(driver, {"cmd": "step", **step})
                row = {
                    "action": step["action"],
                    "target": step.get("text") or step.get("selector") or "",
                    "ok": bool(reply.get("ok")),
                    "reason": str(reply.get("reason") or ("ok" if reply.get("ok") else "failed"))[:48],
                }
                rows.append(row)
            snapshot = self._call_driver(driver, {"cmd": "snapshot"})
        finally:
            self._call_driver(driver, {"cmd": "end"})
        if not snapshot.get("ok"):
            return {"ok": False, "reason": _REASON_PREVIEW, "steps": rows}
        failed = any(not row["ok"] for row in rows)
        stored = self._write_artifacts(task, phase, snapshot)
        if not stored.get("ok"):
            return {"ok": False, "reason": str(stored.get("reason")), "steps": rows}
        return {
            "ok": True,
            "reason": "ok",
            "failed": failed,
            "steps": rows,
            "artifacts": stored["artifacts"],
            "screenshot_note": stored.get("screenshot_note", ""),
            "url": str(snapshot.get("url") or "")[:120],
        }

    # -- public flow --------------------------------------------------------

    @staticmethod
    def _flat(task: dict[str, Any] | None, *, ok: bool, reason: str,
              extra: dict[str, Any] | None = None) -> dict[str, Any]:
        base = {
            "ok": bool(ok),
            "reason": str(reason or ""),
            "task_id": str((task or {}).get("task_id") or ""),
            "workspace_id": str((task or {}).get("workspace_id") or ""),
            "state": str((task or {}).get("state") or ""),
            "base_head": str((task or {}).get("base_head") or ""),
            "base_branch": str((task or {}).get("base_branch") or ""),
            "patch_id": str((task or {}).get("patch_id") or ""),
            "undo_id": str((task or {}).get("undo_id") or ""),
            "commit_sha": str((task or {}).get("commit_sha") or ""),
            "pushed": bool((task or {}).get("pushed")),
            "before_ok": bool((task or {}).get("before_failed")) is False
            if task and task.get("before_steps") else False,
            "before_failed": bool((task or {}).get("before_failed")),
            "after_failed": bool((task or {}).get("after_failed")),
            "before_artifacts": ",".join(sorted((task or {}).get("before_artifacts", {}).keys())),
            "after_artifacts": ",".join(sorted((task or {}).get("after_artifacts", {}).keys())),
            "before_text": str((task or {}).get("before_text") or ""),
            "after_text": str((task or {}).get("after_text") or ""),
            "diff_text": str((task or {}).get("diff_text") or ""),
            "step_count": len((task or {}).get("steps") or []),
        }
        if extra:
            base.update(extra)
        return base

    @staticmethod
    def _summary_text(rows: list[dict[str, Any]]) -> str:
        parts = []
        for row in rows:
            target = row.get("target") or ""
            state = "ok" if row.get("ok") else f"failed ({row.get('reason')})"
            parts.append(f"{row.get('action')} {target!r}: {state}")
        return "; ".join(parts)[:400]

    def start(self, workspace_id: Any, steps: Any, *, base_head: str = "",
              instruction: str = "") -> dict[str, Any]:
        """Reproduce the bug with BEFORE proof, or stop honestly."""
        with self._lock:
            ws = str(workspace_id or "").strip()
            cleaned, bad = _clean_steps(steps)
            if bad:
                return self._flat(None, ok=False, reason=bad)
            expected_head = str(base_head or "").strip().lower()
            if expected_head and not re.fullmatch(r"[0-9a-f]{40}", expected_head):
                return self._flat(None, ok=False, reason="bad_base_head")
            binding = self._binding(ws)
            if expected_head and (not binding["is_git"] or binding["head"] != expected_head):
                return self._flat(None, ok=False, reason=_REASON_DRIFT)
            entry, path, digest = self._entry_and_digest(ws)
            if path is None or not entry:
                return self._flat(
                    {"workspace_id": ws, "state": "proof_unavailable"},
                    ok=False, reason=_REASON_PREVIEW,
                )
            try:
                preview = self._pocket.build_preview(ws)
            except Exception:  # noqa: BLE001
                preview = {}
            if not (isinstance(preview, dict) and preview.get("status") == "ready"
                    and preview.get("previewable")):
                return self._flat(
                    {"workspace_id": ws, "state": "proof_unavailable"},
                    ok=False, reason=_REASON_PREVIEW,
                    extra={"detail": str((preview or {}).get("reason") or "preview_not_ready")[:64]},
                )
            task_id = "pf-" + uuid.uuid4().hex[:12]
            task: dict[str, Any] = {
                "task_id": task_id,
                "workspace_id": ws,
                "state": "reproducing",
                "steps": cleaned,
                "steps_digest": _steps_digest(cleaned),
                "entry": entry,
                "instruction": str(instruction or "").strip()[:MAX_TASK_LABEL_CHARS],
                "base_head": binding["head"],
                "base_branch": binding["branch"],
                "base_digest": digest,
                "expect_content_changed": None,
                "created_ts": float(self._clock()),
                "before_artifacts": {},
                "after_artifacts": {},
                "before_failed": False,
                "after_failed": False,
                "patch_id": "",
                "undo_id": "",
                "commit_sha": "",
                "pushed": False,
            }
            self._tasks[task_id] = task
            before = self._run_phase(task, "before")
            if not before.get("ok"):
                task["state"] = ("refused" if before.get("reason") == _REASON_SECRET
                                 else "proof_unavailable")
                return self._flat(task, ok=False, reason=str(before.get("reason") or _REASON_PREVIEW),
                                  extra={"detail": str(before.get("detail") or "")[:64]})
            task["before_artifacts"] = before["artifacts"]
            task["before_steps"] = before["steps"]
            task["before_failed"] = bool(before["failed"])
            task["before_text"] = self._summary_text(before["steps"])
            task["before_url"] = before.get("url", "")
            if not task["before_failed"]:
                # Nothing failed in the live preview: the bug did not reproduce.
                task["state"] = "not_reproduced"
                return self._flat(task, ok=False, reason=_REASON_NOT_REPRODUCED)
            task["state"] = "reproduced"
            return self._flat(task, ok=True, reason="ok")

    def record_fix(self, task_id: Any, patch_id: Any, undo_id: Any = "") -> dict[str, Any]:
        """Bind the seated applied patch + undo snapshot to this proof task."""
        with self._lock:
            task = self._tasks.get(str(task_id or "").strip())
            if task is None:
                return self._flat(None, ok=False, reason="proof_not_found")
            if task["state"] != "reproduced":
                return self._flat(task, ok=False, reason="proof_not_reproduced")
            pid = str(patch_id or "").strip()
            if not pid:
                return self._flat(task, ok=False, reason="bad_patch_id")
            if self._drifted(task):
                return self._flat(task, ok=False, reason=_REASON_DRIFT)
            uid = str(undo_id or "").strip()
            if not uid:
                try:
                    history = self._pocket.undo_history(task["workspace_id"])
                except Exception:  # noqa: BLE001
                    history = {}
                for entry in history.get("entries") or []:
                    if entry.get("patch_id") == pid and entry.get("can_undo"):
                        uid = str(entry.get("undo_id") or "")
                        break
            if not uid:
                return self._flat(task, ok=False, reason="undo_snapshot_missing")
            diff_text = ""
            try:
                diff_text = str(self._pocket.git_diff(task["workspace_id"]) or "")[:600]
            except Exception:  # noqa: BLE001
                diff_text = ""
            task["patch_id"] = pid
            task["undo_id"] = uid
            task["diff_text"] = diff_text
            task["expect_content_changed"] = True
            task["state"] = "fixed"
            return self._flat(task, ok=True, reason="ok")

    def prove(self, task_id: Any) -> dict[str, Any]:
        """Rerun the same steps on the patched live preview: AFTER proof."""
        with self._lock:
            task = self._tasks.get(str(task_id or "").strip())
            if task is None:
                return self._flat(None, ok=False, reason="proof_not_found")
            if task["state"] != "fixed":
                return self._flat(task, ok=False, reason="proof_not_fixed")
            if not self._artifacts_intact(task):
                task["state"] = "refused"
                return self._flat(task, ok=False, reason=_REASON_TAMPER)
            if self._drifted(task):
                return self._flat(task, ok=False, reason=_REASON_DRIFT)
            after = self._run_phase(task, "after")
            if not after.get("ok"):
                task["state"] = "proof_unavailable"
                return self._flat(task, ok=False,
                                  reason=str(after.get("reason") or _REASON_PREVIEW))
            task["after_artifacts"] = after["artifacts"]
            task["after_steps"] = after["steps"]
            task["after_failed"] = bool(after["failed"])
            task["after_text"] = self._summary_text(after["steps"])
            task["after_url"] = after.get("url", "")
            task["proven_digest"] = self._entry_and_digest(task["workspace_id"])[2]
            if after["failed"] or not task["before_failed"]:
                task["state"] = "unproven"
                return self._flat(task, ok=False, reason=_REASON_NOT_VERIFIED)
            task["state"] = "proven"
            return self._flat(task, ok=True, reason="ok")

    def claim_done(self, task_id: Any, *, evidence: Any = None) -> dict[str, Any]:
        """Verify-Before-Done gate over the existing proof state.

        A completion claim is allowed only when this task already holds fresh
        evidence: the live-preview AFTER proof passed on the patched tree
        (state ``proven`` or ``pushed``) with an intact artifact manifest and
        no workspace drift. When caller-supplied evidence rows are given they
        must each be fresh: kind test/build/preview_proof/lint/typecheck,
        exit_code 0, a real output digest, and a timestamp at or after the
        task was created. A refused claim changes nothing.
        """
        with self._lock:
            task = self._tasks.get(str(task_id or "").strip())
            if task is None:
                return self._flat(None, ok=False, reason="proof_not_found",
                                  extra={"claim_allowed": False})

            def refuse(reason: str, detail: str = "") -> dict[str, Any]:
                extra: dict[str, Any] = {"claim_allowed": False}
                if detail:
                    extra["detail"] = detail
                return self._flat(task, ok=False, reason=reason, extra=extra)

            if task["state"] not in _DONE_STATES:
                return refuse(_REASON_NO_FRESH_EVIDENCE, "proof_not_proven")
            if not self._artifacts_intact(task):
                task["state"] = "refused"
                return refuse(_REASON_TAMPER)
            if self._drifted(task):
                return refuse(_REASON_DRIFT)
            if evidence is not None:
                if not isinstance(evidence, (list, tuple)) or not evidence:
                    return refuse(_REASON_NO_FRESH_EVIDENCE, "evidence_empty")
                if len(evidence) > _MAX_EVIDENCE_ROWS:
                    return refuse(_REASON_NO_FRESH_EVIDENCE, "too_many_evidence_rows")
                created = float(task.get("created_ts") or 0.0)
                for row in evidence:
                    if not isinstance(row, dict):
                        return refuse(_REASON_NO_FRESH_EVIDENCE, "bad_evidence_row")
                    kind = str(row.get("kind") or "").strip().lower()
                    command = row.get("command")
                    exit_code = row.get("exit_code")
                    digest = row.get("output_sha256")
                    observed = row.get("at")
                    if kind not in _EVIDENCE_KINDS:
                        return refuse(_REASON_NO_FRESH_EVIDENCE, "bad_evidence_kind")
                    if (not isinstance(command, str) or not command.strip()
                            or len(command) > 200
                            or any(ord(c) < 32 for c in command)):
                        return refuse(_REASON_NO_FRESH_EVIDENCE, "bad_evidence_command")
                    if isinstance(exit_code, bool) or not isinstance(exit_code, int) \
                            or exit_code != 0:
                        return refuse(_REASON_NO_FRESH_EVIDENCE, "evidence_failed")
                    if not isinstance(digest, str) \
                            or not _EVIDENCE_SHA_RE.match(digest.strip().lower()):
                        return refuse(_REASON_NO_FRESH_EVIDENCE, "missing_output_digest")
                    if isinstance(observed, bool) or not isinstance(observed, (int, float)):
                        return refuse(_REASON_NO_FRESH_EVIDENCE, "evidence_not_timestamped")
                    if float(observed) < created:
                        return refuse(_REASON_NO_FRESH_EVIDENCE, "evidence_stale")
            return self._flat(
                task, ok=True, reason="ok",
                extra={
                    "claim_allowed": True,
                    "evidence": ["preview_proof"],
                    "wording": (
                        "Verified: AFTER proof passed on the patched live "
                        "preview with intact artifacts."
                    ),
                },
            )

    def ship(self, task_id: Any, *, user_confirmed: bool = False) -> dict[str, Any]:
        """Commit + push ONLY with explicit approval and an intact proof."""
        with self._lock:
            task = self._tasks.get(str(task_id or "").strip())
            if task is None:
                return self._flat(None, ok=False, reason="proof_not_found")
            if user_confirmed is not True:
                return self._flat(task, ok=False, reason=_REASON_NOT_APPROVED)
            if task["state"] != "proven":
                return self._flat(task, ok=False, reason="proof_not_complete")
            if not self._artifacts_intact(task):
                task["state"] = "refused"
                return self._flat(task, ok=False, reason=_REASON_TAMPER)
            if self._drifted(task) or self._entry_and_digest(task["workspace_id"])[2] != \
                    str(task.get("proven_digest") or ""):
                return self._flat(task, ok=False, reason=_REASON_DRIFT)
            ws = task["workspace_id"]
            branch = task["base_branch"] or None
            try:
                preview = self._pocket.git_commit_preview(ws)
                if preview.get("status") != "ready":
                    return self._flat(task, ok=False,
                                      reason=str(preview.get("status") or "commit_not_ready"))
                message = ("Fix verified in live preview: "
                           + (task.get("instruction") or "web fix"))[:60]
                commit = self._pocket.git_commit(
                    ws, message, preview["preview_id"], preview["selected_paths"],
                    user_confirmed=True,
                )
            except PermissionError:
                return self._flat(task, ok=False, reason="explicit_commit_approval_required")
            except Exception as exc:  # noqa: BLE001 - honest failure code only
                return self._flat(task, ok=False, reason=str(exc)[:48] or "commit_failed")
            task["commit_sha"] = str((commit or {}).get("commit") or (commit or {}).get("sha") or "")
            try:
                push_preview = self._pocket.git_push_preview(ws, branch)
                if push_preview.get("status") != "ready":
                    return self._flat(task, ok=False,
                                      reason=str(push_preview.get("status") or "push_not_ready"))
                push = self._pocket.git_push(
                    ws, branch, push_preview["preview_id"],
                    user_confirmed=True, user_confirmed_network=True,
                )
            except PermissionError:
                return self._flat(task, ok=False, reason="explicit_push_approval_required")
            except Exception as exc:  # noqa: BLE001
                return self._flat(task, ok=False, reason=str(exc)[:48] or "push_failed")
            task["pushed"] = True
            task["state"] = "pushed"
            return self._flat(task, ok=True, reason="ok",
                              extra={"push_status": str((push or {}).get("status") or "pushed")})

    def undo(self, task_id: Any, *, user_confirmed: bool = False) -> dict[str, Any]:
        """One-tap undo through the seated hash-verified undo path."""
        with self._lock:
            task = self._tasks.get(str(task_id or "").strip())
            if task is None:
                return self._flat(None, ok=False, reason="proof_not_found")
            if user_confirmed is not True:
                return self._flat(task, ok=False, reason="explicit_undo_approval_required")
            if task.get("pushed"):
                return self._flat(task, ok=False, reason="already_pushed")
            if not task.get("undo_id"):
                return self._flat(task, ok=False, reason="undo_snapshot_missing")
            try:
                result = self._pocket.undo_apply(
                    task["workspace_id"], task["undo_id"], user_confirmed=True)
            except PermissionError:
                return self._flat(task, ok=False, reason="explicit_undo_approval_required")
            except Exception as exc:  # noqa: BLE001
                return self._flat(task, ok=False, reason=str(exc)[:48] or "undo_failed")
            task["state"] = "undone"
            return self._flat(
                task, ok=bool((result or {}).get("verified")), reason="ok",
                extra={"undo_status": str((result or {}).get("status") or "undone"),
                       "restored": ",".join(result.get("restored") or []),
                       "removed": ",".join(result.get("removed") or [])},
            )

    def status(self, task_id: Any = "") -> dict[str, Any]:
        with self._lock:
            if task_id:
                task = self._tasks.get(str(task_id or "").strip())
                if task is None:
                    return self._flat(None, ok=False, reason="proof_not_found")
                return self._flat(task, ok=True, reason="ok")
            latest = list(self._tasks.values())[-1] if self._tasks else None
            out = self._flat(latest, ok=True, reason="ok")
            out["task_count"] = len(self._tasks)
            return out

    def artifact_bytes(self, task_id: Any, role: Any) -> bytes | None:
        with self._lock:
            task = self._tasks.get(str(task_id or "").strip())
            if task is None:
                return None
            role_text = str(role or "").strip()
            if not _SAFE_FILE_RE.fullmatch(role_text):
                return None
            if role_text not in task.get("before_artifacts", {}) and \
                    role_text not in task.get("after_artifacts", {}):
                return None
            try:
                directory = self._task_dir(task)
                data = (directory / role_text).read_bytes()
            except (OSError, ValueError):
                return None
            return data if len(data) <= MAX_ARTIFACT_BYTES else None


__all__ = [
    "NodeChromeWebDriver",
    "ProofService",
    "MAX_ARTIFACT_BYTES",
    "MAX_STEPS",
    "MAX_TASK_ARTIFACT_BYTES",
    "STEP_ACTIONS",
]
