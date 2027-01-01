"""Regression coverage for concurrent display sessions and focused code edits."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import json
import threading
import time

import pytest

from jumi_runtime.hidden_sessions import HiddenDisplayHost
from jumi_runtime.model import Proposal, ScriptedModel
from jumi_runtime.pocket_runtime.codeloop import select_relevant_files
from jumi_runtime.pocket_runtime.jobs import JobPaused, PocketJobRunner, PocketJobStore
from jumi_runtime.pocket_runtime.service import PocketRuntimeService


def wait_until(predicate):
    deadline = time.monotonic() + 3
    while not predicate():
        if time.monotonic() >= deadline:
            raise AssertionError("condition did not become true")
        time.sleep(0.005)


def test_independent_displays_and_fifo():
    ids = {"a": 1, "b": 2}
    host = HiddenDisplayHost(lambda aid: {"ok": True, "display_id": ids[aid]})
    a = host.acquire("a")["session"]
    b = host.acquire("b")["session"]
    entered, finish = threading.Event(), threading.Event()
    order = []

    def first():
        order.append(1)
        entered.set()
        assert finish.wait(3)

    with ThreadPoolExecutor(max_workers=4) as pool:
        f1 = pool.submit(a.run, "first", first)
        assert entered.wait(3)
        try:
            f2 = pool.submit(a.run, "second", lambda: order.append(2))
            wait_until(lambda: a.queue_depth == 2)
            f3 = pool.submit(a.run, "third", lambda: order.append(3))
            wait_until(lambda: a.queue_depth == 3)
            assert pool.submit(b.run, "independent", lambda: "done").result(2) == "done"
        finally:
            finish.set()
        for future in (f1, f2, f3):
            future.result(3)
    assert order == [1, 2, 3]


def test_release_waits_for_active_operation_and_cancels_waiters():
    released = []
    host = HiddenDisplayHost(lambda _: {"ok": True, "display_id": 1},
                             release_provider=lambda aid: released.append(aid))
    session = host.acquire("a")["session"]
    entered, finish = threading.Event(), threading.Event()

    def active():
        entered.set()
        assert finish.wait(3)

    with ThreadPoolExecutor(max_workers=3) as pool:
        running = pool.submit(session.run, "active", active)
        assert entered.wait(3)
        try:
            waiting = pool.submit(session.run, "waiting", lambda: None)
            wait_until(lambda: session.queue_depth == 2)
            closing = pool.submit(host.release, "a")
            wait_until(lambda: session.closed)
            assert not released
            assert not host.acquire("a")["ok"]
            with pytest.raises(RuntimeError, match="hidden_display_closed"):
                waiting.result(2)
        finally:
            finish.set()
        running.result(3)
        assert closing.result(3)["ok"]
    assert released == ["a"]


def test_reentrant_session_does_not_deadlock():
    host = HiddenDisplayHost(lambda _: {"ok": True, "display_id": 1})
    session = host.acquire("a")["session"]
    with pytest.raises(RuntimeError, match="hidden_session_reentrant"):
        session.run("outer", lambda: session.run("inner", lambda: None))
    assert session.queue_depth == 0


def test_index_selects_explicit_file_and_its_dependency():
    index = {"paths": ["a.py", "z.py", "other.py"],
             "references": [{"path": "z.py", "defined_in": "a.py", "name": "compute"}]}
    files = select_relevant_files(index, "fix z.py", lambda path: (path, "sha"), max_files=2)
    assert [f.relative_path for f in files] == ["z.py", "a.py"]


def test_job_stop_wins_over_pause_and_completed_state_is_stable(tmp_path):
    store = PocketJobStore(tmp_path)
    job = store.create("test", ["step"])

    def step(_):
        store.request_stop(job.job_id)
        raise JobPaused("pause")

    assert PocketJobRunner(store).run(job.job_id, {"step": step}).state == "stopped"
    done = store.create("test", ["step"])
    assert PocketJobRunner(store).run(done.job_id, {"step": lambda _: {}}).state == "completed"
    assert store.request_stop(done.job_id).state == "completed"


def test_segment_edit_preserves_unseen_file_content(tmp_path):
    src = tmp_path / "source"
    src.mkdir()
    original = "# heading\n" + "# padding\n" * 1000 + "value = 3\n"
    (src / "large.py").write_bytes(original.encode("utf-8"))
    call = {"tool": "pocket_gen_propose_segment", "arguments": {
        "relative_path": "large.py", "old_text": "value = 3", "replacement_text": "value = 2"}}
    model = ScriptedModel([Proposal(kind="answer", answer=json.dumps(call))])
    service = PocketRuntimeService(tmp_path / "workspaces", generator=model)
    wid = service.submit_local_snapshot(src, source_label="fixture").workspace_id
    result = service.generate_patch(wid, "fix value in large.py")
    assert result["status"] == "patch_ready"
    assert "+value = 2" in result["diff_text"]
    assert service.read_file(wid, "large.py")[1] == __import__("hashlib").sha256(original.encode()).hexdigest()


def test_multiple_segments_preserve_other_lines_and_files(tmp_path):
    src = tmp_path / "source"
    src.mkdir()
    originals = {"a.py": "# filler\n" * 1000 + "alpha = 1\n",
                 "b.py": "# filler\n" * 1000 + "beta = 1\n"}
    for name, content in originals.items():
        (src / name).write_bytes(content.encode())
    edits = [{"relative_path": "a.py", "old_text": "alpha = 1", "replacement_text": "alpha = 2"},
             {"relative_path": "b.py", "old_text": "beta = 1", "replacement_text": "beta = 2"}]
    call = {"tool": "pocket_gen_propose_segments", "arguments": {"edits_json": json.dumps(edits)}}
    model = ScriptedModel([Proposal(kind="answer", answer=json.dumps(call))])
    service = PocketRuntimeService(tmp_path / "workspaces", generator=model)
    wid = service.submit_local_snapshot(src, source_label="fixture").workspace_id
    result = service._generate_proposal(wid, "change alpha and beta", max_files=4)
    files = {item["relative_path"]: item["replacement"] for item in result["proposed"]["files"]}
    assert files["a.py"] == originals["a.py"].replace("alpha = 1", "alpha = 2")
    assert files["b.py"] == originals["b.py"].replace("beta = 1", "beta = 2")
