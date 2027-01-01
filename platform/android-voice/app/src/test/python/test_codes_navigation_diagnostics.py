import hashlib
import json
from pathlib import Path

import pytest

from jumi_runtime.model import Proposal, ScriptedModel
from jumi_runtime.pocket_runtime.code_search import search_code
from jumi_runtime.pocket_runtime.diagnostics import extract_diagnostics, failure_context
from jumi_runtime.pocket_runtime.codeloop import select_diagnostic_files
from jumi_runtime.pocket_runtime.service import PocketRuntimeService
from jumi_runtime.pocket_runtime.testrunner import _python_plan


def test_search_pages_do_not_drop_matches(tmp_path):
    (tmp_path / "a.py").write_bytes(b"hit one\nhit two\nhit three\n")
    (tmp_path / "b.py").write_bytes(b"hit four\n")

    def read(rel):
        data = (tmp_path / rel).read_bytes()
        return data.decode(), hashlib.sha256(data).hexdigest()

    cursor = {"offset": 0, "start_line": 1}
    found = []
    for _ in range(10):
        page = search_code(tmp_path, read, "hit", limit=2, **cursor)
        found.extend((m["path"], m["line"]) for m in page["matches"])
        if page["complete"]:
            break
        cursor = {"offset": page["next_offset"], "start_line": page["next_line"]}
    assert found == [("a.py", 1), ("a.py", 2), ("a.py", 3), ("b.py", 1)]
    assert page["complete"]


def test_search_prefix_and_invalid_cursor(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("needle", encoding="utf-8")
    (tmp_path / "b.py").write_text("needle", encoding="utf-8")
    read = lambda rel: ((tmp_path / rel).read_text(encoding="utf-8"), "sha")
    result = search_code(tmp_path, read, "needle", prefix="src")
    assert [m["path"] for m in result["matches"]] == ["src/a.py"]
    with pytest.raises(ValueError):
        search_code(tmp_path, read, "needle", prefix="../")


def test_compiler_diagnostics_and_log_tail():
    log = "e: file:///app/Main.kt:12:7 Unresolved reference: foo\n"
    log += "src/app.ts(4,2): error TS2304: Cannot find name 'x'.\n"
    log += 'File "app.py", line 9, in run\n'
    rows = extract_diagnostics(log)
    assert [(r["path"], r["line"], r["column"]) for r in rows] == [
        ("/app/Main.kt", 12, 7), ("src/app.ts", 4, 2), ("app.py", 9, 0)]
    context = failure_context("x" * 8000, log + "BUILD FAILED")
    assert "Main.kt:12:7" in context
    assert "BUILD FAILED" in context
    assert len(context) <= 4000


def test_generation_can_search_then_edit(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    (src / "a.py").write_bytes(b"# first\nvalue = 3\n")
    calls = [
        {"tool": "pocket_gen_search", "arguments": {"query": "value"}},
        {"tool": "pocket_gen_propose_segment", "arguments": {
            "relative_path": "a.py", "old_text": "value = 3", "replacement_text": "value = 2"}},
    ]
    model = ScriptedModel([Proposal(kind="answer", answer=json.dumps(c)) for c in calls])
    svc = PocketRuntimeService(tmp_path / "workspaces", generator=model)
    wid = svc.submit_local_snapshot(src).workspace_id
    result = svc.generate_patch(wid, "fix value")
    assert result["status"] == "patch_ready"
    assert "a.py:2: value = 3" in model.seen[1]


def test_nested_pytest_suites_are_included(tmp_path):
    for rel in ("tests/test_root.py", "app/src/test/python/test_phone.py"):
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"import pytest\n")
    plan = _python_plan(tmp_path)
    assert plan.ready
    assert set(plan.targets) == {"tests", "app/src/test/python/test_phone.py"}


def test_search_files_follows_cursor_and_deduplicates(tmp_path, monkeypatch):
    svc = PocketRuntimeService(tmp_path / "workspaces")
    pages = iter([
        {"matches": [{"path": "a.py"}, {"path": "a.py"}], "complete": False,
         "next_offset": 0, "next_line": 3},
        {"matches": [{"path": "b.py"}], "complete": True},
    ])
    monkeypatch.setattr(svc, "search_code", lambda *args, **kwargs: next(pages))
    assert svc.search_files("unused", "needle") == ["a.py", "b.py"]


def test_repair_context_reads_near_error_and_skips_external_paths():
    content = "".join(f"line {i}\n" for i in range(1, 101))
    reads = []

    def read(rel):
        reads.append(rel)
        return content, "sha"

    files = select_diagnostic_files(
        "src/app.py:70:2 error here\n/other/app.py:2:1 error there", read,
    )
    assert reads == ["src/app.py"]
    assert files[0].start_line == 45
    assert "line 70\n" in files[0].content
    assert files[0].truncated
