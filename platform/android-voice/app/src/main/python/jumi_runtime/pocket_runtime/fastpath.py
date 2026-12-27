"""No-model fast path: simple Pocket tasks run by ordinary code.

Search, read, diff, status, clone-state and index lookups are deterministic
tool work.  They are parsed and executed directly against the validated tool
table with zero model calls; ``model_calls`` is always 0 for handled
requests.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Callable

from .tool_schema import PocketToolExecutor


@dataclass(frozen=True)
class FastPathResult:
    handled: bool
    tool: str
    ok: bool
    reason: str
    data: dict[str, Any]
    model_calls: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "handled": self.handled,
            "tool": self.tool,
            "ok": self.ok,
            "reason": self.reason,
            "data": self.data,
            "model_calls": self.model_calls,
        }


class FastPathDispatcher:
    """Routes simple text commands to strict tool calls without a model."""

    def __init__(
        self,
        executor: PocketToolExecutor,
        *,
        escalate: Callable[[str], Any] | None = None,
    ) -> None:
        self.executor = executor
        self._escalate = escalate
        self.model_calls = 0

    def handle_call(self, call: dict[str, Any]) -> FastPathResult:
        outcome = self.executor.execute(call)
        return FastPathResult(
            handled=True,
            tool=outcome.tool,
            ok=outcome.ok,
            reason=outcome.reason,
            data=outcome.result or {},
            model_calls=0,
        )

    def handle_text(self, text: str) -> FastPathResult:
        raw = " ".join(str(text or "").split())
        if not raw:
            return self._unhandled(raw, "empty_request")
        call = _parse_text_command(raw)
        if call is None:
            return self._unhandled(raw, "not_a_fast_command")
        return self.handle_call(call)

    def _unhandled(self, raw: str, reason: str) -> FastPathResult:
        if self._escalate is not None:
            self._escalate(raw)
            self.model_calls += 1
        return FastPathResult(
            handled=False,
            tool="",
            ok=False,
            reason=reason,
            data={},
            model_calls=0,
        )


def _parse_text_command(raw: str) -> dict[str, Any] | None:
    m = re.fullmatch(r"(?:git\s+)?status\s+(\S+)", raw)
    if m:
        return {"tool": "pocket_git_status", "arguments": {"workspace_id": m.group(1)}}
    m = re.fullmatch(r"(?:git\s+)?log\s+(\S+)(?:\s+(\d{1,3}))?", raw)
    if m:
        args: dict[str, Any] = {"workspace_id": m.group(1)}
        if m.group(2):
            args["limit"] = int(m.group(2))
        return {"tool": "pocket_git_log", "arguments": args}
    m = re.fullmatch(r"(?:git\s+)?diff\s+(\S+)(?:\s+(\S+))?(?:\s+(\S+))?", raw)
    if m:
        args = {"workspace_id": m.group(1)}
        if m.group(2):
            args["rev_a"] = m.group(2)
        if m.group(3):
            args["rev_b"] = m.group(3)
        return {"tool": "pocket_git_diff", "arguments": args}
    m = re.fullmatch(r"(?:files|ls)\s+(\S+)", raw)
    if m:
        return {"tool": "pocket_list_files", "arguments": {"workspace_id": m.group(1)}}
    m = re.fullmatch(r"read\s+(\S+)\s+(.+)", raw)
    if m:
        return {
            "tool": "pocket_read_file",
            "arguments": {"workspace_id": m.group(1), "relative_path": m.group(2).strip()},
        }
    m = re.fullmatch(r"search\s+(\S+)\s+(.+)", raw)
    if m:
        return {
            "tool": "pocket_search_files",
            "arguments": {"workspace_id": m.group(1), "query": m.group(2).strip()},
        }
    m = re.fullmatch(r"clone\s+state\s+(\S+)", raw)
    if m:
        return {"tool": "pocket_clone_state", "arguments": {"workspace_id": m.group(1)}}
    m = re.fullmatch(r"branches\s+(\S+)", raw)
    if m:
        return {"tool": "pocket_git_branches", "arguments": {"workspace_id": m.group(1)}}
    m = re.fullmatch(r"index\s+(\S+)(?:\s+(.+))?", raw)
    if m:
        if m.group(2):
            return {
                "tool": "pocket_index_search",
                "arguments": {"workspace_id": m.group(1), "query": m.group(2).strip()},
            }
        return {"tool": "pocket_index", "arguments": {"workspace_id": m.group(1)}}
    if raw == "egress":
        return {"tool": "pocket_egress_ledger", "arguments": {}}
    return None
