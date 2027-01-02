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
