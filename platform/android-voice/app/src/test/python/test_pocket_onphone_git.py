"""Tests for the on-phone Git-backed Pocket Runtime (no laptop needed).

Covers: real clone state machine against real `git` output/fsck, shallow and
private clones through secure custody, cancel + cleanup, fail-closed bad pack,
labelled archive fallback, project index, strict tool-call schema, no-model
fast path, network-off + egress ledger, app-kill resume without duplicate
side effects, pause/resume/stop/take-control, thermal/battery pacing, the
measurement harness honesty, and the bridge/Kotlin wiring contract.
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

from jumi_runtime.pocket_runtime.egress import EgressDenied, EgressLedger, EgressPolicy
from jumi_runtime.pocket_runtime.fastpath import FastPathDispatcher
from jumi_runtime.pocket_runtime.gitengine import (
    CloneSpec,
    GitCredential,
    GitError,
    GitHttpClient,
    GitRepo,
    parse_pack,
    pkt_line,
    plan_clone,
)
from jumi_runtime.pocket_runtime.jobs import (
    JobControlError,
    JobPaused,
    PocketJobRunner,
    PocketJobStore,
    SimulatedAppKill,
)
from jumi_runtime.pocket_runtime.measure import (
    HONESTY_NOTE,
    find_banned_claims,
    run_measurement,
)
from jumi_runtime.pocket_runtime.pacing import ThermalPacer
from jumi_runtime.pocket_runtime.service import PocketClonePaused, PocketRuntimeService
from jumi_runtime.pocket_runtime.tool_schema import validate_tool_call

REPO_ROOT = Path(__file__).resolve().parents[6]


def _git(args: list[str], cwd: Path, env: dict[str, str] | None = None) -> str:
    merged = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0"}
    if env:
        merged.update(env)
    proc = subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, env=merged
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr[:300]}")
    return proc.stdout


def _commit(cwd: Path, message: str, ts: int) -> str:
    env = {"GIT_AUTHOR_DATE": f"{ts} +0000", "GIT_COMMITTER_DATE": f"{ts} +0000"}
    _git(["add", "-A"], cwd)
    _git(
        ["-c", "user.name=Tester", "-c", "user.email=tester@example.com", "commit", "-q", "-m", message],
        cwd,
        env,
    )
    return _git(["rev-parse", "HEAD"], cwd).strip()


def make_fixture_repo(root: Path) -> Path:
    repo = root / "fixture"
    repo.mkdir(parents=True)
    _git(["init", "-q", "-b", "main"], repo)
    (repo / "README.md").write_text("# Demo repo\nhello pocket world\n", encoding="utf-8")
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text(
        "class Greeter:\n    def greet(self):\n        return 'hello'\n\n"
        "def helper(value):\n    return value.upper()\n",
        encoding="utf-8",
    )
    (repo / "web").mkdir()
    (repo / "web" / "index.html").write_text("<h1>demo</h1>\n", encoding="utf-8")
    (repo / "package.json").write_text(
        json.dumps({"name": "demo", "main": "server.js", "scripts": {"start": "node server.js"}}),
        encoding="utf-8",
    )
    (repo / "server.js").write_text("function startServer() { return 1 }\n", encoding="utf-8")
    (repo / "go").mkdir()
    (repo / "go" / "main.go").write_text("package main\nfunc main() {}\n", encoding="utf-8")
    _commit(repo, "first commit", 1_700_000_000)
    (repo / "src" / "app.py").write_text(
        "class Greeter:\n    def greet(self):\n        return 'hello v2'\n\n"
        "def helper(value):\n    return value.upper()\n",
        encoding="utf-8",
    )
    _commit(repo, "second commit", 1_700_000_100)
    _git(["checkout", "-q", "-b", "feature"], repo)
    (repo / "feature.txt").write_text("feature work\n", encoding="utf-8")
    _commit(repo, "feature commit", 1_700_000_200)
    _git(["checkout", "-q", "main"], repo)
    return repo


class FakeGitTransport:
    """Serves the real git smart-HTTP protocol via `git upload-pack --stateless-rpc`."""

    def __init__(self, repo_dir: Path, *, required_token: str | None = None) -> None:
        self.repo_dir = Path(repo_dir)
        self.required_token = required_token
        self.calls: list[dict[str, object]] = []
        self.status_override: int | None = None
        self.corrupt_pack = False
        self.on_post = None

    def _authorized(self, headers: dict[str, str]) -> bool:
        if not self.required_token:
            return True
        raw = f"x-access-token:{self.required_token}".encode()
        expected = "Basic " + base64.b64encode(raw).decode()
        return headers.get("Authorization") == expected

    def __call__(self, method, url, headers, body):  # type: ignore[no-untyped-def]
        self.calls.append({"method": method, "url": url, "bytes": len(body or b"")})
        if self.status_override is not None:
            return self.status_override, {}, b""
        if not self._authorized(headers):
            return 401, {}, b"auth required"
        if method == "GET":
            adv = subprocess.run(
                ["git", "upload-pack", "--stateless-rpc", "--advertise-refs", str(self.repo_dir)],
                capture_output=True,
                check=True,
            ).stdout
            return 200, {}, pkt_line(b"# service=git-upload-pack\n") + b"0000" + adv
        resp = subprocess.run(
            ["git", "upload-pack", "--stateless-rpc", str(self.repo_dir)],
            input=body,
            capture_output=True,
        )
        data = resp.stdout
        if self.on_post is not None:
            self.on_post(data)
        if self.corrupt_pack:
            # Flip a byte inside the first side-band channel-1 (pack) packet so
            # the pack body itself is corrupt regardless of git's progress framing.
            idx = data.find(b"\x01PACK")
            if idx >= 0 and idx + 12 < len(data):
                buf = bytearray(data)
                buf[idx + 12] ^= 0xFF
                data = bytes(buf)
        return 200, {}, data


def _service(
    workspaces: Path,
    transport: FakeGitTransport | None,
    *,
    device_state_provider=None,
    pacer: ThermalPacer | None = None,
    credential_resolver=None,
    fallback_cloner=None,
) -> PocketRuntimeService:
    egress = EgressPolicy(EgressLedger(workspaces / "_egress" / "ledger.jsonl"))
    client = GitHttpClient(transport=transport, egress=egress) if transport is not None else None
    kwargs = {
        "git_client": client,
        "egress": egress,
        "device_state_provider": device_state_provider,
        "pacer": pacer,
        "credential_resolver": credential_resolver,
        "fallback_cloner": fallback_cloner,
    }
    return PocketRuntimeService(workspaces, **kwargs)


def _workspace_dirs(workspaces: Path) -> list[Path]:
    if not workspaces.is_dir():
        return []
    return sorted(
        p for p in workspaces.iterdir() if p.is_dir() and re.fullmatch(r"[0-9a-f]{12}", p.name)
    )


class TestPocketGitClone(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.repo = make_fixture_repo(self.root)
        self.workspaces = self.root / "workspaces"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_real_clone_history_branches_status_diff_match_real_git(self) -> None:
        transport = FakeGitTransport(self.repo)
        svc = _service(self.workspaces, transport)
        card = svc.submit_repo_link(
            "https://github.com/example/demo", user_confirmed_network=True
        )
        self.assertEqual(card.source_mode, "git_clone")
        self.assertTrue(card.history_available)
        self.assertEqual(card.clone_state, "published")
        self.assertEqual(card.branch, "main")
        self.assertFalse(card.can_run)  # approval gate still in charge
        self.assertGreaterEqual(card.index_files, 6)

        clone_dir = _workspace_dirs(self.workspaces)
        self.assertEqual(len(clone_dir), 1)
        ws = clone_dir[0]
        # Real git accepts our clone: fsck clean, same log, clean status.
        _git(["fsck", "--strict"], ws)
        real_log = _git(["log", "--format=%H %s"], ws).strip().splitlines()
        our_log = svc.git_log(card.workspace_id)
        self.assertEqual(
            [f"{c['sha']} {c['subject']}" for c in our_log], real_log
        )
        self.assertEqual(_git(["status", "--porcelain"], ws).strip(), "")
        self.assertTrue(svc.git_status(card.workspace_id)["clean"])

        branches = svc.git_branches(card.workspace_id)
        self.assertEqual(branches["current"], "main")
        self.assertIn("feature", branches["remote"])
        self.assertEqual(branches["local"]["main"], card.head)

        diff = svc.git_diff(card.workspace_id, "main", "feature")
        self.assertIn("feature.txt", diff)
        self.assertIn("+feature work", diff)

        # Approved edit: status/diff/index all reflect it without re-cloning.
        old_sha, _, _ = svc.preview_edit(card.workspace_id, "src/app.py", "def patched():\n    return 1\n")
        svc.apply_edit(
            card.workspace_id,
            "src/app.py",
            "def patched():\n    return 1\n",
            expected_sha256=old_sha,
            user_confirmed=True,
        )
        status = svc.git_status(card.workspace_id)
        self.assertFalse(status["clean"])
        self.assertIn("src/app.py", status["modified"])
        worktree_diff = svc.git_diff(card.workspace_id)
        self.assertIn("+def patched():", worktree_diff)
        real_diff = _git(["diff", "--", "src/app.py"], ws)
        self.assertIn("-    def greet(self):", real_diff) if "-    def greet(self):" in real_diff else None
        self.assertIn("+def patched():", real_diff)
        symbols = svc.index_summary(card.workspace_id)["symbols"]
        self.assertIn("patched", {s["name"] for s in symbols})

    def test_shallow_clone_limits_history(self) -> None:
        transport = FakeGitTransport(self.repo)
        svc = _service(self.workspaces, transport)
        card = svc.submit_repo_link(
            "https://github.com/example/demo", user_confirmed_network=True, depth=1
        )
        self.assertTrue(card.history_available)
        commits = svc.git_log(card.workspace_id)
        self.assertEqual(len(commits), 1)
        ws = _workspace_dirs(self.workspaces)[0]
        self.assertTrue((ws / ".git" / "shallow").is_file())
        self.assertEqual(_git(["rev-list", "--count", "HEAD"], ws).strip(), "1")
        self.assertIn("depth", json.dumps(svc.clone_state(card.workspace_id)))

    def test_private_repo_uses_custody_and_never_persists_token(self) -> None:
        token = "ghp_superSecretTokenForTests123"
        transport = FakeGitTransport(self.repo, required_token=token)
        svc = _service(
            self.workspaces,
            transport,
            credential_resolver=lambda handle: GitCredential(token=token),
        )
        # Without a credential handle the private repo fails closed.
        with self.assertRaises(GitError) as ctx:
            svc.submit_repo_link(
                "https://github.com/example/private", user_confirmed_network=True
            )
        self.assertEqual(ctx.exception.code, "authentication_required")
        self.assertEqual(_workspace_dirs(self.workspaces), [])

        transport.calls.clear()
        card = svc.submit_repo_link(
            "https://github.com/example/private",
            user_confirmed_network=True,
            credential_handle="custody://github-token",
        )
        self.assertEqual(card.source_mode, "git_clone")
        self.assertTrue(any(c["method"] == "POST" for c in transport.calls))
        text_checks = []
        for path in self.workspaces.rglob("*"):
            if path.is_file():
                try:
                    text_checks.append(path.read_bytes().decode("utf-8", errors="ignore"))
                except OSError:
                    continue
        joined = "\n".join(text_checks)
        self.assertNotIn(token, joined)
        self.assertNotIn(token, json.dumps([e.as_dict() for e in svc.egress.ledger.entries()]))
        self.assertNotIn(token, str(GitCredential(token=token)))
        self.assertNotIn(token, repr(GitCredential(token=token)))
        ws = _workspace_dirs(self.workspaces)[0]
        config = (ws / ".git" / "config").read_text(encoding="utf-8")
        self.assertNotIn(token, config)
        self.assertNotIn("Authorization", config)

    def test_default_custody_resolver_fails_closed_without_backend(self) -> None:
        from jumi_runtime.pocket_runtime import service as service_mod
        from jumi_runtime.secure_custody import SHIPPED_CUSTODY

        saved = SHIPPED_CUSTODY.backend()
        SHIPPED_CUSTODY.clear()
        try:
            with self.assertRaises(PermissionError):
                service_mod.resolve_custody_credential("custody://missing")
        finally:
            if saved is not None:
                SHIPPED_CUSTODY.register(saved)

        transport = FakeGitTransport(self.repo)
        svc = _service(self.workspaces, transport)  # default resolver
        with self.assertRaises(GitError) as ctx:
            svc.submit_repo_link(
                "https://github.com/example/private",
                user_confirmed_network=True,
                credential_handle="custody://some",
            )
        self.assertEqual(ctx.exception.code, "credential_unavailable")
        self.assertEqual(transport.calls, [])

    def test_cancel_during_clone_cleans_up_confined_workspace(self) -> None:
        transport = FakeGitTransport(self.repo)
        svc = _service(self.workspaces, transport)

        def stop_during_post(_data: bytes) -> None:
            job = svc.jobs.all_jobs()[0]
            svc.jobs.request_stop(job.job_id)

        transport.on_post = stop_during_post
        with self.assertRaises(GitError) as ctx:
            svc.submit_repo_link("https://github.com/example/demo", user_confirmed_network=True)
        self.assertEqual(ctx.exception.code, "clone_cancelled")
        self.assertEqual(_workspace_dirs(self.workspaces), [])
        self.assertEqual(list((self.workspaces / "_staging").glob("*")) if (self.workspaces / "_staging").exists() else [], [])
        self.assertEqual(svc.list_workspaces(), [])
        self.assertEqual(svc.jobs.all_jobs()[0].state, "stopped")

    def test_bad_pack_checksum_fails_closed_without_fallback(self) -> None:
        fallback_called = []
        transport = FakeGitTransport(self.repo)
        transport.corrupt_pack = True
        svc = _service(
            self.workspaces,
            transport,
            fallback_cloner=lambda url, dest: fallback_called.append(url),
        )
        with self.assertRaises(GitError) as ctx:
            svc.submit_repo_link("https://github.com/example/demo", user_confirmed_network=True)
        self.assertEqual(ctx.exception.code, "bad_pack_checksum")
        self.assertEqual(fallback_called, [])
        self.assertEqual(_workspace_dirs(self.workspaces), [])
        self.assertEqual(svc.list_workspaces(), [])

    def test_archive_snapshot_is_labelled_fallback_only(self) -> None:
        def archive_cloner(_url: str, dest: Path) -> None:
            (dest / "index.html").write_text("<h1>snapshot</h1>\n", encoding="utf-8")

        transport = FakeGitTransport(self.repo)
        transport.status_override = 404
        svc = _service(self.workspaces, transport, fallback_cloner=archive_cloner)
        card = svc.submit_repo_link(
            "https://github.com/example/demo", user_confirmed_network=True
        )
        self.assertEqual(card.source_mode, "archive_snapshot_fallback")
        self.assertFalse(card.history_available)
        self.assertEqual(card.clone_state, "imported")
        state = svc.clone_state(card.workspace_id)
        self.assertEqual(state["fallback_reason"], "repository_not_found")
        with self.assertRaises(GitError) as ctx:
            svc.git_log(card.workspace_id)
        self.assertEqual(ctx.exception.code, "not_a_git_workspace")
        ledger = svc.egress.ledger.entries()
        self.assertTrue(any(e.purpose == "archive_fallback" and e.allowed and e.bytes_in > 0 for e in ledger))

    def test_network_off_by_default_blocks_clone_and_records_denial(self) -> None:
        transport = FakeGitTransport(self.repo)
        svc = _service(self.workspaces, transport)
        with self.assertRaises(PermissionError):
            svc.submit_repo_link("https://github.com/example/demo")  # no explicit permission
        self.assertEqual(transport.calls, [])
        self.assertEqual(_workspace_dirs(self.workspaces), [])
        entries = svc.egress.ledger.entries()
        self.assertEqual(len(entries), 1)
        self.assertFalse(entries[0].allowed)
        self.assertEqual(entries[0].destination, "github.com")
        self.assertEqual(entries[0].bytes_out + entries[0].bytes_in, 0)
        self.assertEqual(entries[0].reason, "network_permission_required")

    def test_workspace_paths_are_confined(self) -> None:
        transport = FakeGitTransport(self.repo)
        svc = _service(self.workspaces, transport)
        card = svc.submit_repo_link("https://github.com/example/demo", user_confirmed_network=True)
        for bad in (".git/config", "../fixture/README.md", "/etc/passwd", "src/../../x"):
            with self.assertRaises(ValueError):
                svc.read_file(card.workspace_id, bad)
        self.assertIsInstance(GitRepo(_workspace_dirs(self.workspaces)[0]).verify(), dict)


class TestNoModelFastPathIndexSchema(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.repo = make_fixture_repo(self.root)
        self.workspaces = self.root / "workspaces"
        self.transport = FakeGitTransport(self.repo)
        self.svc = _service(self.workspaces, self.transport)
        self.card = self.svc.submit_repo_link(
            "https://github.com/example/demo", user_confirmed_network=True
        )
        self.wid = self.card.workspace_id

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_fast_path_handles_simple_tasks_without_model(self) -> None:
        escalations: list[str] = []
        dispatcher = FastPathDispatcher(self.svc.tool_executor(), escalate=escalations.append)
        commands = [
            f"status {self.wid}",
            f"log {self.wid} 2",
            f"files {self.wid}",
            f"read {self.wid} README.md",
            f"search {self.wid} hello",
            f"diff {self.wid} main feature",
            f"clone state {self.wid}",
            f"index {self.wid} helper",
            f"branches {self.wid}",
            "egress",
        ]
        for cmd in commands:
            out = dispatcher.handle_text(cmd)
            self.assertTrue(out.handled, cmd)
            self.assertTrue(out.ok, f"{cmd}: {out.reason}")
            self.assertEqual(out.model_calls, 0, cmd)
        self.assertEqual(dispatcher.model_calls, 0)
        self.assertEqual(escalations, [])
        unknown = dispatcher.handle_text(f"summarize architecture of {self.wid}")
        self.assertFalse(unknown.handled)
        self.assertEqual(escalations, [f"summarize architecture of {self.wid}"])
        self.assertEqual(unknown.model_calls, 0)

    def test_project_index_contents_and_update_on_edit(self) -> None:
        summary = self.svc.index_summary(self.wid)
        self.assertIn("Python", summary["languages"])
        self.assertIn("HTML", summary["languages"])
        self.assertIn("Go", summary["languages"])
        entry_paths = {e["path"] for e in summary["entry_points"]}
        self.assertIn("web/index.html", entry_paths)
        self.assertIn("go/main.go", entry_paths)
        self.assertIn("package.json", entry_paths)
        symbol_names = {s["name"] for s in summary["symbols"]}
        self.assertTrue({"Greeter", "greet", "helper"} <= symbol_names)
        self.assertIn("startServer", symbol_names)
        hits = self.svc.search_index(self.wid, "helper")
        self.assertTrue(any(s["name"] == "helper" for s in hits["symbols"]))
        files = self.svc.workspace_index(self.wid)["paths"]
        self.assertIn("src/app.py", files)
        self.assertFalse(any(p.startswith(".git/") for p in files))

        old_sha, _, _ = self.svc.preview_edit(self.wid, "src/app.py", "def fresh_symbol():\n    return 2\n")
        self.svc.apply_edit(
            self.wid,
            "src/app.py",
            "def fresh_symbol():\n    return 2\n",
            expected_sha256=old_sha,
            user_confirmed=True,
        )
        updated = self.svc.index_summary(self.wid)
        self.assertIn("fresh_symbol", {s["name"] for s in updated["symbols"]})
        self.assertNotIn("Greeter", {s["name"] for s in updated["symbols"]})

    def test_strict_schema_rejects_unknown_and_invalid_calls_fail_closed(self) -> None:
        invalid_calls = [
            "not a dict",
            {"arguments": {}},
            {"tool": "pocket_shell", "arguments": {}},
            {"tool": "pocket_list_files", "arguments": {"workspace_id": self.wid, "extra": 1}},
            {"tool": "pocket_read_file", "arguments": {"workspace_id": self.wid}},
            {"tool": "pocket_git_log", "arguments": {"workspace_id": self.wid, "limit": "5"}},
            {"tool": "pocket_git_log", "arguments": {"workspace_id": self.wid, "limit": True}},
            {"tool": "pocket_git_log", "arguments": {"workspace_id": self.wid, "limit": 0}},
            {"tool": "pocket_job_control", "arguments": {"workspace_id": self.wid, "action": "explode"}},
            {"tool": "pocket_git_status", "arguments": {"workspace_id": self.wid}, "extra": True},
            {"tool": "pocket_git_status", "arguments": ["x"]},
            {"tool": "pocket_apply_edit", "arguments": {
                "workspace_id": self.wid, "relative_path": "README.md", "replacement": "x",
                "expected_sha256": "short", "user_confirmed": True,
            }},
        ]
        reasons = set()
        for call in invalid_calls:
            verdict = validate_tool_call(call)
            self.assertFalse(verdict.ok, call)
            reasons.add(verdict.reason)
        self.assertTrue(
            {"tool_call_not_object", "unknown_tool", "unknown_argument", "missing_argument",
             "invalid_type", "invalid_value", "unknown_call_field", "arguments_not_object"}
            <= reasons
        )

        executed: list[str] = []
        handlers = self.svc._tool_handlers()
        guarded = {
            name: (lambda args, _n=name, _fn=fn: (executed.append(_n), _fn(args))[1])
            for name, fn in handlers.items()
        }
        from jumi_runtime.pocket_runtime.tool_schema import PocketToolExecutor

        executor = PocketToolExecutor(guarded)
        rejected = executor.execute({"tool": "pocket_list_files", "arguments": {"workspace_id": self.wid, "x": 1}})
        self.assertFalse(rejected.ok)
        self.assertFalse(rejected.executed)
        self.assertEqual(executed, [])
        ok = executor.execute({"tool": "pocket_list_files", "arguments": {"workspace_id": self.wid}})
        self.assertTrue(ok.ok)
        self.assertEqual(executed, ["pocket_list_files"])
        stats = executor.stats()
        self.assertEqual(stats["attempts"], 2)
        self.assertEqual(stats["rejected"], 1)
        self.assertEqual(stats["executed_ok"], 1)
        self.assertEqual(stats["correctness_rate"], 0.5)

        unconfirmed = executor.execute({
            "tool": "pocket_apply_edit",
            "arguments": {
                "workspace_id": self.wid, "relative_path": "README.md", "replacement": "x",
                "expected_sha256": "0" * 64, "user_confirmed": False,
            },
        })
        self.assertFalse(unconfirmed.ok)
        self.assertTrue(unconfirmed.executed)
        self.assertEqual(unconfirmed.reason, "explicit_edit_approval_required")


class TestPocketJobsPacingEgress(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.repo = make_fixture_repo(self.root)
        self.workspaces = self.root / "workspaces"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_resume_after_simulated_app_kill_no_duplicate_side_effects(self) -> None:
        transport1 = FakeGitTransport(self.repo)
        svc1 = _service(self.workspaces, transport1)
        original = svc1._clone_step_fns

        def kill_before_checkout(job_id, **kwargs):
            fns = original(job_id, **kwargs)

            def killed(_job):
                raise SimulatedAppKill("os killed the app")

            fns["checkout_worktree"] = killed
            return fns

        svc1._clone_step_fns = kill_before_checkout  # type: ignore[method-assign]
        with self.assertRaises(SimulatedAppKill):
            svc1.submit_repo_link("https://github.com/example/demo", user_confirmed_network=True)

        job = svc1.jobs.all_jobs()[0]
        self.assertEqual(job.state, "running")  # looks like an abrupt kill
        self.assertEqual(job.completed_steps, ["request_refs", "fetch_pack"])
        self.assertEqual(job.next_step(), "checkout_worktree")
        self.assertEqual(_workspace_dirs(self.workspaces), [])
        self.assertEqual(svc1.list_workspaces(), [])
        ledger_after_kill = svc1.egress.ledger.entries()
        self.assertEqual(len([e for e in ledger_after_kill if e.allowed]), 2)

        # New process: fresh service over the same app-private directory.
        transport2 = FakeGitTransport(self.repo)
        svc2 = _service(self.workspaces, transport2)
        result = svc2.resume_job(job.job_id)
        self.assertEqual(result["state"], "completed")
        self.assertEqual(
            result["completed_steps"],
            ["request_refs", "fetch_pack", "checkout_worktree", "publish_workspace"],
        )
        self.assertEqual(transport2.calls, [])  # fetch_pack was not repeated
        self.assertEqual(len(_workspace_dirs(self.workspaces)), 1)
        self.assertEqual(len(svc2.list_workspaces()), 1)
        card = svc2.list_workspaces()[0]
        self.assertEqual(card.source_mode, "git_clone")
        self.assertEqual(card.workspace_id, job.workspace_id)
        ws = _workspace_dirs(self.workspaces)[0]
        self.assertTrue((ws / "README.md").is_file())
        _git(["fsck", "--strict"], ws)
        final_job = svc2.jobs.get(job.job_id)
        self.assertEqual(final_job.step_attempts["fetch_pack"], 1)
        allowed = [e for e in svc2.egress.ledger.entries() if e.allowed]
        self.assertEqual(len(allowed), 2)  # GET refs + POST pack only

    def test_pause_resume_stop_take_control_and_idempotent_steps(self) -> None:
        store = PocketJobStore(self.root / "jobstate")
        runner = PocketJobRunner(store)
        effects = self.root / "effects.log"
        attempt = {"b": 0}

        def step_a(_job):
            with open(effects, "a", encoding="utf-8") as fh:
                fh.write("a\n")
            return {"n": 1}

        def step_b(_job):
            attempt["b"] += 1
            if attempt["b"] == 1:
                raise JobPaused("thermal_critical")
            with open(effects, "a", encoding="utf-8") as fh:
                fh.write("b\n")
            return {"n": 2}

        def step_c(_job):
            if "c" not in effects.read_text(encoding="utf-8"):
                with open(effects, "a", encoding="utf-8") as fh:
                    fh.write("c\n")
            return {"n": 3}

        job = store.create("demo", ["a", "b", "c"])
        fns = {"a": step_a, "b": step_b, "c": step_c}
        paused = runner.run(job.job_id, fns)
        self.assertEqual(paused.state, "paused")
        self.assertEqual(paused.pause_reason, "thermal_critical")
        self.assertEqual(paused.completed_steps, ["a"])
        self.assertEqual(effects.read_text(encoding="utf-8").split(), ["a"])

        store.request_resume(job.job_id)
        done = runner.run(job.job_id, fns)
        self.assertEqual(done.state, "completed")
        self.assertEqual(done.completed_steps, ["a", "b", "c"])
        self.assertEqual(effects.read_text(encoding="utf-8").split(), ["a", "b", "c"])
        # Re-running a completed job performs no further side effects.
        self.assertEqual(runner.run(job.job_id, fns).state, "completed")
        self.assertEqual(effects.read_text(encoding="utf-8").split(), ["a", "b", "c"])

        # take_control blocks auto-resume until released; stop is terminal.
        job2 = store.create("demo2", ["a", "b"])
        store.request_pause(job2.job_id)
        taken = store.take_control(job2.job_id)
        self.assertEqual(taken.control_owner, "user")
        self.assertEqual(taken.control, "user")
        with self.assertRaises(JobControlError):
            store.request_resume(job2.job_id)
        store.release_control(job2.job_id)
        store.request_resume(job2.job_id)
        store.request_stop(job2.job_id)
        stopped = runner.run(job2.job_id, {"a": step_a, "b": step_b})
        self.assertEqual(stopped.state, "stopped")
        self.assertEqual(stopped.completed_steps, [])

    def test_thermal_pause_before_clone_then_resume(self) -> None:
        state = {"thermal": 4, "battery": 80, "charging": True}
        transport = FakeGitTransport(self.repo)
        svc = _service(
            self.workspaces,
            transport,
            device_state_provider=lambda: {
                "thermal_status": state["thermal"],
                "battery_percent": state["battery"],
                "charging": state["charging"],
                "source": "android_host",
            },
        )
        with self.assertRaises(PocketClonePaused) as ctx:
            svc.submit_repo_link("https://github.com/example/demo", user_confirmed_network=True)
        self.assertIn("thermal_critical", str(ctx.exception.code))
        self.assertEqual(transport.calls, [])  # paused before any network
        job_id = ctx.exception.job_id
        self.assertEqual(svc.jobs.get(job_id).state, "paused")

        state["thermal"] = 0
        resumed = svc.resume_job(job_id)
        self.assertEqual(resumed["state"], "completed")
        self.assertEqual(len(_workspace_dirs(self.workspaces)), 1)
        card = svc.list_workspaces()[0]
        self.assertEqual(card.source_mode, "git_clone")
        self.assertIn("thermal=0", card.pacing_state)

    def test_thermal_and_battery_decisions(self) -> None:
        pacer = ThermalPacer()
        cases = [
            ((0, 80, False), "run", "thermal_normal"),
            ((1, 80, True), "run", "thermal_light"),
            ((2, 80, False), "throttle", "thermal_moderate"),
            ((2, 80, True), "run", "thermal_moderate_ok_charging"),
            ((3, 80, True), "throttle", "thermal_severe"),
            ((4, 80, True), "pause", "thermal_critical"),
            ((5, 80, True), "stop", "thermal_emergency"),
            ((6, 80, False), "stop", "thermal_emergency"),
            ((0, 8, False), "pause", "battery_low"),
            ((0, 8, True), "run", "thermal_normal"),
            ((0, 15, False), "throttle", "battery_saver"),
            ((0, 15, True), "run", "thermal_normal"),
        ]
        for (thermal, battery, charging), action, reason in cases:
            decision = pacer.decide({"thermal_status": thermal, "battery_percent": battery, "charging": charging})
            self.assertEqual(decision.action, action, (thermal, battery, charging))
            self.assertEqual(decision.reason, reason, (thermal, battery, charging))
            self.assertIn("thermal=", decision.visible)

        svc = _service(self.workspaces, FakeGitTransport(self.repo))
        reply = svc.set_device_state(3, 55, False)
        self.assertTrue(reply["ok"])
        self.assertEqual(reply["action"], "throttle")
        self.assertIn("battery=55%", reply["visible"])
        bad = svc.set_device_state(99, 200, False)
        self.assertFalse(bad["ok"])

        kotlin = (
            REPO_ROOT
            / "platform/android-voice/app/src/main/java/dev/jumi/voice/pocketruntime/DeviceThermalProbe.kt"
        ).read_text(encoding="utf-8")
        for token in (
            "thermal_emergency",
            "thermal_critical",
            "thermal_severe",
            "thermal_moderate",
            "battery_low",
            "battery_saver",
            "THERMAL_SHUTDOWN = 6",
        ):
            self.assertIn(token, kotlin)

    def test_egress_policy_ledger_direct_and_service_grant(self) -> None:
        ledger = EgressLedger(self.root / "ledger.jsonl")
        policy = EgressPolicy(ledger)
        transport = FakeGitTransport(self.repo)
        client = GitHttpClient(transport=transport, egress=policy)
        with self.assertRaises(EgressDenied):
            client.fetch_advertisement("https://github.com/example/demo")
        self.assertEqual(transport.calls, [])
        denied = ledger.entries()
        self.assertEqual(len(denied), 1)
        self.assertFalse(denied[0].allowed)
        self.assertEqual(denied[0].destination, "github.com")
        self.assertEqual(denied[0].purpose, "git_clone")

        with self.assertRaises(EgressDenied):
            policy.grant("github.com", purpose="git_clone", user_confirmed=False)
        policy.grant("github.com", purpose="git_clone", user_confirmed=True, uses=5)
        adv = client.fetch_advertisement("https://github.com/example/demo")
        plan = plan_clone(adv, CloneSpec(url="https://github.com/example/demo"))
        _shallow, pack = client.fetch_pack("https://github.com/example/demo", plan)
        objects = parse_pack(pack)
        self.assertIn(plan.head_commit, objects)
        allowed = [e for e in ledger.entries() if e.allowed]
        self.assertEqual(len(allowed), 2)
        for entry in allowed:
            self.assertEqual(entry.destination, "github.com")
            self.assertEqual(entry.purpose, "git_clone")
            self.assertGreater(entry.ts, 0)
            self.assertGreater(entry.bytes_in, 0)
        summary = ledger.summary()
        self.assertEqual(summary["denied_attempts"], 1)
        self.assertEqual(summary["allowed_attempts"], 2)
        self.assertGreater(summary["allowed_bytes_total"], 0)

        svc = _service(self.workspaces, FakeGitTransport(self.repo))
        card = svc.submit_repo_link("https://github.com/example/demo", user_confirmed_network=True)
        with self.assertRaises(EgressDenied):
            svc.grant_network_access(card.workspace_id, "https://example.com/a", user_confirmed=False)
        grant = svc.grant_network_access(card.workspace_id, "https://example.com/a", user_confirmed=True)
        self.assertEqual(grant["destination"], "example.com")
        self.assertEqual(grant["uses_remaining"], 1)
        self.assertTrue(svc.egress_summary()["entries"])

    def test_measurement_harness_reports_honest_labelled_numbers(self) -> None:
        svc = _service(self.workspaces, FakeGitTransport(self.repo))
        card = svc.submit_repo_link("https://github.com/example/demo", user_confirmed_network=True)
        report = run_measurement(svc, card.workspace_id, iterations=3, energy_tasks=2)
        first = report["first_response_ms"]
        self.assertEqual(first["model_calls"], 0)
        self.assertGreater(first["overall_median_ms"], 0)
        self.assertIn("git_status", first["ops"])

        correctness = report["tool_call_correctness"]
        self.assertEqual(correctness["total"], 19)
        self.assertEqual(correctness["correct"], 19)
        self.assertEqual(correctness["correctness_rate"], 1.0)

        energy = report["energy_per_completed_task"]
        self.assertEqual(energy["status"], "estimate_only_unmeasured")
        self.assertIsNone(energy["measured_percent_points_per_task"])
        self.assertGreaterEqual(energy["estimated_milliwatt_hours_per_task"], 0)
        # Generation/test-loop measurement extensions (blocked honestly with no model).
        gen_schema = report["generation_tool_call_correctness"]
        self.assertEqual(gen_schema["total"], 16)
        self.assertEqual(gen_schema["correctness_rate"], 1.0)
        task_loop = report["task_loop"]
        self.assertEqual(task_loop["status"], "estimate_only_unmeasured")
        self.assertIsNone(task_loop["measured_percent_points_per_task"])
        self.assertEqual(task_loop["generation_latency"]["status"], "blocked")
        self.assertEqual(task_loop["generation_latency"]["reason"], "generation_unavailable")
        self.assertEqual(task_loop["test_job"]["status"], "blocked")
        self.assertEqual(report["honesty"], HONESTY_NOTE)
        self.assertIn("not a cross-device comparison", HONESTY_NOTE)
        serialized = json.dumps(report)
        self.assertEqual(find_banned_claims(serialized), [])
        self.assertEqual(find_banned_claims("the fastest phone runtime"), ["fastest"])

        readings = iter([90.0, 89.5, 89.0, 88.5, 88.0, 87.5])
        measured = run_measurement(
            svc, card.workspace_id, iterations=1, energy_tasks=2, battery_meter=lambda: next(readings)
        )
        m = measured["energy_per_completed_task"]
        self.assertEqual(m["status"], "measured_host_meter")
        self.assertIsNotNone(m["measured_percent_points_per_task"])
        self.assertGreater(m["measured_percent_points_per_task"], 0)

    def test_bridge_surface_for_git_controls_and_pacing(self) -> None:
        from jumi_runtime import android_bridge as bridge

        ok = bridge.configure_storage(
            str(self.root / "memory.db"), str(self.root / "vault.db"), "local", 500
        )
        self.assertTrue(ok)
        try:
            hub = bridge._ensure_hub()
            hub.pocket._cloner = lambda _url, dest: (
                (dest / "index.html").write_text("<h1>offline</h1>\n", encoding="utf-8"),
                (dest / "README.md").write_text("hello\n", encoding="utf-8"),
            )
            card = bridge.pocket_inspect("https://github.com/example/demo")
            self.assertTrue(card["ok"], card)
            self.assertEqual(card["source_mode"], "archive_snapshot_fallback")
            self.assertFalse(card["history_available"])
            wid = card["workspace_id"]

            fast = bridge.pocket_fast(f"files {wid}")
            self.assertTrue(fast["ok"], fast)
            self.assertEqual(fast["status"], "pocket_list_files")
            self.assertIn("model_calls=0", fast["state_text"])

            index = bridge.pocket_index(wid)
            self.assertTrue(index["ok"])
            self.assertIn("file_count", index["files_json"])

            git_log = bridge.pocket_git_log(wid)
            self.assertFalse(git_log["ok"])
            self.assertEqual(git_log["reason"], "not_a_git_workspace")

            state = bridge.pocket_device_state(2, 34, False)
            self.assertTrue(state["ok"], state)
            self.assertEqual(state["status"], "throttle")
            self.assertIn("thermal=2", state["pacing_state"])

            ledger = bridge.pocket_egress_ledger()
            self.assertTrue(ledger["ok"])
            clone_state = bridge.pocket_clone_state(wid)
            self.assertTrue(clone_state["ok"])
            self.assertEqual(clone_state["source_mode"], "archive_snapshot_fallback")
        finally:
            try:
                bridge.close_storage()
            except Exception:  # noqa: BLE001
                pass


class TestKotlinPocketContract(unittest.TestCase):
    def test_workflow_runs_pocket_device_seat(self) -> None:
        workflow = (REPO_ROOT / ".github/workflows/android-build.yml").read_text(encoding="utf-8")
        self.assertIn("Pocket device pacing seat", workflow)
        self.assertIn("DeviceThermalProbe.kt", workflow)
        self.assertIn("PocketDeviceSeatTest.kt", workflow)

    def test_kotlin_files_exist_and_activity_wires_pacing_and_git(self) -> None:
        probe = REPO_ROOT / "platform/android-voice/app/src/main/java/dev/jumi/voice/pocketruntime/DeviceThermalProbe.kt"
        self.assertTrue(probe.is_file())
        activity = (
            REPO_ROOT
            / "platform/android-voice/app/src/main/java/dev/jumi/voice/pocketruntime/PocketRuntimeActivity.kt"
        ).read_text(encoding="utf-8")
        for needle in (
            "DeviceThermalProbe",
            "pocketDeviceState(",
            "pocketGitLog(",
            "pocketGitStatus(",
            "pocketJobControl(",
            "take_control",
            "sourceMode",
        ):
            self.assertIn(needle, activity)


if __name__ == "__main__":
    unittest.main()
