"""Real commit/push tests for the Pocket Runtime against a local bare remote.

No real secrets, no network: a temp bare Git repository is served through the
real smart-HTTP `git upload-pack` / `git receive-pack --stateless-rpc`
processes, so every pack, ref update, status code and non-fast-forward response
is produced by real Git.
"""

from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "main" / "python"))

from jumi_runtime.pocket_runtime.egress import EgressLedger, EgressPolicy
from jumi_runtime.pocket_runtime.gitengine import GitCredential, GitError, GitHttpClient, GitRepo
from jumi_runtime.pocket_runtime.service import PocketRuntimeService

REPO_ROOT = Path(__file__).resolve().parents[6]
TOKEN = "ghp_pushSecretTokenForTests789456"


class SimulatedAppKill(RuntimeError):
    pass


def _git(args: list[str], cwd: Path, env: dict[str, str] | None = None) -> str:
    merged = {
        **os.environ,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_AUTHOR_NAME": "Tester",
        "GIT_AUTHOR_EMAIL": "tester@example.com",
        "GIT_COMMITTER_NAME": "Tester",
        "GIT_COMMITTER_EMAIL": "tester@example.com",
    }
    if env:
        merged.update(env)
    proc = subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, env=merged
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr[:500]}")
    return proc.stdout


def _commit(cwd: Path, message: str, ts: int) -> str:
    env = {"GIT_AUTHOR_DATE": f"{ts} +0000", "GIT_COMMITTER_DATE": f"{ts} +0000"}
    _git(["add", "-A"], cwd)
    _git(["commit", "-q", "-m", message], cwd, env)
    return _git(["rev-parse", "HEAD"], cwd).strip()


def make_remote_fixture(root: Path) -> tuple[Path, Path]:
    repo = root / "seed"
    repo.mkdir()
    _git(["init", "-q", "--initial-branch=main"], repo)
    (repo / ".gitignore").write_text("*.log\nignored.txt\nbuild/\n", encoding="utf-8")
    (repo / "README.md").write_text("# Demo repo\nhello pocket world\n", encoding="utf-8")
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text(
        "def greet():\n    return 'hello'\n", encoding="utf-8"
    )
    (repo / "package.json").write_text(
        json.dumps({"name": "demo", "version": "1.0.0"}), encoding="utf-8"
    )
    _commit(repo, "initial commit", 1_700_000_000)
    (repo / "README.md").write_text("# Demo repo\nhello pocket world v2\n", encoding="utf-8")
    _commit(repo, "second commit", 1_700_000_100)
    bare = root / "remote.git"
    _git(["init", "-q", "--bare", "--initial-branch=main", str(bare)], root)
    _git(["remote", "add", "origin", str(bare)], repo)
    _git(["push", "-q", "origin", "main"], repo)
    return repo, bare


def advance_remote(bare: Path, work_root: Path, path: str, content: str, message: str) -> str:
    work = work_root / f"remote-work-{len(list(work_root.glob('remote-work-*')))}"
    _git(["clone", "-q", str(bare), str(work)], work_root)
    target = work / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    sha = _commit(work, message, 1_700_000_500)
    _git(["push", "-q", "origin", "HEAD:refs/heads/main"], work)
    return sha


class FakeSmartGitTransport:
    """Serves real upload-pack and receive-pack smart HTTP for one bare repo."""

    def __init__(self, repo_dir: Path, *, required_token: str | None = None) -> None:
        self.repo_dir = Path(repo_dir)
        self.required_token = required_token
        self.calls: list[dict[str, object]] = []
        self.receive_posts = 0
        self.before_receive_post = None
        self.after_receive_processed = None
        self.fail_receive_get = False
        self.fail_receive_post_before = False

    def _authorized(self, headers: dict[str, str]) -> bool:
        if not self.required_token:
            return True
        raw = f"x-access-token:{self.required_token}".encode()
        expected = "Basic " + base64.b64encode(raw).decode()
        return headers.get("Authorization") == expected

    def _advertise(self, service: str) -> bytes:
        binary = "upload-pack" if service == "git-upload-pack" else "receive-pack"
        adv = subprocess.run(
            ["git", binary, "--stateless-rpc", "--advertise-refs", str(self.repo_dir)],
            capture_output=True,
            check=True,
        ).stdout
        header = f"# service={service}\n".encode()
        return f"{len(header) + 4:04x}".encode() + header + b"0000" + adv

    def __call__(self, method, url, headers, body):  # type: ignore[no-untyped-def]
        self.calls.append({"method": method, "url": url, "bytes": len(body or b"")})
        if not self._authorized(headers):
            return 401, {}, b"auth required"
        receive = "service=git-receive-pack" in url or url.endswith("/git-receive-pack")
        if method == "GET":
            if receive:
                if self.fail_receive_get:
                    raise GitError("network_unavailable", "test_dns_offline")
                return 200, {}, self._advertise("git-receive-pack")
            return 200, {}, self._advertise("git-upload-pack")
        if receive:
            if self.fail_receive_post_before:
                raise GitError("network_unavailable", "test_socket_offline")
            if self.before_receive_post is not None:
                self.before_receive_post()
            self.receive_posts += 1
            resp = subprocess.run(
                ["git", "receive-pack", "--stateless-rpc", str(self.repo_dir)],
                input=body,
                capture_output=True,
            )
            self.last_receive_response = resp.stdout
            if resp.returncode != 0:
                return 500, {}, resp.stderr
            if self.after_receive_processed is not None:
                self.after_receive_processed()
            return 200, {}, resp.stdout
        resp = subprocess.run(
            ["git", "upload-pack", "--stateless-rpc", str(self.repo_dir)],
            input=body,
            capture_output=True,
        )
        return 200, {}, resp.stdout


class GitFlowBase(unittest.TestCase):
    token_required: str | None = None

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.seed, self.bare = make_remote_fixture(self.root)
        self.workspaces = self.root / "workspaces"
        self.transport = FakeSmartGitTransport(self.bare, required_token=self.token_required)
        self.egress = EgressPolicy(EgressLedger(self.workspaces / "_egress" / "ledger.jsonl"))
        client = GitHttpClient(transport=self.transport, egress=self.egress)
        resolver = (
            (lambda handle: GitCredential(token=self.token_required))
            if self.token_required
            else None
        )
        self.svc = PocketRuntimeService(
            self.workspaces,
            git_client=client,
            egress=self.egress,
            credential_resolver=resolver,
        )
        self.card = self.svc.submit_repo_link(
            "https://github.com/example/demo",
            user_confirmed_network=True,
            credential_handle="custody://github-token" if self.token_required else None,
        )
        self.wid = self.card.workspace_id
        self.ws = self.workspaces / self.wid
        self.initial_head = self.card.head

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def apply(self, path: str, content: str) -> None:
        old_sha, _new_sha, _diff = self.svc.preview_edit(self.wid, path, content)
        self.svc.apply_edit(self.wid, path, content, expected_sha256=old_sha, user_confirmed=True)

    def write_new(self, path: str, content: str) -> None:
        target = self.ws / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    def commit(self, paths: list[str] | None, message: str) -> dict:
        preview = self.svc.git_commit_preview(self.wid, paths)
        self.assertEqual(preview["status"], "ready", preview)
        return self.svc.git_commit(
            self.wid, message, preview["preview_id"], preview["selected_paths"], user_confirmed=True
        )

    def remote_head(self, branch: str = "main") -> str:
        return _git(["rev-parse", f"refs/heads/{branch}"], self.bare).strip()

    def local_tracking(self, branch: str = "main") -> str:
        return _git(["rev-parse", f"refs/remotes/origin/{branch}"], self.ws).strip()

    def ws_files_text(self) -> str:
        chunks = []
        for path in self.workspaces.rglob("*"):
            if path.is_file():
                try:
                    chunks.append(path.read_bytes().decode("utf-8", errors="ignore"))
                except OSError:
                    continue
        return "\n".join(chunks)


class TestCommitFlow(GitFlowBase):
    def test_commit_only_selected_changes_verifies_with_real_git(self) -> None:
        self.apply("README.md", "# Demo repo\nhello changed\n")
        self.apply("src/app.py", "def greet():\n    return 'changed'\n")
        preview = self.svc.git_commit_preview(self.wid)
        self.assertEqual(preview["status"], "ready")
        self.assertEqual(set(preview["selected_paths"]), {"README.md", "src/app.py"})
        self.assertIn("+hello changed", preview["diff"])
        self.assertIn("+    return 'changed'", preview["diff"])
        self.assertEqual(preview["message_suggestion"], "Update 2 files")
        self.assertEqual(preview["branch"], "main")
        self.assertEqual(preview["head"], self.initial_head)

        subset = self.svc.git_commit_preview(self.wid, ["README.md"])
        self.assertEqual(subset["status"], "ready")
        self.assertEqual(subset["selected_paths"], ["README.md"])
        self.assertIn("README.md", subset["diff"])
        self.assertNotIn("src/app.py", subset["diff"])

        with self.assertRaises(PermissionError):
            self.svc.git_commit(
                self.wid, "Update readme", subset["preview_id"], ["README.md"], user_confirmed=False
            )
        with self.assertRaises(GitError) as ctx:
            self.svc.git_commit(self.wid, "   ", subset["preview_id"], ["README.md"], user_confirmed=True)
        self.assertEqual(ctx.exception.code, "empty_commit_message")
        self.assertEqual(_git(["rev-parse", "HEAD"], self.ws).strip(), self.initial_head)

        outcome = self.svc.git_commit(
            self.wid, "Update readme only", subset["preview_id"], ["README.md"], user_confirmed=True
        )
        commit_sha = outcome["commit_sha"]
        self.assertEqual(commit_sha, _git(["rev-parse", "HEAD"], self.ws).strip())
        self.assertEqual(_git(["log", "-1", "--format=%s"], self.ws).strip(), "Update readme only")
        self.assertEqual(_git(["rev-parse", "HEAD^"], self.ws).strip(), self.initial_head)
        self.assertEqual(_git(["rev-parse", "HEAD^{tree}"], self.ws).strip(), outcome["tree_sha"])
        changed = _git(["show", "--pretty=", "--name-only", "HEAD"], self.ws).strip().splitlines()
        self.assertEqual(changed, ["README.md"])
        status_lines = [line for line in _git(["status", "--porcelain"], self.ws).splitlines() if line]
        self.assertEqual(status_lines, [" M src/app.py"])
        _git(["fsck", "--strict"], self.ws)

        state = self.svc.git_state(self.wid)
        self.assertEqual(state["branch"], "main")
        self.assertEqual(state["head"], commit_sha)
        self.assertEqual(state["last_commit_sha"], commit_sha)
        self.assertEqual(state["ahead_count"], 1)
        self.assertEqual(state["ahead"][0]["short"], commit_sha[:7])
        self.assertIn("commit " + commit_sha[:7], state["last_result_text"])
        self.assertTrue((self.workspaces / "_state" / "git_audit.jsonl").is_file())
        audit_text = (self.workspaces / "_state" / "git_audit.jsonl").read_text(encoding="utf-8")
        self.assertIn("commit_applied", audit_text)
        self.assertIn("commit_previewed", audit_text)

    def test_ignored_files_excluded_and_cannot_be_selected(self) -> None:
        self.write_new("debug.log", "ignored log\n")
        self.write_new("ignored.txt", "ignored note\n")
        self.apply("README.md", "# Demo repo\nchanged\n")
        preview = self.svc.git_commit_preview(self.wid)
        paths = {item["path"] for item in preview["files"]}
        self.assertEqual(paths, {"README.md"})
        self.assertNotIn("debug.log", preview["diff"])
        with self.assertRaises(GitError) as ctx:
            self.svc.git_commit_preview(self.wid, ["debug.log"])
        self.assertEqual(ctx.exception.code, "ignored_file_excluded")
        self.commit(["README.md"], "Tracked only")
        tracked = _git(["ls-tree", "-r", "--name-only", "HEAD"], self.ws).splitlines()
        self.assertNotIn("debug.log", tracked)
        self.assertNotIn("ignored.txt", tracked)
        self.assertTrue((self.ws / "debug.log").is_file())

    def test_secret_guard_blocks_env_and_token_patterns_without_echo(self) -> None:
        secret = "ghp_commitSecretValueShouldNeverLeak123456"
        self.apply("README.md", "# Demo repo\nsafe change\n")
        self.write_new(".env", f"GITHUB_TOKEN={secret}\n")
        self.write_new("src/config.py", f'API_TOKEN = "{secret}"\n')
        self.write_new(".ssh/id_rsa", f"-----BEGIN OPENSSH PRIVATE KEY-----\n{secret}\n")
        self.write_new("server.pem", f"-----BEGIN PRIVATE KEY-----\n{secret}\n")
        preview = self.svc.git_commit_preview(self.wid)
        self.assertEqual(preview["status"], "blocked")
        self.assertEqual(preview["reason"], "secret_guard_blocked")
        self.assertEqual(preview["preview_id"], "")
        blocked = {item["path"]: item["reason"] for item in preview["blocked_files"]}
        self.assertEqual(blocked.get(".env"), "env_file")
        self.assertEqual(blocked.get("src/config.py"), "github_token")
        self.assertEqual(blocked.get(".ssh/id_rsa"), "private_key_file")
        self.assertEqual(blocked.get("server.pem"), "private_key_file")
        serialized = json.dumps(preview)
        self.assertNotIn(secret, serialized)
        self.assertNotIn(secret, preview["diff"])

        safe = self.svc.git_commit_preview(self.wid, ["README.md"])
        self.assertEqual(safe["status"], "ready")
        self.assertNotIn(secret, json.dumps(safe))
        self.assertNotIn(secret, safe["diff"])
        outcome = self.svc.git_commit(
            self.wid, "Safe readme update", safe["preview_id"], ["README.md"], user_confirmed=True
        )
        tracked = _git(["ls-tree", "-r", "--name-only", "HEAD"], self.ws).splitlines()
        self.assertNotIn(".env", tracked)
        self.assertNotIn("src/config.py", tracked)
        audit_text = (self.workspaces / "_state" / "git_audit.jsonl").read_text(encoding="utf-8")
        self.assertIn("secret_guard_blocked", audit_text)
        self.assertNotIn(secret, audit_text)
        self.assertNotIn(secret, json.dumps(outcome))

        # A safe preview that turns secret before commit is rejected as stale.
        self.write_new("safe.txt", "hello\n")
        ready = self.svc.git_commit_preview(self.wid, ["safe.txt"])
        self.assertEqual(ready["status"], "ready")
        self.write_new("safe.txt", f'PASSWORD = "{secret}"\n')
        with self.assertRaises(GitError) as ctx:
            self.svc.git_commit(
                self.wid, "stale secret", ready["preview_id"], ["safe.txt"], user_confirmed=True
            )
        self.assertEqual(ctx.exception.code, "stale_preview")
        self.assertNotIn(secret, str(ctx.exception))
        self.assertNotIn(secret, json.dumps(self.svc.git_state(self.wid)))

    def test_empty_selection_empty_message_and_stale_preview_blocked(self) -> None:
        clean = self.svc.git_commit_preview(self.wid)
        self.assertEqual(clean["status"], "blocked")
        self.assertEqual(clean["reason"], "nothing_to_commit")

        self.apply("README.md", "# Demo repo\nv3\n")
        empty = self.svc.git_commit_preview(self.wid, [])
        self.assertEqual(empty["status"], "blocked")
        self.assertEqual(empty["reason"], "empty_selection")
        self.assertEqual(empty["preview_id"], "")

        preview = self.svc.git_commit_preview(self.wid)
        self.assertEqual(preview["status"], "ready")
        self.apply("README.md", "# Demo repo\nv4\n")
        with self.assertRaises(GitError) as ctx:
            self.svc.git_commit(
                self.wid, "stale", preview["preview_id"], preview["selected_paths"], user_confirmed=True
            )
        self.assertEqual(ctx.exception.code, "stale_preview")
        self.assertEqual(_git(["rev-parse", "HEAD"], self.ws).strip(), self.initial_head)
        rejected = self.svc.git_state(self.wid)
        self.assertIn("stale_preview", json.dumps(rejected["last_result"]))

    def test_unsupported_submodule_state_fails_closed(self) -> None:
        self.write_new(
            ".gitmodules",
            '[submodule "vendor"]\n\tpath = vendor\n\turl = https://example.com/vendor\n',
        )
        preview = self.svc.git_commit_preview(self.wid)
        self.assertEqual(preview["status"], "blocked")
        self.assertEqual(preview["reason"], "unsupported_submodule")
        self.assertEqual(preview["preview_id"], "")
        with self.assertRaises(GitError) as ctx:
            self.svc.git_commit(self.wid, "submodule", "a" * 64, [".gitmodules"], user_confirmed=True)
        self.assertEqual(ctx.exception.code, "stale_preview")
        self.assertEqual(_git(["rev-parse", "HEAD"], self.ws).strip(), self.initial_head)
        _git(["fsck", "--strict"], self.ws)

    def test_app_kill_during_commit_resumes_without_duplicate(self) -> None:
        for stage in ("after_checkpoint", "after_ref"):
            before_count = int(_git(["rev-list", "--count", "HEAD"], self.ws).strip())
            self.apply("README.md", f"# Demo repo\nstage {stage}\n")
            preview = self.svc.git_commit_preview(self.wid)
            self.assertEqual(preview["status"], "ready")

            def hook(current: str, target: str = stage) -> None:
                if current == target:
                    raise SimulatedAppKill(current)

            self.svc._git_fault_hook = hook
            with self.assertRaises(SimulatedAppKill):
                self.svc.git_commit(
                    self.wid, f"Commit {stage}", preview["preview_id"], preview["selected_paths"], user_confirmed=True
                )
            self.svc._git_fault_hook = None
            self.assertTrue((self.ws / ".git" / "jumi-commit_tx.json").is_file())
            state = self.svc.git_state(self.wid)
            self.assertEqual(state["recovery"]["state"], "completed")
            self.assertTrue(state["recovery"]["resumed"])
            new_count = int(_git(["rev-list", "--count", "HEAD"], self.ws).strip())
            self.assertEqual(new_count, before_count + 1, stage)
            self.assertFalse((self.ws / ".git" / "jumi-commit_tx.json").exists())
            self.assertEqual(_git(["log", "-1", "--format=%s"], self.ws).strip(), f"Commit {stage}")
            self.assertEqual(_git(["status", "--porcelain"], self.ws).strip(), "")
            _git(["fsck", "--strict"], self.ws)
            state_again = self.svc.git_state(self.wid)
            self.assertEqual(
                int(_git(["rev-list", "--count", "HEAD"], self.ws).strip()), before_count + 1, stage
            )
            self.assertEqual(state_again["head"], state["head"])
            self.assertIn("resumed_after_interrupt", json.dumps(state_again["last_result"]))


class TestPushFlow(GitFlowBase):
    def make_local_commit(self, message: str = "Local change") -> str:
        self.apply("README.md", f"# Demo repo\n{message}\n")
        outcome = self.commit(["README.md"], message)
        return outcome["commit_sha"]

    def test_push_preview_requires_separate_network_approval_and_verifies_remote(self) -> None:
        commit_sha = self.make_local_commit("Push me")
        preview = self.svc.git_push_preview(self.wid)
        self.assertEqual(preview["status"], "ready", preview)
        self.assertEqual(preview["branch"], "main")
        self.assertEqual(preview["remote"], "https://github.com/example/demo")
        self.assertEqual(preview["remote_sha"], self.initial_head)
        self.assertEqual(preview["local_head"], commit_sha)
        self.assertEqual(preview["ahead_count"], 1)
        self.assertEqual(preview["ahead"][0]["short"], commit_sha[:7])
        self.assertEqual(preview["ahead"][0]["subject"], "Push me")
        self.assertEqual(preview["ahead"][0]["sha"], commit_sha)

        with self.assertRaises(PermissionError):
            self.svc.git_push(self.wid, "main", preview["preview_id"])
        posts_before = self.transport.receive_posts
        with self.assertRaises(PermissionError):
            self.svc.git_push(
                self.wid, "main", preview["preview_id"], user_confirmed=True, user_confirmed_network=False
            )
        self.assertEqual(self.transport.receive_posts, posts_before)
        denied = self.egress.ledger.entries()[-1]
        self.assertFalse(denied.allowed)
        self.assertEqual(denied.purpose, "git_push")
        self.assertEqual(denied.destination, "github.com")
        self.assertIn("branch=main", denied.detail)
        self.assertIn(f"commit={commit_sha}", denied.detail)
        self.assertEqual(self.remote_head(), self.initial_head)
        self.assertEqual(_git(["rev-parse", "HEAD"], self.ws).strip(), commit_sha)

        result = self.svc.git_push(
            self.wid, "main", preview["preview_id"], user_confirmed=True, user_confirmed_network=True
        )
        self.assertTrue(result["verified"])
        self.assertEqual(result["status"], "success")
        self.assertEqual(self.remote_head(), commit_sha)
        _git(["--git-dir", str(self.bare), "fsck", "--strict"], self.root)
        self.assertEqual(self.local_tracking(), commit_sha)
        state = self.svc.git_state(self.wid)
        self.assertEqual(state["ahead_count"], 0)
        self.assertIn("push main " + commit_sha[:7] + " success", state["last_result_text"])

        allowed = [
            e for e in self.egress.ledger.entries() if e.allowed and e.purpose == "git_push"
        ]
        self.assertGreaterEqual(len(allowed), 3)
        for entry in allowed:
            self.assertEqual(entry.destination, "github.com")
            self.assertIn("repo=github.com/example/demo", entry.detail)
            self.assertIn("branch=main", entry.detail)
            self.assertIn(f"commit={commit_sha}", entry.detail)
            self.assertNotIn(TOKEN, entry.detail)

        after = self.svc.git_push_preview(self.wid)
        self.assertEqual(after["status"], "blocked")
        self.assertEqual(after["reason"], "nothing_to_push")

    def test_stale_push_preview_when_remote_moved(self) -> None:
        commit_sha = self.make_local_commit("Stale remote test")
        preview = self.svc.git_push_preview(self.wid)
        self.assertEqual(preview["status"], "ready")
        remote_advanced = advance_remote(
            self.bare, self.root, "other.txt", "remote moved\n", "Remote moved"
        )
        with self.assertRaises(GitError) as ctx:
            self.svc.git_push(
                self.wid, "main", preview["preview_id"], user_confirmed=True, user_confirmed_network=True
            )
        self.assertEqual(ctx.exception.code, "remote_moved_stale_preview")
        self.assertEqual(self.transport.receive_posts, 0)
        self.assertEqual(self.remote_head(), remote_advanced)
        self.assertEqual(_git(["rev-parse", "HEAD"], self.ws).strip(), commit_sha)
        state = self.svc.git_state(self.wid)
        self.assertEqual(state["last_result"]["stage"], "stale_preview")
        fresh = self.svc.git_push_preview(self.wid)
        self.assertEqual(fresh["status"], "blocked")
        self.assertEqual(fresh["reason"], "non_fast_forward")
        self.assertEqual(fresh["remote_sha"], remote_advanced)
        tracking = _git(["rev-parse", "refs/remotes/origin/main"], self.ws).strip()
        self.assertEqual(tracking, remote_advanced)

    def test_non_fast_forward_race_rejected_and_local_commit_kept(self) -> None:
        commit_sha = self.make_local_commit("Race push")
        preview = self.svc.git_push_preview(self.wid)
        self.assertEqual(preview["status"], "ready")
        advanced: list[str] = []

        def move_remote_before_post() -> None:
            if not advanced:
                advanced.append(
                    advance_remote(self.bare, self.root, "race.txt", "race\n", "Race commit")
                )

        self.transport.before_receive_post = move_remote_before_post
        with self.assertRaises(GitError) as ctx:
            self.svc.git_push(
                self.wid, "main", preview["preview_id"], user_confirmed=True, user_confirmed_network=True
            )
        self.assertEqual(ctx.exception.code, "non_fast_forward", str(ctx.exception))
        self.assertEqual(self.transport.receive_posts, 1)
        self.assertEqual(self.remote_head(), advanced[0])
        self.assertEqual(_git(["rev-parse", "HEAD"], self.ws).strip(), commit_sha)
        state = self.svc.git_state(self.wid)
        self.assertEqual(state["head"], commit_sha)
        self.assertEqual(state["last_result"]["stage"], "non_fast_forward")
        self.assertFalse((self.ws / ".git" / "jumi-push_tx.json").exists())

    def test_local_divergence_blocked_before_network_without_force_option(self) -> None:
        self.apply("README.md", "# Demo repo\nlocal change\n")
        preview = self.svc.git_commit_preview(self.wid)
        self.svc.git_commit(
            self.wid, "Local change", preview["preview_id"], preview["selected_paths"], user_confirmed=True
        )
        # Create a diverged commit reachable locally and point the tracking ref at it.
        _git(["branch", "other", self.initial_head], self.ws)
        _git(["checkout", "-q", "other"], self.ws)
        (self.ws / "other.txt").write_text("other branch\n", encoding="utf-8")
        diverged = _commit(self.ws, "Other branch commit", 1_700_000_600)
        _git(["checkout", "-q", "main"], self.ws)
        _git(["update-ref", "refs/remotes/origin/main", diverged], self.ws)
        local_head = _git(["rev-parse", "refs/heads/main"], self.ws).strip()
        self.assertFalse(GitRepo(self.ws).is_ancestor(diverged, local_head))
        blocked = self.svc.git_push_preview(self.wid)
        self.assertEqual(blocked["status"], "blocked")
        self.assertEqual(blocked["reason"], "non_fast_forward")
        self.assertEqual(blocked["preview_id"], "")
        before_calls = len(self.transport.calls)
        with self.assertRaises(GitError):
            self.svc.git_push(
                self.wid, "main", "f" * 64, user_confirmed=True, user_confirmed_network=True
            )
        self.assertEqual(len(self.transport.calls), before_calls)
        self.assertEqual(_git(["rev-parse", "refs/heads/main"], self.ws).strip(), _git(["rev-parse", "refs/heads/main"], self.ws).strip())
        with self.assertRaises(TypeError):
            self.svc.git_push(  # type: ignore[call-arg]
                self.wid,
                "main",
                "f" * 64,
                user_confirmed=True,
                user_confirmed_network=True,
                force=True,
            )

    def test_push_failure_stages_keep_local_commit(self) -> None:
        commit_sha = self.make_local_commit("Failure stages")
        preview = self.svc.git_push_preview(self.wid)
        self.assertEqual(preview["status"], "ready")

        # Auth failure: server now demands a token the workspace does not have.
        self.transport.required_token = TOKEN
        with self.assertRaises(GitError) as ctx:
            self.svc.git_push(
                self.wid, "main", preview["preview_id"], user_confirmed=True, user_confirmed_network=True
            )
        self.assertEqual(ctx.exception.code, "authentication_required")
        state = self.svc.git_state(self.wid)
        self.assertEqual(state["last_result"]["stage"], "auth")
        self.assertEqual(state["head"], commit_sha)
        self.assertEqual(self.remote_head(), self.initial_head)
        self.assertFalse((self.ws / ".git" / "jumi-push_tx.json").exists())

        # Network failure at preflight.
        self.transport.required_token = None
        self.transport.fail_receive_get = True
        with self.assertRaises(GitError) as ctx:
            self.svc.git_push(
                self.wid, "main", preview["preview_id"], user_confirmed=True, user_confirmed_network=True
            )
        self.assertEqual(ctx.exception.code, "network_unavailable")
        state = self.svc.git_state(self.wid)
        self.assertEqual(state["last_result"]["stage"], "network")
        self.assertEqual(state["head"], commit_sha)
        self.transport.fail_receive_get = False

        # No upstream: tracking ref vanished after preview.
        _git(["update-ref", "-d", "refs/remotes/origin/main"], self.ws)
        with self.assertRaises(GitError) as ctx:
            self.svc.git_push(
                self.wid, "main", preview["preview_id"], user_confirmed=True, user_confirmed_network=True
            )
        self.assertEqual(ctx.exception.code, "no_upstream")
        state = self.svc.git_state(self.wid)
        self.assertEqual(state["last_result"]["stage"], "no_upstream")
        self.assertEqual(state["head"], commit_sha)
        self.assertEqual(self.transport.receive_posts, 0)
        _git(["fsck", "--strict"], self.ws)

    def test_uncertain_push_result_reconciles_remote_without_resubmit(self) -> None:
        commit_sha = self.make_local_commit("Uncertain push")
        preview = self.svc.git_push_preview(self.wid)
        self.assertEqual(preview["status"], "ready")
        raised = {"done": False}

        def lose_response_after_processing() -> None:
            if not raised["done"]:
                raised["done"] = True
                raise GitError("network_unavailable", "response_lost")

        self.transport.after_receive_processed = lose_response_after_processing
        result = self.svc.git_push(
            self.wid, "main", preview["preview_id"], user_confirmed=True, user_confirmed_network=True
        )
        self.assertTrue(result["verified"])
        self.assertEqual(result["commit_sha"], commit_sha)
        self.assertEqual(self.transport.receive_posts, 1)
        self.assertEqual(self.remote_head(), commit_sha)
        self.assertEqual(self.local_tracking(), commit_sha)
        self.assertFalse((self.ws / ".git" / "jumi-push_tx.json").exists())
        audit_text = (self.workspaces / "_state" / "git_audit.jsonl").read_text(encoding="utf-8")
        self.assertIn("push_result_uncertain", audit_text)
        self.assertIn("push_resumed_verified", audit_text)

    def test_app_kill_during_push_resumes_from_checkpoint_without_duplicate_post(self) -> None:
        commit_sha = self.make_local_commit("App kill push")
        preview = self.svc.git_push_preview(self.wid)
        self.assertEqual(preview["status"], "ready")

        def die_after_server_processed() -> None:
            raise SimulatedAppKill("push_after_server")

        self.transport.after_receive_processed = die_after_server_processed
        with self.assertRaises(SimulatedAppKill):
            self.svc.git_push(
                self.wid, "main", preview["preview_id"], user_confirmed=True, user_confirmed_network=True
            )
        self.assertEqual(self.transport.receive_posts, 1)
        self.assertEqual(self.remote_head(), commit_sha)
        checkpoint = json.loads((self.ws / ".git" / "jumi-push_tx.json").read_text(encoding="utf-8"))
        self.assertIn(checkpoint["state"], ("sending", "unknown"))
        self.assertEqual(checkpoint["local_head"], commit_sha)

        self.transport.after_receive_processed = None
        # A retry must inspect the remote ref first and discover the push landed.
        retry_preview = self.svc.git_push_preview(self.wid)
        self.assertEqual(retry_preview["status"], "ready")
        result = self.svc.git_push(
            self.wid,
            "main",
            retry_preview["preview_id"],
            user_confirmed=True,
            user_confirmed_network=True,
        )
        self.assertTrue(result["verified"])
        self.assertEqual(result["commit_sha"], commit_sha)
        self.assertEqual(self.transport.receive_posts, 1)
        self.assertFalse((self.ws / ".git" / "jumi-push_tx.json").exists())
        self.assertEqual(self.local_tracking(), commit_sha)
        audit_text = (self.workspaces / "_state" / "git_audit.jsonl").read_text(encoding="utf-8")
        self.assertIn("push_resumed_verified", audit_text)
        self.assertEqual(self.svc.git_state(self.wid)["ahead_count"], 0)

    def test_push_transport_failure_before_processing_keeps_checkpoint_safe(self) -> None:
        commit_sha = self.make_local_commit("Lost before server")
        preview = self.svc.git_push_preview(self.wid)
        self.assertEqual(preview["status"], "ready")
        self.transport.fail_receive_post_before = True
        with self.assertRaises(GitError) as ctx:
            self.svc.git_push(
                self.wid, "main", preview["preview_id"], user_confirmed=True, user_confirmed_network=True
            )
        self.assertEqual(ctx.exception.code, "network_unavailable")
        self.assertEqual(self.transport.receive_posts, 0)
        self.assertEqual(self.remote_head(), self.initial_head)
        state = self.svc.git_state(self.wid)
        self.assertEqual(state["head"], commit_sha)
        self.assertEqual(state["last_result"]["stage"], "network")
        self.assertFalse((self.ws / ".git" / "jumi-push_tx.json").exists())


class TestCustodyTokenNeverLeaks(GitFlowBase):
    token_required = TOKEN

    def test_push_uses_keystore_custody_and_token_never_persisted(self) -> None:
        self.apply("README.md", "# Demo repo\nprivate push\n")
        preview = self.svc.git_commit_preview(self.wid)
        self.assertEqual(preview["status"], "ready")
        self.svc.git_commit(
            self.wid, "Private push", preview["preview_id"], preview["selected_paths"], user_confirmed=True
        )
        push_preview = self.svc.git_push_preview(self.wid)
        self.assertEqual(push_preview["status"], "ready", push_preview)
        result = self.svc.git_push(
            self.wid,
            "main",
            push_preview["preview_id"],
            user_confirmed=True,
            user_confirmed_network=True,
        )
        self.assertTrue(result["verified"])
        self.assertEqual(self.remote_head(), result["commit_sha"])

        snapshot = {
            "state": self.svc.git_state(self.wid),
            "egress": [entry.as_dict() for entry in self.egress.ledger.entries()],
            "push": result,
        }
        serialized = json.dumps(snapshot)
        self.assertNotIn(TOKEN, serialized)
        self.assertNotIn(TOKEN, self.ws_files_text())
        config_text = (self.ws / ".git" / "config").read_text(encoding="utf-8")
        self.assertNotIn(TOKEN, config_text)
        self.assertNotIn("Authorization", config_text)


class TestBridgeCommitPush(GitFlowBase):
    def test_bridge_round_trip_commit_and_push(self) -> None:
        from jumi_runtime import android_bridge as bridge

        ok = bridge.configure_storage(
            str(self.root / "memory.db"), str(self.root / "vault.db"), "local", 500
        )
        self.assertTrue(ok)
        try:
            hub = bridge._ensure_hub()
            hub.pocket = self.svc

            state = bridge.pocket_git_state(self.wid)
            self.assertTrue(state["ok"], state)
            self.assertEqual(state["branch"], "main")
            self.assertEqual(state["head"], self.initial_head)
            self.assertEqual(state["ahead_count"], 0)
            self.assertIn("last_result", state["state_text"])

            self.apply("README.md", "# Demo repo\nbridge push\n")
            blank = bridge.pocket_git_commit_preview(self.wid, "")
            self.assertFalse(blank["ok"])
            self.assertEqual(blank["reason"], "invalid_selection")
            preview = bridge.pocket_git_commit_preview(self.wid, json.dumps(["README.md"]))
            self.assertTrue(preview["ok"], preview)
            self.assertEqual(preview["status"], "ready")
            self.assertIn("+bridge push", preview["diff_text"])
            self.assertIn("README.md", preview["files_json"])
            commit = bridge.pocket_git_commit(
                self.wid,
                "Bridge commit",
                preview["selected_paths_json"],
                preview["preview_id"],
                True,
            )
            self.assertTrue(commit["ok"], commit)
            self.assertEqual(commit["status"], "committed")
            commit_sha = commit["commit_sha"]
            self.assertEqual(commit_sha, _git(["rev-parse", "HEAD"], self.ws).strip())

            push_preview = bridge.pocket_git_push_preview(self.wid, "")
            self.assertTrue(push_preview["ok"], push_preview)
            self.assertEqual(push_preview["status"], "ready")
            self.assertEqual(push_preview["ahead_count"], 1)
            self.assertEqual(push_preview["remote"], "https://github.com/example/demo")
            self.assertIn(commit_sha[:7], push_preview["files_json"])

            denied = bridge.pocket_git_push(
                self.wid, push_preview["branch"], push_preview["preview_id"], False
            )
            self.assertFalse(denied["ok"])
            self.assertEqual(denied["reason"], "explicit_push_approval_required")
            self.assertTrue(denied["stage"])

            pushed = bridge.pocket_git_push(
                self.wid, push_preview["branch"], push_preview["preview_id"], True
            )
            self.assertTrue(pushed["ok"], pushed)
            self.assertTrue(pushed["verified"])
            self.assertEqual(self.remote_head(), commit_sha)

            after = bridge.pocket_git_state(self.wid)
            self.assertEqual(after["ahead_count"], 0)
            self.assertIn("push main " + commit_sha[:7] + " success", after["last_result"])
            self.assertEqual(after["last_commit_sha"], commit_sha)
        finally:
            try:
                bridge.close_storage()
            except Exception:  # noqa: BLE001
                pass


class TestBridgeAndUiWiring(unittest.TestCase):
    def test_bridge_and_kotlin_wiring_present(self) -> None:
        py = Path(__file__).resolve().parents[2] / "main" / "python" / "jumi_runtime" / "android_bridge.py"
        bridge_text = py.read_text(encoding="utf-8")
        for fn in (
            "def pocket_git_state",
            "def pocket_git_commit_preview",
            "def pocket_git_commit",
            "def pocket_git_push_preview",
            "def pocket_git_push",
        ):
            self.assertIn(fn, bridge_text)
        main = Path(__file__).resolve().parents[2] / "main" / "java" / "dev" / "jumi" / "voice"
        core = (main / "JumiCoreBridge.kt").read_text(encoding="utf-8")
        for method in (
            "fun pocketGitState",
            "fun pocketGitCommitPreview",
            "fun pocketGitCommit",
            "fun pocketGitPushPreview",
            "fun pocketGitPush",
        ):
            self.assertIn(method, core)
        transport = (main / "ChaquopyVoiceTransport.kt").read_text(encoding="utf-8")
        for call in (
            '"pocket_git_state"',
            '"pocket_git_commit_preview"',
            '"pocket_git_commit"',
            '"pocket_git_push_preview"',
            '"pocket_git_push"',
        ):
            self.assertIn(call, transport)
        activity = (main / "pocketruntime" / "PocketRuntimeActivity.kt").read_text(encoding="utf-8")
        for identifier in (
            "pocket_commit_preview_button",
            "pocket_commit_button",
            "pocket_push_preview_button",
            "pocket_push_button",
            "pocket_commit_message_input",
            "pocket_git_state_text",
        ):
            self.assertIn(identifier, activity)
        layout = (Path(__file__).resolve().parents[2] / "main" / "res" / "layout" / "activity_pocket_runtime.xml").read_text(encoding="utf-8")
        for identifier in (
            "pocket_commit_preview_button",
            "pocket_commit_button",
            "pocket_push_preview_button",
            "pocket_push_button",
            "pocket_commit_message_input",
            "pocket_git_state_text",
        ):
            self.assertIn(f'@+id/{identifier}', layout)
        runtime = (main / "JumiRuntime.kt").read_text(encoding="utf-8")
        for call in ('"pocket_git_state"', '"pocket_git_push_preview"', '"pocket_git_push"'):
            self.assertIn(call, runtime)


if __name__ == "__main__":
    unittest.main()
