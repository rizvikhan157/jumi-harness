"""Phone IDE acceptance tests (gap #5): editor open/jump, diagnostic tap
mapping, stale-editor save refusal, read-only caps, chunk approval through the
#2 patch gate and IDE undo restoring exact prior bytes.

Temp fixtures only; no network, no device proof claimed.
"""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "main" / "python"))

from jumi_runtime.pocket_runtime import ide as ide_view
from jumi_runtime.pocket_runtime.service import PocketRuntimeService

BASE_CALC = "".join(f"line {i}\n" for i in range(1, 31))
BASE_USE = "from app.calc import double\n\n\ndef quadruple(value):\n    return double(double(value))\n"


def _replace_line(text: str, number: int, new_line: str) -> str:
    lines = text.splitlines(keepends=True)
    lines[number - 1] = new_line
    return "".join(lines)


def _project(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "app").mkdir(parents=True, exist_ok=True)
    (root / "app" / "__init__.py").write_text("", encoding="utf-8")
    (root / "app" / "calc.py").write_text(BASE_CALC, encoding="utf-8")
    (root / "app" / "use.py").write_text(BASE_USE, encoding="utf-8")
    (root / "README.md").write_text("# demo\nphone ide\n", encoding="utf-8")
    return root


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.workspaces = self.root / "workspaces"
        self.svc = PocketRuntimeService(self.workspaces)
        self.wid = self.svc.submit_local_snapshot(
            _project(self.root / "src"), source_label="fixture"
        ).workspace_id
        self.ws = self.workspaces / self.wid

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _sha(self, rel: str) -> str:
        return hashlib.sha256((self.ws / rel).read_bytes()).hexdigest()

    def _patch_files(self) -> list[str]:
        root = self.workspaces / "_state" / "patches"
        return sorted(str(p) for p in root.rglob("*") if p.is_file()) if root.is_dir() else []


class TestEditorOpenAndJump(_Base):
    def test_open_and_jump_to_exact_line(self) -> None:
        view = self.svc.ide_open(self.wid, "app/calc.py")
        self.assertTrue(view["exists"])
        self.assertTrue(view["editable"])
        self.assertFalse(view["read_only"])
        self.assertEqual(view["cap_reason"], "")
        self.assertFalse(view["truncated"])
        self.assertEqual(view["content"], BASE_CALC)
        self.assertEqual(view["sha256"], self._sha("app/calc.py"))
        self.assertEqual(view["line_count"], 30)

        # Search results land on exact file + line.
        page = self.svc.search_code(self.wid, "line 17")
        hit = next(m for m in page["matches"] if m["path"] == "app/calc.py")
        self.assertEqual(hit["line"], 17)

        # Jump target maps the match to the opened file, clamped to real lines.
        target = ide_view.location_view(hit["path"], hit["line"])
        self.assertEqual(target, {"relative_path": "app/calc.py", "line": 17, "column": 0})
        self.assertEqual(ide_view.clamp_line(hit["line"], view["line_count"]), 17)
        self.assertEqual(ide_view.clamp_line(999, view["line_count"]), 30)
        self.assertEqual(ide_view.clamp_line(0, view["line_count"]), 1)
        # The text on that exact line is what the editor highlights.
        self.assertEqual(view["content"].splitlines()[target["line"] - 1], "line 17")

        # Definition lookup also returns a file + line target.
        defs = self.svc.lookup_definitions(self.wid, "quadruple")
        loc = defs.get("candidates") or []
        self.assertTrue(loc, defs)
        self.assertEqual(loc[0].get("path"), "app/use.py")
        self.assertEqual(loc[0].get("line"), 4)


class TestDiagnostics(_Base):
    def test_no_recorded_run_is_honest(self) -> None:
        diag = self.svc.ide_diagnostics(self.wid)
        self.assertEqual(diag["status"], "none")
        self.assertFalse(diag["has_run"])
        self.assertEqual(diag["records"], [])
        self.assertEqual(diag["message"], ide_view.NO_DIAGNOSTICS_TEXT)

    def test_diagnostic_tap_maps_to_file_line(self) -> None:
        record = {
            "run_id": "abcdef1234567890",
            "workspace_id": self.wid,
            "created_ts": 10.0,
            "status": "failed",
            "results": [
                {
                    "task": "unit_tests",
                    "diagnostics": [
                        {
                            "path": str(self.ws / "app" / "calc.py"),
                            "line": 17,
                            "column": 4,
                            "message": "AssertionError: expected 34",
                            "source": "test",
                        }
                    ],
                }
            ],
        }
        self.svc._save_build_record(record)
        diag = self.svc.ide_diagnostics(self.wid)
        self.assertTrue(diag["has_run"])
        self.assertEqual(diag["status"], "listed")
        row = diag["records"][0]
        self.assertEqual(row["path"], "app/calc.py")
        self.assertEqual(row["line"], 17)
        self.assertEqual(row["severity"], "error")
        self.assertIn("AssertionError", row["message"])
        # Tap-to-jump: open the file and land on the diagnostic's exact line.
        view = self.svc.ide_open(self.wid, row["path"])
        landed = ide_view.clamp_line(row["line"], view["line_count"])
        self.assertEqual(landed, 17)
        self.assertEqual(view["content"].splitlines()[landed - 1], "line 17")

        # A recorded run with zero diagnostics is reported honestly (not zero errors).
        record2 = {
            "run_id": "abcdef1234567891",
            "workspace_id": self.wid,
            "created_ts": 20.0,
            "status": "passed",
            "results": [{"task": "unit_tests", "diagnostics": []}],
        }
        self.svc._save_build_record(record2)
        diag2 = self.svc.ide_diagnostics(self.wid)
        self.assertEqual(diag2["status"], "empty")
        self.assertEqual(diag2["records"], [])
        self.assertEqual(diag2["message"], "Last recorded run had no diagnostics")


class TestStaleSaveRefusal(_Base):
    def test_stale_editor_save_refused_with_zero_writes(self) -> None:
        view = self.svc.ide_open(self.wid, "app/calc.py")
        stale_base = view["sha256"]
        external = BASE_CALC + "external edit on disk\n"
        (self.ws / "app" / "calc.py").write_text(external, encoding="utf-8")
        before_bytes = (self.ws / "app" / "calc.py").read_bytes()
        before_patches = self._patch_files()

        draft = _replace_line(BASE_CALC, 5, "line 5 draft\n")
        result = self.svc.ide_save_preview(self.wid, "app/calc.py", draft, stale_base)
        self.assertEqual(result["status"], "conflict")
        self.assertEqual(result["reason"], "editor_stale_disk_changed")
        self.assertTrue(result["zero_writes"])
        self.assertEqual(result["patch_id"], "")
        self.assertEqual(result["disk_sha256"], hashlib.sha256(external.encode("utf-8")).hexdigest())
        self.assertEqual((self.ws / "app" / "calc.py").read_bytes(), before_bytes)
        self.assertEqual(self._patch_files(), before_patches)

    def test_save_previews_through_gate_and_applies_only_on_approval(self) -> None:
        view = self.svc.ide_open(self.wid, "app/calc.py")
        draft = _replace_line(BASE_CALC, 5, "line 5 saved via gate\n")
        before_bytes = (self.ws / "app" / "calc.py").read_bytes()
        result = self.svc.ide_save_preview(self.wid, "app/calc.py", draft, view["sha256"])
        self.assertEqual(result["status"], "preview")
        self.assertTrue(result["patch_id"])
        self.assertIn("+line 5 saved via gate", result["diff"])
        self.assertTrue(result["hunk_digest"])
        # Preview stage writes nothing.
        self.assertEqual((self.ws / "app" / "calc.py").read_bytes(), before_bytes)

        with self.assertRaises(PermissionError):
            self.svc.approve_patch(self.wid, result["patch_id"], user_confirmed=False)
        self.assertEqual((self.ws / "app" / "calc.py").read_bytes(), before_bytes)

        applied = self.svc.approve_patch(self.wid, result["patch_id"], user_confirmed=True)
        self.assertIn(applied["status"], ("applied", "ok", "approved"), applied)
        self.assertEqual((self.ws / "app" / "calc.py").read_text(encoding="utf-8"), draft)


class TestReadOnlyCaps(_Base):
    def test_oversize_file_is_read_only_with_explicit_cap(self) -> None:
        big = ("0123456789abcdef" * 64 + "\n") * 520  # > 512 KiB
        (self.ws / "big.txt").write_text(big, encoding="utf-8")
        self.assertGreater(len(big.encode("utf-8")), ide_view.EDITOR_MAX_BYTES)
        view = self.svc.ide_open(self.wid, "big.txt")
        self.assertFalse(view["editable"])
        self.assertTrue(view["read_only"])
        self.assertEqual(view["cap_reason"], "oversize")
        self.assertTrue(view["truncated"])
        self.assertLessEqual(len(view["content"].encode("utf-8")), ide_view.READ_ONLY_PREVIEW_BYTES)
        self.assertEqual(view["sha256"], hashlib.sha256(big.encode("utf-8")).hexdigest())
        self.assertEqual(view["size"], len(big.encode("utf-8")))
        # A save against a read-only oversize file is refused with zero writes.
        result = self.svc.ide_save_preview(self.wid, "big.txt", "small", view["sha256"])
        self.assertEqual(result["status"], "refused")
        self.assertEqual(result["reason"], "editor_read_only_file")
        self.assertEqual((self.ws / "big.txt").read_text(encoding="utf-8"), big)

    def test_binary_file_is_read_only_with_explicit_cap(self) -> None:
        raw = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + bytes(range(64))
        (self.ws / "logo.png").write_bytes(raw)
        view = self.svc.ide_open(self.wid, "logo.png")
        self.assertFalse(view["editable"])
        self.assertTrue(view["binary"])
        self.assertTrue(view["read_only"])
        self.assertEqual(view["cap_reason"], "binary")
        self.assertTrue(view["truncated"])
        self.assertEqual(view["content"], "")
        self.assertEqual(view["sha256"], hashlib.sha256(raw).hexdigest())
        result = self.svc.ide_save_preview(self.wid, "logo.png", "text", view["sha256"])
        self.assertEqual(result["status"], "refused")
        self.assertEqual(result["reason"], "editor_read_only_file")
        self.assertEqual((self.ws / "logo.png").read_bytes(), raw)


class TestChunkApprovalAndUndo(_Base):
    def test_chunk_approval_applies_only_approved_content_and_undo_restores_bytes(self) -> None:
        view = self.svc.ide_open(self.wid, "app/calc.py")
        draft = _replace_line(_replace_line(BASE_CALC, 3, "line 3 changed\n"), 27, "line 27 changed\n")
        result = self.svc.ide_save_preview(self.wid, "app/calc.py", draft, view["sha256"])
        self.assertEqual(result["status"], "preview")
        self.assertEqual(len(result["hunks"]), 2)
        pid = result["patch_id"]
        self.assertEqual((self.ws / "app" / "calc.py").read_text(encoding="utf-8"), BASE_CALC)

        self.svc.set_hunk_selection(self.wid, pid, "0:0", "accepted")
        self.svc.set_hunk_selection(self.wid, pid, "0:1", "rejected")
        state = self.svc.hunk_review_state(self.wid, pid)
        digest = state["approval_digest"]
        self.assertTrue(digest)

        with self.assertRaises(PermissionError):
            self.svc.approve_hunks(self.wid, pid, approval_digest=digest, user_confirmed=False)

        applied = self.svc.approve_hunks(self.wid, pid, approval_digest=digest, user_confirmed=True)
        self.assertEqual(applied["status"], "applied")
        self.assertTrue(applied["verified"])
        self.assertEqual(applied["applied_hunk_count"], 1)
        self.assertEqual(applied["skipped_hunk_count"], 1)
        expected = _replace_line(BASE_CALC, 3, "line 3 changed\n")
        self.assertEqual((self.ws / "app" / "calc.py").read_text(encoding="utf-8"), expected)
        self.assertNotIn("line 27 changed", (self.ws / "app" / "calc.py").read_text(encoding="utf-8"))

        entry = self.svc.undo_history(self.wid)["entries"][0]
        self.assertTrue(entry["can_undo"])
        with self.assertRaises(PermissionError):
            self.svc.undo_apply(self.wid, entry["undo_id"], user_confirmed=False)
        undone = self.svc.undo_apply(self.wid, entry["undo_id"], user_confirmed=True)
        self.assertEqual(undone["status"], "undone")
        self.assertEqual((self.ws / "app" / "calc.py").read_bytes(), BASE_CALC.encode("utf-8"))


    def test_tampered_binding_is_rejected_with_zero_writes(self) -> None:
        view = self.svc.ide_open(self.wid, "app/calc.py")
        draft = _replace_line(BASE_CALC, 7, "line 7 changed\n")
        result = self.svc.ide_save_preview(self.wid, "app/calc.py", draft, view["sha256"])
        self.assertEqual(result["status"], "preview")
        pid = result["patch_id"]
        self.svc.set_hunk_selection(self.wid, pid, "0:0", "accepted")
        before = (self.ws / "app" / "calc.py").read_bytes()
        with self.assertRaises(RuntimeError):
            self.svc.approve_hunks(self.wid, pid, approval_digest="0" * 64, user_confirmed=True)
        self.assertEqual((self.ws / "app" / "calc.py").read_bytes(), before)


class TestBridgeWiring(_Base):
    def test_bridge_ide_open_save_and_diagnostics(self) -> None:
        from jumi_runtime import android_bridge as bridge

        ok = bridge.configure_storage(
            str(self.root / "memory.db"), str(self.root / "vault.db"), "local", 500
        )
        self.assertTrue(ok)
        try:
            bridge._ensure_hub().pocket = self.svc

            opened = bridge.pocket_ide_open(self.wid, "app/calc.py")
            self.assertTrue(opened["ok"], opened)
            self.assertEqual(opened["status"], "editable")
            self.assertEqual(opened["file_sha256"], self._sha("app/calc.py"))
            self.assertEqual(opened["file_content"], BASE_CALC)
            meta = json.loads(opened["files_json"])
            self.assertEqual(meta["line_count"], 30)
            self.assertFalse(meta["read_only"])

            diag = bridge.pocket_ide_diagnostics(self.wid)
            self.assertTrue(diag["ok"], diag)
            self.assertEqual(diag["status"], "none")
            self.assertEqual(diag["file_content"], ide_view.NO_DIAGNOSTICS_TEXT)

            stale = bridge.pocket_ide_save_preview(
                self.wid, "app/calc.py", "changed\n", "f" * 64
            )
            self.assertTrue(stale["ok"], stale)
            self.assertEqual(stale["status"], "conflict")
            self.assertEqual(stale["reason"], "editor_stale_disk_changed")
            self.assertEqual(self._sha("app/calc.py"), opened["file_sha256"])

            preview = bridge.pocket_ide_save_preview(
                self.wid, "app/calc.py", _replace_line(BASE_CALC, 2, "line 2 bridge\n"),
                opened["file_sha256"],
            )
            self.assertEqual(preview["status"], "preview")
            self.assertTrue(preview["patch_id"])
            self.assertIn("+line 2 bridge", preview["diff_text"])
            hunks = json.loads(preview["hunk_state_json"])
            self.assertEqual(len(hunks["hunks"]), 1)
            self.assertTrue(hunks["hunk_digest"])
        finally:
            try:
                bridge.close_storage()
            except Exception:  # noqa: BLE001
                pass


if __name__ == "__main__":
    unittest.main()
