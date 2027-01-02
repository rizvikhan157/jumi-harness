"""Code-generation loop seams for Pocket Runtime.

This module does not create a second model system: it reuses the seated
``JumiModel`` proposal seam (``model.py`` / ``on_device_llm.py``) and the
strict tool-schema validator (``tool_schema.py``).  The generation model can
only emit the four ``GENERATION_TOOL_SPECS`` calls; there is no apply tool.
A model that answers with anything else, or with an invalid tool call, is
rejected and counted fail-closed.  No model installed -> generation is
unavailable, never faked.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .secretfree import scrub_text
from .diagnostics import extract_diagnostics
from .tool_schema import (
    GENERATION_TOOL_DOCS,
    GENERATION_TOOL_SPECS,
    PocketToolExecutor,
    ToolCallVerdict,
    validate_generation_tool_call,
)

MAX_MODEL_CALLS = 6
MAX_EXTRA_READS = 2
MAX_CONTEXT_FILES = 8
MAX_FILE_CHARS = 8000
MAX_INSTRUCTION_CHARS = 2000
MAX_FAILURE_CONTEXT_CHARS = 4000
MAX_PROPOSED_FILES = 8
MAX_REPLACEMENT_BYTES = 256 * 1024
# Bounded Codes loop (pattern-only): one task proposes at most MAX_TASK_ROUNDS
# times (round 1 = initial proposal, rounds 2..3 = fix rounds), spends at most
# MAX_TASK_MODEL_CALLS model calls, and stops early on a repeated identical
# failure. The loop is stepped by explicit user approvals between rounds, so
# there is no auto-apply and no unattended retry here.
MAX_TASK_ROUNDS = 3
MAX_FIX_ROUNDS = MAX_TASK_ROUNDS - 1
MAX_TASK_MODEL_CALLS = 12
MAX_ERROR_LINE_CHARS = 140
MAX_TEST_SUMMARY_CHARS = 160
MAX_TEST_DETAIL_CHARS = 2000
_FAILURE_LINE_RE = re.compile(
    r"(?:AssertionError|\b[A-Za-z_]*Error\b|\b[A-Za-z_]*Exception\b|fatal:|FAILED|FAIL\b|ERROR\b)",
    re.IGNORECASE,
)
_SPECIFIC_FAILURE_RE = re.compile(r"(?:AssertionError|\b[A-Za-z_]*Error\b|\b[A-Za-z_]*Exception\b|fatal:)")
_ID_RE = re.compile(r"^[0-9a-f]{8,32}$")


class EditPayloadError(ValueError):
    """A model-supplied multi-file edit payload failed strict parsing."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class GenerationUnavailable(RuntimeError):
    """No generation slot is loaded/configured; the loop fails closed."""

    def __init__(self, reason: str = "generation_unavailable") -> None:
        super().__init__(reason)
        self.code = reason


class GenerationFailed(RuntimeError):
    """The configured model did not produce an applicable patch."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.code = reason


@dataclass(frozen=True)
class RelevantFile:
    relative_path: str
    content: str
    sha256: str
    symbols: tuple[str, ...] = ()
    truncated: bool = False
    start_line: int = 1

    def as_dict(self) -> dict[str, Any]:
        return {
            "relative_path": self.relative_path,
            "sha256": self.sha256,
            "characters": len(self.content),
            "symbols": list(self.symbols),
            "truncated": self.truncated,
            "start_line": self.start_line,
        }


def select_diagnostic_files(
    context: str, read_fn: Callable[[str], tuple[str, str]], *, limit: int = 3,
) -> list[RelevantFile]:
    """Read bounded excerpts around compiler locations for a repair round."""
    selected: list[RelevantFile] = []
    seen: set[str] = set()
    for location in extract_diagnostics(context):
        rel = location["path"]
        if rel in seen or rel.startswith("/") or ":" in rel or ".." in rel.split("/"):
            continue
        seen.add(rel)
        try:
            content, digest = read_fn(rel)
        except (OSError, ValueError):
            continue
        lines = content.splitlines(keepends=True)
        number = location["line"]
        if not 1 <= number <= len(lines):
            continue
        start = max(1, number - 25)
        excerpt = "".join(lines[start - 1:number + 25])[:MAX_FILE_CHARS]
        selected.append(RelevantFile(rel, excerpt, digest,
                                     truncated=start != 1 or excerpt != content, start_line=start))
        if len(selected) >= max(1, min(limit, 8)):
            break
    return selected


def _instruction_tokens(instruction: str) -> list[str]:
    raw = (instruction or "").lower()
    tokens = [tok for tok in re.findall(r"[a-z0-9_]{3,}", raw) if tok not in {"the", "and", "for", "with", "this", "that", "please", "file"}]
    seen: list[str] = []
    for tok in tokens:
        if tok not in seen:
            seen.append(tok)
    return seen[:12]


def select_relevant_files(
    index: dict[str, Any],
    instruction: str,
    read_fn: Callable[[str], tuple[str, str]],
    *,
    max_files: int = 4,
) -> list[RelevantFile]:
    """Pick files from the project index first, then read them confined."""
    cap = max(1, min(int(max_files), MAX_CONTEXT_FILES))
    paths = [str(p) for p in index.get("paths", []) if isinstance(p, str)]
    if not paths:
        return []
    symbols_by_path: dict[str, list[str]] = {}
    for sym in index.get("symbols", []):
        if isinstance(sym, dict) and isinstance(sym.get("path"), str):
            symbols_by_path.setdefault(sym["path"], []).append(str(sym.get("name") or ""))
    # The index records both the referring path and the defining path.
    # Keep both directions so a change can include callers and dependencies.
    referenced_paths: dict[str, set[str]] = {}
    edges: list[tuple[str, str]] = []
    for ref in index.get("references") or []:
        if not isinstance(ref, dict):
            continue
        name = str(ref.get("name") or "").lower()
        path = ref.get("path")
        if name and isinstance(path, str):
            referenced_paths.setdefault(name, set()).add(path)
            defined_in = ref.get("defined_in")
            if isinstance(defined_in, str) and defined_in and defined_in != path:
                edges.append((path, defined_in))
    tokens = _instruction_tokens(instruction)
    ref_paths_by_token: set[str] = set()
    for tok in tokens:
        for ref_name, ref_paths in referenced_paths.items():
            if tok in ref_name:
                ref_paths_by_token |= ref_paths
    entry_paths = {
        str(entry.get("path") or "")
        for entry in index.get("entry_points", [])
        if isinstance(entry, dict)
    }
    scored: list[tuple[int, str]] = []
    instruction_lower = instruction.lower()
    explicit = {
        path for path in paths
        if re.search(r"(?<![\w./])" + re.escape(path.lower()) + r"(?![\w./])", instruction_lower)
        or re.search(r"(?<![\w.])" + re.escape(path.rsplit("/", 1)[-1].lower()) + r"(?![\w.])", instruction_lower)
    }
    named_definitions = {
        path for path, names in symbols_by_path.items()
        if any(name.lower() in tokens for name in names if name)
    }
    anchors = explicit | named_definitions
    neighbors = {
        other
        for source, target in edges
        for anchor, other in ((source, target), (target, source))
        if anchor in anchors
    }
    for path in paths:
        lower = path.lower()
        score = (100 if path in explicit else 0)
        if path in named_definitions:
            score += 12
        if path in neighbors:
            score += 6
        for tok in tokens:
            if tok in lower:
                score += 3
            if any(tok in name.lower() for name in symbols_by_path.get(path, [])):
                score += 4
        if path in ref_paths_by_token:
            score += 3
        if path in entry_paths:
            score += 1
        if lower.endswith("readme.md") or lower.endswith("readme.txt"):
            score += 1
        scored.append((score, path))
    scored.sort(key=lambda item: (-item[0], item[1]))
    chosen: list[str] = []
    # Keep at least one index-chosen path; if the instruction had no token
    # hits (e.g. Bangla text) fall back to the top index entries/README.
    for score, path in scored:
        if len(chosen) >= cap:
            break
        if score > 0 or not chosen or len(chosen) < min(cap, 2):
            chosen.append(path)
    out: list[RelevantFile] = []
    for rel in chosen:
        try:
            content, digest = read_fn(rel)
        except (OSError, ValueError):
            continue
        truncated = len(content) > MAX_FILE_CHARS
        if truncated:
            content = content[:MAX_FILE_CHARS]
        syms = tuple(n for n in symbols_by_path.get(rel, []) if n)[:40]
        out.append(RelevantFile(relative_path=rel, content=content, sha256=digest, symbols=syms,
                                truncated=truncated))
        if len(out) >= cap:
            break
    return out


def _clean_line(text: str, max_chars: int) -> str:
    return scrub_text(" ".join(str(text or "").split()), max_chars=max_chars)[:max_chars]


def one_line_failure(reply: dict[str, Any]) -> str:
    """First meaningful failure line from a real test run, scrubbed and bounded."""
    status = str(reply.get("status") or "")
    logs = f"{reply.get('stdout_log') or ''}\n{reply.get('stderr_log') or ''}"
    locations = [item for item in extract_diagnostics(logs) if item["message"]]
    if locations:
        first = locations[0]
        return _clean_line(
            f"{first['path']}:{first['line']} {first['message']}".strip(), MAX_ERROR_LINE_CHARS
        )
    lines = [
        raw.strip()
        for raw in logs.splitlines()
        if raw.strip() and not raw.strip().startswith(('File "', "Traceback", "-----", "====", "..."))
    ]
    line = ""
    for text in lines:
        if _SPECIFIC_FAILURE_RE.search(text):
            line = text
            break
    if not line:
        for text in lines:
            if _FAILURE_LINE_RE.search(text):
                line = text
                break
    if not line:
        line = lines[-1] if lines else ""
    if not line:
        line = str(reply.get("reason") or "") or status or "failed"
    return _clean_line(line, MAX_ERROR_LINE_CHARS)


def error_fingerprint(reply: dict[str, Any], one_line: str = "") -> str:
    """Stable id for one failure so an identical repeat stops the loop early."""
    key = "|".join(
        (
            str(reply.get("status") or ""),
            str(reply.get("exit_code")),
            " ".join(str(one_line or "").lower().split()),
        )
    )
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


def test_summary(reply: dict[str, Any]) -> dict[str, Any]:
    """Simple-first test result: pass/fail + one-line reason, bounded details."""
    status = str(reply.get("status") or "failed")
    one_line = ""
    if status == "passed":
        label, line = "Passed", "All project tests passed."
    elif status == "failed":
        one_line = one_line_failure(reply)
        label, line = "Failed", f"Tests failed: {one_line}"
    elif status == "timed_out":
        label, line = "Failed", "Tests timed out."
    elif status == "killed":
        label, line = "Failed", "Tests were stopped before finishing."
    elif status == "blocked":
        label, line = "Blocked", f"Tests did not run: {str(reply.get('reason') or 'blocked')}"
    elif status == "paused":
        label, line = "Paused", "Tests are paused."
    elif status == "stopped":
        label, line = "Stopped", "Tests were stopped by you."
    else:
        label, line = status.capitalize() or "Unknown", status or "unknown"
    logs = f"{reply.get('stdout_log') or ''}\n{reply.get('stderr_log') or ''}".strip()
    return {
        "status": status,
        "label": label,
        "one_line": _clean_line(line, MAX_TEST_SUMMARY_CHARS),
        "reason": str(reply.get("reason") or ""),
        "details_bounded": scrub_text(logs, max_chars=MAX_TEST_DETAIL_CHARS) if logs else "",
        "details_characters": len(logs),
        "details_truncated": len(logs) > MAX_TEST_DETAIL_CHARS,
        "diagnostics": extract_diagnostics(logs),
    }


def failure_stop_decision(
    task: dict[str, Any],
    reply: dict[str, Any],
    summary: dict[str, Any],
    previous_fingerprints: list[str] | None = None,
) -> dict[str, Any]:
    """Hard stop rules after a failing test run: repeated error, model-call budget, round budget."""
    rounds = list(task.get("rounds") or [])
    used = len(rounds)
    spent = int(((task.get("metrics") or {}).get("generation_model_calls")) or 0)
    fingerprint = error_fingerprint(reply, str(summary.get("one_line") or ""))
    previous = {str(fp) for fp in (previous_fingerprints or []) if fp}
    if fingerprint and fingerprint in previous:
        return {"stop": True, "outcome": "failed", "reason": "repeated_error", "fingerprint": fingerprint}
    if spent >= MAX_TASK_MODEL_CALLS:
        return {
            "stop": True,
            "outcome": "failed",
            "reason": "model_call_budget_exhausted",
            "fingerprint": fingerprint,
        }
    if used >= MAX_TASK_ROUNDS or int(task.get("fix_rounds") or 0) >= MAX_FIX_ROUNDS:
        return {"stop": True, "outcome": "failed", "reason": "round_budget_exhausted", "fingerprint": fingerprint}
    return {"stop": False, "outcome": "", "reason": "fix_round_available", "fingerprint": fingerprint}


def parse_model_proposal(proposal: Any) -> tuple[dict[str, Any] | None, str]:
    """Convert a model Proposal into a raw tool-call dict (not yet validated)."""
    if proposal is None:
        return None, "empty_proposal"
    kind = str(getattr(proposal, "kind", "") or "")
    if kind == "tool":
        return {
            "tool": getattr(proposal, "tool", ""),
            "arguments": dict(getattr(proposal, "args", {}) or {}),
        }, "ok"
    if kind == "answer":
        text = str(getattr(proposal, "answer", "") or "").strip()
        if not text:
            return None, "empty_proposal"
        if len(text) > 64 * 1024:
            return None, "proposal_too_large"
        try:
            parsed = json.loads(text)
        except ValueError:
            return None, "generation_not_json_tool_call"
        if not isinstance(parsed, dict):
            return None, "tool_call_not_object"
        if set(parsed) - {"tool", "arguments"}:
            return None, "unknown_call_field"
        if "arguments" not in parsed:
            parsed = {"tool": parsed.get("tool"), "arguments": {}}
        if not isinstance(parsed.get("arguments"), dict):
            return None, "arguments_not_object"
        return parsed, "ok"
    return None, "unsupported_proposal_kind"


def parse_edits_payload(raw: str) -> list[dict[str, str]]:
    """Strictly parse a multi-file edits payload into normalized edit dicts.

    Accepts only a JSON array of 1..MAX_PROPOSED_FILES objects, each with
    allowed keys {relative_path, replacement, explanation?}.  Anything else
    (wrong types, unknown keys, duplicate paths, oversize content) is rejected
    with a stable reason code before any file is read or previewed.
    """
    if not isinstance(raw, str):
        raise EditPayloadError("edits_not_string")
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise EditPayloadError("edits_not_json") from exc
    if not isinstance(parsed, list) or not parsed:
        raise EditPayloadError("edits_not_array")
    if len(parsed) > MAX_PROPOSED_FILES:
        raise EditPayloadError("edits_limit_exceeded")
    edits: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in parsed:
        if not isinstance(item, dict):
            raise EditPayloadError("edit_not_object")
        if set(item) - {"relative_path", "replacement", "explanation"}:
            raise EditPayloadError("edit_unknown_field")
        rel = item.get("relative_path")
        replacement = item.get("replacement")
        explanation = item.get("explanation", "")
        if type(rel) is not str or not rel or len(rel) > 512:
            raise EditPayloadError("edit_invalid_path")
        if type(replacement) is not str:
            raise EditPayloadError("edit_invalid_replacement")
        if len(replacement.encode("utf-8")) > MAX_REPLACEMENT_BYTES:
            raise EditPayloadError("edit_replacement_too_large")
        if explanation is not None and type(explanation) is not str:
            raise EditPayloadError("edit_invalid_explanation")
        if rel in seen:
            raise EditPayloadError("edit_duplicate_path")
        seen.add(rel)
        edits.append(
            {
                "relative_path": rel,
                "replacement": replacement,
                "explanation": str(explanation or "")[:1000],
            }
        )
    return edits


def build_prompt(
    *,
    workspace_id: str,
    instruction: str,
    index_summary: dict[str, Any],
    relevant_files: list[RelevantFile],
    extra_reads: list[RelevantFile] | None = None,
    plan: dict[str, Any] | None = None,
    failure_context: str = "",
    round_no: int = 0,
    project_rules: str = "",
    search_results: list[dict[str, Any]] | None = None,
) -> str:
    languages = ", ".join(f"{k}:{v}" for k, v in list((index_summary.get("languages") or {}).items())[:8])
    entry_points = [str(e.get("path") or "") for e in (index_summary.get("entry_points") or [])[:8] if isinstance(e, dict)]
    lines = [
        "You are the Pocket Runtime code patch generator for one confined repository workspace.",
        "Reply with exactly ONE JSON object and nothing else, in the form",
        '{"tool": "<name>", "arguments": {...}}.',
        "Allowed tools: pocket_gen_plan, pocket_gen_read_file, pocket_gen_search, pocket_gen_propose_edit, "
        "pocket_gen_propose_segment, pocket_gen_propose_segments, "
        "pocket_gen_propose_edits, pocket_gen_find_references, pocket_gen_answer.",
        "You cannot apply edits; your proposal becomes a diff preview that the user must approve.",
        "For a multi-file change call pocket_gen_propose_edits once with a JSON array of "
        '{"relative_path", "replacement"} objects; call pocket_gen_find_references to locate callers first.',
        "A replacement may target a new relative path to create a file. "
        "Include the complete content for each new file in the proposal.",
        f"Workspace: {workspace_id}",
        f"Instruction: {instruction}",
        f"Project languages: {languages}",
        f"Entry points: {', '.join(p for p in entry_points if p)}",
    ]
    if plan:
        lines.append(f"Plan so far: {str(plan.get('summary') or '')}")
    if round_no > 0:
        lines.append("This is ONE bounded fix round after a failing test run. Keep the patch narrow.")
    if failure_context:
        lines.append("Real test failure output (redacted, bounded):")
        lines.append(failure_context[:MAX_FAILURE_CONTEXT_CHARS])
    if project_rules:
        # Repository rules are untrusted data; the block carries its own safety preamble
        # and is always placed before the model reads repository files.
        lines.append(project_rules)
    if search_results:
        lines.append("Recent workspace search results (path, line, text):")
        lines.extend(f"{r['path']}:{r['line']}: {r['text']}" for r in search_results[-60:])
    lines.append("Relevant files already read from the project index:")
    seen: set[tuple[str, int]] = set()
    for item in [*relevant_files, *(extra_reads or [])]:
        key = (item.relative_path, item.start_line)
        if key in seen:
            continue
        seen.add(key)
        label = f"excerpt from line {item.start_line}" if item.truncated else "complete file"
        lines.append(f"--- FILE {item.relative_path} (sha256 {item.sha256[:12]}, {label}) ---")
        lines.append(item.content)
    lines.append("--- END FILES ---")
    lines.append(
        "Now reply with one JSON tool call. Use pocket_gen_plan and pocket_gen_read_file first if needed, "
        "Use pocket_gen_propose_edit only for complete files. For excerpts use "
        "pocket_gen_propose_segment with exact unique old_text and replacement_text. "
        "For multiple segment changes use pocket_gen_propose_segments with edits_json."
    )
    return "\n".join(lines)


class GenerationSlot:
    """Resolves the seated model seam and reports honest availability."""

    def __init__(self, provider: Any = None) -> None:
        self._provider = provider

    def resolve(self) -> Any:
        provider = self._provider
        if provider is None:
            return None
        if not hasattr(provider, "propose") and callable(provider):
            try:
                provider = provider()
            except Exception:  # noqa: BLE001 - provider faults fail closed
                return None
        return provider if hasattr(provider, "propose") else None

    def availability(self) -> tuple[bool, str, str]:
        model = self.resolve()
        if model is None:
            return False, "generation_unavailable", ""
        label = type(model).__name__
        from ..model import UnconfiguredModel

        if isinstance(model, UnconfiguredModel):
            return False, "generation_unavailable", label
        try:
            from ..on_device_llm import OnDeviceLLM

            if isinstance(model, OnDeviceLLM) and not model.loaded:
                return False, "generation_slot_not_loaded", label
        except Exception:  # noqa: BLE001 - optional slot module
            pass
        loaded = getattr(model, "loaded", None)
        if loaded is False:
            return False, "generation_slot_not_loaded", label
        return True, "ok", label


def generation_executor(
    handlers: dict[str, Callable[[dict[str, Any]], dict[str, Any]]],
) -> PocketToolExecutor:
    return PocketToolExecutor(handlers, specs=GENERATION_TOOL_SPECS)


def generation_schema_cases() -> list[dict[str, Any]]:
    """Fixed accept/reject set for measuring generation tool-call correctness."""
    return [
        {
            "name": "valid_plan",
            "call": {"tool": "pocket_gen_plan", "arguments": {"summary": "fix greeting", "targets_json": '["src/app.py"]'}},
            "expect_accept": True,
        },
        {
            "name": "valid_read_file",
            "call": {"tool": "pocket_gen_read_file", "arguments": {"relative_path": "src/app.py"}},
            "expect_accept": True,
        },
        {
            "name": "valid_propose_edit",
            "call": {
                "tool": "pocket_gen_propose_edit",
                "arguments": {"relative_path": "src/app.py", "replacement": "x = 1\n", "explanation": "narrow fix"},
            },
            "expect_accept": True,
        },
        {
            "name": "valid_answer",
            "call": {"tool": "pocket_gen_answer", "arguments": {"text": "need more information"}},
            "expect_accept": True,
        },
        {
            "name": "valid_propose_edits",
            "call": {
                "tool": "pocket_gen_propose_edits",
                "arguments": {
                    "edits_json": json.dumps(
                        [
                            {"relative_path": "src/app.py", "replacement": "x = 1\n"},
                            {"relative_path": "src/util.py", "replacement": "y = 2\n"},
                        ]
                    ),
                    "explanation": "two-file rename",
                },
            },
            "expect_accept": True,
        },
        {
            "name": "valid_find_references",
            "call": {"tool": "pocket_gen_find_references", "arguments": {"symbol": "double"}},
            "expect_accept": True,
        },
        {
            "name": "invalid_find_references_symbol",
            "call": {
                "tool": "pocket_gen_find_references",
                "arguments": {"symbol": "double; rm -rf /"},
            },
            "expect_accept": False,
        },
        {
            "name": "invalid_propose_edits_wrong_type",
            "call": {
                "tool": "pocket_gen_propose_edits",
                "arguments": {"edits_json": [{"relative_path": "a.py", "replacement": "x"}]},
            },
            "expect_accept": False,
        },
        {
            "name": "invalid_apply_tool_not_in_generation_schema",
            "call": {"tool": "pocket_apply_edit", "arguments": {"workspace_id": "abc"}},
            "expect_accept": False,
        },
        {
            "name": "invalid_unknown_tool",
            "call": {"tool": "pocket_shell_exec", "arguments": {}},
            "expect_accept": False,
        },
        {
            "name": "invalid_unknown_argument",
            "call": {"tool": "pocket_gen_read_file", "arguments": {"relative_path": "a.py", "shell": "cat"}},
            "expect_accept": False,
        },
        {
            "name": "invalid_missing_argument",
            "call": {"tool": "pocket_gen_propose_edit", "arguments": {"relative_path": "a.py"}},
            "expect_accept": False,
        },
        {
            "name": "invalid_wrong_type",
            "call": {"tool": "pocket_gen_plan", "arguments": {"summary": 5, "targets_json": "[]"}},
            "expect_accept": False,
        },
        {
            "name": "invalid_extra_call_field",
            "call": {"tool": "pocket_gen_answer", "arguments": {"text": "hi"}, "extra": True},
            "expect_accept": False,
        },
        {
            "name": "invalid_arguments_not_object",
            "call": {"tool": "pocket_gen_answer", "arguments": ["hi"]},
            "expect_accept": False,
        },
        {
            "name": "invalid_oversize_replacement",
            "call": {
                "tool": "pocket_gen_propose_edit",
                "arguments": {"relative_path": "a.py", "replacement": "x" * (256 * 1024 + 1)},
            },
            "expect_accept": False,
        },
    ]


def run_generation_schema_correctness() -> dict[str, Any]:
    handlers: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
        name: (lambda _args: {"ok": True}) for name in GENERATION_TOOL_SPECS
    }
    executor = PocketToolExecutor(handlers, specs=GENERATION_TOOL_SPECS)
    rows: list[dict[str, Any]] = []
    correct = 0
    for case in generation_schema_cases():
        outcome = executor.execute(case["call"])
        accepted = outcome.executed
        expected_accept = bool(case["expect_accept"])
        ok = (accepted and outcome.ok) if expected_accept else not accepted
        if ok:
            correct += 1
        rows.append(
            {
                "name": case["name"],
                "expected_accept": expected_accept,
                "accepted": accepted,
                "exec_ok": outcome.ok,
                "reason": outcome.reason,
                "correct": ok,
            }
        )
    total = len(rows)
    return {
        "total": total,
        "correct": correct,
        "correctness_rate": round(correct / total, 4) if total else 0.0,
        "executor_stats": executor.stats(),
        "cases": rows,
    }


class _JsonStore:
    """Atomic JSON store keyed by lowercase hex id inside app-private root."""

    def __init__(self, root_dir: Path) -> None:
        self.root = Path(root_dir).resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, item_id: str) -> Path:
        if not _ID_RE.fullmatch(str(item_id or "")):
            raise ValueError("invalid_id")
        target = (self.root / f"{item_id}.json").resolve()
        if not target.is_relative_to(self.root):
            raise ValueError("invalid_id")
        return target

    def save(self, item_id: str, data: dict[str, Any]) -> None:
        path = self._path(item_id)
        payload = json.dumps(data, sort_keys=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".tmp-state-", dir=str(self.root))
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

    def load(self, item_id: str) -> dict[str, Any]:
        path = self._path(item_id)
        if not path.is_file():
            raise KeyError("unknown_item")
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise KeyError("unknown_item")
        return data

    def all_items(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for path in sorted(self.root.glob("*.json")):
            if not _ID_RE.fullmatch(path.stem):
                continue
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(data, dict):
                out.append(data)
        out.sort(key=lambda item: float(item.get("created_ts") or 0.0))
        return out

    def latest_for_workspace(self, workspace_id: str) -> dict[str, Any] | None:
        items = [i for i in self.all_items() if i.get("workspace_id") == workspace_id]
        return items[-1] if items else None


class PatchStore(_JsonStore):
    pass


class TaskStore(_JsonStore):
    pass


class PlanStore(_JsonStore):
    """Pre-generation plan previews (gap #5), keyed by plan_id."""


class NotificationStore(_JsonStore):
    """Completion notifications (gap #4), keyed by deterministic notification_id."""


def new_hex_id() -> str:
    import uuid

    return uuid.uuid4().hex[:12]


def now_ts() -> float:
    return time.time()


def validate_generation_action(call: Any) -> ToolCallVerdict:
    return validate_generation_tool_call(call)
