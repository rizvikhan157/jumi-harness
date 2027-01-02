"""Project index/catalog: files, languages, entry points and symbols.

Built after a clone and refreshed after an approved edit so later work can
query paths and symbols without re-reading the whole workspace.
"""

from __future__ import annotations

import ast
import hashlib
import io
import json
import os
import re
import tempfile
import tokenize
from pathlib import Path
from typing import Any

from .code_graph import dependency_graph, source_facts

SKIP_DIRS = frozenset({".git", ".tmp", "node_modules", "__pycache__", ".venv", "venv", "dist", "build"})
MAX_FILES = 5000
MAX_SCAN_BYTES = 256 * 1024
MAX_SYMBOLS_PER_FILE = 200
INDEX_VERSION = 6
MAX_REFS_PER_FILE = 20
MAX_REFERENCES = 4000
_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{2,}")
_REF_STOPWORDS = frozenset(
    {
        "the", "and", "for", "with", "this", "that", "from", "import", "return",
        "def", "class", "self", "none", "true", "false", "null", "var", "let",
        "const", "function", "public", "private", "static", "void", "string",
        "int", "bool", "new", "else", "elif", "while", "try", "except", "pass",
        "raise", "lambda", "package", "object", "interface", "override", "val",
        "fun", "when", "then", "endif", "include", "struct", "enum", "type",
    }
)

LANGUAGE_BY_EXT: dict[str, str] = {
    ".py": "Python",
    ".kt": "Kotlin",
    ".kts": "Kotlin",
    ".java": "Java",
    ".js": "JavaScript",
    ".mjs": "JavaScript",
    ".cjs": "JavaScript",
    ".jsx": "JavaScript",
    ".ts": "TypeScript",
    ".tsx": "TypeScript",
    ".html": "HTML",
    ".htm": "HTML",
    ".css": "CSS",
    ".scss": "SCSS",
    ".md": "Markdown",
    ".json": "JSON",
    ".xml": "XML",
    ".yml": "YAML",
    ".yaml": "YAML",
    ".sh": "Shell",
    ".bash": "Shell",
    ".c": "C",
    ".h": "C/C++ Header",
    ".cpp": "C++",
    ".cc": "C++",
    ".hpp": "C/C++ Header",
    ".go": "Go",
    ".rs": "Rust",
    ".rb": "Ruby",
    ".php": "PHP",
    ".swift": "Swift",
    ".dart": "Dart",
    ".sql": "SQL",
    ".aidl": "AIDL",
    ".gradle": "Gradle",
    ".toml": "TOML",
    ".txt": "Text",
}

ENTRY_FILENAMES = frozenset(
    {
        "index.html",
        "index.htm",
        "main.py",
        "app.py",
        "server.py",
        "manage.py",
        "__main__.py",
        "main.js",
        "index.js",
        "main.ts",
        "index.ts",
        "main.go",
        "main.rs",
        "main.c",
        "main.cpp",
        "main.dart",
        "index.php",
        "Program.cs",
    }
)

_SYMBOL_PATTERNS: dict[str, tuple[re.Pattern[str], ...]] = {
    "Python": (
        re.compile(r"^\s*(?:async\s+)?def\s+([A-Za-z_]\w*)\s*\("),
        re.compile(r"^\s*class\s+([A-Za-z_]\w*)"),
    ),
    "JavaScript": (
        re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s+([A-Za-z_$][\w$]*)"),
        re.compile(r"^\s*(?:export\s+)?class\s+([A-Za-z_$][\w$]*)"),
        re.compile(r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?\("),
    ),
    "TypeScript": (
        re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s+([A-Za-z_$][\w$]*)"),
        re.compile(r"^\s*(?:export\s+)?(?:abstract\s+)?class\s+([A-Za-z_$][\w$]*)"),
        re.compile(r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?\("),
        re.compile(r"^\s*(?:export\s+)?interface\s+([A-Za-z_$][\w$]*)"),
    ),
    "Kotlin": (
        re.compile(r"\b(?:fun|class|object|interface)\s+([A-Za-z_]\w*)"),
    ),
    "Java": (
        re.compile(r"\b(?:class|interface|enum|record)\s+([A-Za-z_]\w*)"),
        re.compile(r"^\s*(?:public|private|protected|static|final|\s)+\s*[\w<>\[\]]+\s+([A-Za-z_]\w*)\s*\("),
    ),
    "Go": (
        re.compile(r"^\s*func\s+(?:\([^)]*\)\s*)?([A-Za-z_]\w*)"),
        re.compile(r"^\s*type\s+([A-Za-z_]\w*)\s+struct"),
    ),
    "Rust": (
        re.compile(r"^\s*(?:pub\s+)?(?:async\s+)?(?:fn|struct|enum|trait)\s+([A-Za-z_]\w*)"),
    ),
    "Ruby": (
        re.compile(r"^\s*(?:def|class|module)\s+([A-Za-z_]\w*)"),
    ),
    "C": (
        re.compile(r"^\s*(?:static\s+)?(?:int|void|char|long|float|double|bool|size_t)\s+([A-Za-z_]\w*)\s*\("),
    ),
    "C++": (
        re.compile(r"^\s*(?:class|struct)\s+([A-Za-z_]\w*)"),
        re.compile(r"^\s*(?:static\s+)?(?:int|void|char|long|float|double|bool|size_t)\s+([A-Za-z_]\w*)\s*\("),
    ),
    "Shell": (
        re.compile(r"^\s*(?:function\s+)?([A-Za-z_]\w*)\s*\(\)\s*\{"),
    ),
}
_SYMBOL_PATTERNS["JavaScript"] = _SYMBOL_PATTERNS["JavaScript"]
_SYMBOL_PATTERNS["C/C++ Header"] = _SYMBOL_PATTERNS["C++"]


def language_for(path: str) -> str:
    name = path.rsplit("/", 1)[-1]
    if name == "Dockerfile":
        return "Dockerfile"
    ext = ("." + name.rsplit(".", 1)[-1].lower()) if "." in name else ""
    if name.endswith(".gradle.kts") or ext == ".kts":
        return "Kotlin"
    return LANGUAGE_BY_EXT.get(ext, "Other")


def _entry_points(files: list[str], root: Path) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for rel in files:
        name = rel.rsplit("/", 1)[-1]
        if name in ENTRY_FILENAMES:
            out.append({"path": rel, "kind": "file"})
        elif name == "package.json" and rel.count("/") == 0:
            try:
                data = json.loads((root / rel).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(data, dict):
                if isinstance(data.get("main"), str):
                    out.append({"path": rel, "kind": "package_main"})
                scripts = data.get("scripts")
                if isinstance(scripts, dict) and any(k in scripts for k in ("start", "dev", "serve")):
                    out.append({"path": rel, "kind": "package_start"})
        elif name == "AndroidManifest.xml" and rel.endswith("src/main/AndroidManifest.xml"):
            out.append({"path": rel, "kind": "android_manifest"})
    out.sort(key=lambda item: (item["path"], item["kind"]))
    return out


def _extract_symbols(
    rel: str, language: str, text: str, *, max_symbols: int | None = None
) -> list[dict[str, Any]]:
    cap = max(1, int(max_symbols if max_symbols is not None else MAX_SYMBOLS_PER_FILE))
    if language == "Python":
        try:
            tree = ast.parse(text, filename=rel)
        except (SyntaxError, ValueError, RecursionError):
            pass  # Incomplete files still get the lightweight fallback below.
        else:
            nodes = sorted(
                (node for node in ast.walk(tree)
                 if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))),
                key=lambda node: (node.lineno, node.col_offset),
            )
            return [{"name": node.name, "line": node.lineno,
                     "kind": "class" if isinstance(node, ast.ClassDef) else "function"}
                    for node in nodes[:cap]]
    patterns = _SYMBOL_PATTERNS.get(language)
    if not patterns:
        return []
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, int]] = set()
    for lineno, line in enumerate(text.splitlines(), start=1):
        if len(line) > 400:
            continue
        for pattern in patterns:
            for match in pattern.finditer(line):
                name = match.group(1)
                key = (name, lineno)
                if key in seen:
                    continue
                seen.add(key)
                out.append({"name": name, "line": lineno, "kind": _symbol_kind(line, language)})
                if len(out) >= cap:
                    return out
    return out


def _symbol_kind(line: str, language: str) -> str:
    stripped = line.strip()
    for prefix, kind in (
        ("async def ", "function"),
        ("def ", "function"),
        ("fun ", "function"),
        ("function ", "function"),
        ("func ", "function"),
        ("fn ", "function"),
        ("class ", "class"),
        ("data class ", "class"),
        ("abstract class ", "class"),
        ("interface ", "interface"),
        ("trait ", "trait"),
        ("struct ", "struct"),
        ("enum ", "enum"),
        ("object ", "object"),
        ("type ", "type"),
    ):
        if stripped.startswith(prefix) or f" {prefix}" in f" {stripped}":
            if prefix in ("class ", "data class "):
                return "class"
            return kind
    return "symbol"


def _scan_text(full: Path) -> str:
    try:
        with full.open("rb") as stream:
            raw = stream.read(MAX_SCAN_BYTES)
    except OSError:
        return ""
    if b"\x00" in raw[:4096]:
        return ""
    return raw.decode("utf-8", errors="ignore")


def _extract_references(text: str, known_names: dict[str, str], own_names: set[str],
                        language: str = "", *, max_refs: int | None = None) -> list[dict[str, Any]]:
    ref_cap = max(1, int(max_refs if max_refs is not None else MAX_REFS_PER_FILE))
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, int]] = set()
    def identifiers():
        if language == "Python":
            try:
                for token in tokenize.generate_tokens(io.StringIO(text).readline):
                    if token.type == tokenize.NAME:
                        yield token.start[0], token.string
                return
            except (tokenize.TokenError, IndentationError, SyntaxError):
                return
        for lineno, line in enumerate(text.splitlines(), start=1):
            if len(line) <= 400:
                for match in _IDENT_RE.finditer(line):
                    yield lineno, match.group(0)

    for lineno, ident in identifiers():
        if ident in own_names or ident in _REF_STOPWORDS:
            continue
        if ident not in known_names:
            continue
        key = (ident, lineno)
        if key in seen:
            continue
        seen.add(key)
        out.append({"name": ident, "line": lineno})
        if len(out) >= ref_cap:
            return out
    return out


def _python_import_targets(text: str, rel: str, paths: set[str],
                           symbols_by_path: dict[str, set[str]]) -> dict[str, str]:
    """Resolve explicit Python imports against workspace modules when unambiguous."""
    if "import " not in text:
        return {}
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError):
        return {}
    targets: dict[str, str] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom):
            continue
        parts = (node.module or "").split(".") if node.module else []
        if node.level:
            parent = rel.split("/")[:-1]
            if node.level > len(parent) + 1:
                continue
            parts = parent[:len(parent) - node.level + 1] + parts
            prefixes = ["/".join(parts)]
        else:
            module = "/".join(parts)
            prefixes = [module, "src/" + module]
        candidates = {candidate for prefix in prefixes
                      for candidate in (prefix + ".py", prefix + "/__init__.py")
                      if candidate in paths}
        if len(candidates) != 1:
            continue
        target = next(iter(candidates))
        for alias in node.names:
            if alias.name in symbols_by_path.get(target, set()):
                targets[alias.asname or alias.name] = target
    return targets


def build_index(
    root: Path,
    *,
    existing: dict[str, Any] | None = None,
    limits: dict[str, Any] | None = None,
) -> dict[str, Any]:
    root = Path(root).resolve()
    lim = limits or {}
    max_files = max(1, int(lim.get("index_max_files") or MAX_FILES))
    max_symbols = max(1, int(lim.get("index_max_symbols_per_file") or MAX_SYMBOLS_PER_FILE))
    max_references = max(1, int(lim.get("index_max_references") or MAX_REFERENCES))
    budget_profile = str(lim.get("profile") or "normal")
    caps_reduced = bool(lim.get("caps_reduced", False))
    files: list[str] = []
    truncated = False
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        rel_dir = Path(dirpath).relative_to(root).as_posix()
        if rel_dir == ".":
            rel_dir = ""
        for filename in sorted(filenames):
            full = Path(dirpath) / filename
            if full.is_symlink() or not full.is_file():
                continue
            rel = f"{rel_dir}/{filename}" if rel_dir else filename
            if rel.startswith(".git/"):
                continue
            files.append(rel)
            if len(files) >= max_files:
                truncated = True
                break
        if truncated:
            break
    files.sort()

    previous_files = {}
    if existing and isinstance(existing.get("files"), dict) and existing.get("version") == INDEX_VERSION:
        previous_files = existing["files"]

    file_map: dict[str, dict[str, Any]] = {}
    languages: dict[str, int] = {}
    symbols: list[dict[str, Any]] = []
    for rel in files:
        language = language_for(rel)
        languages[language] = languages.get(language, 0) + 1
        full = root / rel
        try:
            stat = full.stat()
            mtime_ns = stat.st_mtime_ns
            size = stat.st_size
        except OSError:
            continue
        prev = previous_files.get(rel)
        if (
            prev
            and prev.get("mtime_ns") == mtime_ns
            and prev.get("size") == size
            and prev.get("language") == language
            and "references" in prev
        ):
            entry = prev
        else:
            file_symbols: list[dict[str, Any]] = []
            facts = None
            if language in _SYMBOL_PATTERNS:
                text = _scan_text(full)
                file_symbols = _extract_symbols(rel, language, text, max_symbols=max_symbols)
                if language in ("Python", "Kotlin"):
                    facts = source_facts(rel, text)
                    if size > MAX_SCAN_BYTES:
                        facts["complete"] = False
                    if language == "Kotlin":
                        file_symbols = facts["declarations"][:max_symbols]
            entry = {
                "language": language,
                "mtime_ns": mtime_ns,
                "size": size,
                "symbols": file_symbols,
                "references": None,
                "source_facts": facts,
            }
        file_map[rel] = entry
        for sym in entry.get("symbols", []):
            symbols.append({"name": sym["name"], "path": rel, "line": sym["line"], "kind": sym["kind"]})

    # Cross-file reference resolution: which files use a symbol defined
    # elsewhere.  A cached per-file reference list is only trustworthy while
    # the global set of definitions is unchanged, so renaming or removing a
    # symbol in one file invalidates every file's cached references.
    definitions: dict[str, str] = {}
    for sym in symbols:
        name, path = str(sym["name"]), str(sym["path"])
        if name not in definitions:
            definitions[name] = path
        elif definitions[name] != path:
            definitions[name] = ""
    definitions_sig = hashlib.sha256(
        ("|".join(sorted(f"{name}:{path}" for name, path in definitions.items()))
         + "\n" + "|".join(path for path in files if path.endswith(".py"))).encode("utf-8")
    ).hexdigest()
    references_cache_ok = bool(
        existing and existing.get("definitions_sig") == definitions_sig
    )
    references: list[dict[str, Any]] = []
    path_set = set(files)
    symbols_by_path: dict[str, set[str]] = {}
    for symbol in symbols:
        symbols_by_path.setdefault(str(symbol["path"]), set()).add(str(symbol["name"]))
    for rel in files:
        entry = file_map.get(rel)
        if entry is None:
            continue
        refs = entry.get("references")
        if refs is None or not references_cache_ok:
            own_names = {str(s.get("name") or "") for s in entry.get("symbols", [])}
            text = _scan_text(root / rel)
            imports = _python_import_targets(text, rel, path_set, symbols_by_path) if entry["language"] == "Python" else {}
            known = {**definitions, **imports}
            refs = _extract_references(
                text, known, own_names, entry["language"],
                max_refs=max(1, min(MAX_REFS_PER_FILE, max_references)),
            )
            if imports:
                refs = [{**ref, "defined_in": imports.get(ref["name"], definitions.get(ref["name"], ""))}
                        for ref in refs]
            entry["references"] = refs
        for ref in refs:
            if len(references) >= max_references:
                break
            references.append(
                {
                    "name": ref["name"],
                    "path": rel,
                    "line": ref.get("line"),
                    "defined_in": ref.get("defined_in", definitions.get(ref["name"], "")),
                }
            )
        if len(references) >= max_references:
            break

    symbol_cap_hit = any(len(entry.get("symbols") or []) >= max_symbols for entry in file_map.values())
    budget_truncated = bool(
        caps_reduced and (truncated or len(references) >= max_references or symbol_cap_hit)
    )
    return {
        "version": INDEX_VERSION,
        "root": str(root),
        "file_count": len(file_map),
        "truncated": truncated,
        "budget_profile": budget_profile,
        "budget_caps_reduced": caps_reduced,
        "budget_truncated": budget_truncated,
        "budget_caps": {
            "index_max_files": max_files,
            "index_max_symbols_per_file": max_symbols,
            "index_max_references": max_references,
        },
        "languages": dict(sorted(languages.items(), key=lambda kv: (-kv[1], kv[0]))),
        "entry_points": _entry_points(files, root),
        "files": file_map,
        "paths": files,
        "symbols": symbols,
        "references": references,
        "dependency_graph": dependency_graph({
            rel: entry["source_facts"] for rel, entry in file_map.items()
            if isinstance(entry.get("source_facts"), dict)
        }),
        "definitions_sig": definitions_sig,
    }


class WorkspaceIndexStore:
    """Persists one compact index JSON per workspace outside the worktree."""

    def __init__(self, root_dir: Path) -> None:
        self.root = Path(root_dir).resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, workspace_id: str) -> Path:
        if not workspace_id or any(ch not in "0123456789abcdef-" for ch in workspace_id):
            raise ValueError("invalid_workspace_id")
        target = (self.root / f"{workspace_id}.json").resolve()
        if not target.is_relative_to(self.root):
            raise ValueError("invalid_workspace_id")
        return target

    def load(self, workspace_id: str) -> dict[str, Any] | None:
        path = self._path(workspace_id)
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        # Older index versions lack the cross-file reference graph; treat them
        # as a cache miss so the next read rebuilds a fresh index.
        if not isinstance(data, dict) or data.get("version") != INDEX_VERSION:
            return None
        return data

    def save(self, workspace_id: str, index: dict[str, Any]) -> None:
        path = self._path(workspace_id)
        payload = json.dumps(index, sort_keys=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".tmp-index-", dir=str(self.root))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, path)
        finally:
            try:
                os.unlink(tmp_name)
            except FileNotFoundError:
                pass

    def build_and_save(
        self, workspace_id: str, workspace_path: Path, *, limits: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        existing = self.load(workspace_id)
        index = build_index(workspace_path, existing=existing, limits=limits)
        self.save(workspace_id, index)
        return index


def search_index(
    index: dict[str, Any],
    query: str,
    *,
    limit: int = 50,
    max_limit: int | None = None,
    budget_profile: str = "normal",
    caps_reduced: bool = False,
) -> dict[str, Any]:
    needle = (query or "").strip().lower()
    if not needle:
        raise ValueError("search_query_required")
    requested = int(limit)
    cap = max(1, min(requested, 200, int(max_limit or 200)))
    paths = [p for p in index.get("paths", []) if needle in p.lower()][:cap]
    files = index.get("files", {})
    symbol_hits: list[dict[str, Any]] = []
    for sym in index.get("symbols", []):
        if needle in str(sym.get("name", "")).lower() or needle in str(sym.get("path", "")).lower():
            symbol_hits.append(sym)
            if len(symbol_hits) >= cap:
                break
    language_hits = [
        lang
        for lang, count in (index.get("languages") or {}).items()
        if needle in lang.lower()
    ]
    capped = requested > cap
    return {
        "paths": paths,
        "symbols": symbol_hits,
        "languages": language_hits,
        "entry_points": index.get("entry_points", []),
        "files_considered": len(files),
        "effective_limit": cap,
        "budget_capped": capped,
        "budget_profile": budget_profile,
        "truncated_by_budget": bool(
            caps_reduced and (capped or len(paths) >= cap or len(symbol_hits) >= cap)
        ),
    }


def find_references(index: dict[str, Any], symbol: str, *, limit: int = 50) -> dict[str, Any]:
    """Resolve a symbol's definitions and cross-file references from the index."""
    needle = (symbol or "").strip()
    if not needle:
        raise ValueError("symbol_required")
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", needle):
        raise ValueError("invalid_symbol")
    cap = max(1, min(int(limit), 200))
    definitions = [
        {"path": str(s.get("path") or ""), "line": s.get("line"), "kind": str(s.get("kind") or "")}
        for s in index.get("symbols", [])
        if str(s.get("name") or "") == needle
    ][:cap]
    refs = [
        {"path": str(r.get("path") or ""), "line": r.get("line")}
        for r in index.get("references", [])
        if str(r.get("name") or "") == needle
    ]
    truncated = len(refs) > cap
    files: list[str] = []
    for row in [*definitions, *refs[:cap]]:
        path = row.get("path") or ""
        if path and path not in files:
            files.append(path)
    return {
        "symbol": needle,
        "definitions": definitions,
        "references": refs[:cap],
        "files": files[:cap],
        "reference_count": len(refs),
        "truncated": truncated,
        "entry_points": index.get("entry_points", []),
    }
