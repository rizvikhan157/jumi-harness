#!/usr/bin/env python3
"""Run the Pocket Runtime measurement harness against a local git fixture.

Builds a throwaway git repository, serves it through the real Git smart-HTTP
protocol (via `git upload-pack --stateless-rpc`, no sockets), clones it with
Jumi's pure-Python engine, and measures the no-model fast path, strict
tool-call correctness and labelled energy-per-task on this host.

Usage:
    python3 tools/pocket-bench/run_bench.py [--iterations N] [--energy-tasks N] [--out FILE]
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "platform/android-voice/app/src/main/python"))

from jumi_runtime.pocket_runtime.egress import EgressLedger, EgressPolicy  # noqa: E402
from jumi_runtime.pocket_runtime.gitengine import GitHttpClient  # noqa: E402
from jumi_runtime.pocket_runtime.measure import run_measurement  # noqa: E402
from jumi_runtime.pocket_runtime.service import PocketRuntimeService  # noqa: E402


def _git(args: list[str], cwd: Path, env: dict[str, str] | None = None) -> str:
    merged = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0"}
    if env:
        merged.update(env)
    proc = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, env=merged)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr[:200])
    return proc.stdout


def _build_fixture(root: Path) -> Path:
    repo = root / "fixture"
    repo.mkdir(parents=True)
    _git(["init", "-q", "-b", "main"], repo)
    (repo / "README.md").write_text("# fixture\nhello pocket\n", encoding="utf-8")
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text(
        "class Greeter:\n    def greet(self):\n        return 'hello'\n\ndef helper(x):\n    return x\n",
        encoding="utf-8",
    )
    _git(["add", "-A"], repo)
    _git(
        ["-c", "user.name=Bench", "-c", "user.email=bench@example.com", "commit", "-q", "-m", "init"],
        repo,
        {"GIT_AUTHOR_DATE": "1700000000 +0000", "GIT_COMMITTER_DATE": "1700000000 +0000"},
    )
    return repo


def _make_transport(repo: Path):
    def transport(method, url, headers, body):
        if method == "GET":
            adv = subprocess.run(
                ["git", "upload-pack", "--stateless-rpc", "--advertise-refs", str(repo)],
                capture_output=True,
                check=True,
            ).stdout
            payload = b"# service=git-upload-pack\n"
            prefix = f"{len(payload) + 4:04x}".encode() + payload + b"0000"
            return 200, {}, prefix + adv
        resp = subprocess.run(
            ["git", "upload-pack", "--stateless-rpc", str(repo)], input=body, capture_output=True
        )
        return 200, {}, resp.stdout

    return transport


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--iterations", type=int, default=25)
    parser.add_argument("--energy-tasks", type=int, default=10)
    parser.add_argument("--out", type=str, default="")
    args = parser.parse_args()

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        fixture = _build_fixture(root)
        workspaces = root / "workspaces"
        egress = EgressPolicy(EgressLedger(workspaces / "_egress" / "ledger.jsonl"))
        client = GitHttpClient(transport=_make_transport(fixture), egress=egress)
        svc = PocketRuntimeService(workspaces, git_client=client, egress=egress)
        card = svc.submit_repo_link(
            "https://github.com/example/pocket-bench-fixture", user_confirmed_network=True
        )
        report = run_measurement(
            svc,
            card.workspace_id,
            iterations=args.iterations,
            energy_tasks=args.energy_tasks,
        )
        report["workload"] = {
            "repo_files": card.index_files,
            "source_mode": card.source_mode,
            "measured_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        text = json.dumps(report, indent=2, sort_keys=True) + "\n"
        if args.out:
            Path(args.out).write_text(text, encoding="utf-8")
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
