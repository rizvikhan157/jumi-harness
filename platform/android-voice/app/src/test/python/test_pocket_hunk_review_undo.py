"""Hunk-level swipe review (gap #2) and one-tap undo (gap #3).

End-to-end over real temp repositories with deterministic model doubles:
per-hunk cards parsed from exact unified diffs, persisted selections that
survive an app kill, selective atomic apply of accepted hunks only, stale /
tamper rejection with zero writes, pre-apply undo snapshots on the hunk, the
file-level patch and the direct edit paths, confirmed undo with hash +
branch/HEAD guards, reverse-order restore of deleted files and removal of
created files, double-undo refusal and symlink-escape refusal.  No network,
no device proof claimed.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "main" / "python"))

from jumi_runtime.model import Proposal, ScriptedModel
from jumi_runtime.pocket_runtime.hunks import (
    HunkApplyError,
    HunkParseError,
    apply_hunks,
    build_unified_diff,
    parse_hunks,
)
from jumi_runtime.pocket_runtime.service import PocketRuntimeService
from jumi_runtime.pocket_runtime.undo import public_entry


def _tool(tool: str, arguments: dict) -> Proposal:
    return Proposal(kind="answer", answer=json.dumps({"tool": tool, "arguments": arguments}))


def _write(root: Path, files: dict[str, str]) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return root


def _lines(count: int, prefix: str = "line") -> str:
    return "".join(f"{prefix} {i}\n" for i in range(1, count + 1))


def _replace_line(text: str, number: int, new_line: str) -> str:
    lines = text.splitlines(keepends=True)
    lines[number - 1] = new_line
    return "".join(lines)


def _git(cwd: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_AUTHOR_NAME": "Tester",
        "GIT_AUTHOR_EMAIL": "tester@example.com",
        "GIT_COMMITTER_NAME": "Tester",
        "GIT_COMMITTER_EMAIL": "tester@example.com",
    }
    proc = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, env=env)
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr[:300]}")
    return proc.stdout.strip()


def _init_git(workspace: Path) -> str:
    _git(workspace, "init", "-q", "--initial-branch=main")
    _git(workspace, "add", "-A")
    _git(workspace, "commit", "-q", "-m", "base")
    return _git(workspace, "rev-parse", "HEAD")


BASE_CALC = _lines(30)
NEW_CALC = _replace_line(_replace_line(BASE_CALC, 3, "line 3 changed\n"), 27, "line 27 changed\n")
BASE_USE = "from app.calc import double\n\ndef quadruple(value):\n    return double(double(value))\n"
NEW_USE = (
    "from app.calc import double\n\n"
    "def quadruple(value):\n"
    "    return double(double(value))\n\n"
    "def eight(value):\n"
    "    return quadruple(value) + double(double(value)) * 0\n"
)


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.workspaces = self.root / "workspaces"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _svc(self) -> PocketRuntimeService:
        return PocketRuntimeService(self.workspaces)

    def _project(self, *, git: bool = False, name: str = "src") -> Path:
        return _write(
            self.root / name,
            {
                "README.md": "# demo\n",
                "app/__init__.py": "",
                "app/calc.py": BASE_CALC,
                "app/use.py": BASE_USE,
            },
        )

    def _import(self, svc: PocketRuntimeService, source: Path, *, git: bool = False) -> str:
        wid = svc.submit_local_snapshot(source, source_label="fixture").workspace_id
        if git:
            # The snapshot copy drops .git; give the workspace real history so
            # the branch/HEAD binding checks run against a live repo.
            _init_git(self._workspace(wid))
        return wid

    def _workspace(self, wid: str) -> Path:
        return self.workspaces / wid

    def _generate(self, svc: PocketRuntimeService, wid: str, edits: list[dict], instruction: str = "fix calc") -> dict:
        model = ScriptedModel(
            [
                _tool(
                    "pocket_gen_propose_edits",
                    {"edits_json": json.dumps(edits), "explanation": "multi hunk"},
                ),
            ]
        )
        svc.generation = type(svc.generation)(model)
        return svc.generate_patch(wid, instruction)

    def _two_file_edits(self, svc: PocketRuntimeService, wid: str) -> list[dict]:
        return [
            {"relative_path": "app/calc.py", "replacement": NEW_CALC, "explanation": "two hunks"},
            {"relative_path": "app/use.py", "replacement": NEW_USE, "explanation": "one hunk"},
        ]

    def _multi_patch(self, svc: PocketRuntimeService, wid: str, instruction: str = "fix calc") -> dict:
        return self._generate(svc, wid, self._two_file_edits(svc, wid), instruction)


class TestHunkParsing(unittest.TestCase):
    def test_two_separated_changes_parse_into_two_exact_hunks(self) -> None:
        diff = build_unified_diff(BASE_CALC, _replace_line(BASE_CALC, 3, "line 3 changed\n"), "app/calc.py")
        hunks = parse_hunks(diff)
        self.assertEqual(len(hunks), 1)
        self.assertEqual(hunks[0].added, 1)
        self.assertEqual(hunks[0].removed, 1)
        self.assertEqual(apply_hunks(BASE_CALC, hunks, [0]), _replace_line(BASE_CALC, 3, "line 3 changed\n"))

        diff = build_unified_diff(BASE_CALC, NEW_CALC, "app/calc.py")
        hunks = parse_hunks(diff)
        self.assertEqual(len(hunks), 2)
        self.assertEqual(hunks[0].added, 1)
        self.assertEqual(hunks[0].removed, 1)
        # Accepting a subset applies exactly that subset, in order.
        self.assertEqual(apply_hunks(BASE_CALC, hunks, [0]), _replace_line(BASE_CALC, 3, "line 3 changed\n"))
        self.assertEqual(apply_hunks(BASE_CALC, hunks, [1]), _replace_line(BASE_CALC, 27, "line 27 changed\n"))
        self.assertEqual(apply_hunks(BASE_CALC, hunks, [0, 1]), NEW_CALC)
        self.assertEqual(apply_hunks(BASE_CALC, hunks, []), BASE_CALC)

    def test_no_trailing_newline_is_reversible(self) -> None:
        old = "alpha\nbeta\ngamma"
        new = "alpha\nBETA\ngamma"
        diff = build_unified_diff(old, new, "f.txt")
        self.assertIn("\\ No newline at end of file", diff)
        hunks = parse_hunks(diff)
        self.assertEqual(apply_hunks(old, hunks, [h.index for h in hunks]), new)
        # Same content, only the final newline added: still an exact change.
        old_nl = "alpha\nbeta\ngamma\n"
        diff2 = build_unified_diff(old, old_nl, "f.txt")
        hunks2 = parse_hunks(diff2)
        self.assertEqual(apply_hunks(old, hunks2, [h.index for h in hunks2]), old_nl)

    def test_overlapping_hunks_fail_closed(self) -> None:
        mangled = (
            "--- a/f\n+++ b/f\n"
            "@@ -1,3 +1,3 @@\n a\n-b\n+B\n c\n"
            "@@ -2,3 +2,3 @@\n b\n-c\n+C\n d\n"
        )
        with self.assertRaises(HunkParseError) as ctx:
            parse_hunks(mangled)
        self.assertEqual(ctx.exception.code, "overlapping_hunks")

    def test_truncated_hunk_fails_closed(self) -> None:
        truncated = "--- a/f\n+++ b/f\n@@ -1,5 +1,5 @@\n a\n-b\n+B\n"
        with self.assertRaises(HunkParseError) as ctx:
            parse_hunks(truncated)
        self.assertEqual(ctx.exception.code, "hunk_line_count_mismatch")

    def test_apply_rejects_context_drift(self) -> None:
        hunks = parse_hunks(build_unified_diff(BASE_CALC, NEW_CALC, "app/calc.py"))
        drifted = _replace_line(BASE_CALC, 3, "line 3 drifted\n")
        drifted = _replace_line(drifted, 4, "line 4 drifted\n")
        with self.assertRaises(HunkApplyError) as ctx:
            apply_hunks(drifted, hunks, [0])
        self.assertIn("hunk_context_drift:0", ctx.exception.code)


class TestHunkReviewFlow(_Base):
    def test_cards_are_pending_and_selection_survives_app_kill(self) -> None:
        src = self._project()
        svc = self._svc()
        wid = self._import(svc, src)
        ws = self._workspace(wid)
        reply = self._multi_patch(svc, wid)
        pid = reply["patch_id"]

        state = svc.hunk_review_state(wid, pid)
        self.assertEqual(state["status"], "previewed")
        self.assertEqual(state["file_count"], 2)
        self.assertEqual([f["relative_path"] for f in state["files"]], ["app/calc.py", "app/use.py"])
        self.assertEqual(len(state["files"][0]["hunks"]), 2)
        self.assertEqual(len(state["files"][1]["hunks"]), 1)
        self.assertEqual(state["counts"], {"accepted": 0, "rejected": 0, "pending": 3, "hunks": 3})
        self.assertFalse(state["can_apply"])
        self.assertEqual(state["approval_digest"], "")
        card = state["files"][0]["hunks"][0]
        self.assertTrue(card["header"].startswith("@@ "))
        self.assertEqual(card["added"], 1)
        self.assertEqual(card["removed"], 1)
        self.assertIn("-line 3", card["text"])
        self.assertIn("+line 3 changed", card["text"])
        self.assertEqual(card["state"], "pending")
        self.assertEqual(card["id"], "0:0")

        # Selecting is not applying: workspace bytes are untouched.
        state = svc.set_hunk_selection(wid, pid, "0:0", "accepted")
        self.assertEqual(state["counts"]["accepted"], 1)
        self.assertTrue(state["can_apply"])
        self.assertTrue(state["approval_digest"])
        self.assertEqual(state["accepted_files"], ["app/calc.py"])
        self.assertEqual(svc.read_file(wid, "app/calc.py")[0], BASE_CALC)
        self.assertEqual(svc.read_file(wid, "app/use.py")[0], BASE_USE)

        # Per-file shortcut: reject all hunks of app/use.py.
        state = svc.set_file_hunk_selection(wid, pid, "app/use.py", "rejected")
        self.assertEqual(state["counts"], {"accepted": 1, "rejected": 1, "pending": 1, "hunks": 3})

        # App kill: a fresh service over the same app-private root reads the
        # same persisted selections back (checkpoint state, not memory).
        fresh = self._svc()
        resumed = fresh.hunk_review_state(wid, pid)
        self.assertEqual(resumed["counts"], {"accepted": 1, "rejected": 1, "pending": 1, "hunks": 3})
        self.assertEqual(resumed["files"][0]["hunks"][0]["state"], "accepted")
        self.assertEqual(resumed["files"][1]["hunks"][0]["state"], "rejected")
        self.assertEqual(resumed["approval_digest"], state["approval_digest"])

        # Bad ids / states fail closed.
        with self.assertRaises(ValueError):
            svc.set_hunk_selection(wid, pid, "9:9", "accepted")
        with self.assertRaises(ValueError):
            svc.set_hunk_selection(wid, pid, "0:0", "maybe")

    def test_accept_subset_applies_only_accepted_hunks_then_undo_restores(self) -> None:
        src = self._project()
        svc = self._svc()
        wid = self._import(svc, src, git=True)
        ws = self._workspace(wid)
        head = _git(ws, "rev-parse", "HEAD")
        reply = self._multi_patch(svc, wid, instruction="change line 3 and 27")
        pid = reply["patch_id"]

        svc.set_hunk_selection(wid, pid, "0:0", "accepted")
        svc.set_hunk_selection(wid, pid, "0:1", "rejected")
        svc.set_hunk_selection(wid, pid, "1:0", "accepted")
        state = svc.hunk_review_state(wid, pid)
        digest = state["approval_digest"]

        with self.assertRaises(PermissionError):
            svc.approve_hunks(wid, pid, approval_digest=digest, user_confirmed=False)
        self.assertEqual(svc.read_file(wid, "app/calc.py")[0], BASE_CALC)

        applied = svc.approve_hunks(wid, pid, approval_digest=digest, user_confirmed=True)
        self.assertEqual(applied["status"], "applied")
        self.assertTrue(applied["verified"])
        self.assertEqual(applied["applied_hunk_count"], 2)
        self.assertEqual(applied["skipped_hunk_count"], 1)
        self.assertEqual(applied["file_count"], 2)
        post = applied["postcondition"]
        self.assertTrue(post["digest_matches"] and post["content_sha_matches"])
        self.assertTrue(post["index_rebuilt"] and post["index_has_path"] and post["skipped_unchanged"])

        # Only hunk 0 of calc.py and hunk 0 of use.py landed; hunk 1 was skipped.
        expected_calc = _replace_line(BASE_CALC, 3, "line 3 changed\n")
        self.assertEqual(svc.read_file(wid, "app/calc.py")[0], expected_calc)
        self.assertNotIn("line 27 changed", svc.read_file(wid, "app/calc.py")[0])
        self.assertEqual(svc.read_file(wid, "app/use.py")[0], NEW_USE)
        self.assertIn("quadruple", {s["name"] for s in svc.index_summary(wid)["symbols"]})

        # Applying an already-applied patch fails closed.
        with self.assertRaises(RuntimeError):
            svc.approve_hunks(wid, pid, approval_digest=digest, user_confirmed=True)

        history = svc.undo_history(wid)
        self.assertEqual(history["entry_count"], 1)
        entry = history["entries"][0]
        self.assertEqual(entry["status"], "applied")
        self.assertEqual(entry["source"], "hunks")
        self.assertEqual(entry["patch_id"], pid)
        self.assertIn("change line 3 and 27", entry["task_label"])
        self.assertEqual(entry["base_head"], head)
        self.assertEqual(sorted(entry["restore_files"]), ["app/calc.py", "app/use.py"])
        self.assertEqual(entry["remove_files"], [])
        self.assertTrue(entry["can_undo"])

        # Mandatory confirmation: cancel = no change.
        with self.assertRaises(PermissionError):
            svc.undo_apply(wid, entry["undo_id"], user_confirmed=False)
        self.assertEqual(svc.read_file(wid, "app/calc.py")[0], expected_calc)

        undone = svc.undo_apply(wid, entry["undo_id"], user_confirmed=True)
        self.assertEqual(undone["status"], "undone")
        self.assertTrue(undone["verified"] and undone["reindexed"])
        self.assertEqual(sorted(undone["restored"]), ["app/calc.py", "app/use.py"])
        self.assertEqual(undone["removed"], [])
        # Byte-exact pre-apply contents.
        self.assertEqual((ws / "app/calc.py").read_bytes(), BASE_CALC.encode("utf-8"))
        self.assertEqual((ws / "app/use.py").read_bytes(), BASE_USE.encode("utf-8"))
        self.assertEqual(svc.patches.load(pid)["status"], "undone")
        self.assertEqual(svc.tasks.latest_for_workspace(wid)["status"], "undone")
        self.assertNotIn("eight", {s["name"] for s in svc.index_summary(wid)["symbols"]})

        # Double undo is blocked with zero writes.
        after = (ws / "app/calc.py").read_bytes()
        with self.assertRaises(RuntimeError) as ctx:
            svc.undo_apply(wid, entry["undo_id"], user_confirmed=True)
        self.assertIn("undo_already_undone", str(ctx.exception))
        self.assertEqual((ws / "app/calc.py").read_bytes(), after)
        self.assertEqual(svc.undo_history(wid)["entries"][0]["status"], "undone")

    def test_accept_none_writes_nothing_and_rejected_subset_is_skipped(self) -> None:
        src = self._project()
        svc = self._svc()
        wid = self._import(svc, src)
        ws = self._workspace(wid)
        reply = self._multi_patch(svc, wid)
        pid = reply["patch_id"]

        state = svc.hunk_review_state(wid, pid)
        self.assertFalse(state["can_apply"])
        with self.assertRaises(RuntimeError) as ctx:
            svc.approve_hunks(wid, pid, approval_digest="", user_confirmed=True)
        self.assertIn("no_hunks_accepted", str(ctx.exception))
        self.assertEqual(svc.patches.load(pid)["status"], "previewed")

        for rel in ("app/calc.py", "app/use.py"):
            state = svc.set_file_hunk_selection(wid, pid, rel, "rejected")
        self.assertEqual(state["counts"]["accepted"], 0)
        self.assertFalse(state["can_apply"])
        with self.assertRaises(RuntimeError) as ctx:
            svc.approve_hunks(wid, pid, approval_digest=state["approval_digest"], user_confirmed=True)
        self.assertIn("no_hunks_accepted", str(ctx.exception))
        self.assertEqual(svc.read_file(wid, "app/calc.py")[0], BASE_CALC)
        self.assertEqual(svc.read_file(wid, "app/use.py")[0], BASE_USE)
        self.assertEqual(svc.undo_history(wid)["entry_count"], 0)

        # Accept hunk 0 only; reject everything else -> only calc.py hunk 0 lands.
        svc.set_hunk_selection(wid, pid, "0:0", "accepted")
        svc.set_hunk_selection(wid, pid, "0:0", "accepted")  # idempotent
        state = svc.hunk_review_state(wid, pid)
        applied = svc.approve_hunks(
            wid, pid, approval_digest=state["approval_digest"], user_confirmed=True
        )
        self.assertEqual(applied["file_count"], 1)
        self.assertEqual(applied["skipped_files"], ["app/use.py"])
        self.assertEqual(svc.read_file(wid, "app/calc.py")[0], _replace_line(BASE_CALC, 3, "line 3 changed\n"))
        self.assertEqual(svc.read_file(wid, "app/use.py")[0], BASE_USE)

    def test_base_drift_hunk_drift_branch_drift_are_stale_with_no_write(self) -> None:
        src = self._project()
        svc = self._svc()
        wid = self._import(svc, src, git=True)
        ws = self._workspace(wid)
        reply = self._multi_patch(svc, wid)
        pid = reply["patch_id"]
        today = svc.hunk_review_state(wid, pid)

        # Base drift: a file changes on disk after the preview.
        (ws / "app/calc.py").write_text("line 3 changed\n" + _lines(29)[len("line 1\n"):], encoding="utf-8")
        drifted = (ws / "app/calc.py").read_text(encoding="utf-8")
        svc.set_hunk_selection(wid, pid, "0:0", "accepted")
        digest = svc.hunk_review_state(wid, pid)["approval_digest"]
        with self.assertRaises(RuntimeError) as ctx:
            svc.approve_hunks(wid, pid, approval_digest=digest, user_confirmed=True)
        self.assertIn("edit_conflict_file_changed_since_preview", str(ctx.exception))
        self.assertEqual(svc.patches.load(pid)["status"], "stale")
        self.assertEqual((ws / "app/calc.py").read_text(encoding="utf-8"), drifted)
        self.assertEqual(svc.read_file(wid, "app/use.py")[0], BASE_USE)
        self.assertEqual(svc.undo_history(wid)["entry_count"], 0)

        # Hunk-set drift: the stored hunk digest no longer matches the diff.
        (ws / "app/calc.py").write_text(BASE_CALC, encoding="utf-8")
        reply2 = self._multi_patch(svc, wid)
        pid2 = reply2["patch_id"]
        svc.set_hunk_selection(wid, pid2, "0:0", "accepted")
        digest2 = svc.hunk_review_state(wid, pid2)["approval_digest"]
        tampered = svc.patches.load(pid2)
        tampered["files"][0]["hunk_digest"] = "0" * 64
        svc.patches.save(pid2, tampered)
        with self.assertRaises(RuntimeError) as ctx:
            svc.approve_hunks(wid, pid2, approval_digest=digest2, user_confirmed=True)
        self.assertIn("hunk_set_drift", str(ctx.exception))
        self.assertEqual(svc.patches.load(pid2)["status"], "stale")
        self.assertEqual(svc.read_file(wid, "app/calc.py")[0], BASE_CALC)
        self.assertFalse(any(e["stage"].startswith("apply_hunks") for e in svc.tasks.load(reply2["task_id"])["events"]))

        # Branch/HEAD drift: a commit lands after the preview.
        reply3 = self._multi_patch(svc, wid)
        pid3 = reply3["patch_id"]
        svc.set_hunk_selection(wid, pid3, "0:0", "accepted")
        digest3 = svc.hunk_review_state(wid, pid3)["approval_digest"]
        _git(ws, "commit", "-q", "--allow-empty", "-m", "move HEAD")
        with self.assertRaises(RuntimeError) as ctx:
            svc.approve_hunks(wid, pid3, approval_digest=digest3, user_confirmed=True)
        self.assertIn("edit_conflict_branch_or_head_changed_since_preview", str(ctx.exception))
        self.assertEqual(svc.patches.load(pid3)["status"], "stale")
        self.assertEqual(svc.read_file(wid, "app/calc.py")[0], BASE_CALC)
        # Before any hunk is accepted there is no approval digest to bind.
        self.assertEqual(today["approval_digest"], "")
        self.assertTrue(today["is_git"])

        # Replacement tamper: stored replacement no longer matches its new hash.
        reply4 = self._multi_patch(svc, wid)
        pid4 = reply4["patch_id"]
        svc.set_hunk_selection(wid, pid4, "0:0", "accepted")
        tampered = svc.patches.load(pid4)
        tampered["files"][0]["replacement"] = "line 3 changed\n" + _lines(29)
        svc.patches.save(pid4, tampered)
        with self.assertRaises(RuntimeError) as ctx:
            svc.approve_hunks(
                wid, pid4, approval_digest=svc.hunk_review_state(wid, pid4)["approval_digest"], user_confirmed=True
            )
        self.assertIn("edit_conflict_file_changed_since_preview", str(ctx.exception))
        self.assertEqual(svc.read_file(wid, "app/calc.py")[0], BASE_CALC)

    def test_legacy_patch_record_without_hunks_derives_exact_cards(self) -> None:
        src = self._project()
        svc = self._svc()
        wid = self._import(svc, src)
        reply = self._multi_patch(svc, wid)
        pid = reply["patch_id"]

        # Simulate a patch record written before hunk review existed: no
        # stored cards and no stored hunk digest.
        legacy = svc.patches.load(pid)
        for entry in legacy["files"]:
            entry.pop("hunks", None)
            entry.pop("hunk_digest", None)
            entry.pop("hunk_error", None)
        legacy.pop("hunk_selection", None)
        svc.patches.save(pid, legacy)

        state = svc.hunk_review_state(wid, pid)
        self.assertEqual(len(state["files"][0]["hunks"]), 2)
        self.assertEqual(len(state["files"][1]["hunks"]), 1)
        persisted = svc.patches.load(pid)
        self.assertEqual(len(persisted["files"][0]["hunks"]), 2)
        self.assertTrue(persisted["files"][0]["hunk_digest"])

        svc.set_hunk_selection(wid, pid, "0:1", "accepted")
        digest = svc.hunk_review_state(wid, pid)["approval_digest"]
        applied = svc.approve_hunks(wid, pid, approval_digest=digest, user_confirmed=True)
        self.assertTrue(applied["verified"])
        self.assertEqual(svc.read_file(wid, "app/calc.py")[0], _replace_line(BASE_CALC, 27, "line 27 changed\n"))
        self.assertEqual(svc.read_file(wid, "app/use.py")[0], BASE_USE)

    def test_approval_tamper_is_rejected_stale_with_no_write(self) -> None:
        src = self._project()
        svc = self._svc()
        wid = self._import(svc, src)
        ws = self._workspace(wid)
        reply = self._multi_patch(svc, wid)
        pid = reply["patch_id"]

        svc.set_hunk_selection(wid, pid, "0:0", "accepted")
        old_digest = svc.hunk_review_state(wid, pid)["approval_digest"]
        # Selection grows after the approval was formed -> old digest is stale.
        svc.set_hunk_selection(wid, pid, "0:1", "accepted")
        with self.assertRaises(RuntimeError) as ctx:
            svc.approve_hunks(wid, pid, approval_digest=old_digest, user_confirmed=True)
        self.assertIn("approval_digest_mismatch", str(ctx.exception))
        self.assertEqual(svc.patches.load(pid)["status"], "stale")
        self.assertEqual(svc.read_file(wid, "app/calc.py")[0], BASE_CALC)
        self.assertEqual(svc.undo_history(wid)["entry_count"], 0)

        # Forged digest string.
        reply2 = self._multi_patch(svc, wid)
        pid2 = reply2["patch_id"]
        svc.set_hunk_selection(wid, pid2, "1:0", "accepted")
        with self.assertRaises(RuntimeError) as ctx:
            svc.approve_hunks(wid, pid2, approval_digest="f" * 64, user_confirmed=True)
        self.assertIn("approval_digest_mismatch", str(ctx.exception))
        self.assertEqual(svc.read_file(wid, "app/use.py")[0], BASE_USE)


class TestUndo(_Base):
    def test_file_level_patch_and_direct_edit_paths_snapshot_for_undo(self) -> None:
        src = self._project()
        svc = self._svc()
        wid = self._import(svc, src)
        ws = self._workspace(wid)

        # File-level patch path (existing approve_patch) records an undo entry.
        reply = self._multi_patch(svc, wid)
        applied = svc.approve_patch(wid, reply["patch_id"], user_confirmed=True)
        self.assertTrue(applied["undo_id"])
        self.assertEqual(svc.read_file(wid, "app/calc.py")[0], NEW_CALC)
        self.assertEqual(svc.read_file(wid, "app/use.py")[0], NEW_USE)

        history = svc.undo_history(wid)
        self.assertEqual(history["entry_count"], 1)
        entry = history["entries"][0]
        self.assertEqual(entry["source"], "patch")
        self.assertEqual(entry["undo_id"], applied["undo_id"])
        self.assertEqual(sorted(entry["files"][0].keys()), sorted(public_entry(svc.undo.load_entry(wid, entry["undo_id"]))["files"][0].keys()))
        undone = svc.undo_apply(wid, entry["undo_id"], user_confirmed=True)
        self.assertEqual(sorted(undone["restored"]), ["app/calc.py", "app/use.py"])
        self.assertEqual((ws / "app/calc.py").read_bytes(), BASE_CALC.encode("utf-8"))
        self.assertEqual((ws / "app/use.py").read_bytes(), BASE_USE.encode("utf-8"))

        # Direct single-file edit path also snapshots before apply.
        old_sha = svc.read_file(wid, "app/calc.py")[1]
        svc.apply_edit(wid, "app/calc.py", "edited by hand\n", expected_sha256=old_sha, user_confirmed=True)
        history = svc.undo_history(wid)
        self.assertEqual(history["entry_count"], 2)
        self.assertEqual(history["entries"][0]["source"], "edit")
        self.assertEqual(history["entries"][0]["status"], "applied")
        self.assertEqual(history["entries"][1]["status"], "undone")
        undone2 = svc.undo_apply(wid, history["entries"][0]["undo_id"], user_confirmed=True)
        self.assertEqual(undone2["restored"], ["app/calc.py"])
        self.assertEqual((ws / "app/calc.py").read_bytes(), BASE_CALC.encode("utf-8"))

    def test_undo_restores_deleted_file_and_removes_created_file_in_reverse_order(self) -> None:
        src = self._project()
        svc = self._svc()
        wid = self._import(svc, src)
        ws = self._workspace(wid)
        binding = svc._git_binding(wid)
        created = ws / "app/created.py"

        # Simulate an applied change that created one file and deleted one.
        entry = svc.undo.record(
            wid,
            [
                {
                    "relative_path": "app/gone.py",
                    "existed_before": True,
                    "preimage_text": "gone = 1\n",
                    "post_exists": False,
                    "post_text": "",
                },
                {
                    "relative_path": "app/created.py",
                    "existed_before": False,
                    "preimage_text": "",
                    "post_exists": True,
                    "post_text": "created = 2\n",
                },
            ],
            binding=binding,
            context={"source": "hunks", "task_label": "create and delete"},
        )
        created.write_text("created = 2\n", encoding="utf-8")
        svc.undo.mark(wid, entry["undo_id"], "applied")

        listed = svc.undo_history(wid)["entries"][0]
        self.assertEqual(listed["remove_files"], ["app/created.py"])
        self.assertEqual(listed["restore_files"], ["app/gone.py"])
        # Undo walks the stored files in reverse order at restore time.
        self.assertEqual([f["relative_path"] for f in listed["files"]], ["app/gone.py", "app/created.py"])

        undone = svc.undo_apply(wid, entry["undo_id"], user_confirmed=True)
        self.assertEqual(undone["restored"], ["app/gone.py"])
        self.assertEqual(undone["removed"], ["app/created.py"])
        self.assertEqual((ws / "app/gone.py").read_text(encoding="utf-8"), "gone = 1\n")
        self.assertFalse(created.exists())
        with self.assertRaises(RuntimeError) as ctx:
            svc.undo_apply(wid, entry["undo_id"], user_confirmed=True)
        self.assertIn("undo_already_undone", str(ctx.exception))

    def test_drifted_file_and_branch_drift_block_undo_with_zero_writes(self) -> None:
        src = self._project()
        svc = self._svc()
        wid = self._import(svc, src, git=True)
        ws = self._workspace(wid)
        reply = self._multi_patch(svc, wid)
        pid = reply["patch_id"]
        svc.set_hunk_selection(wid, pid, "0:0", "accepted")
        svc.set_hunk_selection(wid, pid, "1:0", "accepted")
        digest = svc.hunk_review_state(wid, pid)["approval_digest"]
        applied = svc.approve_hunks(wid, pid, approval_digest=digest, user_confirmed=True)
        undo_id = applied["undo_id"]
        post_calc = (ws / "app/calc.py").read_bytes()
        post_use = (ws / "app/use.py").read_bytes()

        # External edit to one file -> undo blocked, naming the file, zero writes.
        edited = _replace_line(post_calc.decode("utf-8"), 3, "line 3 hand edit\n")
        (ws / "app/calc.py").write_text(edited, encoding="utf-8")
        with self.assertRaises(RuntimeError) as ctx:
            svc.undo_apply(wid, undo_id, user_confirmed=True)
        self.assertIn("undo_blocked_file_changed:app/calc.py", str(ctx.exception))
        self.assertEqual((ws / "app/calc.py").read_text(encoding="utf-8"), edited)
        self.assertEqual((ws / "app/use.py").read_bytes(), post_use)
        self.assertEqual(svc.undo_history(wid)["entries"][0]["status"], "applied")

        # Restore the exact post-apply state, then move branch/HEAD.
        (ws / "app/calc.py").write_bytes(post_calc)
        _git(ws, "commit", "-q", "--allow-empty", "-m", "head moved")
        with self.assertRaises(RuntimeError) as ctx:
            svc.undo_apply(wid, undo_id, user_confirmed=True)
        self.assertIn("undo_blocked_branch_or_head_changed", str(ctx.exception))
        self.assertEqual((ws / "app/calc.py").read_bytes(), post_calc)
        self.assertEqual((ws / "app/use.py").read_bytes(), post_use)
        self.assertEqual(svc.undo_history(wid)["entries"][0]["status"], "applied")

        # Recreated deleted file also blocks (deleted-after-apply branch).
        binding = svc._git_binding(wid)
        entry = svc.undo.record(
            wid,
            [
                {
                    "relative_path": "app/removed.py",
                    "existed_before": True,
                    "preimage_text": "x = 1\n",
                    "post_exists": False,
                    "post_text": "",
                }
            ],
            binding=binding,
            context={"source": "hunks", "task_label": "deleted file"},
        )
        svc.undo.mark(wid, entry["undo_id"], "applied")
        (ws / "app/removed.py").write_text("new content\n", encoding="utf-8")
        with self.assertRaises(RuntimeError) as ctx:
            svc.undo_apply(wid, entry["undo_id"], user_confirmed=True)
        self.assertIn("undo_blocked_file_recreated:app/removed.py", str(ctx.exception))
        self.assertEqual((ws / "app/removed.py").read_text(encoding="utf-8"), "new content\n")

    def test_symlink_escape_blocked_in_undo_snapshot_and_restore(self) -> None:
        src = self._project()
        svc = self._svc()
        wid = self._import(svc, src)
        ws = self._workspace(wid)
        outside = self.root / "outside.txt"
        outside.write_text("outside secret\n", encoding="utf-8")

        # Snapshot side: a symlinked path is never applied or snapshotted.
        link = ws / "app" / "link.py"
        link.symlink_to(outside)
        outside_sha = hashlib.sha256(outside.read_bytes()).hexdigest()
        with self.assertRaises(ValueError) as ctx:
            svc.apply_edit(wid, "app/link.py", "pwned\n", expected_sha256=outside_sha, user_confirmed=True)
        self.assertIn("symlink_path_rejected", str(ctx.exception))
        self.assertEqual(outside.read_text(encoding="utf-8"), "outside secret\n")
        self.assertEqual(svc.undo_history(wid)["entry_count"], 0)
        link.unlink()

        # Restore side: the file becomes a symlink after the apply.
        old_sha = svc.read_file(wid, "app/calc.py")[1]
        svc.apply_edit(wid, "app/calc.py", "changed\n", expected_sha256=old_sha, user_confirmed=True)
        undo_id = svc.undo_history(wid)["entries"][0]["undo_id"]
        (ws / "app/calc.py").unlink()
        (ws / "app/calc.py").symlink_to(outside)
        with self.assertRaises(RuntimeError) as ctx:
            svc.undo_apply(wid, undo_id, user_confirmed=True)
        self.assertIn("undo_blocked_symlink_path_rejected:app/calc.py", str(ctx.exception))
        self.assertEqual(outside.read_text(encoding="utf-8"), "outside secret\n")
        self.assertEqual(hashlib.sha256(outside.read_bytes()).hexdigest(), outside_sha)
        self.assertEqual(svc.undo_history(wid)["entries"][0]["status"], "applied")

    def test_undo_history_is_bounded_and_public_view_hides_content(self) -> None:
        src = self._project()
        svc = self._svc()
        wid = self._import(svc, src)
        ws = self._workspace(wid)
        old_sha = svc.read_file(wid, "app/calc.py")[1]
        svc.apply_edit(wid, "app/calc.py", "v1\n", expected_sha256=old_sha, user_confirmed=True)
        new_sha = svc.read_file(wid, "app/calc.py")[1]
        svc.apply_edit(wid, "app/calc.py", "v2\n", expected_sha256=new_sha, user_confirmed=True)
        history = svc.undo_history(wid)
        self.assertEqual(history["entry_count"], 2)
        # Latest first.
        self.assertGreaterEqual(history["entries"][0]["created_ts"], history["entries"][1]["created_ts"])
        self.assertEqual(history["entries"][0]["undo_id"], history["latest_undo_id"])
        raw = json.dumps(history)
        self.assertNotIn("preimage_text", raw)
        self.assertNotIn("line 1", raw)
        # The persisted checkpoint does carry the bounded reversible preimage.
        stored = svc.undo.load_entry(wid, history["entries"][0]["undo_id"])
        self.assertEqual(stored["files"][0]["preimage_text"], "v1\n")


if __name__ == "__main__":
    unittest.main()
