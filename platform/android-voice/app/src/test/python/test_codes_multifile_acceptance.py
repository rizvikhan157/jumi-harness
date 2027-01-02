import json

import pytest

from jumi_runtime.pocket_runtime.service import PocketRuntimeService


@pytest.fixture
def workspace(tmp_path):
    src = tmp_path / "source"
    src.mkdir()
    (src / "a.py").write_bytes(b"old = 1\r\n")
    (src / "b.py").write_bytes(b"class Before: pass\n")
    service = PocketRuntimeService(tmp_path / "state")
    wid = service.submit_local_snapshot(src).workspace_id
    return service, wid, service._require(wid).workspace_path


def operations():
    return [
        {"operation": "edit", "relative_path": "a.py", "replacement": "new = 2\n"},
        {"operation": "rename", "relative_path": "b.py", "destination": "nested/c.py"},
        {"operation": "create", "relative_path": "last.py", "replacement": "last = True\n"},
    ]


def test_edit_create_rename_approve_and_undo(workspace):
    svc, wid, root = workspace
    original = {p: (root / p).read_bytes() for p in ("a.py", "b.py")}
    preview = svc.propose_file_operations(wid, operations())
    assert len(preview["files"]) == 4
    assert all(f["diff"] for f in preview["files"])
    assert all(f["hunks"] for f in preview["files"])
    with pytest.raises(PermissionError):
        svc.approve_patch(wid, preview["patch_id"])
    applied = svc.approve_patch(wid, preview["patch_id"], user_confirmed=True)
    assert applied["verified"]
    assert not (root / "b.py").exists()
    assert (root / "nested/c.py").read_bytes() == original["b.py"]
    index = svc.workspace_index(wid)
    assert "b.py" not in index["paths"] and "nested/c.py" in index["paths"]
    undo_id = svc.patches.load(preview["patch_id"])["undo_id"]
    svc.undo_apply(wid, undo_id, user_confirmed=True)
    assert {p: (root / p).read_bytes() for p in original} == original
    assert not (root / "nested/c.py").exists() and not (root / "last.py").exists()
    with pytest.raises(RuntimeError):
        svc.undo_apply(wid, undo_id, user_confirmed=True)


def test_stale_last_file_refuses_every_write(workspace):
    svc, wid, root = workspace
    preview = svc.propose_file_operations(wid, operations())
    (root / "last.py").write_bytes(b"external\n")
    with pytest.raises(RuntimeError, match="edit_conflict"):
        svc.approve_patch(wid, preview["patch_id"], user_confirmed=True)
    assert (root / "a.py").read_bytes() == b"old = 1\r\n"
    assert (root / "b.py").exists() and not (root / "nested/c.py").exists()
    assert (root / "last.py").read_bytes() == b"external\n"


def test_last_file_failure_rolls_back_all_touched_bytes(workspace, monkeypatch):
    svc, wid, root = workspace
    preview = svc.propose_file_operations(wid, operations())
    original_link = svc._publish_new_file

    def fail_last(src, dst, *args, **kwargs):
        if str(dst).endswith("last.py"):
            raise OSError("injected last-file failure")
        return original_link(src, dst, *args, **kwargs)

    monkeypatch.setattr(svc, "_publish_new_file", fail_last)
    with pytest.raises(RuntimeError, match="atomic_apply_failed_rolled_back"):
        svc.approve_patch(wid, preview["patch_id"], user_confirmed=True)
    assert (root / "a.py").read_bytes() == b"old = 1\r\n"
    assert (root / "b.py").read_bytes() == b"class Before: pass\n"
    assert not (root / "nested/c.py").exists()
    assert not (root / "last.py").exists()


def test_tool_gateway_only_previews_until_approval(workspace):
    svc, wid, root = workspace
    executor = svc.tool_executor()
    preview = executor.execute({"tool": "pocket_propose_file_operations", "arguments": {
        "workspace_id": wid, "operations_json": json.dumps(operations())}})
    assert preview.ok
    assert (root / "b.py").exists() and not (root / "last.py").exists()
    denied = executor.execute({"tool": "pocket_approve_patch", "arguments": {
        "workspace_id": wid, "patch_id": preview.result["patch_id"], "user_confirmed": False}})
    assert not denied.ok
    assert (root / "a.py").read_bytes() == b"old = 1\r\n"


def _symbol_project(tmp_path):
    src = tmp_path / "source"
    src.mkdir()
    (src / "b.py").write_bytes(b"class Before:\n    def run(self):\n        return 1\n")
    service = PocketRuntimeService(tmp_path / "state")
    wid = service.submit_local_snapshot(src).workspace_id
    return service, wid, service._require(wid).workspace_path


def test_rename_keeps_index_and_search_consistent_then_undo_restores(tmp_path):
    svc, wid, root = _symbol_project(tmp_path)
    preview = svc.propose_file_operations(
        wid, [{"operation": "rename", "relative_path": "b.py", "destination": "nested/c.py"}]
    )
    applied = svc.approve_patch(wid, preview["patch_id"], user_confirmed=True)
    assert applied["verified"] is True
    # old path gone (disk + #1 index + search + definitions)
    assert not (root / "b.py").exists()
    assert (root / "nested/c.py").read_bytes() == b"class Before:\n    def run(self):\n        return 1\n"
    index = svc.workspace_index(wid)
    assert "b.py" not in index["paths"] and "nested/c.py" in index["paths"]
    assert [m["path"] for m in svc.search_code(wid, "Before")["matches"]] == ["nested/c.py"]
    defs = svc.lookup_definitions(wid, "Before")
    assert [c["path"] for c in defs["candidates"]] == ["nested/c.py"]

    # undo is gated exactly like apply, then restores the prior tree + index
    with pytest.raises(PermissionError):
        svc.undo_apply(wid, applied["undo_id"])
    undone = svc.undo_apply(wid, applied["undo_id"], user_confirmed=True)
    assert undone["restored"] == ["b.py"] and undone["removed"] == ["nested/c.py"]
    assert (root / "b.py").read_bytes() == b"class Before:\n    def run(self):\n        return 1\n"
    assert not (root / "nested/c.py").exists()
    assert not (root / "nested").exists()  # created folder pruned, exact prior tree
    index = svc.workspace_index(wid, rebuild=True)
    assert "b.py" in index["paths"] and "nested/c.py" not in index["paths"]
    assert [m["path"] for m in svc.search_code(wid, "Before")["matches"]] == ["b.py"]
    assert [c["path"] for c in svc.lookup_definitions(wid, "Before")["candidates"]] == ["b.py"]
    with pytest.raises(RuntimeError, match="undo_already_undone"):
        svc.undo_apply(wid, applied["undo_id"], user_confirmed=True)


def test_rename_onto_existing_destination_and_duplicates_refused(tmp_path):
    svc, wid, root = _symbol_project(tmp_path)
    (root / "taken.py").write_bytes(b"already here\n")
    with pytest.raises(RuntimeError, match="edit_conflict"):
        svc.propose_file_operations(
            wid, [{"operation": "rename", "relative_path": "b.py", "destination": "taken.py"}]
        )
    with pytest.raises(ValueError, match="duplicate_or_excessive_edit_path"):
        svc.propose_file_operations(
            wid,
            [
                {"operation": "edit", "relative_path": "b.py", "replacement": "x = 1\n"},
                {"operation": "rename", "relative_path": "b.py", "destination": "c.py"},
            ],
        )
    # zero writes from refused proposals
    assert (root / "b.py").read_bytes() == b"class Before:\n    def run(self):\n        return 1\n"
    assert (root / "taken.py").read_bytes() == b"already here\n"


def test_stale_conflict_names_the_changed_file_and_writes_nothing(tmp_path):
    svc, wid, root = _symbol_project(tmp_path)
    preview = svc.propose_file_operations(
        wid,
        [
            {"operation": "edit", "relative_path": "b.py", "replacement": "class After: pass\n"},
            {"operation": "create", "relative_path": "fresh/new.py", "replacement": "new = 1\n"},
        ],
    )
    (root / "fresh").mkdir()
    (root / "fresh/new.py").write_bytes(b"external\n")
    with pytest.raises(RuntimeError, match="edit_conflict_file_changed_since_preview:fresh/new.py"):
        svc.approve_patch(wid, preview["patch_id"], user_confirmed=True)
    stored = svc.patches.load(preview["patch_id"])
    assert stored["status"] == "stale"
    assert stored["stale_files"] == ["fresh/new.py"]
    assert (root / "b.py").read_bytes() == b"class Before:\n    def run(self):\n        return 1\n"
    assert (root / "fresh/new.py").read_bytes() == b"external\n"
    assert [p.name for p in root.iterdir() if p.name.startswith(".jumi")] == []


def test_failed_apply_cleans_created_directories_too(workspace, monkeypatch):
    svc, wid, root = workspace
    preview = svc.propose_file_operations(
        wid,
        [
            {"operation": "edit", "relative_path": "a.py", "replacement": "new = 2\n"},
            {"operation": "create", "relative_path": "fresh/deep/n.py", "replacement": "n = 1\n"},
        ],
    )
    original_link = svc._publish_new_file

    def fail_last(src, dst, *args, **kwargs):
        if str(dst).endswith("n.py"):
            raise OSError("injected failure")
        return original_link(src, dst, *args, **kwargs)

    monkeypatch.setattr(svc, "_publish_new_file", fail_last)
    with pytest.raises(RuntimeError, match="atomic_apply_failed_rolled_back"):
        svc.approve_patch(wid, preview["patch_id"], user_confirmed=True)
    assert (root / "a.py").read_bytes() == b"old = 1\r\n"
    assert not (root / "fresh").exists()  # no orphan file, no orphan folder
    assert [p.name for p in root.iterdir() if p.name.startswith(".jumi")] == []


def test_generated_multifile_proposal_applies_atomically_and_undoes(tmp_path):
    from jumi_runtime.model import Proposal, ScriptedModel

    src = tmp_path / "source"
    src.mkdir()
    (src / "one.py").write_bytes(b"one = 1\n")
    (src / "two.py").write_bytes(b"two = 2\n")
    payload = json.dumps([
        {"relative_path": "one.py", "replacement": "one = 10\n"},
        {"relative_path": "two.py", "replacement": "two = 20\n"},
    ])
    model = ScriptedModel(
        [Proposal(kind="tool", tool="pocket_gen_propose_edits", args={"edits_json": payload})]
    )
    svc = PocketRuntimeService(tmp_path / "state", generator=model)
    wid = svc.submit_local_snapshot(src).workspace_id
    root = svc._require(wid).workspace_path
    reply = svc.generate_patch(wid, "update one and two")
    assert reply["status"] == "patch_ready"
    assert reply["file_count"] == 2
    assert {f["relative_path"] for f in reply["files"]} == {"one.py", "two.py"}
    # nothing written before approval
    assert (root / "one.py").read_bytes() == b"one = 1\n"
    assert (root / "two.py").read_bytes() == b"two = 2\n"
    applied = svc.approve_patch(wid, reply["patch_id"], user_confirmed=True)
    assert applied["verified"] is True and applied["file_count"] == 2
    assert (root / "one.py").read_bytes() == b"one = 10\n"
    assert (root / "two.py").read_bytes() == b"two = 20\n"
    undone = svc.undo_apply(wid, applied["undo_id"], user_confirmed=True)
    assert sorted(undone["restored"]) == ["one.py", "two.py"]
    assert (root / "one.py").read_bytes() == b"one = 1\n"
    assert (root / "two.py").read_bytes() == b"two = 2\n"
    # Creation stays explicit: a generated edit cannot create a missing file.
    creating = ScriptedModel([Proposal(kind="tool", tool="pocket_gen_propose_edits", args={
        "edits_json": json.dumps([{"relative_path": "three.py", "replacement": "three = 3\n"}])})])
    svc_creating = PocketRuntimeService(tmp_path / "state-create", generator=creating)
    wid2 = svc_creating.submit_local_snapshot(src).workspace_id
    from jumi_runtime.pocket_runtime.codeloop import GenerationFailed

    with pytest.raises(GenerationFailed):
        svc_creating.generate_patch(wid2, "add three")
    assert not (svc_creating._require(wid2).workspace_path / "three.py").exists()
