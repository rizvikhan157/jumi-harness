from jumi_runtime.pocket_runtime.code_graph import MAX_FACTS, definitions, source_facts, traverse
from jumi_runtime.pocket_runtime.index import build_index


def fixture(root):
    files = {
        "pkg/__init__.py": "",
        "pkg/a.py": "from .b import Beta\nclass Alpha: pass\n",
        "pkg/b.py": "from .a import Alpha\nclass Beta: pass\n",
        "android/A.kt": "package demo\nimport demo.Beta\nclass Alpha { fun run() { Beta() } }\n",
        "android/B.kt": "package demo\nimport demo.Alpha\nclass Beta\n",
    }
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content.encode())


def test_mixed_definitions_references_and_cycles(tmp_path):
    fixture(tmp_path)
    index = build_index(tmp_path)
    result = definitions(index, "Alpha")
    assert result["ambiguous"]
    assert {c["path"] for c in result["candidates"]} == {"pkg/a.py", "android/A.kt"}
    assert definitions(index, "Missing")["candidates"] == []
    graph = index["dependency_graph"]
    assert graph["edges"]["pkg/a.py"] == ["pkg/b.py"]
    assert graph["edges"]["android/A.kt"] == ["android/B.kt"]
    assert traverse(graph, "android/A.kt")["paths"] == ["android/A.kt", "android/B.kt"]
    assert traverse(graph, "android/A.kt", max_nodes=1)["truncated"]
    assert any(c["name"] == "Beta" for c in index["files"]["android/A.kt"]["source_facts"]["calls"])
    assert any(r["path"] == "pkg/a.py" and r["name"] == "Beta" for r in index["references"])


def test_incremental_edit_and_rename_remove_old_symbols(tmp_path):
    fixture(tmp_path)
    before = build_index(tmp_path)
    old = tmp_path / "android/B.kt"
    old.rename(tmp_path / "android/C.kt")
    (tmp_path / "pkg/a.py").write_bytes(b"class ReplacementName: pass\n")
    after = build_index(tmp_path, existing=before)
    assert "android/B.kt" not in after["files"]
    assert "android/C.kt" in after["files"]
    assert all(c["path"] != "android/B.kt" for c in definitions(after, "Beta")["candidates"])
    assert definitions(after, "ReplacementName")["candidates"]
    assert after["dependency_graph"]["edges"]["android/A.kt"] == ["android/C.kt"]


def test_fact_and_traversal_caps_are_explicit():
    facts = source_facts("many.kt", "class X {}\n" * (MAX_FACTS + 1))
    assert not facts["complete"]
    assert len(facts["declarations"]) == MAX_FACTS
    graph = {"edges": {"a": ["b"], "b": ["c"], "c": ["a"]}}
    assert traverse(graph, "a", max_depth=1)["truncated"]
    assert not traverse(graph, "missing")["found"]


def test_ambiguous_unimported_names_have_no_guessed_owner(tmp_path):
    (tmp_path / "a.py").write_bytes(b"class Widget: pass\n")
    (tmp_path / "b.py").write_bytes(b"class Widget: pass\n")
    (tmp_path / "caller.py").write_bytes(b"value = Widget()\n")
    index = build_index(tmp_path)
    assert len(definitions(index, "Widget")["candidates"]) == 2
    refs = [r for r in index["references"] if r["path"] == "caller.py" and r["name"] == "Widget"]
    assert refs and refs[0]["defined_in"] == ""


def test_repository_cap_is_reported_and_search_can_continue(tmp_path, monkeypatch):
    from jumi_runtime.pocket_runtime import index as index_module
    from jumi_runtime.pocket_runtime.code_search import search_code

    monkeypatch.setattr(index_module, "MAX_FILES", 3)
    for i in range(6):
        (tmp_path / f"file{i}.py").write_bytes(f"class Item{i}: pass\n".encode())
    index = build_index(tmp_path)
    assert index["truncated"] and index["file_count"] == 3
    assert definitions(index, "Item5")["truncated"]
    read = lambda rel: ((tmp_path / rel).read_text(encoding="utf-8"), "sha")
    page = search_code(tmp_path, read, "Item5", limit=1)
    assert page["matches"][0]["path"] == "file5.py"
