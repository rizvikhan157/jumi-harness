"""Bounded static navigation for Python and Kotlin workspace files."""

from __future__ import annotations

import ast
from bisect import bisect_right
import re
from collections import deque
from pathlib import PurePosixPath
from typing import Any

MAX_FACTS = 500
_KOTLIN_MASK = re.compile(r'//[^\n]*|/\*[\s\S]*?\*/|"""[\s\S]*?"""|"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'')
_KOTLIN_IMPORT = re.compile(r"^\s*import\s+([\w.]+(?:\.\*)?)(?:\s+as\s+(\w+))?", re.M)
_KOTLIN_PACKAGE = re.compile(r"^\s*package\s+([\w.]+)", re.M)
_KOTLIN_DECL = re.compile(r"\b(class|interface|object|typealias|fun)\s+(?:<[^>]+>\s*)?(?:[\w.<>?]+\.)?([A-Za-z_]\w*)")
_CALL = re.compile(r"\b([A-Za-z_]\w*)\s*\(")


def _blank(match: re.Match[str]) -> str:
    return "".join("\n" if c == "\n" else " " for c in match.group())


def source_facts(path: str, text: str) -> dict[str, Any]:
    """Extract evidence, retaining line numbers and reporting incomplete parsing."""
    imports: list[dict[str, Any]] = []
    calls: list[dict[str, Any]] = []
    declarations: list[dict[str, Any]] = []
    package = ""
    complete = True
    if path.endswith(".py"):
        try:
            tree = ast.parse(text, filename=path)
        except (SyntaxError, ValueError, RecursionError):
            return {"imports": [], "calls": [], "declarations": [], "package": "", "complete": False}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imports.extend({"module": a.name, "level": 0, "line": node.lineno} for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                imports.append({"module": node.module or "", "level": node.level, "line": node.lineno,
                                "names": [a.name for a in node.names]})
            elif isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                declarations.append({"name": node.name, "line": node.lineno,
                                     "kind": "class" if isinstance(node, ast.ClassDef) else "function"})
            elif isinstance(node, ast.Call):
                name = node.func.id if isinstance(node.func, ast.Name) else (
                    node.func.attr if isinstance(node.func, ast.Attribute) else "")
                if name:
                    calls.append({"name": name, "line": node.lineno})
    elif path.endswith((".kt", ".kts")):
        clean = _KOTLIN_MASK.sub(_blank, text)
        newlines = [m.start() for m in re.finditer("\n", clean)]
        line = lambda pos: bisect_right(newlines, pos - 1) + 1
        pkg = _KOTLIN_PACKAGE.search(clean)
        package = pkg.group(1) if pkg else ""
        imports = [{"module": m.group(1), "alias": m.group(2) or "", "level": 0,
                    "line": line(m.start(1))} for m in _KOTLIN_IMPORT.finditer(clean)]
        decl_positions = set()
        cursor = depth = 0
        for match in _KOTLIN_DECL.finditer(clean):
            between = clean[cursor:match.start()]
            depth += between.count("{") - between.count("}")
            declarations.append({"name": match.group(2), "kind": match.group(1),
                                 "line": line(match.start(2)), "top_level": depth == 0})
            decl_positions.add(match.start(2))
            cursor = match.start()
        calls = [{"name": m.group(1), "line": line(m.start(1))} for m in _CALL.finditer(clean)
                 if m.start(1) not in decl_positions]
    else:
        complete = False
    for values in (imports, calls, declarations):
        if len(values) > MAX_FACTS:
            complete = False
            del values[MAX_FACTS:]
    return {"imports": imports, "calls": calls, "declarations": declarations,
            "package": package, "complete": complete}


def dependency_graph(facts: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Resolve only unique module/package matches and preserve ambiguous imports."""
    paths = set(facts)
    kotlin: dict[str, set[str]] = {}
    for path, info in facts.items():
        package = info.get("package") or ""
        for decl in info.get("declarations") or []:
            name = decl["name"]
            if package and decl.get("top_level") and decl["kind"] in ("class", "interface", "object", "typealias", "fun"):
                kotlin.setdefault(package + "." + name, set()).add(path)
    edges: dict[str, list[str]] = {}
    unresolved: dict[str, list[dict[str, Any]]] = {}
    for path, info in facts.items():
        targets: set[str] = set()
        unknown = []
        for imp in info.get("imports") or []:
            module = imp["module"]
            level = imp.get("level", 0)
            if path.endswith(".py"):
                parts = module.split(".") if module else []
                if level:
                    parent = list(PurePosixPath(path).parent.parts)
                    if level > len(parent) + 1:
                        unknown.append(imp)
                        continue
                    prefixes = ["/".join(parent[:len(parent) - level + 1] + parts)]
                else:
                    prefix = "/".join(parts)
                    prefixes = [prefix, "src/" + prefix]
                matches = {p for prefix in prefixes for p in (prefix + ".py", prefix + "/__init__.py")
                           if p in paths}
                if level and not module:
                    submodules = set()
                    for prefix in prefixes:
                        for name in imp.get("names", []):
                            candidate = "/".join(p for p in (prefix, name) if p) + ".py"
                            if candidate in paths:
                                submodules.add(candidate)
                            package = "/".join(p for p in (prefix, name, "__init__.py") if p)
                            if package in paths:
                                submodules.add(package)
                    if submodules:
                        targets.update(submodules - {path})
                        continue
            else:
                matches = kotlin.get(module, set())
            if len(matches) == 1:
                targets.update(matches - {path})
            else:
                unknown.append({**imp, "candidates": sorted(matches)})
        edges[path] = sorted(targets)
        if unknown:
            unresolved[path] = unknown
    return {"edges": edges, "unresolved": unresolved,
            "complete": all(f.get("complete", False) for f in facts.values())}


def traverse(graph: dict[str, Any], start: str, *, max_nodes: int = 100, max_depth: int = 4) -> dict[str, Any]:
    cap = max(1, min(max_nodes, 1000))
    depth = max(0, min(max_depth, 20))
    edges = graph.get("edges") or {}
    if start not in edges:
        return {"paths": [], "truncated": False, "found": False}
    queue = deque([(start, 0)])
    seen = {start}
    truncated = False
    while queue:
        path, level = queue.popleft()
        for child in edges.get(path, []):
            if child in seen:
                continue
            if level >= depth or len(seen) >= cap:
                truncated = True
                continue
            seen.add(child)
            queue.append((child, level + 1))
    return {"paths": sorted(seen), "truncated": truncated, "found": True}


def definitions(index: dict[str, Any], name: str) -> dict[str, Any]:
    candidates = [{"path": s["path"], "line": s["line"], "kind": s["kind"]}
                  for s in index.get("symbols", []) if s.get("name") == name]
    return {"name": name, "candidates": candidates, "ambiguous": len(candidates) > 1,
            "truncated": bool(index.get("truncated"))}


def call_references(index: dict[str, Any], name: str, *, limit: int = 100) -> dict[str, Any]:
    """Return syntactic call sites and all definition candidates without type guessing."""
    cap = max(1, min(limit, 1000))
    hits = []
    complete = not bool(index.get("truncated"))
    for path, entry in (index.get("files") or {}).items():
        facts = entry.get("source_facts")
        if not isinstance(facts, dict):
            continue
        complete = complete and bool(facts.get("complete"))
        for call in facts.get("calls") or []:
            if call["name"] == name:
                hits.append({"path": path, "line": call["line"]})
    return {"name": name, "calls": hits[:cap], "truncated": len(hits) > cap or not complete,
            "definitions": definitions(index, name)["candidates"], "resolution": "syntax_only"}
