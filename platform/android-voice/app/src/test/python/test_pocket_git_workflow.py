"""Git workflow acceptance tests (gap #6): status parsing, explicit stage +
commit, `git diff --check` blocking, branch create/switch, dirty-switch
refusal, fast-forward push to a local bare remote, conflicted state blocking
commit/push, mark-resolved flow, gated abort and no force-push code path.

Uses real `git` for the fixture remote and for producing a real merge conflict;
the engine under test is the pure-Python GitRepo / PocketRuntimeService.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "main" / "python"))

from jumi_runtime.pocket_runtime.egress import EgressLedger, EgressPolicy
from jumi_runtime.pocket_runtime.gitengine import GitError, GitHttpClient, GitRepo
from jumi_runtime.pocket_runtime.service import PocketRuntimeService

REPO_ROOT = Path(__file__).resolve().parents[6]

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_pocket_git_commit_push import FakeSmartGitTransport, make_remote_fixture  # noqa: E402


def _git(args: list[str], cwd: Path, *, check: bool = True) -> subprocess.CompletedProcess:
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
    if check and proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr[:400]}")
    return proc


class WorkflowBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.seed, self.bare = make_remote_fixture(self.root)
        self.workspaces = self.root / "workspaces"
        self.transport = FakeSmartGitTransport(self.bare)
        self.egress = EgressPolicy(EgressLedger(self.workspaces / "_egress" / "ledger.jsonl"))
        client = GitHttpClient(transport=self.transport, egress=self.egress)
        self.svc = PocketRuntimeService(self.workspaces, git_client=client, egress=self.egress)
        card = self.svc.submit_repo_link("https://github.com/example/demo", user_confirmed_network=True)
        self.wid = card.workspace_id
        self.ws = self.workspaces / self.wid
        self.initial_head = card.head
        self.repo = GitRepo(self.ws)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def edit(self, rel: str, content: str) -> None:
        target = self.ws / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    def commit_via_engine(self, paths: list[str], message: str) -> dict:
        preview = self.svc.git_commit_preview(self.wid, paths)
        self.assertEqual(preview["status"], "ready", preview)
        return self.svc.git_commit(
            self.wid, message, preview["preview_id"], preview["selected_paths"], user_confirmed=True
        )

    def remote_head(self, branch: str = "main") -> str:
        return _git(["rev-parse", f"refs/heads/{branch}"], self.bare).stdout.strip()

    def make_conflict(self) -> None:
        """Produce a real merge conflict in the workspace with real git."""
        _git(["checkout", "-q", "-b", "side"], self.ws)
        self.edit("README.md", "# side edit\n")
        _git(["add", "README.md"], self.ws)
        _git(["commit", "-q", "-m", "side edit"], self.ws)
        _git(["checkout", "-q", "main"], self.ws)
        self.edit("README.md", "# main edit\n")
        _git(["add", "README.md"], self.ws)
        _git(["commit", "-q", "-m", "main edit"], self.ws)
        proc = _git(["merge", "side"], self.ws, check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertTrue((self.ws / ".git" / "MERGE_HEAD").exists())


class TestStatusAndStaging(WorkflowBase):
    def test_status_parsing_reports_changed_staged_conflicted_in_progress(self) -> None:
        clean = self.svc.git_state(self.wid)
        self.assertTrue(clean["clean"])
        self.assertEqual(clean["branch"], "main")
        self.assertEqual(clean["head"], self.initial_head)
        self.assertEqual(clean["staged"], [])
        self.assertEqual(clean["conflicted"], [])
        self.assertFalse(clean["in_progress"]["in_progress"])

        self.edit("README.md", "# Demo repo\nchanged\n")
        self.edit("src/new.py", "print('new')\n")
        state = self.svc.git_state(self.wid)
        self.assertFalse(state["clean"])
        self.assertIn("README.md", state["modified"])
        self.assertIn("src/new.py", state["untracked"])
        self.assertEqual(state["staged"], [])

        staged = self.svc.git_stage(self.wid, ["README.md"])
        self.assertEqual(staged["staged"], ["README.md"])
        self.assertEqual(self.svc.git_state(self.wid)["staged"], ["README.md"])

        # Explicit unstage works; staging an unchanged path is refused.
        unstaged = self.svc.git_stage(self.wid, ["README.md"], staged=False)
        self.assertEqual(unstaged["staged"], [])
        with self.assertRaises(GitError) as ctx:
            self.svc.git_stage(self.wid, ["package.json"])
        self.assertEqual(ctx.exception.code, "file_not_changed")
        with self.assertRaises(GitError):
            self.svc.git_stage(self.wid, ["../escape.txt"])

        self.make_conflict()
        conflicted = self.svc.git_state(self.wid)
        self.assertIn("README.md", conflicted["conflicted"])
        self.assertTrue(conflicted["in_progress"]["in_progress"])
        self.assertEqual(conflicted["in_progress"]["operation"], "merge")

    def test_explicit_stage_and_commit_create_exactly_the_selected_commit(self) -> None:
        self.edit("README.md", "# Demo repo\nstaged change\n")
        self.edit("src/app.py", "def greet():\n    return 'unstaged'\n")
        # Empty explicit selection is blocked: never an implicit add-all.
        empty = self.svc.git_commit_preview(self.wid, [])
        self.assertEqual(empty["status"], "blocked")
        self.assertEqual(empty["reason"], "empty_selection")

        # Stage only README.md, then preview with no explicit list: staged wins.
        self.svc.git_stage(self.wid, ["README.md"])
        preview = self.svc.git_commit_preview(self.wid)
        self.assertEqual(preview["status"], "ready", preview)
        self.assertEqual(preview["selection_source"], "staged")
        self.assertEqual(preview["selected_paths"], ["README.md"])
        self.assertIn("staged change", preview["diff"])
        self.assertNotIn("unstaged", preview["diff"])

        committed = self.svc.git_commit(
            self.wid, "README only", preview["preview_id"], preview["selected_paths"], user_confirmed=True
        )
        commit_sha = committed["commit_sha"]
        self.assertEqual(commit_sha, _git(["rev-parse", "HEAD"], self.ws).stdout.strip())

        changed = _git(["show", "--name-only", "--pretty=format:", commit_sha], self.ws).stdout.split()
        self.assertEqual(changed, ["README.md"])
        # The unstaged file change stayed out of the commit.
        status = self.svc.git_state(self.wid)
        self.assertIn("src/app.py", status["modified"])
        self.assertNotIn("README.md", status["modified"])
        self.assertEqual(_git(["rev-parse", "HEAD~1"], self.ws).stdout.strip(), self.initial_head)


class TestDiffCheck(WorkflowBase):
    def test_diff_check_blocks_commit_preview_with_exact_output(self) -> None:
        self.edit("ws.txt", "clean line\nbad trailing   \n")
        real = _git(["diff", "--no-index", "/dev/null", "ws.txt"], self.ws, check=False)
        # engine's diff --check must match real git's wording for the added lines
        preview = self.svc.git_commit_preview(self.wid, ["ws.txt"])
        self.assertEqual(preview["status"], "blocked")
        self.assertEqual(preview["reason"], "diff_check_failed")
        self.assertEqual(preview["preview_id"], "")
        expected = "ws.txt:2: trailing whitespace.\n+bad trailing   \n"
        self.assertEqual(preview["check_output"], expected)
        self.assertEqual(preview["detail"], expected)

        # Compare against real `git diff --check` on a real repo with the same file.
        other = self.root / "realcheck"
        other.mkdir()
        _git(["init", "-q", "--initial-branch=main"], other)
        _git(["config", "user.email", "t@example.com"], other)
        _git(["config", "user.name", "T"], other)
        (other / "ws.txt").write_text("clean line\n", encoding="utf-8")
        _git(["add", "ws.txt"], other)
        _git(["commit", "-q", "-m", "base"], other)
        (other / "ws.txt").write_text("clean line\nbad trailing   \n", encoding="utf-8")
        real_check = _git(["diff", "--check"], other, check=False)
        self.assertEqual(real_check.returncode, 2)
        self.assertEqual(real_check.stdout, expected)

    def test_conflict_markers_and_space_before_tab_block_with_exact_output(self) -> None:
        self.edit(
            "markers.txt",
            "a\n<<<<<<< HEAD\nx\n=======\ny\n>>>>>>> side\nb\n",
        )
        preview = self.svc.git_commit_preview(self.wid, ["markers.txt"])
        self.assertEqual(preview["status"], "blocked")
        self.assertEqual(preview["reason"], "diff_check_failed")
        self.assertEqual(
            preview["check_output"],
            "markers.txt:2: leftover conflict marker\n"
            "markers.txt:4: leftover conflict marker\n"
            "markers.txt:6: leftover conflict marker\n",
        )

        self.edit("tabs.txt", "a\n \tspace-tab\n")
        preview2 = self.svc.git_commit_preview(self.wid, ["tabs.txt"])
        self.assertEqual(preview2["reason"], "diff_check_failed")
        self.assertEqual(
            preview2["check_output"],
            "tabs.txt:2: space before tab in indent.\n+ \tspace-tab\n",
        )


class TestBranches(WorkflowBase):
    def test_branch_create_switch_and_refusals(self) -> None:
        with self.assertRaises(PermissionError):
            self.svc.git_branch_create(self.wid, "feature/x", user_confirmed=False)
        created = self.svc.git_branch_create(self.wid, "feature/x", user_confirmed=True)
        self.assertEqual(created["status"], "created")
        self.assertEqual(created["head"], self.initial_head)
        branches = self.svc.git_branches(self.wid)
        self.assertEqual(branches["current"], "main")
        self.assertIn("feature/x", branches["local"])

        with self.assertRaises(GitError) as ctx:
            self.svc.git_branch_create(self.wid, "feature/x", user_confirmed=True)
        self.assertEqual(ctx.exception.code, "branch_exists")

        with self.assertRaises(GitError) as ctx2:
            self.svc.git_branch_create(self.wid, "bad..name", user_confirmed=True)
        self.assertEqual(ctx2.exception.code, "invalid_branch_name")

        with self.assertRaises(PermissionError):
            self.svc.git_branch_switch(self.wid, "feature/x", user_confirmed=False)
        switched = self.svc.git_branch_switch(self.wid, "feature/x", user_confirmed=True)
        self.assertEqual(switched["status"], "switched")
        self.assertEqual(switched["branch"], "feature/x")
        self.assertEqual(_git(["rev-parse", "--abbrev-ref", "HEAD"], self.ws).stdout.strip(), "feature/x")
        self.assertEqual(self.svc.git_state(self.wid)["branch"], "feature/x")

        back = self.svc.git_branch_switch(self.wid, "main", user_confirmed=True)
        self.assertEqual(back["branch"], "main")
        self.assertEqual(_git(["rev-parse", "--abbrev-ref", "HEAD"], self.ws).stdout.strip(), "main")

        with self.assertRaises(GitError) as missing:
            self.svc.git_branch_switch(self.wid, "does-not-exist", user_confirmed=True)
        self.assertEqual(missing.exception.code, "branch_not_found")

    def test_dirty_switch_refused_with_git_reason(self) -> None:
        self.svc.git_branch_create(self.wid, "feature/x", user_confirmed=True)
        self.edit("README.md", "# Demo repo\ndirty worktree\n")
        with self.assertRaises(GitError) as ctx:
            self.svc.git_branch_switch(self.wid, "feature/x", user_confirmed=True)
        self.assertEqual(ctx.exception.code, "checkout_dirty_worktree")
        detail = ctx.exception.detail
        self.assertIn(
            "Your local changes to the following files would be overwritten by checkout:",
            detail,
        )
        self.assertIn("\tREADME.md", detail)
        self.assertIn("Please commit your changes or stash them before you switch branches.", detail)
        self.assertTrue(detail.endswith("Aborting"))
        # Nothing switched, nothing lost.
        self.assertEqual(self.svc.git_state(self.wid)["branch"], "main")
        self.assertEqual((self.ws / "README.md").read_text(encoding="utf-8"), "# Demo repo\ndirty worktree\n")
        self.assertEqual(_git(["rev-parse", "--abbrev-ref", "HEAD"], self.ws).stdout.strip(), "main")


class TestPush(WorkflowBase):
    def test_fast_forward_push_to_bare_remote(self) -> None:
        self.edit("README.md", "# Demo repo\nff push\n")
        committed = self.commit_via_engine(["README.md"], "ff push commit")
        commit_sha = committed["commit_sha"]
        preview = self.svc.git_push_preview(self.wid)
        self.assertEqual(preview["status"], "ready", preview)
        self.assertEqual(preview["ahead_count"], 1)
        with self.assertRaises(PermissionError):
            self.svc.git_push(
                self.wid, "main", preview["preview_id"], user_confirmed=False, user_confirmed_network=True
            )
        pushed = self.svc.git_push(
            self.wid, "main", preview["preview_id"], user_confirmed=True, user_confirmed_network=True
        )
        self.assertTrue(pushed["verified"])
        self.assertEqual(self.remote_head("main"), commit_sha)
        self.assertEqual(self.svc.git_state(self.wid)["ahead_count"], 0)

    def test_non_fast_forward_is_refused_with_no_force_path(self) -> None:
        self.edit("README.md", "# Demo repo\nlocal\n")
        committed = self.commit_via_engine(["README.md"], "local commit")
        # A remote-side commit that is not an ancestor of local main (diverged).
        _git(["branch", "other", self.initial_head], self.ws)
        _git(["checkout", "-q", "other"], self.ws)
        self.edit("other.txt", "other branch\n")
        _git(["add", "other.txt"], self.ws)
        _git(["commit", "-q", "-m", "Other branch commit"], self.ws)
        diverged = _git(["rev-parse", "HEAD"], self.ws).stdout.strip()
        _git(["checkout", "-q", "main"], self.ws)
        _git(["update-ref", "refs/remotes/origin/main", diverged], self.ws)
        blocked = self.svc.git_push_preview(self.wid)
        self.assertEqual(blocked["status"], "blocked")
        self.assertEqual(blocked["reason"], "non_fast_forward")
        self.assertEqual(blocked["preview_id"], "")
        with self.assertRaises(TypeError):
            self.svc.git_push(
                self.wid, "main", "f" * 64, user_confirmed=True, user_confirmed_network=True, force=True
            )
        self.assertEqual(self.remote_head("main"), self.initial_head)
        self.assertEqual(_git(["rev-parse", "HEAD"], self.ws).stdout.strip(), committed["commit_sha"])

    def test_no_force_push_code_path_exists(self) -> None:
        sources = [
            REPO_ROOT / "platform/android-voice/app/src/main/python/jumi_runtime/pocket_runtime/gitengine.py",
            REPO_ROOT / "platform/android-voice/app/src/main/python/jumi_runtime/pocket_runtime/service.py",
            REPO_ROOT / "platform/android-voice/app/src/main/python/jumi_runtime/android_bridge.py",
        ]
        for path in sources:
            text = path.read_text(encoding="utf-8")
            for forbidden in ("--force", "force=True", "force_with_lease", '"force"'):
                self.assertNotIn(forbidden, text, f"{forbidden} found in {path.name}")
        import inspect

        signature = inspect.signature(PocketRuntimeService.git_push)
        self.assertNotIn("force", signature.parameters)
        self.assertNotIn("force_ref", signature.parameters)


class TestConflicts(WorkflowBase):
    def test_conflicted_state_blocks_commit_and_push_then_mark_resolved_and_abort(self) -> None:
        self.make_conflict()
        state = self.svc.git_state(self.wid)
        self.assertIn("README.md", state["conflicted"])
        self.assertEqual(state["in_progress"]["operation"], "merge")

        # Commit preview refuses while conflicted.
        blocked_commit = self.svc.git_commit_preview(self.wid, ["README.md"])
        self.assertEqual(blocked_commit["status"], "blocked")
        self.assertEqual(blocked_commit["reason"], "unmerged_conflicts")
        self.assertIn("README.md", blocked_commit["detail"])

        # Push preview + push refuse while conflicted.
        blocked_push = self.svc.git_push_preview(self.wid)
        self.assertEqual(blocked_push["status"], "blocked")
        self.assertEqual(blocked_push["reason"], "unmerged_conflicts")
        with self.assertRaises(GitError) as ctx:
            self.svc.git_push(
                self.wid, "main", "f" * 64, user_confirmed=True, user_confirmed_network=True
            )
        self.assertEqual(ctx.exception.code, "unmerged_conflicts")
        self.assertEqual(self.remote_head("main"), self.initial_head)

        # Mark-resolved requires explicit confirmation and only works on conflicted paths.
        with self.assertRaises(PermissionError):
            self.svc.git_mark_resolved(self.wid, "README.md", user_confirmed=False)
        with self.assertRaises(GitError) as not_conflicted:
            self.svc.git_mark_resolved(self.wid, "src/app.py", user_confirmed=True)
        self.assertEqual(not_conflicted.exception.code, "not_conflicted")

        resolved = self.svc.git_mark_resolved(self.wid, "README.md", user_confirmed=True)
        self.assertEqual(resolved["status"], "resolved")
        self.assertEqual(resolved["conflicted"], [])
        self.assertTrue(resolved["staged"])
        self.assertTrue(resolved["in_progress"]["in_progress"])

        # Conflicts gone, but the in-progress merge itself is still honestly blocked
        # (merge-completion commits are not fabricated by the engine).
        after_resolve = self.svc.git_commit_preview(self.wid, ["README.md"])
        self.assertEqual(after_resolve["status"], "blocked")
        self.assertEqual(after_resolve["reason"], "repository_state_unsupported")

        # Explicit gated abort restores HEAD content and clears the merge state.
        with self.assertRaises(PermissionError):
            self.svc.git_abort(self.wid, user_confirmed=False)
        aborted = self.svc.git_abort(self.wid, user_confirmed=True)
        self.assertEqual(aborted["status"], "aborted")
        self.assertEqual(aborted["operation"], "merge")
        self.assertIn("MERGE_HEAD", aborted["cleared"])
        self.assertFalse((self.ws / ".git" / "MERGE_HEAD").exists())
        self.assertFalse(self.repo.in_progress_state()["in_progress"])
        self.assertEqual(self.repo.unmerged_paths(), [])
        head_readme = _git(["show", "HEAD:README.md"], self.ws).stdout
        self.assertEqual((self.ws / "README.md").read_text(encoding="utf-8"), head_readme)
        clean_state = self.svc.git_state(self.wid)
        self.assertTrue(clean_state["clean"], clean_state)
        self.assertEqual(clean_state["conflicted"], [])

        # After abort the normal explicit stage + commit path works again.
        self.edit("README.md", "# after abort\n")
        committed = self.commit_via_engine(["README.md"], "after abort")
        self.assertEqual(_git(["rev-parse", "HEAD"], self.ws).stdout.strip(), committed["commit_sha"])

        with self.assertRaises(GitError) as none:
            self.svc.git_abort(self.wid, user_confirmed=True)
        self.assertEqual(none.exception.code, "no_operation_in_progress")


class TestBridgeWorkflow(WorkflowBase):
    def test_bridge_stage_branch_conflict_abort_replies(self) -> None:
        from jumi_runtime import android_bridge as bridge

        ok = bridge.configure_storage(
            str(self.root / "memory.db"), str(self.root / "vault.db"), "local", 500
        )
        self.assertTrue(ok)
        try:
            bridge._ensure_hub().pocket = self.svc
            self.edit("README.md", "# bridge\n")
            staged = bridge.pocket_git_stage(self.wid, json.dumps(["README.md"]), True)
            self.assertTrue(staged["ok"], staged)
            self.assertEqual(json.loads(staged["selected_paths_json"]), ["README.md"])
            state = bridge.pocket_git_state(self.wid)
            self.assertIn("S README.md", json.loads(state["files_json"]))

            denied = bridge.pocket_git_branch_create(self.wid, "topic", False)
            self.assertFalse(denied["ok"])
            self.assertEqual(denied["reason"], "explicit_branch_confirmation_required")
            created = bridge.pocket_git_branch_create(self.wid, "topic", True)
            self.assertTrue(created["ok"], created)
            self.assertEqual(created["branch"], "topic")

            self.make_conflict_after_cleanup()
            state2 = bridge.pocket_git_state(self.wid)
            self.assertIn("U README.md", json.loads(state2["files_json"]))
            aborted = bridge.pocket_git_abort(self.wid, True)
            self.assertTrue(aborted["ok"], aborted)
            self.assertEqual(aborted["status"], "aborted")
        finally:
            try:
                bridge.close_storage()
            except Exception:  # noqa: BLE001
                pass

    def make_conflict_after_cleanup(self) -> None:
        # Undo the dirty README + staged selection so the merge fixture starts clean.
        _git(["checkout", "--", "README.md"], self.ws)
        GitRepo(self.ws).clear_checkpoint("stage_selection")
        self.make_conflict()


if __name__ == "__main__":
    unittest.main()
