"""Multi-file change sets, cross-file index references and honest live preview.

Covers the phone coding-agent loop end to end with deterministic doubles:
one bounded multi-file proposal -> full per-file diff preview -> approval
bound to exact files+diff+branch+HEAD (stale rejected) -> confined atomic
apply -> reindex -> postcondition verification, explicit rejection, rollback
on a mid-apply failure, the index reference graph, and the confined static
preview (with honest BLOCKED for unsupported project types).  No real secrets,
no network, temp fixtures only.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "main" / "python"))

from jumi_runtime.model import Proposal, ScriptedModel
from jumi_runtime.pocket_runtime.codeloop import (
    EditPayloadError,
    GenerationFailed,
    parse_edits_payload,
    select_relevant_files,
)
from jumi_runtime.pocket_runtime.index import build_index, find_references
from jumi_runtime.pocket_runtime.service import PocketRuntimeService

REPO_ROOT = Path(__file__).resolve().parents[6]


def _write(root: Path, files: dict[str, str]) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return root


def _tool(tool: str, arguments: dict) -> Proposal:
    return Proposal(kind="answer", answer=json.dumps({"tool": tool, "arguments": arguments}))


def _multi_project(root: Path) -> Path:
    """Tiny Python project where app/use.py calls a function defined in app/calc.py."""
    return _write(
        root,
        {
            "README.md": "# demo\nsmall python project\n",
            "app/__init__.py": "",
            "app/calc.py": "def double(value):\n    return value * 3\n",
            "app/use.py": (
                "from app.calc import double\n\n"
                "def quadruple(value):\n"
                "    return double(double(value))\n"
            ),
            "tests/__init__.py": "",
            "tests/test_calc.py": (
                "import unittest\n"
                "from app.calc import double\n"
                "from app.use import quadruple\n"
                "class CalcTest(unittest.TestCase):\n"
                "    def test_double(self):\n"
                "        self.assertEqual(double(4), 8)\n"
                "    def test_quadruple(self):\n"
                "        self.assertEqual(quadruple(2), 8)\n"
            ),
        },
    )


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


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.workspaces = self.root / "workspaces"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _svc(self, *, generator=None) -> PocketRuntimeService:
        return PocketRuntimeService(self.workspaces, generator=generator)

    def _import(self, svc: PocketRuntimeService, source: Path) -> str:
        return svc.submit_local_snapshot(source, source_label="fixture").workspace_id


class TestMultiFileChangeSet(_Base):
    def _multi_patch_reply(self, svc: PocketRuntimeService, wid: str) -> dict:
        calc_new = "def double(value):\n    return value * 2\n"
        use_new = (
            "from app.calc import double\n\n"
            "def quadruple(value):\n"
            "    return double(double(value))\n\n"
            "def eight(value):\n"
            "    return quadruple(value) + double(value) * 0\n"
        )
        model = ScriptedModel(
            [
                _tool("pocket_gen_plan", {"summary": "fix double", "targets_json": '["app/calc.py","app/use.py"]'}),
                _tool(
                    "pocket_gen_propose_edits",
                    {
                        "edits_json": json.dumps(
                            [
                                {"relative_path": "app/calc.py", "replacement": calc_new, "explanation": "double"},
                                {"relative_path": "app/use.py", "replacement": use_new, "explanation": "add eight"},
                            ]
                        ),
                        "explanation": "two-file change",
                    },
                ),
            ]
        )
        svc.generation = type(svc.generation)(model)
        return svc.generate_patch(wid, "double function ta thik koro and add eight")

    def test_multi_file_preview_approval_atomic_apply_reindex_postcondition(self) -> None:
        src = _multi_project(self.root / "src")
        svc = self._svc()
        wid = self._import(svc, src)
        reply = self._multi_patch_reply(svc, wid)

        # Diff preview: both files listed, combined diff, nothing written yet.
        self.assertEqual(reply["status"], "patch_ready")
        self.assertEqual(reply["file_count"], 2)
        self.assertEqual([f["relative_path"] for f in reply["files"]], ["app/calc.py", "app/use.py"])
        self.assertIn("-    return value * 3", reply["diff_text"])
        self.assertIn("+def eight(value):", reply["diff_text"])
        for path, expected in (
            ("app/calc.py", "def double(value):\n    return value * 3\n"),
            ("app/use.py", "from app.calc import double\n\ndef quadruple(value):\n    return double(double(value))\n"),
        ):
            self.assertEqual(svc.read_file(wid, path)[0], expected)

        with self.assertRaises(PermissionError):
            svc.approve_patch(wid, reply["patch_id"], user_confirmed=False)
        # Nothing applied without explicit approval.
        self.assertEqual(svc.read_file(wid, "app/calc.py")[0], "def double(value):\n    return value * 3\n")

        applied = svc.approve_patch(wid, reply["patch_id"], user_confirmed=True)
        self.assertEqual(applied["status"], "applied")
        self.assertTrue(applied["verified"])
        self.assertEqual(applied["file_count"], 2)
        post = applied["postcondition"]
        self.assertEqual(post["file_count"], 2)
        self.assertEqual(len(post["files"]), 2)
        self.assertTrue(post["digest_matches"] and post["content_sha_matches"])
        self.assertTrue(post["index_rebuilt"] and post["index_has_path"])
        for row in post["files"]:
            self.assertTrue(row["digest_matches"], row)
            self.assertTrue(row["content_sha_matches"], row)
            self.assertTrue(row["index_rebuilt"], row)
            self.assertTrue(row["index_has_path"], row)

        # Both files changed only after approval; index re-read both new symbols.
        self.assertIn("return value * 2", svc.read_file(wid, "app/calc.py")[0])
        self.assertIn("def eight(value):", svc.read_file(wid, "app/use.py")[0])
        symbols = {s["name"] for s in svc.index_summary(wid)["symbols"]}
        self.assertIn("eight", symbols)
        # Re-approving an applied change set fails closed.
        with self.assertRaises(RuntimeError):
            svc.approve_patch(wid, reply["patch_id"], user_confirmed=True)
        # An approved change set clears run approval (fresh gate before tests).
        self.assertFalse(svc._require(wid).run_approved_by_user)
        task = svc.tasks.latest_for_workspace(wid)
        self.assertEqual(task["status"], "applied")

    def test_one_bad_file_in_batch_rejects_the_whole_set(self) -> None:
        src = _multi_project(self.root / "src")
        model = ScriptedModel(
            [
                _tool(
                    "pocket_gen_propose_edits",
                    {
                        "edits_json": json.dumps(
                            [
                                {"relative_path": "app/calc.py", "replacement": "def double(v):\n    return v\n"},
                                {"relative_path": "app/missing.py", "replacement": "x = 1\n"},
                            ]
                        )
                    },
                ),
                _tool("pocket_gen_answer", {"text": "cannot patch safely"}),
            ]
        )
        svc = self._svc(generator=model)
        wid = self._import(svc, src)
        with self.assertRaises(GenerationFailed):
            svc.generate_patch(wid, "change both")
        self.assertEqual(
            svc.read_file(wid, "app/calc.py")[0], "def double(value):\n    return value * 3\n"
        )
        patches_dir = self.workspaces / "_state" / "patches"
        self.assertEqual(list(patches_dir.glob("*.json")) if patches_dir.exists() else [], [])
        stats = svc.generation_status()["tool_call_correctness"]
        self.assertGreaterEqual(stats["executed_failed"], 1)

    def test_stale_file_in_change_set_rejects_approval_without_partial_apply(self) -> None:
        src = _multi_project(self.root / "src")
        svc = self._svc()
        wid = self._import(svc, src)
        reply = self._multi_patch_reply(svc, wid)
        # Someone edits the SECOND file after the preview.
        _, sha = svc.read_file(wid, "app/use.py")
        svc.apply_edit(
            wid,
            "app/use.py",
            "from app.calc import double\n\ndef quadruple(value):\n    return value\n",
            expected_sha256=sha,
            user_confirmed=True,
        )
        with self.assertRaises(RuntimeError) as ctx:
            svc.approve_patch(wid, reply["patch_id"], user_confirmed=True)
        self.assertIn("edit_conflict_file_changed_since_preview", str(ctx.exception))
        # First file was never touched and the patch is marked stale.
        self.assertEqual(svc.read_file(wid, "app/calc.py")[0], "def double(value):\n    return value * 3\n")
        patch = svc.patches.load(reply["patch_id"])
        self.assertEqual(patch["status"], "stale")
        with self.assertRaises(RuntimeError):
            svc.approve_patch(wid, reply["patch_id"], user_confirmed=True)

    def test_branch_or_head_change_after_preview_is_stale(self) -> None:
        src = _multi_project(self.root / "src")
        svc = self._svc()
        wid = self._import(svc, src)
        ws = svc._require(wid).workspace_path
        first_head = _init_git(ws)
        reply = self._multi_patch_reply(svc, wid)
        self.assertEqual(reply["base_branch"], "main")
        self.assertEqual(reply["base_head"], first_head)
        # A new commit changes HEAD after the diff was previewed.
        (ws / "notes.txt").write_text("later\n", encoding="utf-8")
        _git(ws, "add", "-A")
        _git(ws, "commit", "-q", "-m", "moved head")
        with self.assertRaises(RuntimeError) as ctx:
            svc.approve_patch(wid, reply["patch_id"], user_confirmed=True)
        self.assertIn("edit_conflict_branch_or_head_changed_since_preview", str(ctx.exception))
        self.assertEqual(svc.patches.load(reply["patch_id"])["status"], "stale")
        self.assertEqual(svc.read_file(wid, "app/calc.py")[0], "def double(value):\n    return value * 3\n")

    def test_branch_switch_after_preview_is_stale(self) -> None:
        src = _multi_project(self.root / "src")
        svc = self._svc()
        wid = self._import(svc, src)
        ws = svc._require(wid).workspace_path
        _init_git(ws)
        reply = self._multi_patch_reply(svc, wid)
        _git(ws, "checkout", "-q", "-b", "other-work")
        with self.assertRaises(RuntimeError) as ctx:
            svc.approve_patch(wid, reply["patch_id"], user_confirmed=True)
        self.assertIn("edit_conflict_branch_or_head_changed_since_preview", str(ctx.exception))

    def test_non_git_snapshot_binding_is_honest(self) -> None:
        src = _multi_project(self.root / "src")
        svc = self._svc()
        wid = self._import(svc, src)
        reply = self._multi_patch_reply(svc, wid)
        self.assertEqual(reply["base_branch"], "")
        self.assertEqual(reply["base_head"], "")
        applied = svc.approve_patch(wid, reply["patch_id"], user_confirmed=True)
        self.assertTrue(applied["verified"])

    def test_reject_patch_gate_marks_rejected_and_never_applies(self) -> None:
        src = _multi_project(self.root / "src")
        svc = self._svc()
        wid = self._import(svc, src)
        reply = self._multi_patch_reply(svc, wid)
        with self.assertRaises(KeyError):
            svc.reject_patch(wid, "ffffffffffff")
        rejected = svc.reject_patch(wid, reply["patch_id"])
        self.assertEqual(rejected["status"], "rejected")
        self.assertEqual(rejected["file_count"], 2)
        self.assertEqual(svc.patches.load(reply["patch_id"])["status"], "rejected")
        self.assertEqual(svc.read_file(wid, "app/calc.py")[0], "def double(value):\n    return value * 3\n")
        with self.assertRaises(RuntimeError):
            svc.approve_patch(wid, reply["patch_id"], user_confirmed=True)
        with self.assertRaises(RuntimeError):
            svc.reject_patch(wid, reply["patch_id"])
        task = svc.tasks.latest_for_workspace(wid)
        self.assertEqual(task["status"], "patch_rejected")
        self.assertTrue(any(e.get("status") == "rejected" for e in task["events"]))

    def test_atomic_rollback_restores_first_file_when_second_replace_fails(self) -> None:
        src = _multi_project(self.root / "src")
        svc = self._svc()
        wid = self._import(svc, src)
        calc_sha = svc.read_file(wid, "app/calc.py")[1]
        use_sha = svc.read_file(wid, "app/use.py")[1]
        real_replace = os.replace
        calls = {"n": 0}

        def flaky_replace(src_path, dst_path):
            if str(dst_path).endswith("use.py"):
                raise OSError("simulated disk failure")
            calls["n"] += 1
            return real_replace(src_path, dst_path)

        edits = [
            {
                "relative_path": "app/calc.py",
                "replacement": "def double(value):\n    return value * 2\n",
                "expected_sha256": calc_sha,
            },
            {
                "relative_path": "app/use.py",
                "replacement": "from app.calc import double\n\ndef quadruple(value):\n    return 0\n",
                "expected_sha256": use_sha,
            },
        ]
        with mock.patch("jumi_runtime.pocket_runtime.service.os.replace", side_effect=flaky_replace):
            with self.assertRaises(RuntimeError) as ctx:
                svc.apply_edits(wid, edits, user_confirmed=True)
        self.assertIn("atomic_apply_failed_rolled_back", str(ctx.exception))
        self.assertGreaterEqual(calls["n"], 1)
        # The first file was replaced then rolled back to its exact bytes.
        self.assertEqual(svc.read_file(wid, "app/calc.py")[0], "def double(value):\n    return value * 3\n")
        self.assertEqual(svc.read_file(wid, "app/use.py")[0], "from app.calc import double\n\ndef quadruple(value):\n    return double(double(value))\n")

    def test_apply_edits_validates_inputs_before_writing(self) -> None:
        src = _multi_project(self.root / "src")
        svc = self._svc()
        wid = self._import(svc, src)
        calc_sha = svc.read_file(wid, "app/calc.py")[1]
        with self.assertRaises(PermissionError):
            svc.apply_edits(wid, [], user_confirmed=False)
        with self.assertRaises(PermissionError):
            svc.apply_edits(
                wid,
                [{"relative_path": "app/calc.py", "replacement": "x", "expected_sha256": calc_sha}],
                user_confirmed=False,
            )
        with self.assertRaises(ValueError):
            svc.apply_edits(wid, [], user_confirmed=True)
        with self.assertRaises(ValueError):
            svc.apply_edits(
                wid,
                [
                    {"relative_path": "app/calc.py", "replacement": "x", "expected_sha256": calc_sha},
                    {"relative_path": "app/calc.py", "replacement": "y", "expected_sha256": calc_sha},
                ],
                user_confirmed=True,
            )
        with self.assertRaises(ValueError):
            svc.apply_edits(
                wid,
                [{"relative_path": "../escape.txt", "replacement": "x", "expected_sha256": calc_sha}],
                user_confirmed=True,
            )
        with self.assertRaises(RuntimeError):
            svc.apply_edits(
                wid,
                [{"relative_path": "app/calc.py", "replacement": "x", "expected_sha256": "0" * 64}],
                user_confirmed=True,
            )
        self.assertEqual(svc.read_file(wid, "app/calc.py")[0], "def double(value):\n    return value * 3\n")

    def test_generation_task_checkpoint_and_interrupted_resume_semantics(self) -> None:
        src = _multi_project(self.root / "src")
        svc = self._svc()
        wid = self._import(svc, src)
        # Simulate an app kill mid-generation: a persisted task left "generating".
        stale = {
            "task_id": "abcdef123456",
            "workspace_id": wid,
            "instruction": "was generating",
            "status": "generating",
            "fix_rounds": 0,
            "patch_ids": [],
            "test_job_ids": [],
            "last_test": None,
            "events": [],
            "metrics": {"generation_latency_ms": [], "test_durations_seconds": []},
            "created_ts": 1.0,
            "updated_ts": 1.0,
        }
        svc.tasks.save(stale["task_id"], stale)
        # Next generation starts from the live state, not the stale task, and
        # records the interrupted task honestly instead of resuming a half-write.
        reply = self._multi_patch_reply(svc, wid)
        interrupted = svc.tasks.load("abcdef123456")
        self.assertEqual(interrupted["status"], "interrupted")
        self.assertTrue(any(e.get("reason") == "interrupted_before_proposal" for e in interrupted["events"]))
        self.assertNotEqual(reply["task_id"], "abcdef123456")
        # No patch exists for the interrupted task (no duplicate side effects).
        self.assertEqual(interrupted["patch_ids"], [])

    def test_generation_failure_marks_task_no_patch_proposed(self) -> None:
        src = _multi_project(self.root / "src")
        model = ScriptedModel([Proposal(kind="answer", answer="not json at all")])
        svc = self._svc(generator=model)
        wid = self._import(svc, src)
        with self.assertRaises(GenerationFailed):
            svc.generate_patch(wid, "fix double")
        task = svc.tasks.latest_for_workspace(wid)
        self.assertEqual(task["status"], "no_patch_proposed")
        self.assertTrue(any(e.get("status") == "blocked" for e in task["events"]))
        self.assertEqual(task["patch_ids"], [])


class TestEditsPayloadParsing(unittest.TestCase):
    def test_accepts_valid_payload(self) -> None:
        edits = parse_edits_payload(
            json.dumps([{"relative_path": "a.py", "replacement": "x = 1\n", "explanation": "why"}])
        )
        self.assertEqual(edits, [{"relative_path": "a.py", "replacement": "x = 1\n", "explanation": "why"}])

    def test_rejects_malformed_payloads_with_stable_codes(self) -> None:
        cases = {
            "edits_not_json": "not json",
            "edits_not_array": json.dumps({"relative_path": "a.py"}),
            "edits_limit_exceeded": json.dumps(
                [{"relative_path": f"f{i}.py", "replacement": "x"} for i in range(9)]
            ),
            "edit_unknown_field": json.dumps(
                [{"relative_path": "a.py", "replacement": "x", "shell": "rm"}]
            ),
            "edit_invalid_path": json.dumps([{"relative_path": "", "replacement": "x"}]),
            "edit_invalid_replacement": json.dumps([{"relative_path": "a.py", "replacement": 5}]),
            "edit_duplicate_path": json.dumps(
                [
                    {"relative_path": "a.py", "replacement": "x"},
                    {"relative_path": "a.py", "replacement": "y"},
                ]
            ),
            "edit_replacement_too_large": json.dumps(
                [{"relative_path": "a.py", "replacement": "x" * (256 * 1024 + 1)}]
            ),
        }
        for expected, raw in cases.items():
            with self.assertRaises(EditPayloadError) as ctx:
                parse_edits_payload(raw)
            self.assertEqual(ctx.exception.code, expected)


class TestCrossFileReferences(_Base):
    def test_index_builds_reference_graph_and_find_references_resolves_callers(self) -> None:
        src = _multi_project(self.root / "src")
        index = build_index(src)
        names = {(r["name"], r["path"]) for r in index["references"]}
        self.assertIn(("double", "app/use.py"), names)
        self.assertIn(("double", "tests/test_calc.py"), names)
        # A definition is never counted as a reference to itself.
        self.assertNotIn(("double", "app/calc.py"), names)

        result = find_references(index, "double")
        self.assertEqual({d["path"] for d in result["definitions"]}, {"app/calc.py"})
        ref_paths = {r["path"] for r in result["references"]}
        self.assertIn("app/use.py", ref_paths)
        self.assertIn("tests/test_calc.py", ref_paths)
        self.assertIn("app/use.py", result["files"])
        self.assertGreaterEqual(result["reference_count"], 2)
        with self.assertRaises(ValueError):
            find_references(index, "double; rm -rf /")
        with self.assertRaises(ValueError):
            find_references(index, "  ")

    def test_rebuild_invalidates_cached_references_when_definitions_change(self) -> None:
        src = _multi_project(self.root / "src")
        first = build_index(src)
        rows = {(r["name"], r["path"]): r for r in first["references"]}
        self.assertIn(("quadruple", "tests/test_calc.py"), rows)
        self.assertEqual(rows[("quadruple", "tests/test_calc.py")]["defined_in"], "app/use.py")
        # A new definition appears in app/calc.py; the CALLER file
        # (tests/test_calc.py) is untouched but its cached references must not
        # stay bound to the old definition owner.
        calc = src / "app" / "calc.py"
        calc.write_text(
            "def double(value):\n    return value * 3\n\ndef quadruple(value):\n    return value * 4\n",
            encoding="utf-8",
        )
        second = build_index(src, existing=first)
        rows2 = {(r["name"], r["path"]): r for r in second["references"]}
        self.assertEqual(rows2[("quadruple", "tests/test_calc.py")]["defined_in"], "app/calc.py")
        self.assertEqual(
            {d["path"] for d in find_references(second, "quadruple")["definitions"]},
            {"app/calc.py", "app/use.py"},
        )
        # An unchanged rebuild reuses the cached reference lists exactly.
        third = build_index(src, existing=second)
        self.assertEqual(third["references"], second["references"])
        self.assertEqual(third["definitions_sig"], second["definitions_sig"])

    def test_relevant_file_selection_pulls_in_cross_file_callers(self) -> None:
        src = _multi_project(self.root / "src")
        index = build_index(src)
        svc = self._svc()
        wid = self._import(svc, src)
        chosen = select_relevant_files(
            index,
            "rename double and update callers",
            lambda rel: svc.read_file(wid, rel),
            max_files=4,
        )
        paths = [f.relative_path for f in chosen]
        self.assertIn("app/calc.py", paths)
        self.assertIn("app/use.py", paths)

    def test_service_find_references_uses_refreshed_index_after_edit(self) -> None:
        src = _multi_project(self.root / "src")
        svc = self._svc()
        wid = self._import(svc, src)
        before = svc.find_references(wid, "quadruple")
        self.assertTrue(any(r["path"] == "tests/test_calc.py" for r in before["references"]))
        _, sha = svc.read_file(wid, "tests/test_calc.py")
        content, _ = svc.read_file(wid, "tests/test_calc.py")
        svc.apply_edit(
            wid,
            "tests/test_calc.py",
            content.replace("from app.use import quadruple\n", "").replace(
                "    def test_quadruple(self):\n        self.assertEqual(quadruple(2), 8)\n", ""
            ),
            expected_sha256=sha,
            user_confirmed=True,
        )
        after = svc.find_references(wid, "quadruple")
        self.assertFalse(any(r["path"] == "tests/test_calc.py" for r in after["references"]))

    def test_generation_find_references_tool_feeds_callers_into_prompt(self) -> None:
        src = _multi_project(self.root / "src")
        model = ScriptedModel(
            [
                _tool("pocket_gen_find_references", {"symbol": "double"}),
                _tool(
                    "pocket_gen_propose_edit",
                    {"relative_path": "app/calc.py", "replacement": "def double(value):\n    return value * 2\n"},
                ),
            ]
        )
        svc = self._svc(generator=model)
        wid = self._import(svc, src)
        reply = svc.generate_patch(wid, "change double callers too")
        self.assertEqual(reply["status"], "patch_ready")
        # Second prompt includes the caller content pulled in by the index lookup.
        self.assertIn("def quadruple(value):", model.seen[-1])
        self.assertIn("quadruple", model.seen[-1])


class TestHonestLivePreview(_Base):
    def test_static_web_project_previews_with_inlined_styles_and_scripts_flagged(self) -> None:
        src = _write(
            self.root / "src",
            {
                "README.md": "# static demo\n",
                "index.html": (
                    "<!doctype html><html><head>"
                    '<link rel="stylesheet" href="css/site.css">'
                    "</head><body><h1>Hi</h1>"
                    '<script src="https://example.com/x.js"></script>'
                    "</body></html>"
                ),
                "css/site.css": "body { background: #000; }\n",
            },
        )
        svc = self._svc()
        wid = self._import(svc, src)
        preview = svc.build_preview(wid)
        self.assertEqual(preview["status"], "ready")
        self.assertTrue(preview["previewable"])
        self.assertEqual(preview["kind"], "static_html")
        self.assertEqual(preview["entry_path"], "index.html")
        self.assertIn("body { background: #000; }", preview["html"])
        self.assertEqual(preview["inlined_styles"], ["css/site.css"])
        self.assertTrue(preview["scripts_blocked"])
        self.assertFalse(preview["network_allowed"])
        self.assertFalse(preview["personal_memory_access"])
        self.assertFalse(preview["credentials_access"])

    def test_python_project_preview_is_blocked_not_faked(self) -> None:
        src = _multi_project(self.root / "src")
        svc = self._svc()
        wid = self._import(svc, src)
        preview = svc.build_preview(wid)
        self.assertEqual(preview["status"], "blocked")
        self.assertFalse(preview["previewable"])
        self.assertEqual(preview["reason"], "preview_not_supported_for_python")
        self.assertEqual(preview["kind"], "none")
        self.assertEqual(preview["html"], "")

    def test_stylesheet_outside_workspace_is_not_inlined(self) -> None:
        outside = self.root / "outside.css"
        outside.write_text("body { color: red; }\n", encoding="utf-8")
        src = _write(
            self.root / "src",
            {
                "index.html": (
                    "<html><head>"
                    '<link rel="stylesheet" href="../outside.css">'
                    "</head><body>hi</body></html>"
                ),
            },
        )
        svc = self._svc()
        wid = self._import(svc, src)
        preview = svc.build_preview(wid)
        self.assertEqual(preview["status"], "ready")
        self.assertNotIn("body { color: red; }", preview["html"])
        self.assertIn("../outside.css", preview["blocked_assets"])


class TestTextTaskEntry(_Base):
    def test_fast_path_text_stays_model_free(self) -> None:
        src = _multi_project(self.root / "src")
        svc = self._svc(generator=None)
        wid = self._import(svc, src)
        result = svc.run_text_task(f"files {wid}")
        self.assertEqual(result["route"], "fast_path")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["model_calls"], 0)
        self.assertIn("app/calc.py", result["data"]["files"])

    def test_task_text_escalates_to_generation_and_fails_closed_without_model(self) -> None:
        src = _multi_project(self.root / "src")
        svc = self._svc()
        wid = self._import(svc, src)
        result = svc.run_text_task("double function ta thik koro", workspace_id=wid)
        self.assertEqual(result["route"], "generation")
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["reason"], "generation_unavailable")
        self.assertEqual(svc.read_file(wid, "app/calc.py")[0], "def double(value):\n    return value * 3\n")
        # No workspace to target -> honest blocked, no guess.
        empty = self._svc().run_text_task("fix double", workspace_id="ffffffffffff")
        self.assertEqual(empty["status"], "blocked")
        self.assertEqual(empty["reason"], "workspace_required")

    def test_task_text_with_model_returns_patch_preview_only(self) -> None:
        src = _multi_project(self.root / "src")
        model = ScriptedModel(
            [
                _tool(
                    "pocket_gen_propose_edit",
                    {"relative_path": "app/calc.py", "replacement": "def double(value):\n    return value * 2\n"},
                )
            ]
        )
        svc = self._svc(generator=model)
        wid = self._import(svc, src)
        result = svc.run_text_task("double er answer 2 koro", workspace_id=wid)
        self.assertEqual(result["route"], "generation")
        self.assertEqual(result["status"], "patch_ready")
        self.assertEqual(result["file_count"], 1)
        self.assertFalse(result["applied"])
        self.assertEqual(svc.read_file(wid, "app/calc.py")[0], "def double(value):\n    return value * 3\n")

    def test_hub_parses_explicit_pocket_task_prefix_only(self) -> None:
        from jumi_runtime.jumi_hub.hub import parse_jumi_command

        parsed = parse_jumi_command("pocket task: double return value*2 koro")
        self.assertEqual(parsed.intent, "pocket_task_text")
        self.assertEqual(parsed.params["instruction"], "double return value*2 koro")
        bangla = parse_jumi_command("পকেট: double thik koro")
        self.assertEqual(bangla.intent, "pocket_task_text")
        self.assertEqual(bangla.params["instruction"], "double thik koro")
        # Text without the explicit prefix keeps its existing routing.
        self.assertNotEqual(parse_jumi_command("fix double please").intent, "pocket_task_text")
        self.assertEqual(parse_jumi_command("pocket:").intent, "unknown")


class TestBridgeAndKotlinWiring(_Base):
    def test_bridge_exposes_reject_references_preview_and_patch_files(self) -> None:
        from jumi_runtime import android_bridge as bridge

        src = _multi_project(self.root / "src")
        ok = bridge.configure_storage(
            str(self.root / "memory.db"), str(self.root / "vault.db"), "local", 500
        )
        self.assertTrue(ok)
        previous_model = bridge._MODEL
        try:
            hub = bridge._ensure_hub()
            hub.pocket._cloner = lambda _url, dest: _copy_into(src, dest)  # type: ignore[attr-defined]
            card = bridge.pocket_inspect("https://github.com/example/python-demo")
            self.assertTrue(card["ok"], card)
            wid = card["workspace_id"]

            refs = bridge.pocket_find_references(wid, "double")
            self.assertTrue(refs["ok"], refs)
            self.assertIn("app/use.py", json.loads(refs["files_json"])["files"])

            preview = bridge.pocket_preview(wid)
            self.assertFalse(preview["ok"])
            self.assertEqual(preview["status"], "blocked")
            self.assertEqual(preview["reason"], "preview_not_supported_for_python")

            model = ScriptedModel(
                [
                    _tool(
                        "pocket_gen_propose_edits",
                        {
                            "edits_json": json.dumps(
                                [
                                    {"relative_path": "app/calc.py", "replacement": "def double(value):\n    return value * 2\n"},
                                    {"relative_path": "app/use.py", "replacement": "from app.calc import double\n\ndef quadruple(value):\n    return double(double(value))\n"},
                                ]
                            )
                        },
                    )
                ]
            )
            bridge.set_model(model)
            gen = bridge.pocket_generate_patch(wid, "double fix")
            self.assertTrue(gen["ok"], gen)
            patch_files = json.loads(gen["patch_files_json"])
            self.assertEqual([f["relative_path"] for f in patch_files], ["app/calc.py", "app/use.py"])
            self.assertNotIn('"files"', gen["state_text"])

            rejected = bridge.pocket_reject_patch(wid, gen["patch_id"])
            self.assertTrue(rejected["ok"], rejected)
            self.assertEqual(rejected["status"], "rejected")
            denied = bridge.pocket_approve_patch(wid, gen["patch_id"], True)
            self.assertFalse(denied["ok"])
            self.assertEqual(denied["reason"], "patch_not_awaiting_approval")
        finally:
            bridge.set_model(previous_model)
            try:
                bridge.close_storage()
            except Exception:  # noqa: BLE001
                pass

    def test_kotlin_and_python_surfaces_pin_multi_file_editor_and_preview(self) -> None:
        root = REPO_ROOT / "platform/android-voice/app/src/main"
        bridge_py = (root / "python/jumi_runtime/android_bridge.py").read_text(encoding="utf-8")
        for fn in ("def pocket_reject_patch(", "def pocket_find_references(", "def pocket_preview("):
            self.assertIn(fn, bridge_py, fn)
        core = (root / "java/dev/jumi/voice/JumiCoreBridge.kt").read_text(encoding="utf-8")
        for needle in (
            "fun pocketRejectPatch(",
            "fun pocketFindReferences(",
            "fun pocketPreview(",
            "val patchFilesJson: String",
            'map["patch_files_json"]',
        ):
            self.assertIn(needle, core, needle)
        chaq = (root / "java/dev/jumi/voice/ChaquopyVoiceTransport.kt").read_text(encoding="utf-8")
        for fn in ('"pocket_reject_patch"', '"pocket_find_references"', '"pocket_preview"'):
            self.assertIn(fn, chaq, fn)
        runtime = (root / "java/dev/jumi/voice/JumiRuntime.kt").read_text(encoding="utf-8")
        for fn in ('wireMap("pocket_reject_patch"', 'wireMap("pocket_find_references"', 'wireMap("pocket_preview"'):
            self.assertIn(fn, runtime, fn)
        activity = (
            root / "java/dev/jumi/voice/pocketruntime/PocketRuntimeActivity.kt"
        ).read_text(encoding="utf-8")
        for needle in (
            "renderChangeList(",
            "loadPatchFiles(",
            "PocketChangeSet.gateBlockReason(",
            "populateFileTree(",
            "pocketFindReferences(",
            "pocketPreview(",
            "javaScriptEnabled = false",
            "blockNetworkLoads = true",
            "shouldInterceptRequest(",
        ):
            self.assertIn(needle, activity, needle)
        layout = (root / "res/layout/activity_pocket_runtime.xml").read_text(encoding="utf-8")
        for widget in (
            "pocket_change_list_text",
            "pocket_change_list_container",
            "pocket_patch_approval_checkbox",
            "pocket_reject_patch_button",
            "pocket_file_tree_container",
            "pocket_references_button",
            "pocket_preview_button",
            "pocket_preview_close_button",
            "pocket_preview_status_text",
            "pocket_preview_webview",
        ):
            self.assertIn(widget, layout, widget)
        change_set = (
            root / "java/dev/jumi/voice/pocketruntime/PocketChangeSet.kt"
        ).read_text(encoding="utf-8")
        for needle in ("fun summary(", "fun gateBlockReason(", "fun rejectBlockReason("):
            self.assertIn(needle, change_set, needle)


def _copy_into(src: Path, dest: Path) -> None:
    import shutil

    for item in src.rglob("*"):
        rel = item.relative_to(src)
        target = dest / rel
        if item.is_dir():
            target.mkdir(parents=True, exist_ok=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(item.read_bytes())


if __name__ == "__main__":
    unittest.main()
