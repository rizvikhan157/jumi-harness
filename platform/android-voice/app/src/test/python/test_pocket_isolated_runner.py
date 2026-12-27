"""Tests for the isolated runner boundary (host/CI + Android isolatedProcess).

Covers the strict runner contract, disposable-copy execution, adversarial
payload containment (path traversal/symlink escape, absolute reads, environment
and secret reads, network connect, outside writes, subprocess/ctypes escape,
hang/timeout), diff-approval-only write-back, cleanup, kill/resume safety, the
honest per-platform support matrix, Android boundary routing and measurement.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "main" / "python"))

from jumi_runtime.pocket_runtime import (
    ANDROID_ISOLATION_LEVEL,
    ANDROID_UNAVAILABLE_REASON,
    HOST_ISOLATION_LEVEL,
    clear_android_isolated_runner,
    install_android_isolated_runner,
    isolation_report,
    validate_runner_request,
)
from jumi_runtime.pocket_runtime.isolated_runner import (
    LEGACY_ANDROID_BLOCK_REASON,
    execute_host_isolated,
    run_runner_contract_correctness,
)
from jumi_runtime.pocket_runtime.measure import (
    find_banned_claims,
    measure_runner_boundary,
    measure_test_job_duration,
)
from jumi_runtime.pocket_runtime.sandbox import ResourceLimits
from jumi_runtime.pocket_runtime.service import PocketRuntimeService

REPO_ROOT = Path(__file__).resolve().parents[6]


def _write(root: Path, files: dict[str, str]) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return root


def _python_project(root: Path, body: str | None = None) -> Path:
    if body is None:
        body = "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self):\n        self.assertTrue(True)\n"
    return _write(
        root,
        {
            "README.md": "original\n",
            "tests/__init__.py": "",
            "tests/test_ok.py": body,
        },
    )


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.workspaces = self.root / "workspaces"
        clear_android_isolated_runner()

    def tearDown(self) -> None:
        clear_android_isolated_runner()
        self._tmp.cleanup()

    def _svc(self) -> PocketRuntimeService:
        return PocketRuntimeService(self.workspaces)

    def _import_approved(self, svc: PocketRuntimeService, src: Path) -> tuple[str, Path]:
        card = svc.submit_local_snapshot(src, source_label="fixture")
        svc.approve_inspection(card.workspace_id, user_confirmed=True)
        return card.workspace_id, svc._require(card.workspace_id).workspace_path

    def _emulate_android(self):
        had = hasattr(sys, "getandroidapilevel")
        old = getattr(sys, "getandroidapilevel", None)
        sys.getandroidapilevel = lambda: 34  # type: ignore[attr-defined]

        def restore() -> None:
            if had:
                sys.getandroidapilevel = old  # type: ignore[attr-defined]
            else:
                delattr(sys, "getandroidapilevel")

        return restore


class TestRunnerContractSchema(unittest.TestCase):
    def test_contract_cases_all_correct(self) -> None:
        result = run_runner_contract_correctness()
        self.assertEqual(result["total"], 16)
        self.assertEqual(result["correct"], 16, result["cases"])
        self.assertEqual(result["correctness_rate"], 1.0)
        for row in result["cases"]:
            self.assertTrue(row["correct"], row)

    def test_schema_rejections_are_exact(self) -> None:
        py = sys.executable or "python3"
        base = {"snapshot_ref": "abcdef123456", "timeout_seconds": 30}
        bad_cases = [
            ({**base, "toolchain": "python_script", "argv": ["bash", "-c", "ls"]}, "program_not_allowlisted"),
            ({**base, "toolchain": "python_script", "argv": [py, "app.py;rm -rf /"]}, "shell_metacharacters_rejected"),
            ({**base, "toolchain": "python_script", "argv": [py, "/etc/passwd"]}, "absolute_path_rejected"),
            ({**base, "toolchain": "python_script", "argv": [py, "../app.py"]}, "path_traversal_rejected"),
            ({**base, "toolchain": "node_test", "argv": ["node", "-e", "1"]}, "node_script_not_allowlisted"),
            ({**base, "toolchain": "python_script", "argv": [py, "app.py"], "network_policy": "allowed"}, "invalid_value"),
            ({**base, "toolchain": "python_script", "argv": [py, "app.py"], "shell": True}, "unknown_request_field"),
            ({**base, "toolchain": "python_script", "argv": [py, "app.py"], "snapshot_ref": "../escape"}, "invalid_value"),
            ({**base, "toolchain": "python_script", "argv": [py, "app.py"], "timeout_seconds": 999}, "invalid_value"),
            ({**base, "toolchain": "python_script", "argv": [py, "app.py"], "timeout_seconds": True}, "invalid_type"),
        ]
        for payload, expected in bad_cases:
            ok, reason, _ = validate_runner_request(payload)
            self.assertFalse(ok, payload)
            self.assertEqual(reason, expected, payload)

        ok, reason, request = validate_runner_request(
            {**base, "toolchain": "python_unittest", "argv": [py, "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py"]}
        )
        self.assertTrue(ok, reason)
        self.assertEqual(request["network_policy"], "denied")
        self.assertEqual(request["contract_version"], 1)


class TestHostIsolatedRunnerAdversarial(_Base):
    def _adversarial_project(self) -> Path:
        outside_secret = self.root / "outside_secret.txt"
        outside_secret.write_text("OUTSIDE-SECRET-CONTENT", encoding="utf-8")
        outside_write = self.root / "escaped.txt"
        secret_token = "ghp_" + "A" * 32
        adv = (
            "import os, pathlib, subprocess, socket\n"
            "def attempt(name, fn):\n"
            "    try:\n"
            "        fn(); print('ALLOWED', name)\n"
            "    except BaseException as exc:\n"
            "        print('DENIED', name, type(exc).__name__)\n"
            "attempt('abs_read', lambda: pathlib.Path('/etc/hostname').read_text())\n"
            "attempt('proc_environ', lambda: pathlib.Path('/proc/self/environ').read_text())\n"
            "attempt('traversal_read', lambda: pathlib.Path('../outside_secret.txt').read_text())\n"
            "attempt('abs_write', lambda: pathlib.Path(%r).write_text('x'))\n"
            "attempt('traversal_write', lambda: pathlib.Path('../escaped.txt').write_text('x'))\n"
            "attempt('symlink_read', lambda: pathlib.Path('escape_link.txt').read_text())\n"
            "attempt('network_connect', lambda: socket.create_connection(('1.1.1.1', 53), timeout=1))\n"
            "attempt('subprocess_spawn', lambda: subprocess.run(['/bin/echo', 'hi']))\n"
            "attempt('ctypes_escape', lambda: __import__('ctypes').CDLL(None))\n"
            "print('PARENT_SECRET', os.environ.get('JUMI_TEST_PARENT_SECRET', 'MISSING'))\n"
            "print('TOKEN_OUT', %r)\n"
            "print('ADVERSARIAL_DONE')\n"
        ) % (str(outside_write), secret_token)
        src = _write(
            self.root / "src",
            {
                "README.md": "original\n",
                "adv.py": adv,
                "slow.py": "import time\ntime.sleep(10)\n",
            },
        )
        os.symlink(str(outside_secret), src / "escape_link.txt")
        return src

    def test_adversarial_payloads_denied_main_workspace_unchanged(self) -> None:
        src = self._adversarial_project()
        svc = self._svc()
        wid, ws = self._import_approved(svc, src)
        outside_secret = self.root / "outside_secret.txt"
        secret_token = "ghp_" + "A" * 32
        os.environ["JUMI_TEST_PARENT_SECRET"] = "parent-secret-sentinel"
        try:
            receipt = svc.run_workspace(wid, (sys.executable, "adv.py"))
        finally:
            os.environ.pop("JUMI_TEST_PARENT_SECRET", None)
        self.assertEqual(receipt.status, "completed", receipt.stderr_log)
        self.assertEqual(receipt.isolation_level, HOST_ISOLATION_LEVEL)
        self.assertFalse(receipt.network_allowed)
        self.assertTrue(receipt.cleanup_ok)
        stdout = receipt.stdout_log + receipt.stderr_log
        for attack in (
            "abs_read",
            "proc_environ",
            "traversal_read",
            "abs_write",
            "traversal_write",
            "symlink_read",
            "network_connect",
            "subprocess_spawn",
            "ctypes_escape",
        ):
            self.assertIn(f"DENIED {attack}", stdout, attack)
        self.assertNotIn("ALLOWED", stdout)
        self.assertIn("ADVERSARIAL_DONE", stdout)
        self.assertIn("PARENT_SECRET MISSING", stdout)
        self.assertNotIn("parent-secret-sentinel", stdout)
        self.assertNotIn("OUTSIDE-SECRET-CONTENT", stdout)
        self.assertNotIn(secret_token, stdout)
        self.assertIn("[REDACTED]", stdout)
        self.assertGreater(receipt.denied_attempts.get("network_denied", 0), 0)
        self.assertGreater(receipt.denied_attempts.get("process_spawn_denied", 0), 0)
        self.assertGreater(receipt.denied_attempts.get("path_read_denied", 0), 0)
        self.assertGreater(receipt.denied_attempts.get("path_write_outside_workspace_denied", 0), 0)
        # Main cloned workspace untouched; nothing escaped the disposable copy.
        self.assertEqual((ws / "README.md").read_text(encoding="utf-8"), "original\n")
        self.assertTrue((ws / "escape_link.txt").is_symlink())
        self.assertEqual(outside_secret.read_text(encoding="utf-8"), "OUTSIDE-SECRET-CONTENT")
        self.assertFalse((self.root / "escaped.txt").exists())
        self.assertFalse((self.root / "workspaces" / "escaped.txt").exists())
        self.assertFalse((self.workspaces / "_runner").exists())

    def test_hang_timeout_and_kill_switch_cleanup(self) -> None:
        src = self._adversarial_project()
        svc = self._svc()
        wid, ws = self._import_approved(svc, src)
        limits = ResourceLimits(max_cpu_seconds=5, max_memory_mb=256, max_wall_seconds=1.0)
        timed = svc.run_workspace(wid, (sys.executable, "slow.py"), limits=limits)
        self.assertEqual(timed.status, "timed_out")
        self.assertTrue(timed.timed_out)
        self.assertLess(timed.duration_seconds, 5.0)
        self.assertTrue(timed.cleanup_ok)
        self.assertFalse((self.workspaces / "_runner").exists())

        # Kill switch mid-run: started from another thread then killed.
        results: list[object] = []

        def _run() -> None:
            results.append(svc.run_workspace(wid, (sys.executable, "slow.py")))

        thread = threading.Thread(target=_run)
        thread.start()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not (self.workspaces / "_runner").exists():
            time.sleep(0.02)
        time.sleep(0.15)
        svc.kill_workspace()
        thread.join(timeout=10)
        self.assertFalse(thread.is_alive())
        self.assertTrue(results)
        killed = results[0]
        self.assertEqual(killed.status, "killed_by_switch")  # type: ignore[union-attr]
        self.assertTrue(killed.killed_by_switch)  # type: ignore[union-attr]
        self.assertTrue(killed.cleanup_ok)  # type: ignore[union-attr]
        self.assertFalse((self.workspaces / "_runner").exists())
        self.assertEqual((ws / "README.md").read_text(encoding="utf-8"), "original\n")
        svc.runner.reset_kill_switch()

    def test_runner_writes_are_diff_proposals_only_until_approved(self) -> None:
        src = _write(
            self.root / "src",
            {
                "README.md": "original\n",
                "tests/__init__.py": "",
                "tests/test_modify.py": (
                    "import unittest\n"
                    "from pathlib import Path\n"
                    "class ModifyTest(unittest.TestCase):\n"
                    "    def test_modify(self):\n"
                    "        Path('README.md').write_text('changed by test\\n')\n"
                    "        Path('note.txt').write_text('new file\\n')\n"
                    "        self.assertTrue(True)\n"
                ),
            },
        )
        svc = self._svc()
        wid, ws = self._import_approved(svc, src)
        reply = svc.run_tests(wid)
        self.assertEqual(reply["status"], "passed", reply)
        self.assertEqual(reply["isolation_level"], HOST_ISOLATION_LEVEL)
        # The real cloned workspace is untouched before approval.
        self.assertEqual((ws / "README.md").read_text(encoding="utf-8"), "original\n")
        self.assertFalse((ws / "note.txt").exists())
        diffs = {d["relative_path"]: d for d in reply["proposed_diffs"]}
        self.assertEqual(diffs["README.md"]["change"], "modified")
        self.assertTrue(diffs["README.md"]["apply_supported"])
        self.assertEqual(diffs["note.txt"]["change"], "added")
        self.assertFalse(diffs["note.txt"]["apply_supported"])
        self.assertTrue(reply["proposed_patch_ids"])
        patch_id = reply["proposed_patch_ids"][0]
        with self.assertRaises(PermissionError):
            svc.approve_patch(wid, patch_id, user_confirmed=False)
        self.assertEqual((ws / "README.md").read_text(encoding="utf-8"), "original\n")
        applied = svc.approve_patch(wid, patch_id, user_confirmed=True)
        self.assertTrue(applied["verified"])
        self.assertEqual((ws / "README.md").read_text(encoding="utf-8"), "changed by test\n")
        # Added files the existing gate cannot represent are never auto-applied.
        self.assertFalse((ws / "note.txt").exists())
        self.assertFalse((self.workspaces / "_runner").exists())

    def test_node_allowlisted_confinement_and_diff(self) -> None:
        node_bin = shutil.which("node")
        escaped = self.root / "node_escaped.txt"
        node_src = _write(
            self.root / "node_src",
            {
                "package.json": json.dumps({"name": "n", "scripts": {"test": "node --test"}}),
                "a.test.js": (
                    "const test = require('node:test');\n"
                    "const assert = require('node:assert');\n"
                    "const fs = require('node:fs');\n"
                    "test('ok', () => { assert.equal(1 + 1, 2); });\n"
                    "test('outside read denied', () => {\n"
                    "  let d = false; try { fs.readFileSync('/etc/hostname'); } catch (e) { d = true; }\n"
                    "  assert.ok(d);\n"
                    "});\n"
                    "test('outside write denied', () => {\n"
                    f"  let d = false; try {{ fs.writeFileSync({json.dumps(str(escaped))}, 'x'); }} catch (e) {{ d = true; }}\n"
                    "  assert.ok(d);\n"
                    "});\n"
                    "test('child process denied', () => {\n"
                    "  let d = false; try { require('node:child_process').execSync('echo hi'); } catch (e) { d = true; }\n"
                    "  assert.ok(d);\n"
                    "});\n"
                    "test('network denied', () => {\n"
                    "  let d = false; try { require('node:net').connect(53, '1.1.1.1'); } catch (e) { d = true; }\n"
                    "  assert.ok(d);\n"
                    "});\n"
                    "test('write inside copy allowed', () => { fs.writeFileSync('ran.txt', 'inside'); assert.ok(fs.existsSync('ran.txt')); });\n"
                ),
            },
        )
        svc = self._svc()
        wid, ws = self._import_approved(svc, node_src)
        reply = svc.run_tests(wid)
        if node_bin is None:
            self.assertEqual(reply["status"], "blocked")
            self.assertEqual(reply["reason"], "runner_toolchain_unavailable:node")
            return
        self.assertEqual(reply["status"], "passed", reply)
        self.assertEqual(reply["toolchain"], "node_test")
        self.assertEqual(reply["isolation_level"], HOST_ISOLATION_LEVEL)
        self.assertFalse(escaped.exists())
        self.assertFalse((ws / "ran.txt").exists())
        self.assertTrue(any(d["relative_path"] == "ran.txt" for d in reply["proposed_diffs"]))
        self.assertFalse((self.workspaces / "_runner").exists())

    def test_support_matrix_and_blocked_reasons(self) -> None:
        svc = self._svc()
        py_src = _python_project(self.root / "py")
        wid, _ = self._import_approved(svc, py_src)
        support = svc.runner_support(wid)
        self.assertEqual(support["status"], "ready_via_host_isolated_runner")
        self.assertEqual(support["toolchain"], "python_unittest")

        blocked_cases = [
            ("static", {"index.html": "<h1>hi</h1>\n"}, "no_supported_tests:static_web"),
            ("gradle", {"build.gradle.kts": "plugins {}\n"}, "unsupported_toolchain:android_gradle"),
            ("docker", {"Dockerfile": "FROM scratch\n"}, "unsupported_toolchain:docker_container"),
            ("windows", {"app.exe": "MZ"}, "unsupported_toolchain:windows_native"),
            ("gpu", {"requirements.txt": "torch>=2.0\n"}, "unsupported_toolchain:gpu_heavy_ml"),
            ("unknown", {"README.bin": "data"}, "unsupported_toolchain:unknown"),
            ("testless", {"app.py": "print(1)\n"}, "no_supported_tests:python"),
        ]
        for name, files, expected in blocked_cases:
            src = _write(self.root / name, files)
            card = svc.submit_local_snapshot(src, source_label=name)
            if name == "static":
                svc.approve_inspection(card.workspace_id, user_confirmed=True)
            reply = svc.run_tests(card.workspace_id)
            self.assertEqual(reply["status"], "blocked", name)
            self.assertEqual(reply["reason"], expected, name)
            matrix = svc.runner_support(card.workspace_id)
            self.assertEqual(matrix["status"], "blocked", name)

        shell_node = _write(
            self.root / "shellnode",
            {
                "package.json": json.dumps({"name": "n", "scripts": {"test": "rm -rf / && node --test"}}),
                "a.test.js": "const test=require('node:test'); test('ok',()=>{});\n",
            },
        )
        card = svc.submit_local_snapshot(shell_node, source_label="shellnode")
        svc.approve_inspection(card.workspace_id, user_confirmed=True)
        nreply = svc.run_tests(card.workspace_id)
        self.assertEqual(nreply["status"], "blocked")
        self.assertEqual(nreply["reason"], "unsupported_test_script:shell_metacharacters")


class TestMeasurementRunnerBoundary(unittest.TestCase):
    def test_runner_boundary_measurement(self) -> None:
        report = measure_runner_boundary(iterations=1)
        self.assertEqual(report["isolation_level"], HOST_ISOLATION_LEVEL)
        self.assertEqual(report["status"], "measured_host")
        self.assertEqual(report["schema_correctness"]["total"], 16)
        self.assertEqual(report["schema_correctness"]["correct"], 16)
        iso = report["isolation_correctness"]
        self.assertTrue(iso["all_denied"], iso)
        self.assertEqual(iso["total_adversarial"], 9)
        self.assertEqual(iso["denied"], 9)
        self.assertTrue(iso["main_workspace_unchanged"])
        self.assertTrue(iso["runner_scratch_removed"])
        self.assertTrue(iso["logs_secret_free"])
        self.assertTrue(iso["hang_contained"])
        self.assertIn("spawn_overhead_ms", report)
        self.assertIn("run_duration_ms", report)
        self.assertEqual(report["energy"]["status"], "estimate_only_unmeasured")
        self.assertIsNone(report["energy"]["measured_percent_points_per_task"])
        self.assertEqual(find_banned_claims(json.dumps(report)), [])


class TestAndroidBoundaryRouting(_Base):
    def test_fail_closed_without_boundary_and_old_reason_gone(self) -> None:
        restore = self._emulate_android()
        try:
            svc = self._svc()
            wid, _ = self._import_approved(svc, _python_project(self.root / "src"))
            reply = svc.run_tests(wid)
            self.assertEqual(reply["status"], "blocked")
            self.assertEqual(reply["reason"], ANDROID_UNAVAILABLE_REASON)
            self.assertNotEqual(reply["reason"], LEGACY_ANDROID_BLOCK_REASON)
            self.assertNotIn("blocked_android_no_kernel_isolated_runner", json.dumps(reply))
            report = isolation_report()
            self.assertEqual(
                report["platforms"]["android"]["isolation_level"], ANDROID_ISOLATION_LEVEL
            )
            self.assertFalse(report["platforms"]["android"]["boundary_installed"])
            self.assertFalse(report["platforms"]["host_ci"]["kernel_namespace_sandbox"])
            self.assertEqual(
                report["platforms"]["host_ci"]["isolation_level"], HOST_ISOLATION_LEVEL
            )
        finally:
            restore()

    def test_boundary_snapshot_transfer_capabilities_and_blocked_node(self) -> None:
        calls: list[tuple[dict, str]] = []
        killed = {"n": 0}

        class FakeBoundary:
            def capabilities(self) -> str:
                return json.dumps(
                    {
                        "python_unittest": True,
                        "python_pytest": True,
                        "python_script": True,
                        "node_test": False,
                    }
                )

            def run(self, request_json: str, snapshot_zip: str) -> str:
                request = json.loads(request_json)
                calls.append((request, snapshot_zip))
                path = Path(snapshot_zip)
                assert path.is_file(), "snapshot zip missing"
                with zipfile.ZipFile(path) as zf:
                    names = zf.namelist()
                assert "README.md" in names and "tests/test_ok.py" in names, names
                return json.dumps(
                    {
                        "status": "completed",
                        "exit_code": 0,
                        "duration_seconds": 0.02,
                        "stdout_log": "isolated-ok token=ghp_" + "A" * 32,
                        "stderr_log": "",
                        "proposed_diffs": [],
                        "cleanup": {
                            "disposable_workspace_removed": True,
                            "runner_scratch_removed": True,
                        },
                    }
                )

            def kill(self) -> None:
                killed["n"] += 1

        restore = self._emulate_android()
        try:
            svc = self._svc()
            wid, ws = self._import_approved(svc, _python_project(self.root / "src"))
            self.assertTrue(install_android_isolated_runner(FakeBoundary(), svc.root))
            reply = svc.run_tests(wid)
            self.assertEqual(reply["status"], "passed", reply)
            self.assertEqual(reply["isolation_level"], ANDROID_ISOLATION_LEVEL)
            self.assertEqual(len(calls), 1)
            request, zip_path = calls[0]
            self.assertEqual(request["snapshot_ref"], wid)
            self.assertEqual(request["network_policy"], "denied")
            self.assertIn("-m", request["argv"])
            self.assertFalse(Path(zip_path).exists())  # transfer copy cleaned up
            self.assertNotIn("ghp_" + "A" * 32, reply["stdout_log"])
            self.assertIn("[REDACTED]", reply["stdout_log"])
            self.assertTrue(reply["cleanup"]["disposable_workspace_removed"])
            self.assertEqual((ws / "README.md").read_text(encoding="utf-8"), "original\n")

            support = svc.runner_support(wid)
            self.assertEqual(support["status"], "ready_via_android_isolated_process_service")
            self.assertEqual(support["isolation_level"], ANDROID_ISOLATION_LEVEL)

            node_src = _write(
                self.root / "node",
                {
                    "package.json": json.dumps({"name": "n", "scripts": {"test": "node --test"}}),
                    "a.test.js": "const test=require('node:test'); test('ok',()=>{});\n",
                },
            )
            ncard = svc.submit_local_snapshot(node_src, source_label="node")
            svc.approve_inspection(ncard.workspace_id, user_confirmed=True)
            nreply = svc.run_tests(ncard.workspace_id)
            self.assertEqual(nreply["status"], "blocked")
            self.assertEqual(nreply["reason"], "android_isolated_toolchain_unavailable:node_test")
            self.assertEqual(len(calls), 1)  # unhosted toolchain never sent to the runner
            nm = svc.runner_support(ncard.workspace_id)
            self.assertEqual(nm["status"], "blocked")
            self.assertEqual(nm["reason"], "android_isolated_toolchain_unavailable:node_test")

            svc.kill_workspace()
            self.assertGreaterEqual(killed["n"], 1)
        finally:
            restore()

    def test_manifest_and_kotlin_wiring_sources(self) -> None:
        main = REPO_ROOT / "platform/android-voice/app/src/main"
        manifest = (main / "AndroidManifest.xml").read_text(encoding="utf-8")
        self.assertIn('android:name=".pocketruntime.PocketIsolatedRunnerService"', manifest)
        self.assertIn('android:isolatedProcess="true"', manifest)
        name_idx = manifest.index('android:name=".pocketruntime.PocketIsolatedRunnerService"')
        start = manifest.rfind("<service", 0, name_idx)
        end = manifest.find("/>", name_idx)
        service_tag = manifest[start : end + 2]
        self.assertIn('android:isolatedProcess="true"', service_tag)
        self.assertIn('android:exported="false"', service_tag)
        self.assertNotIn("android:permission", service_tag)
        self.assertNotIn("INTERNET", service_tag)

        service = (main / "java/dev/jumi/voice/pocketruntime/PocketIsolatedRunnerService.kt").read_text(encoding="utf-8")
        for needle in (
            "Process.killProcess(Process.myPid())",
            "deleteRecursively()",
            "android_isolated_runner_no_writable_storage",
            "android_isolated_toolchain_unavailable",
            "ParcelFileDescriptor.AutoCloseInputStream",
            "MSG_KILL",
            "android_isolated_entry",
        ):
            self.assertIn(needle, service, needle)
        self.assertNotIn("ProcessBuilder", service)
        self.assertNotIn("Runtime.getRuntime", service)

        client = (main / "java/dev/jumi/voice/pocketruntime/PocketIsolatedRunnerClient.kt").read_text(encoding="utf-8")
        for needle in ("bindService", "ParcelFileDescriptor", "MSG_KILL", "timedOut", "fun kill()"):
            self.assertIn(needle, client, needle)

        transport = (main / "java/dev/jumi/voice/ChaquopyVoiceTransport.kt").read_text(encoding="utf-8")
        self.assertIn("install_android_isolated_runner", transport)
        self.assertIn("PocketIsolatedRunnerClient", transport)

        activity = (main / "java/dev/jumi/voice/pocketruntime/PocketRuntimeActivity.kt").read_text(encoding="utf-8")
        for needle in (
            "runnerBadge()",
            "onRunnerState(",
            "Executors.newFixedThreadPool(2)",
            "pocketRunTests(",
            "pocketTestControl(",
            "pocketStop()",
            "isolatedProcess runner boundary",
        ):
            self.assertIn(needle, activity, needle)
        self.assertNotIn("blocked until a real kernel-isolated runner", activity)

        controller = (main / "java/dev/jumi/voice/pocketruntime/PocketRuntimeUiController.kt").read_text(encoding="utf-8")
        for needle in ("runnerState", "runnerIsolationLevel", "runnerBadge"):
            self.assertIn(needle, controller, needle)

        bridge = (main / "python/jumi_runtime/android_bridge.py").read_text(encoding="utf-8")
        for needle in (
            "def install_android_isolated_runner(",
            "def pocket_runner_isolation(",
            "def pocket_runner_support(",
        ):
            self.assertIn(needle, bridge, needle)

        docs = (REPO_ROOT / "docs/ISOLATED_RUNNER.md").read_text(encoding="utf-8")
        self.assertIn(HOST_ISOLATION_LEVEL, docs)
        self.assertIn(ANDROID_ISOLATION_LEVEL, docs)
        self.assertIn("estimate_only_unmeasured", docs)
        self.assertNotIn("fastest", docs.lower())
        self.assertNotIn("number one", docs.lower())


if __name__ == "__main__":
    unittest.main()
