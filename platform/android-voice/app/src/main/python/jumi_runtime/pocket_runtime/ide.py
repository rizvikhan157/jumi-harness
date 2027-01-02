"""Phone IDE primitives (gap #5): bounded open views, stale-safe save gate and
diagnostic row normalisation.

Pure logic only: the service owns workspace confinement, `#2` proposal approval
and atomic apply.  Nothing here writes to disk.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

# Same editable cap as read_file / apply_edit: a larger file is opened read-only.
EDITOR_MAX_BYTES = 512 * 1024
# Read-only oversize preview: the first slice is shown for context only.
READ_ONLY_PREVIEW_BYTES = 16 * 1024
# A binary sniff over the first bytes; matches the diff decoder's rule.
BINARY_SNIFF_BYTES = 8000

NO_DIAGNOSTICS_TEXT = "No diagnostics recorded"


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def is_binary(data: bytes) -> bool:
    return b"\x00" in data[:BINARY_SNIFF_BYTES]


def count_lines(text: str) -> int:
    if not text:
        return 0
    return len(text.splitlines())


def clamp_line(line: int, total: int) -> int:
    """Jump targets clamp to a real line; an empty file lands on line 1."""
    try:
        wanted = int(line)
    except (TypeError, ValueError):
        wanted = 1
    upper = max(1, int(total))
    return max(1, min(wanted, upper))


def location_view(relative_path: str, line: int, column: int = 0) -> dict[str, Any]:
    return {
        "relative_path": relative_path,
        "line": max(1, int(line or 1)),
        "column": max(0, int(column or 0)),
    }


def read_open_view(path: Path, relative_path: str) -> dict[str, Any]:
    """Build the editor open payload without ever silently truncating an
    editable buffer.  Binary or oversize files are read-only with an explicit
    cap flag; the sha256 always covers the whole on-disk file."""
    if not path.is_file():
        return {
            "relative_path": relative_path,
            "exists": False,
            "size": 0,
            "binary": False,
            "read_only": True,
            "cap_reason": "missing",
            "truncated": False,
            "editable": False,
            "content": "",
            "sha256": "",
            "line_count": 0,
        }
    size = path.stat().st_size
    digest = hashlib.sha256()
    head = bytearray()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            digest.update(chunk)
            if len(head) < EDITOR_MAX_BYTES + 1:
                head.extend(chunk[: EDITOR_MAX_BYTES + 1 - len(head)])
    raw_head = bytes(head[: EDITOR_MAX_BYTES + 1])
    binary = is_binary(raw_head)
    oversize = size > EDITOR_MAX_BYTES
    cap_reason = ""
    if binary:
        cap_reason = "binary"
    elif oversize:
        cap_reason = "oversize"
    read_only = bool(cap_reason)
    content = ""
    truncated = False
    if binary:
        truncated = True
    elif oversize:
        content = raw_head[:READ_ONLY_PREVIEW_BYTES].decode("utf-8", errors="replace")
        truncated = True
    else:
        try:
            content = raw_head.decode("utf-8")
        except UnicodeDecodeError:
            read_only = True
            cap_reason = "binary"
            truncated = True
            content = raw_head[:READ_ONLY_PREVIEW_BYTES].decode("utf-8", errors="replace")
    return {
        "relative_path": relative_path,
        "exists": True,
        "size": int(size),
        "binary": bool(binary),
        "read_only": read_only,
        "cap_reason": cap_reason,
        "truncated": truncated,
        "editable": not read_only,
        "content": content,
        "sha256": digest.hexdigest(),
        "line_count": count_lines(content),
    }


def save_gate(*, read_only: bool, cap_reason: str, base_sha256: str, disk_sha256: str, exists: bool) -> str:
    """Empty string when the save may enter the #2 preview; otherwise the
    refusal reason.  A stale base never writes."""
    if read_only:
        return "editor_read_only_file" if cap_reason != "missing" else "editor_file_missing"
    if not exists:
        return "editor_file_missing"
    if not base_sha256 or base_sha256 != disk_sha256:
        return "editor_stale_disk_changed"
    return ""


def diagnostic_rows(raw_rows: list[dict[str, Any]], *, source: str, limit: int = 200) -> list[dict[str, Any]]:
    """Normalise compiler/test diagnostic records to file:line rows."""
    rows: list[dict[str, Any]] = []
    seen: set[tuple[str, int, int, str]] = set()
    for raw in raw_rows or []:
        if not isinstance(raw, dict):
            continue
        path = str(raw.get("path") or raw.get("relative_path") or "").replace("\\", "/").lstrip("/")
        line = int(raw.get("line") or 0)
        column = int(raw.get("column") or 0)
        message = str(raw.get("message") or "").strip()[:240]
        if not path or line <= 0 or not message:
            continue
        severity = str(raw.get("severity") or "").strip().lower()
        if severity not in ("error", "warning"):
            severity = "warning" if message.lower().startswith("warning") else "error"
        key = (path, line, column, message)
        if key in seen:
            continue
        seen.add(key)
        rows.append(
            {
                "severity": severity,
                "path": path,
                "line": line,
                "column": column,
                "message": message,
                "source": str(raw.get("source") or source or ""),
            }
        )
        if len(rows) >= limit:
            break
    return rows
