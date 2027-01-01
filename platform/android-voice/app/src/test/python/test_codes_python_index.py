from jumi_runtime.pocket_runtime.index import _extract_references, _extract_symbols


def test_python_multiline_and_nested_definitions():
    source = "class Example:\n    async def work(\n        self,\n    ):\n        def inner():\n            pass\n"
    symbols = _extract_symbols("example.py", "Python", source)
    assert [(s["name"], s["line"], s["kind"]) for s in symbols] == [
        ("Example", 1, "class"), ("work", 2, "function"), ("inner", 5, "function")]


def test_python_references_ignore_comments_and_strings():
    source = "# Widget\nvalue = 'Widget'\nresult = Widget()\n"
    refs = _extract_references(source, {"Widget": "widget.py"}, set(), "Python")
    assert refs == [{"name": "Widget", "line": 3}]


def test_incomplete_python_still_indexes_definitions():
    symbols = _extract_symbols("broken.py", "Python", "def work():\n    return (\n")
    assert symbols[0]["name"] == "work"
