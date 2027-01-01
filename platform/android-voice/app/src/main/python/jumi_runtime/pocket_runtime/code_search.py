"""Paged, line-oriented workspace search for Codes."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Callable

from .index import SKIP_DIRS

MAX_SCAN_FILES = 20000
MAX_MATCHES = 100
MAX_FILE_BYTES = 512 * 1024


def search_code(
    root: Path,
    read_file: Callable[[str], tuple[str, str]],
    query: str,
    *,
    offset: int = 0,
    start_line: int = 1,
    limit: int = 30,
    prefix: str = "",
) -> dict[str, Any]:
    """Search text files in stable path order, returning a continuation cursor.

    The cursor contains a candidate-file offset and a one-based line number.
    A match-heavy file can span pages without losing its remaining lines.
    """
    if not isinstance(query, str) or not query.strip() or len(query) > 128:
        raise ValueError("invalid_search_query")
    if (type(offset) is not int or offset < 0 or type(limit) is not int
            or type(start_line) is not int or start_line < 1):
        raise ValueError("invalid_search_cursor")
    if not isinstance(prefix, str) or "\\" in prefix or any(
        part in (".", "..") for part in prefix.split("/")
    ) or prefix.startswith("/"):
        raise ValueError("invalid_search_prefix")
    limit = max(1, min(limit, MAX_MATCHES))
    needle = re.compile(re.escape(query), re.IGNORECASE)
    matches: list[dict[str, Any]] = []
    scanned = 0
    candidate = 0
    skipped = 0
    root = Path(root).resolve()
    for directory, dirs, names in os.walk(root, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and not (Path(directory) / d).is_symlink())
        for name in sorted(names):
            path = Path(directory) / name
            rel = path.relative_to(root).as_posix()
            if prefix and not (rel == prefix or rel.startswith(prefix.rstrip("/") + "/")):
                continue
            if path.is_symlink() or not path.is_file():
                continue
            if candidate < offset:
                candidate += 1
                continue
            if scanned >= MAX_SCAN_FILES or len(matches) >= limit:
                return {"matches": matches, "next_offset": candidate, "next_line": 1, "complete": False,
                        "scanned_files": scanned, "skipped_files": skipped}
            candidate += 1
            scanned += 1
            try:
                if path.stat().st_size > MAX_FILE_BYTES:
                    skipped += 1
                    continue
                content, digest = read_file(rel)
            except (OSError, ValueError):
                skipped += 1
                continue
            first_line = start_line if candidate - 1 == offset else 1
            for line_no, line in enumerate(content.splitlines(), 1):
                if line_no < first_line:
                    continue
                match = needle.search(line)
                if match:
                    excerpt_start = max(0, min(match.start() - 80, len(line) - 240))
                    matches.append({"path": rel, "line": line_no, "column": match.start() + 1,
                                    "text": line[excerpt_start:excerpt_start + 240],
                                    "excerpt_column": excerpt_start + 1, "sha256": digest})
                    if len(matches) >= limit:
                        return {"matches": matches, "next_offset": candidate - 1, "next_line": line_no + 1,
                                "complete": False, "scanned_files": scanned, "skipped_files": skipped}
    return {"matches": matches, "next_offset": None, "next_line": None, "complete": True,
            "scanned_files": scanned, "skipped_files": skipped}
