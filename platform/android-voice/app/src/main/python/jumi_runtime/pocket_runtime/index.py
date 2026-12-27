"""Project index/catalog: files, languages, entry points and symbols.

Built after a clone and refreshed after an approved edit so later work can
query paths and symbols without re-reading the whole workspace.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any

SKIP_DIRS = frozenset({".git", ".tmp", "node_modules", "__pycache__", ".venv", "venv", "dist", "build"})
MAX_FILES = 5000
MAX_SCAN_BYTES = 256 * 1024
MAX_SYMBOLS_PER_FILE = 200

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


def _extract_symbols(rel: str, language: str, text: str) -> list[dict[str, Any]]:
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
                if len(out) >= MAX_SYMBOLS_PER_FILE:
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


def build_index(root: Path, *, existing: dict[str, Any] | None = None) -> dict[str, Any]:
    root = Path(root).resolve()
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
            if len(files) >= MAX_FILES:
                truncated = True
                break
        if truncated:
            break
    files.sort()

    previous_files = {}
    if existing and isinstance(existing.get("files"), dict):
        previous_files = existing["files"]

    file_map: dict[str, dict[str, Any]] = {}
    languages: dict[str, int] = {}
    symbols: list[dict[str, Any]] = []
    for rel in files:
        language = language_for(rel)
        languages[language] = languages.get(language, 0) + 1
        full = root / rel
        try:
            mtime_ns = full.stat().st_mtime_ns
        except OSError:
            continue
        prev = previous_files.get(rel)
        if prev and prev.get("mtime_ns") == mtime_ns and prev.get("language") == language:
            entry = prev
        else:
            file_symbols: list[dict[str, Any]] = []
            if language in _SYMBOL_PATTERNS:
                try:
                    raw = full.read_bytes()[:MAX_SCAN_BYTES]
                    text = raw.decode("utf-8", errors="ignore")
                    file_symbols = _extract_symbols(rel, language, text)
                except OSError:
                    file_symbols = []
            entry = {"language": language, "mtime_ns": mtime_ns, "symbols": file_symbols}
        file_map[rel] = entry
        for sym in entry.get("symbols", []):
            symbols.append({"name": sym["name"], "path": rel, "line": sym["line"], "kind": sym["kind"]})

    return {
        "version": 1,
        "root": str(root),
        "file_count": len(file_map),
        "truncated": truncated,
        "languages": dict(sorted(languages.items(), key=lambda kv: (-kv[1], kv[0]))),
        "entry_points": _entry_points(files, root),
        "files": file_map,
        "paths": files,
        "symbols": symbols,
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
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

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

    def build_and_save(self, workspace_id: str, workspace_path: Path) -> dict[str, Any]:
        existing = self.load(workspace_id)
        index = build_index(workspace_path, existing=existing)
        self.save(workspace_id, index)
        return index


def search_index(index: dict[str, Any], query: str, *, limit: int = 50) -> dict[str, Any]:
    needle = (query or "").strip().lower()
    if not needle:
        raise ValueError("search_query_required")
    cap = max(1, min(int(limit), 200))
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
    return {
        "paths": paths,
        "symbols": symbol_hits,
        "languages": language_hits,
        "entry_points": index.get("entry_points", []),
        "files_considered": len(files),
    }
