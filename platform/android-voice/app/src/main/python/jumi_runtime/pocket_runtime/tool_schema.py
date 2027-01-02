"""Fixed strict tool-call schema for Pocket Runtime.

Every internal agent tool call goes through one validator: a call is a dict
with only ``tool`` and ``arguments``.  Unknown tools, unknown arguments,
missing fields, wrong types (a bool is not an int), out-of-range values and
pattern/enum mismatches are rejected before any handler runs (fail-closed).
The executor counts attempts, rejections and successful executions so tool
correctness can be measured instead of assumed.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True)
class ArgSpec:
    kind: str  # "string" | "integer" | "boolean"
    required: bool = True
    min_len: int | None = None
    max_len: int | None = None
    pattern: str | None = None
    minimum: int | None = None
    maximum: int | None = None
    enum: tuple[str, ...] | None = None


_ID = ArgSpec("string", min_len=1, max_len=64, pattern=r"^[0-9a-fA-F-]+$")
_REL_PATH = ArgSpec("string", min_len=1, max_len=512)
_QUERY = ArgSpec("string", min_len=1, max_len=128)
_SYMBOL = ArgSpec("string", min_len=1, max_len=128, pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")
_SHA = ArgSpec("string", required=False, min_len=1, max_len=40, pattern=r"^[0-9a-fA-F]{1,40}$")
_REV = ArgSpec("string", required=False, min_len=1, max_len=64, pattern=r"^[A-Za-z0-9._/-]+$")
_ACTION = ArgSpec("string", min_len=1, max_len=20, enum=("pause", "resume", "stop", "take_control"))
_HEX_SUFFIX = r"^[0-9a-f]{8,32}$"
_PATCH_ID = ArgSpec("string", min_len=8, max_len=32, pattern=_HEX_SUFFIX)
_TASK_ID = ArgSpec("string", required=False, min_len=8, max_len=32, pattern=_HEX_SUFFIX)
_INSTRUCTION = ArgSpec("string", min_len=1, max_len=2000)
_AGENT_ID = ArgSpec("string", required=False, min_len=1, max_len=40, pattern=r"^[A-Za-z0-9_.:-]+$")
_JOB_ID = ArgSpec("string", required=False, min_len=8, max_len=32, pattern=_HEX_SUFFIX)

TOOL_SPECS: dict[str, dict[str, ArgSpec]] = {
    "pocket_list_files": {"workspace_id": _ID},
    "pocket_read_file": {"workspace_id": _ID, "relative_path": _REL_PATH},
    "pocket_ide_open": {"workspace_id": _ID, "relative_path": _REL_PATH},
    "pocket_ide_save_preview": {
        "workspace_id": _ID,
        "relative_path": _REL_PATH,
        "draft": ArgSpec("string", min_len=0, max_len=512 * 1024),
        "base_sha256": ArgSpec("string", min_len=64, max_len=64, pattern=r"^[0-9a-f]{64}$"),
    },
    "pocket_ide_diagnostics": {"workspace_id": _ID},
    "pocket_search_files": {"workspace_id": _ID, "query": _QUERY},
    "pocket_git_log": {
        "workspace_id": _ID,
        "limit": ArgSpec("integer", required=False, minimum=1, maximum=200),
    },
    "pocket_git_branches": {"workspace_id": _ID},
    "pocket_git_status": {"workspace_id": _ID},
    "pocket_git_stage": {
        "workspace_id": _ID,
        "selected_paths_json": ArgSpec("string", min_len=2, max_len=20000),
        "staged": ArgSpec("boolean", required=False),
    },
    "pocket_git_branch_create": {
        "workspace_id": _ID,
        "name": ArgSpec("string", min_len=1, max_len=100, pattern=r"^[A-Za-z0-9._/-]+$"),
        "user_confirmed": ArgSpec("boolean", required=True),
    },
    "pocket_git_branch_switch": {
        "workspace_id": _ID,
        "name": ArgSpec("string", min_len=1, max_len=100, pattern=r"^[A-Za-z0-9._/-]+$"),
        "user_confirmed": ArgSpec("boolean", required=True),
    },
    "pocket_git_mark_resolved": {
        "workspace_id": _ID,
        "relative_path": _REL_PATH,
        "user_confirmed": ArgSpec("boolean", required=True),
    },
    "pocket_git_abort": {
        "workspace_id": _ID,
        "user_confirmed": ArgSpec("boolean", required=True),
    },
    "pocket_git_diff": {
        "workspace_id": _ID,
        "rev_a": _REV,
        "rev_b": _REV,
        "path": ArgSpec("string", required=False, min_len=1, max_len=512),
    },
    "pocket_clone_state": {"workspace_id": _ID},
    "pocket_index": {"workspace_id": _ID},
    "pocket_index_search": {"workspace_id": _ID, "query": _QUERY},
    "pocket_preview_edit": {
        "workspace_id": _ID,
        "relative_path": _REL_PATH,
        "replacement": ArgSpec("string", min_len=0, max_len=512 * 1024),
    },
    "pocket_apply_edit": {
        "workspace_id": _ID,
        "relative_path": _REL_PATH,
        "replacement": ArgSpec("string", min_len=0, max_len=512 * 1024),
        "expected_sha256": ArgSpec("string", min_len=64, max_len=64, pattern=r"^[0-9a-f]{64}$"),
        "user_confirmed": ArgSpec("boolean", required=True),
    },
    "pocket_job_control": {"workspace_id": _ID, "action": _ACTION},
    "pocket_egress_ledger": {},
    "pocket_grant_network": {
        "workspace_id": _ID,
        "url": ArgSpec(
            "string",
            min_len=1,
            max_len=256,
            pattern=r"^https://[A-Za-z0-9.-]+(/[A-Za-z0-9._/-]*)?$",
        ),
        "purpose": ArgSpec(
            "string",
            required=False,
            min_len=1,
            max_len=40,
            pattern=r"^[a-z_]+$",
        ),
        "user_confirmed": ArgSpec("boolean", required=True),
    },
    "pocket_generate_patch": {
        "workspace_id": _ID,
        "instruction": _INSTRUCTION,
        "max_files": ArgSpec("integer", required=False, minimum=1, maximum=8),
    },
    "pocket_propose_file_operations": {
        "workspace_id": _ID,
        "operations_json": ArgSpec("string", min_len=2, max_len=512 * 1024),
    },
    "pocket_lookup_definitions": {"workspace_id": _ID, "symbol": _SYMBOL},
    "pocket_lookup_calls": {"workspace_id": _ID, "symbol": _SYMBOL},
    "pocket_dependency_paths": {"workspace_id": _ID, "relative_path": _REL_PATH},
    "pocket_task_fix": {"workspace_id": _ID, "task_id": _TASK_ID},
    "pocket_approve_patch": {
        "workspace_id": _ID,
        "patch_id": _PATCH_ID,
        "user_confirmed": ArgSpec("boolean", required=True),
    },
    "pocket_run_tests": {
        "workspace_id": _ID,
        "timeout_seconds": ArgSpec("integer", required=False, minimum=1, maximum=120),
        "agent_id": _AGENT_ID,
    },
    "pocket_test_control": {"workspace_id": _ID, "action": _ACTION, "job_id": _JOB_ID},
    "pocket_task_status": {"workspace_id": _ID, "task_id": _TASK_ID},
    "pocket_recovery_scan": {},
    "pocket_recovery_resume": {
        "task_id": ArgSpec("string", min_len=8, max_len=64, pattern=r"^[0-9A-Za-z_-]+$"),
        "user_confirmed": ArgSpec("boolean", required=True),
    },
    "pocket_recovery_prune": {},
    "pocket_detect_build": {"workspace_id": _ID},
    "pocket_run_build": {
        "workspace_id": _ID,
        "task": ArgSpec("string", min_len=1, max_len=80, pattern=r"^[a-z0-9_]+$"),
        "timeout_seconds": ArgSpec("integer", required=False, minimum=1, maximum=1800),
        "user_confirmed": ArgSpec("boolean", required=True),
    },
    "pocket_retry_build": {
        "workspace_id": _ID,
        "run_id": ArgSpec("string", min_len=8, max_len=32, pattern=_HEX_SUFFIX),
        "user_confirmed": ArgSpec("boolean", required=True),
    },
    "pocket_perf_status": {},
    "pocket_reindex": {"workspace_id": _ID},
}

_EDIT_REPLACEMENT = ArgSpec("string", min_len=0, max_len=256 * 1024)

# The only tool calls a generation model may emit.  There is deliberately no
# apply/edit-on-disk tool: a model can plan, read and propose a replacement,
# but only the explicit user-approval gate can apply a previewed patch.
GENERATION_TOOL_SPECS: dict[str, dict[str, ArgSpec]] = {
    "pocket_gen_plan": {
        "summary": ArgSpec("string", min_len=1, max_len=2000),
        "targets_json": ArgSpec("string", min_len=2, max_len=2000),
    },
    "pocket_gen_read_file": {
        "relative_path": _REL_PATH,
        "start_line": ArgSpec("integer", required=False, minimum=1, maximum=1000000),
        "line_count": ArgSpec("integer", required=False, minimum=1, maximum=400),
    },
    "pocket_gen_search": {
        "query": ArgSpec("string", min_len=1, max_len=128),
        "prefix": ArgSpec("string", required=False, min_len=0, max_len=512),
        "offset": ArgSpec("integer", required=False, minimum=0, maximum=1000000),
        "start_line": ArgSpec("integer", required=False, minimum=1, maximum=1000000),
    },
    "pocket_gen_propose_segment": {
        "relative_path": _REL_PATH,
        "old_text": ArgSpec("string", min_len=1, max_len=8000),
        "replacement_text": ArgSpec("string", min_len=0, max_len=8000),
        "explanation": ArgSpec("string", required=False, min_len=0, max_len=1000),
    },
    "pocket_gen_propose_segments": {
        "edits_json": ArgSpec("string", min_len=2, max_len=512 * 1024),
        "explanation": ArgSpec("string", required=False, min_len=0, max_len=1000),
    },
    "pocket_gen_propose_edit": {
        "relative_path": _REL_PATH,
        "replacement": _EDIT_REPLACEMENT,
        "explanation": ArgSpec("string", required=False, min_len=0, max_len=1000),
    },
    # Multi-file change set: one strict call carrying a JSON array of
    # {relative_path, replacement, explanation?}.  The array is parsed and
    # merged into ONE approval-bound patch (all files applied atomically).
    "pocket_gen_propose_edits": {
        "edits_json": ArgSpec("string", min_len=2, max_len=512 * 1024),
        "explanation": ArgSpec("string", required=False, min_len=0, max_len=1000),
    },
    # Cross-file lookup against the project index (callers of a symbol) so the
    # model can pull dependent files into its context before editing.
    "pocket_gen_find_references": {"symbol": _SYMBOL},
    "pocket_gen_answer": {"text": ArgSpec("string", min_len=1, max_len=4000)},
}

GENERATION_TOOL_DOCS: list[dict[str, object]] = [
    {
        "name": "pocket_gen_plan",
        "arguments": {"summary": "string", "targets_json": "JSON array of relative paths"},
    },
    {"name": "pocket_gen_read_file", "arguments": {
        "relative_path": "string", "start_line": "integer (optional, 1-based)",
        "line_count": "integer (optional, max 400)",
    }},
    {"name": "pocket_gen_search", "arguments": {
        "query": "literal text", "prefix": "relative directory or file (optional)",
        "offset": "integer (optional continuation)", "start_line": "integer (optional continuation)",
    }},
    {"name": "pocket_gen_propose_segment", "arguments": {
        "relative_path": "string", "old_text": "exact unique text from the file",
        "replacement_text": "string", "explanation": "string (optional)",
    }},
    {"name": "pocket_gen_propose_segments", "arguments": {
        "edits_json": 'JSON array of {"relative_path": string, "old_text": string, "replacement_text": string}',
        "explanation": "string (optional)",
    }},
    {
        "name": "pocket_gen_propose_edit",
        "arguments": {
            "relative_path": "string",
            "replacement": "string (full new file content)",
            "explanation": "string (optional)",
        },
    },
    {
        "name": "pocket_gen_propose_edits",
        "arguments": {
            "edits_json": 'JSON array of {"relative_path": string, "replacement": string, "explanation"?: string}',
            "explanation": "string (optional)",
        },
    },
    {"name": "pocket_gen_find_references", "arguments": {"symbol": "string"}},
    {"name": "pocket_gen_answer", "arguments": {"text": "string"}},
]


@dataclass(frozen=True)
class ToolCallVerdict:
    ok: bool
    tool: str
    reason: str
    args: dict[str, Any]


def _type_ok(spec: ArgSpec, value: Any) -> bool:
    if spec.kind == "string":
        return type(value) is str
    if spec.kind == "integer":
        return type(value) is int
    if spec.kind == "boolean":
        return type(value) is bool
    return False


def _validate(call: Any, specs: dict[str, dict[str, ArgSpec]]) -> ToolCallVerdict:
    if not isinstance(call, dict):
        return ToolCallVerdict(False, "", "tool_call_not_object", {})
    extra = set(call) - {"tool", "arguments"}
    if extra:
        return ToolCallVerdict(False, "", "unknown_call_field", {})
    tool = call.get("tool")
    if type(tool) is not str or not tool:
        return ToolCallVerdict(False, "", "missing_tool", {})
    spec = specs.get(tool)
    if spec is None:
        return ToolCallVerdict(False, str(tool), "unknown_tool", {})
    args = call.get("arguments", {})
    if not isinstance(args, dict):
        return ToolCallVerdict(False, tool, "arguments_not_object", {})
    for key in args:
        if key not in spec:
            return ToolCallVerdict(False, tool, "unknown_argument", {})
    normalized: dict[str, Any] = {}
    for name, arg_spec in spec.items():
        if name not in args:
            if arg_spec.required:
                return ToolCallVerdict(False, tool, "missing_argument", {})
            continue
        value = args[name]
        if not _type_ok(arg_spec, value):
            return ToolCallVerdict(False, tool, "invalid_type", {})
        if arg_spec.kind == "string":
            if arg_spec.min_len is not None and len(value) < arg_spec.min_len:
                return ToolCallVerdict(False, tool, "invalid_value", {})
            if arg_spec.max_len is not None and len(value) > arg_spec.max_len:
                return ToolCallVerdict(False, tool, "invalid_value", {})
            if arg_spec.pattern is not None and not re.fullmatch(arg_spec.pattern, value):
                return ToolCallVerdict(False, tool, "invalid_value", {})
            if arg_spec.enum is not None and value not in arg_spec.enum:
                return ToolCallVerdict(False, tool, "invalid_value", {})
        elif arg_spec.kind == "integer":
            if arg_spec.minimum is not None and value < arg_spec.minimum:
                return ToolCallVerdict(False, tool, "invalid_value", {})
            if arg_spec.maximum is not None and value > arg_spec.maximum:
                return ToolCallVerdict(False, tool, "invalid_value", {})
        normalized[name] = value
    return ToolCallVerdict(True, tool, "ok", normalized)


def validate_strict_arguments(
    args: Any, specs: dict[str, ArgSpec]
) -> tuple[bool, str, dict[str, Any]]:
    """Validate a flat argument map against ArgSpecs with the same strict rules.

    Reuses the exact tool-call validator (unknown keys, missing required,
    strict types - bool is never an int - patterns, enums, ranges) for
    internal contracts that are not model tool calls, such as the isolated
    runner request.
    """
    verdict = _validate({"tool": "strict", "arguments": args}, {"strict": specs})
    return verdict.ok, verdict.reason, (dict(verdict.args) if verdict.ok else {})


def validate_tool_call(call: Any) -> ToolCallVerdict:
    return _validate(call, TOOL_SPECS)


def validate_generation_tool_call(call: Any) -> ToolCallVerdict:
    return _validate(call, GENERATION_TOOL_SPECS)


@dataclass(frozen=True)
class ToolOutcome:
    ok: bool
    tool: str
    reason: str
    executed: bool
    result: dict[str, Any] | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "tool": self.tool,
            "reason": self.reason,
            "executed": self.executed,
            "result": self.result,
        }


class PocketToolExecutor:
    """Schema gate + strict dispatch table + correctness counters."""

    def __init__(
        self,
        handlers: dict[str, Callable[[dict[str, Any]], dict[str, Any]]],
        *,
        specs: dict[str, dict[str, ArgSpec]] | None = None,
    ) -> None:
        self._specs = TOOL_SPECS if specs is None else specs
        missing = set(self._specs) - set(handlers)
        if missing:
            raise ValueError("missing_tool_handlers:" + ",".join(sorted(missing)))
        unknown = set(handlers) - set(self._specs)
        if unknown:
            raise ValueError("unknown_tool_handlers:" + ",".join(sorted(unknown)))
        self._handlers = dict(handlers)
        self._attempts = 0
        self._accepted = 0
        self._rejected = 0
        self._executed_ok = 0
        self._executed_failed = 0
        self._rejection_reasons: dict[str, int] = {}

    def record_rejection(self, reason: str, *, tool: str = "") -> None:
        """Count a pre-parse rejection (e.g. model text that is not a tool call)."""
        self._attempts += 1
        self._rejected += 1
        code = str(reason or "rejected")[:64]
        self._rejection_reasons[code] = self._rejection_reasons.get(code, 0) + 1

    def execute(self, call: Any) -> ToolOutcome:
        self._attempts += 1
        verdict = _validate(call, self._specs)
        if not verdict.ok:
            self._rejected += 1
            self._rejection_reasons[verdict.reason] = self._rejection_reasons.get(verdict.reason, 0) + 1
            return ToolOutcome(ok=False, tool=verdict.tool, reason=verdict.reason, executed=False)
        self._accepted += 1
        handler = self._handlers[verdict.tool]
        try:
            result = handler(dict(verdict.args))
        except Exception as exc:  # noqa: BLE001 - boundary converts to reason code
            self._executed_failed += 1
            reason = getattr(exc, "code", None) or str(exc) or type(exc).__name__
            return ToolOutcome(ok=False, tool=verdict.tool, reason=str(reason)[:120], executed=True)
        self._executed_ok += 1
        return ToolOutcome(ok=True, tool=verdict.tool, reason="ok", executed=True, result=result or {})

    def stats(self) -> dict[str, Any]:
        rate = (self._executed_ok / self._attempts) if self._attempts else 0.0
        return {
            "attempts": self._attempts,
            "accepted": self._accepted,
            "rejected": self._rejected,
            "executed_ok": self._executed_ok,
            "executed_failed": self._executed_failed,
            "correctness_rate": round(rate, 4),
            "rejection_reasons": dict(sorted(self._rejection_reasons.items())),
        }
