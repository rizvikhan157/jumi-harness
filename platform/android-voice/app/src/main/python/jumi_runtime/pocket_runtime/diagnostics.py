"""Extract actionable locations from compiler and test output."""

from __future__ import annotations

import re
from typing import Any

from .secretfree import scrub_text

_PATTERNS = (
    re.compile(r"^(?:[ew]:\s*)?(?:file:///)?(?P<path>.+?\.(?:kt|kts|java|py|[cm]?js|tsx?)):(?P<line>\d+):(?P<col>\d+):?\s*(?P<message>.+)$"),
    re.compile(r"^(?:[ew]:\s*)?(?:file:///)?(?P<path>.+?\.(?:kt|kts|java|py|[cm]?js|tsx?)):(?P<line>\d+):\s*(?P<message>.+)$"),
    re.compile(r"^(?P<path>.+?\.tsx?)\((?P<line>\d+),(?P<col>\d+)\):\s*(?P<message>.+)$"),
    re.compile(r'^File "(?P<path>.+?\.py)", line (?P<line>\d+)(?:, in .*)?$'),
    re.compile(r"^[ew]:\s*(?:file:///)?(?P<path>.+?\.kts?):\s*\((?P<line>\d+),\s*(?P<col>\d+)\):?\s*(?P<message>.+)$"),
)


def extract_diagnostics(text: str, *, limit: int = 20) -> list[dict[str, Any]]:
    """Return unique locations in log order, without assuming host path layout."""
    rows: list[dict[str, Any]] = []
    seen: set[tuple[str, int, int, str]] = set()
    for raw in str(text or "").splitlines():
        line = raw.strip()
        for pattern in _PATTERNS:
            match = pattern.match(line)
            if not match:
                continue
            data = match.groupdict()
            path = str(data["path"]).replace("\\", "/")
            if "file:///" in line and path and not path.startswith("/"):
                path = "/" + path
            number = int(data["line"])
            column = int(data.get("col") or 0)
            message = scrub_text(data.get("message") or "", max_chars=240)
            key = (path, number, column, message)
            if key not in seen:
                seen.add(key)
                rows.append({"path": path, "line": number, "column": column, "message": message})
            break
        if len(rows) >= max(1, min(limit, 100)):
            break
    return rows


def failure_context(stdout: str, stderr: str, *, max_chars: int = 4000) -> str:
    """Keep locations and the end of logs, where test summaries usually appear."""
    combined = f"{stdout or ''}\n{stderr or ''}".strip()
    locations = extract_diagnostics(combined, limit=12)
    header = "\n".join(
        f"{r['path']}:{r['line']}:{r['column']} {r['message']}" for r in locations
    )
    max_chars = max(1, max_chars)
    if header:
        header = header[:max(0, max_chars // 2 - 24)]
    prefix = f"Locations:\n{header}\n\nLog tail:\n" if header else ""
    tail = combined[-max(1, max_chars - len(prefix)):]
    text = prefix + tail
    return scrub_text(text, max_chars=max_chars)[:max_chars]
