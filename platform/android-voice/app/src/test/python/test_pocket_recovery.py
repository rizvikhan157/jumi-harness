"""Long-task recovery acceptance tests (gap #7).

Crash at each phase boundary is simulated by raising ``RecoveryCrash`` from
the service's recovery fault hook (no cleanup runs), then a fresh
PocketRuntimeService instance over the same app-private directory proves what
the journal decides: pre-apply returns to preview with the stale rule,
mid-apply completes an all-or-nothing rollback, post-apply continues to the
test phase without reapplying, corrupt state fails closed, double resume
refuses, startup scan lists tasks without executing them, and retention only
prunes finished/expired journals.
"""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "main" / "python"))

from jumi_runtime.pocket_runtime.recovery import RecoveryCrash, RecoveryStore
from jumi_runtime.pocket_runtime.service import PocketRuntimeService

BASE_CALC = "".join(f"line {i}\n" for i in range(1, 21))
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
    (root / "README.md").write_text("# demo\nrecovery\n", encoding="utf-8")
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

    def fresh(self) -> PocketRuntimeService:
        """A brand new service over the same app-private directory (app restart)."""
        return PocketRuntimeService(self.workspaces)

    def crash_at(self, target: str) -> None:
        def hook(stage: str) -> None:
            if stage == target:
                raise RecoveryCrash(stage)

        self.svc._recovery_fault_hook = hook

    def edit_and_apply(self, svc: PocketRuntimeService, rel: str, content: str) -> None:
        old_sha, _new_sha, _diff = svc.preview_edit(self.wid, rel, content)
        svc.apply_edit(self.wid, rel, content, expected_sha256=old_sha, user_confirmed=True)

    def only_task(self, svc: PocketRuntimeService) -> dict:
        scan = svc.recovery_scan()
        self.assertEqual(len(scan["tasks"]), 1, scan)
        return scan["tasks"][0]

    def multi_patch(self, svc: PocketRuntimeService) -> dict:
        draft_calc = _replace_line(BASE_CALC, 3, "line 3 changed\n")
        draft_use = BASE_USE + "\ndef eight(value):\n    return quadruple(value)\n"
        proposed = svc.propose_file_operations(
            self.wid,
            [
                {"operation": "edit", "relative_path": "app/calc.py", "replacement": draft_calc},
                {"operation": "edit", "relative_path": "app/use.py", "replacement": draft_use},
            ],
        )
        return {"patch_id": proposed["patch_id"], "calc": draft_calc, "use": draft_use}


class TestStartupScan(_Base):
    def test_startup_scan_lists_tasks_without_auto_executing(self) -> None:
        self.crash_at("post_apply")
        with self.assertRaises(RecoveryCrash):
            self.edit_and_apply(self.svc, "app/calc.py", _replace_line(BASE_CALC, 2, "line 2 new\n"))
        before = {p.relative_to(self.ws).as_posix(): p.read_bytes() for p in self.ws.rglob("*") if p.is_file()}

        svc2 = self.fresh()
        scan = svc2.recovery_scan()
        self.assertEqual(scan["auto_resumed"], 0)
        self.assertEqual(len(scan["tasks"]), 1)
        task = scan["tasks"][0]
        self.assertEqual(task["kind"], "edit_apply")
        self.assertEqual(task["phase"], "post_apply")
        self.assertEqual(task["status"], "active")
        self.assertTrue(task["resumable"])
        self.assertEqual(task["workspace_id"], self.wid)
        self.assertEqual(task["op_count"], 1)
        # Listing never executes: bytes untouched, no lock taken, resume_count 0.
        after = {p.relative_to(self.ws).as_posix(): p.read_bytes() for p in self.ws.rglob("*") if p.is_file()}
        self.assertEqual(before, after)
        self.assertFalse(svc2.recovery.has_lock(task["task_id"]))
        self.assertEqual(svc2.recovery.load(task["task_id"])["resume_count"], 0)
        self.assertEqual(scan["resumable"][0]["task_id"], task["task_id"])


class TestPreApplyResume(_Base):
    def test_pre_apply_crash_resumes_to_preview_with_reapproval(self) -> None:
        before = (self.ws / "app" / "calc.py").read_bytes()
        self.crash_at("pre_apply")
        with self.assertRaises(RecoveryCrash):
            self.edit_and_apply(self.svc, "app/calc.py", _replace_line(BASE_CALC, 2, "line 2 new\n"))
        self.assertEqual((self.ws / "app" / "calc.py").read_bytes(), before)

        svc2 = self.fresh()
        task = self.only_task(svc2)
        self.assertEqual(task["phase"], "pre_apply")
        with self.assertRaises(PermissionError):
            svc2.recovery_resume(task["task_id"], user_confirmed=False)
        resumed = svc2.recovery_resume(task["task_id"], user_confirmed=True)
        self.assertEqual(resumed["status"], "returned_to_preview")
        self.assertTrue(resumed["resumed"])
        self.assertTrue(resumed["reapproval_required"])
        self.assertFalse(resumed["applied"])
        self.assertTrue(resumed["undo_id"])
        # Returning to preview never writes.
        self.assertEqual((self.ws / "app" / "calc.py").read_bytes(), before)
        self.assertFalse(svc2.recovery.has_lock(task["task_id"]))
        self.assertEqual(svc2.recovery.load(task["task_id"])["resume_count"], 1)

    def test_pre_apply_resume_applies_stale_rule(self) -> None:
        self.crash_at("pre_apply")
        with self.assertRaises(RecoveryCrash):
            self.edit_and_apply(self.svc, "README.md", "# demo\npre-apply crash\n")
        # The file changes on disk after the crash: approval binding is stale.
        (self.ws / "README.md").write_text("# demo\nexternal edit\n", encoding="utf-8")
        external = (self.ws / "README.md").read_bytes()
        svc2 = self.fresh()
        task = self.only_task(svc2)
        resumed = svc2.recovery_resume(task["task_id"], user_confirmed=True)
        self.assertEqual(resumed["status"], "needs_reapproval")
        self.assertEqual(resumed["reason"], "stale_approval")
        self.assertFalse(resumed["resumed"])
        self.assertFalse(resumed["applied"])
        self.assertEqual(resumed["mismatched"][0]["relative_path"], "README.md")
        self.assertEqual((self.ws / "README.md").read_bytes(), external)


class TestMidApplyRollback(_Base):
    def test_mid_apply_crash_completes_all_or_nothing_rollback(self) -> None:
        calc_before = (self.ws / "app" / "calc.py").read_bytes()
        use_before = (self.ws / "app" / "use.py").read_bytes()
        patch = self.multi_patch(self.svc)
        self.crash_at("mid_apply_replaced:0")
        with self.assertRaises(RecoveryCrash):
            self.svc.approve_patch(self.wid, patch["patch_id"], user_confirmed=True)
        # Simulated kill left a half-applied state: first file new, second old.
        self.assertEqual((self.ws / "app" / "calc.py").read_text(encoding="utf-8"), patch["calc"])
        self.assertEqual((self.ws / "app" / "use.py").read_bytes(), use_before)

        svc2 = self.fresh()
        task = self.only_task(svc2)
        self.assertEqual(task["phase"], "mid_apply")
        self.assertEqual(task["op_count"], 2)
        resumed = svc2.recovery_resume(task["task_id"], user_confirmed=True)
        self.assertEqual(resumed["status"], "rolled_back")
        self.assertTrue(resumed["resumed"])
        self.assertEqual(resumed["restored"], ["app/calc.py"])
        self.assertEqual(resumed["already_old"], ["app/use.py"])
        # All-or-nothing: every byte is back to the pre-apply content.
        self.assertEqual((self.ws / "app" / "calc.py").read_bytes(), calc_before)
        self.assertEqual((self.ws / "app" / "use.py").read_bytes(), use_before)
        self.assertEqual(svc2.recovery.load(task["task_id"])["status"], "cancelled")
        self.assertEqual(svc2.undo.load_entry(self.wid, resumed["undo_id"])["status"], "aborted")
        # Resuming the finished task again refuses honestly.
        again = svc2.recovery_resume(task["task_id"], user_confirmed=True)
        self.assertEqual(again["status"], "refused")
        self.assertEqual(again["reason"], "task_already_finished")


class TestPostApplyResume(_Base):
    def test_post_apply_crash_continues_to_test_without_reapplying(self) -> None:
        self.crash_at("post_apply")
        with self.assertRaises(RecoveryCrash):
            self.edit_and_apply(self.svc, "app/calc.py", _replace_line(BASE_CALC, 4, "line 4 new\n"))
        after_apply = (self.ws / "app" / "calc.py").read_bytes()
        calc_mtime = (self.ws / "app" / "calc.py").stat().st_mtime_ns
        use_mtime = (self.ws / "app" / "use.py").stat().st_mtime_ns

        svc2 = self.fresh()
        task = self.only_task(svc2)
        self.assertEqual(task["phase"], "post_apply")
        resumed = svc2.recovery_resume(task["task_id"], user_confirmed=True)
        self.assertEqual(resumed["status"], "continue_to_test")
        self.assertEqual(resumed["phase"], "pre_test")
        self.assertTrue(resumed["resumed"])
        self.assertEqual(resumed["reapplied"], 0)
        self.assertEqual(resumed["operation_count"], 1)
        self.assertEqual(resumed["skipped_operations"], 1)
        self.assertTrue(resumed["bytes_unchanged"])
        # Idempotency: no reapply, bytes and mtimes untouched.
        self.assertEqual((self.ws / "app" / "calc.py").read_bytes(), after_apply)
        self.assertEqual((self.ws / "app" / "calc.py").stat().st_mtime_ns, calc_mtime)
        self.assertEqual((self.ws / "app" / "use.py").stat().st_mtime_ns, use_mtime)
        self.assertEqual(svc2.recovery.load(task["task_id"])["phase"], "pre_test")
        # A second resume from pre_test is still a no-reapply continue.
        again = svc2.recovery_resume(task["task_id"], user_confirmed=True)
        self.assertEqual(again["status"], "continue_to_test")
        self.assertEqual(again["reapplied"], 0)
        self.assertEqual(svc2.recovery.load(task["task_id"])["resume_count"], 2)


class TestFailClosed(_Base):
    def _make_task(self) -> str:
        self.crash_at("pre_apply")
        with self.assertRaises(RecoveryCrash):
            self.edit_and_apply(self.svc, "README.md", "# demo\ncrash\n")
        return self.only_task(self.svc)["task_id"]

    def _task_file(self, task_id: str) -> Path:
        return self.workspaces / "_state" / "recovery" / f"{task_id}.json"

    def test_corrupt_truncated_and_checksum_mismatch_fail_closed(self) -> None:
        task_id = self._make_task()
        path = self._task_file(task_id)
        svc2 = self.fresh()
        readme_before = (self.ws / "README.md").read_bytes()

        # 1. Truncated JSON.
        raw = path.read_text(encoding="utf-8")
        path.write_text(raw[: len(raw) // 2], encoding="utf-8")
        scan = svc2.recovery_scan()
        self.assertTrue(scan["tasks"][0]["unavailable"])
        self.assertFalse(scan["tasks"][0]["resumable"])
        out = svc2.recovery_resume(task_id, user_confirmed=True)
        self.assertEqual(out["status"], "unavailable")
        self.assertEqual(out["reason"], "recovery_unavailable")
        self.assertFalse(out["resumed"])
        self.assertEqual((self.ws / "README.md").read_bytes(), readme_before)
        self.assertTrue(path.exists(), "corrupt state is never silently deleted")

        # 2. Checksum mismatch (valid JSON, tampered phase).
        record = json.loads(raw)
        record["phase"] = "post_apply"
        path.write_text(json.dumps(record), encoding="utf-8")
        out2 = svc2.recovery_resume(task_id, user_confirmed=True)
        self.assertEqual(out2["status"], "unavailable")
        self.assertEqual(out2["detail"], "checksum_mismatch")
        self.assertEqual((self.ws / "README.md").read_bytes(), readme_before)

        # 3. Schema version change fails closed too.
        record = json.loads(raw)
        record["schema"] = 999
        path.write_text(json.dumps(record), encoding="utf-8")
        out3 = svc2.recovery_resume(task_id, user_confirmed=True)
        self.assertEqual(out3["status"], "unavailable")
        self.assertEqual(out3["detail"], "schema_unsupported")

    def test_double_concurrent_resume_refused(self) -> None:
        task_id = self._make_task()
        svc2 = self.fresh()
        self.assertTrue(svc2.recovery.acquire_lock(task_id))
        blocked = svc2.recovery_resume(task_id, user_confirmed=True)
        self.assertEqual(blocked["status"], "refused")
        self.assertEqual(blocked["reason"], "resume_in_progress")
        self.assertFalse(blocked["resumed"])
        svc2.recovery.release_lock(task_id)
        ok = svc2.recovery_resume(task_id, user_confirmed=True)
        self.assertEqual(ok["status"], "returned_to_preview")
        self.assertFalse(svc2.recovery.has_lock(task_id))

    def test_resume_of_completed_and_cancelled_tasks_refuses(self) -> None:
        task_id = self._make_task()
        svc2 = self.fresh()
        svc2.recovery.update(task_id, error="last failure text")
        scan = self.only_task(svc2)
        self.assertEqual(scan["last_error"], "last failure text")
        svc2.recovery.finish(task_id, "completed", detail={"done": True})
        done = svc2.recovery_resume(task_id, user_confirmed=True)
        self.assertEqual(done["status"], "refused")
        self.assertEqual(done["reason"], "task_already_finished")
        svc2.recovery.finish(task_id, "cancelled")
        cancelled = svc2.recovery_resume(task_id, user_confirmed=True)
        self.assertEqual(cancelled["status"], "refused")
        self.assertEqual(cancelled["reason"], "task_already_finished")


class TestRetention(_Base):
    def test_prune_only_finished_expired_oldest_first_never_active(self) -> None:
        store = self.svc.recovery
        # Capacity: 2 active + 3 finished with max_tasks=3 → oldest finished pruned, active kept.
        for name in ("aaa11111", "bbb22222"):
            store.write_task(kind="test", task_id=name, workspace_id=self.wid, phase="pre_apply")
        for index, name in enumerate(("fin00001", "fin00002", "fin00003")):
            store.write_task(
                kind="test", task_id=name, workspace_id=self.wid, phase="post_apply", status="completed"
            )
            finished = store.load(name)
            finished["updated_ts"] = 100.0 + index  # oldest first: fin00001, fin00002, fin00003
            # Re-seal the tampered timestamp through the public writer path:
            store._write_atomic(store._path(name), json.dumps({**finished, "checksum": store_checksum(finished)}))
        capped = RecoveryStore(store.root, max_tasks=3, max_age_seconds=10 ** 9)
        result = capped.prune(now=200.0)
        self.assertEqual(result["kept_active"], ["aaa11111", "bbb22222"])
        self.assertEqual(result["active_count"], 2)
        self.assertTrue(result["capacity_flag"])
        self.assertIn("max_tasks_cap", result["flags"])
        self.assertEqual(sorted(result["pruned"]), ["fin00001", "fin00002"])
        self.assertFalse(result["truncated"])
        self.assertTrue((store.root / "aaa11111.json").exists())
        self.assertTrue((store.root / "fin00003.json").exists())
        self.assertFalse((store.root / "fin00001.json").exists())

        # Age cap: expired finished journal is pruned; active old task is never pruned.
        aged = RecoveryStore(store.root, max_tasks=100, max_age_seconds=50.0)
        result2 = aged.prune(now=200.0)
        self.assertEqual(result2["kept_active"], ["aaa11111", "bbb22222"])
        self.assertTrue(result2["expired_flag"])
        self.assertIn("age_cap", result2["flags"])
        self.assertIn("fin00003", result2["pruned"])
        self.assertTrue((store.root / "aaa11111.json").exists())
        self.assertTrue((store.root / "bbb22222.json").exists())


def store_checksum(record: dict) -> str:
    body = {k: v for k, v in record.items() if k != "checksum"}
    return hashlib.sha256(
        json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    ).hexdigest()


class TestSecretFreeAndBridge(_Base):
    def test_recovery_state_is_secret_free(self) -> None:
        secret = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
        old_sha, _new_sha, _diff = self.svc.preview_edit(
            self.wid, "README.md", f"# demo\nTOKEN={secret}\n"
        )
        self.crash_at("post_apply")
        with self.assertRaises(RecoveryCrash):
            self.svc.apply_edits(
                self.wid,
                [
                    {
                        "relative_path": "README.md",
                        "replacement": f"# demo\nTOKEN={secret}\n",
                        "expected_sha256": old_sha,
                    }
                ],
                user_confirmed=True,
                context={
                    "source": "edit",
                    "task_label": f"label {secret} secret",
                    "patch_id": "abcdef1234567890",
                },
            )
        task = self.only_task(self.svc)
        raw = (self.workspaces / "_state" / "recovery" / f"{task['task_id']}.json").read_text(encoding="utf-8")
        self.assertNotIn(secret, raw)
        self.assertNotIn("ghp_", raw)
        # No file content (pre-image bytes) is stored in the recovery record.
        self.assertNotIn("TOKEN=", raw)
        self.assertNotIn("\nline 1", raw)
        record = json.loads(raw)
        self.assertEqual(record["ops"][0]["relative_path"], "README.md")
        self.assertTrue(record["ops"][0]["new_sha256"])

    def test_bridge_scan_and_gated_resume_and_build_retry_records(self) -> None:
        from jumi_runtime import android_bridge as bridge

        ok = bridge.configure_storage(
            str(self.root / "memory.db"), str(self.root / "vault.db"), "local", 500
        )
        self.assertTrue(ok)
        try:
            bridge._ensure_hub().pocket = self.svc
            empty = bridge.pocket_recovery_scan()
            self.assertTrue(empty["ok"], empty)
            self.assertEqual(empty["status"], "none")
            self.assertEqual(empty["file_content"], "No resumable tasks recorded")

            self.crash_at("pre_apply")
            with self.assertRaises(RecoveryCrash):
                self.edit_and_apply(self.svc, "README.md", "# demo\nbridge crash\n")
            svc2 = self.fresh()
            bridge._ensure_hub().pocket = svc2
            listed = bridge.pocket_recovery_scan()
            self.assertTrue(listed["ok"], listed)
            self.assertEqual(listed["status"], "listed")
            tasks = json.loads(listed["files_json"])
            self.assertEqual(tasks[0]["phase"], "pre_apply")
            task_id = tasks[0]["task_id"]

            denied = bridge.pocket_recovery_resume(task_id, False)
            self.assertFalse(denied["ok"])
            self.assertEqual(denied["reason"], "explicit_resume_confirmation_required")
            done = bridge.pocket_recovery_resume(task_id, True)
            self.assertTrue(done["ok"], done)
            self.assertEqual(done["status"], "returned_to_preview")
            self.assertEqual(done["resume_action"], "returned_to_preview")

            # Failed build run is journaled as a resumable build_retry task.
            failed_run = {
                "run_id": "abcdef1234567890",
                "workspace_id": self.wid,
                "status": "failed",
                "tasks": ["unit_tests"],
                "failed_tasks": ["unit_tests"],
            }
            self.svc._register_build_recovery(failed_run, "unit_tests")
            scan = svc2.recovery_scan()
            build_tasks = [t for t in scan["tasks"] if t["kind"] == "build_retry"]
            self.assertEqual(len(build_tasks), 1)
            self.assertEqual(build_tasks[0]["phase"], "pre_test")
            self.assertEqual(build_tasks[0]["detail"]["failed_tasks"], ["unit_tests"])
            resumed = svc2.recovery_resume(build_tasks[0]["task_id"], user_confirmed=True)
            self.assertEqual(resumed["status"], "continue_to_test")
            # A passing retry finishes the failed run's journal.
            passed_retry = {
                "run_id": "abcdef1234567891",
                "workspace_id": self.wid,
                "status": "passed",
                "tasks": ["unit_tests"],
                "failed_tasks": [],
            }
            svc2._register_build_recovery(passed_retry, retry_of="abcdef1234567890")
            self.assertEqual(svc2.recovery.load("abcdef1234567890")["status"], "completed")
            self.assertTrue(svc2.recovery.load("abcdef1234567890")["detail"]["retried_passed"])
        finally:
            try:
                bridge.close_storage()
            except Exception:  # noqa: BLE001
                pass


if __name__ == "__main__":
    unittest.main()
