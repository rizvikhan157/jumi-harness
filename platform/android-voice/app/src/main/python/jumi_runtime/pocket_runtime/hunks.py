"""Selective hunk review for Pocket Runtime patch previews (gap #2).

Jumi-style implementation written for this repository, pattern-only: the
unified-diff formatter, the hunk parser, the exact-base selective apply and
the approval-set digest below are original stdlib code, not copied from any
third-party project.  The open-source audit (java-diff-utils, python-unidiff,
python-patch) is recorded in docs/HUNK_SWIPE_AND_UNDO.md.

A hunk is one ``@@`` section of a single file's unified diff.  Selecting a
hunk is not applying: selections live in the patch checkpoint record and the
final apply re-validates the exact base contents, the accepted hunk set, the
diff digest and the branch/HEAD binding before anything is written.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any, Iterable

CONTEXT_LINES = 3
MAX_DISPLAY_HUNK_CHARS = 32 * 1024
NO_NEWLINE_MARKER = "\\ No newline at end of file\n"
_LINE_RE = re.compile(r"[^\n]*\n|[^\n]+")
_HUNK_HEADER_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(.*)$")
_VALID_PREFIXES = (" ", "+", "-")


class HunkParseError(ValueError):
    """The unified diff could not be turned into exact, applicable hunks."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class HunkApplyError(RuntimeError):
    """An accepted hunk set cannot be applied cleanly onto the exact base."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Hunk:
    index: int
    header: str
    old_start: int
    old_count: int
    new_start: int
    new_count: int
    added: int
    removed: int
    # Body lines with their prefix (" ", "+", "-").  A line that has no
    # trailing newline in the file is stored without "\n" (the parser already
    # consumed its "\ No newline at end of file" marker).
    lines: tuple[str, ...]


def split_lines(text: str) -> list[str]:
    """Split on "\n" only, keeping line endings; a final line may lack one."""
    if not text:
        return []
    return _LINE_RE.findall(text)


def _emit(prefix: str, line: str) -> str:
    if line.endswith("\n"):
        return prefix + line
    return prefix + line + "\n" + NO_NEWLINE_MARKER


def _format_range(start: int, stop: int) -> str:
    beginning = start + 1
    length = stop - start
    if length == 1:
        return str(beginning)
    if not length:
        beginning -= 1
    return f"{beginning},{length}"


def build_unified_diff(old_text: str, new_text: str, relative_path: str, *, context: int = CONTEXT_LINES) -> str:
    """Single-file unified diff that survives files without a trailing newline.

    difflib.unified_diff concatenates a changed final line without a newline
    onto the next prefixed line ("-old+new"), which is ambiguous to parse and
    to apply.  This formatter emits git-style "\\ No newline at end of file"
    markers instead, so every hunk line stays exact and reversible.
    """
    old_lines = split_lines(old_text)
    new_lines = split_lines(new_text)
    out = [f"--- a/{relative_path}\n", f"+++ b/{relative_path}\n"]
    matcher = difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False)
    for group in matcher.get_grouped_opcodes(context):
        first, last = group[0], group[-1]
        old_range = _format_range(first[1], last[2])
        new_range = _format_range(first[3], last[4])
        out.append(f"@@ -{old_range} +{new_range} @@\n")
        for tag, i1, i2, j1, j2 in group:
            if tag == "equal":
                for line in old_lines[i1:i2]:
                    out.append(_emit(" ", line))
                continue
            if tag in ("replace", "delete"):
                for line in old_lines[i1:i2]:
                    out.append(_emit("-", line))
            if tag in ("replace", "insert"):
                for line in new_lines[j1:j2]:
                    out.append(_emit("+", line))
    return "".join(out)


def parse_hunks(diff_text: str) -> list[Hunk]:
    """Parse one file's unified diff into exact, ordered, non-overlapping hunks."""
    if not isinstance(diff_text, str):
        raise HunkParseError("diff_not_text")
    raw_lines = split_lines(diff_text)
    hunks: list[Hunk] = []
    header: tuple[str, int, int, int, int] | None = None
    body: list[str] = []
    file_headers = 0

    def finish() -> None:
        nonlocal header, body
        if header is None:
            return
        header_text, old_start, old_count, new_start, new_count = header
        old_side = [line for line in body if line[:1] in (" ", "-")]
        new_side = [line for line in body if line[:1] in (" ", "+")]
        if len(old_side) != old_count or len(new_side) != new_count:
            raise HunkParseError("hunk_line_count_mismatch")
        if not body:
            raise HunkParseError("empty_hunk")
        hunks.append(
            Hunk(
                index=len(hunks),
                header=header_text,
                old_start=old_start,
                old_count=old_count,
                new_start=new_start,
                new_count=new_count,
                added=sum(1 for line in body if line[:1] == "+"),
                removed=sum(1 for line in body if line[:1] == "-"),
                lines=tuple(body),
            )
        )
        header = None
        body = []

    for raw in raw_lines:
        if raw.startswith("--- ") or raw.startswith("+++ "):
            if header is not None or hunks:
                raise HunkParseError("unexpected_file_header")
            file_headers += 1
            if file_headers > 2:
                raise HunkParseError("multi_file_diff")
            continue
        if raw.startswith("@@ "):
            finish()
            matched = _HUNK_HEADER_RE.match(raw.rstrip("\n"))
            if not matched:
                raise HunkParseError("malformed_hunk_header")
            header = (
                raw.rstrip("\n"),
                int(matched.group(1)),
                int(matched.group(2)) if matched.group(2) is not None else 1,
                int(matched.group(3)),
                int(matched.group(4)) if matched.group(4) is not None else 1,
            )
            continue
        if header is None:
            if raw.strip() == "":
                continue
            raise HunkParseError("unexpected_diff_line")
        if raw.startswith("\\"):
            if not body:
                raise HunkParseError("no_newline_marker_without_line")
            if not body[-1].endswith("\n"):
                raise HunkParseError("duplicate_no_newline_marker")
            body[-1] = body[-1][:-1]
            continue
        if raw[:1] not in _VALID_PREFIXES:
            raise HunkParseError("malformed_hunk_line")
        if not raw.endswith("\n"):
            raise HunkParseError("truncated_hunk")
        body.append(raw)
    finish()

    previous_begin = -1
    previous_end = -1
    for hunk in hunks:
        begin, end = _old_interval(hunk)
        if begin < previous_begin:
            raise HunkParseError("hunks_out_of_order")
        if hunk.old_count > 0 and previous_end > 0 and begin < previous_end:
            raise HunkParseError("overlapping_hunks")
        if hunk.old_count == 0 and begin < previous_end:
            raise HunkParseError("overlapping_hunks")
        previous_begin = begin
        previous_end = end
    return hunks


def _old_interval(hunk: Hunk) -> tuple[int, int]:
    """Half-open [begin, end) 0-based interval in the base file's lines."""
    begin = hunk.old_start - 1 if hunk.old_count else hunk.old_start
    if begin < 0:
        raise HunkParseError("malformed_hunk_range")
    return begin, begin + hunk.old_count


def render_hunk_text(hunk: Hunk) -> str:
    """Exact git-style text for one hunk (header + body + no-newline markers)."""
    parts = [hunk.header + "\n"]
    for line in hunk.lines:
        parts.append(_emit(line[:1], line[1:]))
    return "".join(parts)


def hunk_sha256(hunk: Hunk) -> str:
    return hashlib.sha256(render_hunk_text(hunk).encode("utf-8")).hexdigest()


def hunk_digest(hunks: list[Hunk]) -> str:
    """Digest pinning the exact hunk structure of one file's diff."""
    parts = [
        f"{h.index}:{h.header}:{h.old_start}:{h.old_count}:{h.new_start}:{h.new_count}:{hunk_sha256(h)}"
        for h in hunks
    ]
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()


def public_hunks(hunks: list[Hunk]) -> list[dict[str, Any]]:
    """Structured hunk cards for the phone UI and checkpoint record."""
    return [
        {
            "index": h.index,
            "header": h.header,
            "old_start": h.old_start,
            "old_count": h.old_count,
            "new_start": h.new_start,
            "new_count": h.new_count,
            "added": h.added,
            "removed": h.removed,
            "hunk_sha256": hunk_sha256(h),
            "text": render_hunk_text(h),
        }
        for h in hunks
    ]


def apply_hunks(base_text: str, hunks: list[Hunk], accepted: Iterable[int]) -> str:
    """Rebuild the file from exact base lines, applying only accepted hunks.

    Every hunk's old-side lines are validated against the base first, so a
    drifted context, an overlapping range or a count mismatch fails closed
    with zero partial output.  Rejected or pending hunks leave their base
    lines untouched.
    """
    accepted_set = set(accepted)
    base_lines = split_lines(base_text)
    out: list[str] = []
    cursor = 0
    for hunk in hunks:
        begin, end = _old_interval(hunk)
        if begin < cursor:
            raise HunkApplyError(f"overlapping_hunks:{hunk.index}")
        if end > len(base_lines):
            raise HunkApplyError(f"hunk_context_drift:{hunk.index}")
        old_side = [line[1:] for line in hunk.lines if line[:1] in (" ", "-")]
        new_side = [line[1:] for line in hunk.lines if line[:1] in (" ", "+")]
        if len(new_side) != hunk.new_count:
            raise HunkApplyError(f"hunk_line_count_mismatch:{hunk.index}")
        actual = base_lines[begin:end]
        if actual != old_side:
            raise HunkApplyError(f"hunk_context_drift:{hunk.index}")
        out.extend(base_lines[cursor:begin])
        if hunk.index in accepted_set:
            out.extend(new_side)
        else:
            out.extend(actual)
        cursor = end
    out.extend(base_lines[cursor:])
    return "".join(out)


def approval_digest_from_accepted(
    *,
    patch_id: str,
    workspace_id: str,
    diff_sha256: str,
    is_git: bool,
    base_branch: str,
    base_head: str,
    files: list[dict[str, Any]],
    accepted: list[str],
) -> str:
    """Digest binding approval to accepted hunks + diff + base hashes + branch/HEAD."""
    binding = {
        "patch_id": patch_id,
        "workspace_id": workspace_id,
        "diff_sha256": diff_sha256,
        "is_git": bool(is_git),
        "base_branch": base_branch,
        "base_head": base_head,
        "files": [
            f"{entry.get('relative_path')}:{entry.get('old_sha256')}:{entry.get('new_sha256')}"
            for entry in files
        ],
        "accepted": accepted,
    }
    return hashlib.sha256(json.dumps(binding, sort_keys=True).encode("utf-8")).hexdigest()


def approval_digest(
    *,
    patch_id: str,
    workspace_id: str,
    diff_sha256: str,
    is_git: bool,
    base_branch: str,
    base_head: str,
    files: list[dict[str, Any]],
    hunks_by_path: dict[str, list[Hunk]],
    selection: dict[str, str],
) -> str:
    """Digest binding approval to accepted hunks + diff + base hashes + branch/HEAD."""
    accepted: list[str] = []
    for file_index, entry in enumerate(files):
        rel = str(entry.get("relative_path") or "")
        for hunk in hunks_by_path.get(rel, []):
            state = selection.get(f"{file_index}:{hunk.index}", "pending")
            if state == "accepted":
                accepted.append(f"{rel}:{hunk.index}:{hunk.header}:{hunk_sha256(hunk)}")
    return approval_digest_from_accepted(
        patch_id=patch_id,
        workspace_id=workspace_id,
        diff_sha256=diff_sha256,
        is_git=is_git,
        base_branch=base_branch,
        base_head=base_head,
        files=files,
        accepted=accepted,
    )
