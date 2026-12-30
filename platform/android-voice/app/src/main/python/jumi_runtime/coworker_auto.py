"""Coworker auto multi-agent: the system decides how many agents a task needs.

Owner order (30 Dec 2026, locked): inside Coworker, multi-agent is the
default. The system itself decomposes a task from the work type and
divides the work; there is no manual agent-builder and no user-side
agent arranging. This module is the Coworker half of the two-mode
shell; Codes keeps its own seated coding loop untouched.

What it does, in the existing runtime:

  * ``plan_task(text)`` is a deterministic, content-free-of-surprise
    planner over the seated roster task catalog
    (``agent_roster.TASK_KEYWORDS`` / ``TASK_ROLE``):
      - one clause, an unknown clause, more than 8 clauses, or two
        clauses of the same work type  -> ``single`` (main Jumi handles
        the whole sentence as 1 agent; never spawn a useless agent);
      - clauses joined by a dependent connector (then / after that /
        after / tarpor / তারপর) or two clauses sharing a role ->
        ``sequential`` (parts queue FIFO, one at a time);
      - independent clauses mapping to distinct roles -> ``parallel``
        (dispatched together up to MAX_PARALLEL_AGENTS = 4, bounded by
        the seated hidden-display cap of four; more independent lanes
        than that run one at a time instead of dropping a part).
  * Every parallel lane agent is bound to its OWN hidden display session
    (``hidden_sessions.HiddenDisplayHost``): its own display id, its own
    FIFO turn and its own metadata-only tape. The display comes from the
    host provider (the Kotlin ``JumiPhoneSessions`` bridge in the app, a
    test provider in tests). No provider, a refused display, an exhausted
    pool or a display already owned by another agent fails the plan
    closed BEFORE any task is created - parallel work never runs on the
    main display labelled as hidden and never on another agent's display.
    Sessions are released once the plan has nothing left queued, running
    or paused.
  * ``CoworkerAutoCoordinator`` provisions one lane agent per required
    work type through the existing roster (``add_agent`` +
    ``set_enabled(..., confirmed_by_owner=True)`` + narrow
    ``grant_scope``: file/read only), creates one typed plan on the
    seated ``AgentTeamService`` and starts it. A lane the owner
    disabled or revoked is never re-created or re-enabled: the plan
    falls back honestly to the single-agent chat path.
  * Every sub-task still runs the ONE roster gate
    (scope -> default-deny PermissionGateway -> allowlisted tool ->
    postcondition verifier) with ``confirmed=False``. Nothing here
    executes work, adds a tool, or bypasses the gate; destructive or
    confirm-only tools stay blocked/needs-approval and the task fails
    closed with an honest reason token.
  * Results merge only when executed AND postcondition-verified;
    ``summary_text`` is a consolidated plain-word answer with honest
    failures, never a fake success.
  * Parallel dispatch needs the live roster to allow up to
    MAX_PARALLEL_AGENTS in-flight specialists while a parallel plan is
    active; the coordinator raises the roster limit to MAX_PARALLEL_AGENTS
    explicitly and puts it back to 1 once no parallel plan has
    queued/running/paused work left. Within one agent, its own sub-tasks
    run one at a time (own FIFO turn on its own display session).

Original Jumi-native stdlib code. The bounded-parallel / FIFO / merge
shapes come from the already-seated AgentTeamService; nothing is copied
from any upstream project and no dependency is added.
"""

from __future__ import annotations

import re
import threading
import uuid
from typing import Any

from .agent_roster import TASK_ROLE  # shared catalog
from .agent_roster import _TASK_KEYWORDS as TASK_KEYWORDS
from .hidden_sessions import (
    MAX_HIDDEN_DISPLAYS,
    HiddenDisplayHost,
    is_hidden_reason,
)

STRATEGY_SINGLE = "single"
STRATEGY_SEQUENTIAL = "sequential"
STRATEGY_PARALLEL = "parallel"
STRATEGIES = (STRATEGY_SINGLE, STRATEGY_SEQUENTIAL, STRATEGY_PARALLEL)

#: Owner order (30 Dec 2026): Coworker runs 3-4 independent agents truly
#: at the same time, each on its own hidden display session. Matches the
#: seated Kotlin hidden-display bound (JumiPhoneCommandLimits:
#: MAX_AGENTS_PER_COMMAND = 4, MAX_HIDDEN_DISPLAYS = 4) and the team
#: ceiling (agent_team._MAX_CONCURRENT_CEILING = 4).
MAX_PARALLEL_AGENTS = 4
#: Existing per-plan task cap (agent_team_submit accepts 1..8 sub-tasks).
MAX_PARTS = 8
_MAX_PART_CHARS = 160

HIDDEN_UNAVAILABLE = "hidden_display_unavailable"

#: Every auto sub-task asks for the narrowest seated scope: a file read.
#: The gateway still decides whether the allowlisted tool may run.
RESOURCE = "file"
CAPABILITY = "read"
AUTO_SCOPE_RESOURCES = ("file",)
AUTO_SCOPE_CAPABILITIES = ("read",)

LANE_NAMES: dict[str, str] = {
    "voice": "Voice Agent",
    "memory": "Memory Agent",
    "file": "File Agent",
    "photo": "Photo Agent",
    "browser": "Browser Agent",
    "chat": "Chat Agent",
}
LANE_MASCOT = "sparklet-dot"

_PLAN_PREFIX = "cw-"

# Clause connectors. Dependent connectors chain onto the previous part;
# everything else starts an independent part.
_DEPENDENT_CONNECTORS = ("then", "after that", "after", "tarpor", "তারপর", "তার পর")
_SPLIT_RE = re.compile(
    r"\s+(then|after that|after|tarpor|তারপর|তার পর|and|also|plus|ebong|এবং)\s+"
    r"|[;\n&]+",
    re.IGNORECASE,
)

# Fixed failure token -> plain words for the consolidated answer. Mirrors
# shell/CoworkerProgress.kt so Python and Kotlin never disagree.
_PLAIN_REASONS: dict[str, str] = {
    "ok": "done",
    "executor_needs_confirmation": "needs your approval",
    "needs_confirmation": "needs your approval",
    "confirmation_required": "needs your approval",
    "executor_blocked": "blocked by permission",
    "executor_denied": "blocked by permission",
    "gateway_denied": "blocked by permission",
    "gateway_error": "blocked by permission",
    "no_gateway": "blocked by permission",
    "specialist_disabled": "agent turned off",
    "specialist_revoked": "agent revoked",
    "agent_not_found": "no agent available",
    "task_not_assigned": "no agent available",
    "concurrency_limit": "waiting for a free agent",
    "agent_budget_exhausted": "agent step limit reached",
    "iteration_budget_exhausted": "agent step limit reached",
    "tool_unmapped": "not available on this device",
    "executor_unavailable": "not available on this device",
    "executor_partial": "partly done",
    "executor_timeout": "timed out",
    "out_of_scope_resource": "outside the agent's allowed scope",
    "out_of_scope_capability": "outside the agent's allowed scope",
    "out_of_scope_memory_scope": "outside the agent's allowed scope",
    "out_of_scope_project": "outside the agent's allowed scope",
    "scope_invalid": "outside the agent's allowed scope",
    "scope_error": "outside the agent's allowed scope",
    "paused": "paused",
    "cancelled": "stopped",
    "hidden_display_unavailable": "hidden screen unavailable",
    "hidden_display_limit_reached": "no free hidden screen",
    "hidden_display_conflict": "hidden screen conflict",
    "hidden_display_closed": "hidden screen closed",
    "parallel_cap_exceeded": "too many independent parts for hidden screens",
}


def plain_reason(reason: Any) -> str:
    """Plain-word wording for one fixed failure token (never invents success)."""
    token = str(reason or "").strip().lower()
    if not token:
        return "did not finish"
    return _PLAIN_REASONS.get(token, "did not finish")


def _keyword_hit(keyword: str, low: str) -> bool:
    """Word-aware keyword hit: every token of the phrase must be present.

    The seated catalog keys are short phrases ("find photo",
    "search web"); a natural sentence says "find my photos" or "search
    the web". Matching every token keeps that routing while staying a
    plain substring check for Bangla keywords.
    """
    tokens = keyword.split()
    return bool(tokens) and all(token in low for token in tokens)


def detect_task(text: Any) -> tuple[str, str]:
    """(task, role) for one clause using the seated roster catalog."""
    low = str(text or "").lower()
    for task, words in TASK_KEYWORDS.items():
        if any(_keyword_hit(word, low) for word in words):
            return task, TASK_ROLE.get(task, "")
    return "", ""


_ALL_CONNECTORS = tuple(sorted(
    set(_DEPENDENT_CONNECTORS) | {"and", "also", "plus", "ebong", "এবং"},
    key=len,
    reverse=True,
))


def _strip_leading_connector(chunk: str) -> tuple[str, bool | None]:
    """Pull leading connector words ("and also ...", "then ...") off a clause."""
    text = chunk.strip()
    hint: bool | None = None
    changed = True
    while changed:
        changed = False
        low = text.lower()
        for connector in _ALL_CONNECTORS:
            if low.startswith(connector + " "):
                hint = connector in _DEPENDENT_CONNECTORS
                text = text[len(connector):].strip()
                changed = True
                break
    return text, hint


def split_parts(text: Any) -> list[dict[str, Any]]:
    """Split one sentence into clauses with a dependency flag each.

    A clause following a dependent connector ("then", "after that",
    "tarpor", ...) carries ``depends_on_prev=True``. A leading
    connector attaches to nothing and is ignored. Never returns empty
    text parts and never loses trailing text.
    """
    raw = str(text or "")
    tokens = _SPLIT_RE.split(raw)
    parts: list[dict[str, Any]] = []
    next_dependent = False
    for index, token in enumerate(tokens):
        if token is None:
            next_dependent = False
            continue
        if index % 2 == 1:
            next_dependent = token.strip().lower() in _DEPENDENT_CONNECTORS
            continue
        chunk = " ".join(token.split())
        if not chunk:
            continue
        chunk, leading_hint = _strip_leading_connector(chunk)
        if leading_hint is not None:
            next_dependent = leading_hint
        if not chunk:
            next_dependent = False
            continue
        depends = bool(parts) and next_dependent
        parts.append({
            "text": chunk[:_MAX_PART_CHARS],
            "depends_on_prev": depends,
        })
        next_dependent = False
    return parts


def _single_plan(reason: str,
                 clauses: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    mapped: list[dict[str, Any]] = []
    for clause in clauses or []:
        task, role = detect_task(clause["text"])
        mapped.append({
            "text": clause["text"],
            "task": task,
            "role": role,
            "depends_on_prev": clause["depends_on_prev"],
        })
    return {
        "ok": True,
        "strategy": STRATEGY_SINGLE,
        "reason": reason,
        "agent_count": 1,
        "tasks": [],
        "parts": mapped,
    }


def plan_task(text: Any) -> dict[str, Any]:
    """Decide the agent count and division for one Coworker task.

    Returns ``{ok, strategy, reason, agent_count, tasks, parts}`` where
    each part is ``{text, task, role, depends_on_prev}``. ``single``
    means the seated single-agent chat path handles the whole sentence.
    """
    clauses = split_parts(text)
    if len(clauses) < 2:
        return _single_plan("single_clause", clauses)
    if len(clauses) > MAX_PARTS:
        return _single_plan("too_many_parts", clauses[:MAX_PARTS])
    parts: list[dict[str, Any]] = []
    for clause in clauses:
        task, role = detect_task(clause["text"])
        parts.append({
            "text": clause["text"],
            "task": task,
            "role": role,
            "depends_on_prev": clause["depends_on_prev"],
        })
    if any(not part["task"] or not part["role"] for part in parts):
        # An unmapped clause must never be dropped from the plan.
        return _single_plan("unmapped_part", parts)
    tasks = [part["task"] for part in parts]
    roles = [part["role"] for part in parts]
    distinct_tasks = list(dict.fromkeys(tasks))
    distinct_roles = list(dict.fromkeys(roles))
    if len(distinct_tasks) < 2 or len(distinct_roles) < 2:
        # Same work type repeated: one lane, one step at a time.
        return {
            "ok": True,
            "strategy": STRATEGY_SEQUENTIAL,
            "reason": "same_work_type",
            "agent_count": 1,
            "tasks": distinct_tasks,
            "parts": parts,
        }
    dependent = any(part["depends_on_prev"] for part in parts[1:])
    shared_role = len(distinct_roles) < len(roles)
    if dependent or shared_role:
        return {
            "ok": True,
            "strategy": STRATEGY_SEQUENTIAL,
            "reason": "dependent_parts" if dependent else "shared_role",
            "agent_count": len(distinct_roles),
            "tasks": distinct_tasks,
            "parts": parts,
        }
    if len(distinct_roles) > min(MAX_PARALLEL_AGENTS, MAX_HIDDEN_DISPLAYS):
        # More independent lanes than hidden displays: run them one at a
        # time instead of dropping a part or faking extra hidden screens.
        return {
            "ok": True,
            "strategy": STRATEGY_SEQUENTIAL,
            "reason": "parallel_cap_exceeded",
            "agent_count": len(distinct_roles),
            "tasks": distinct_tasks,
            "parts": parts,
        }
    return {
        "ok": True,
        "strategy": STRATEGY_PARALLEL,
        "reason": "independent_parts",
        "agent_count": len(distinct_roles),
        "tasks": distinct_tasks,
        "parts": parts,
    }


def _flat(
    ok: bool,
    reason: str,
    *,
    strategy: str = "",
    agent_count: int = 0,
    plan_id: str = "",
    task_id: str = "",
    task_ids: list[str] | None = None,
    counts: dict[str, Any] | None = None,
    verified_done: int = 0,
    merged: int = 0,
    summary_text: str = "",
    progress_text: str = "",
) -> dict[str, Any]:
    return {
        "ok": bool(ok),
        "reason": str(reason or ""),
        "strategy": str(strategy or ""),
        "agent_count": max(0, int(agent_count or 0)),
        "plan_id": str(plan_id or ""),
        "task_id": str(task_id or ""),
        "task_ids": list(task_ids or []),
        "counts": dict(counts or {}),
        "verified_done": max(0, int(verified_done or 0)),
        "merged": max(0, int(merged or 0)),
        "summary_text": str(summary_text or ""),
        "progress_text": str(progress_text or ""),
    }


class CoworkerAutoCoordinator:
    """Plans, provisions lanes, dispatches and merges one Coworker task."""

    def __init__(
        self,
        roster: Any,
        *,
        team_parallel: Any,
        team_sequential: Any,
        hidden_host: HiddenDisplayHost | None = None,
    ) -> None:
        self._roster = roster
        self._team_parallel = team_parallel
        self._team_sequential = team_sequential
        # One hidden display session per parallel lane agent. A host with
        # no attached provider fails closed: parallel work never silently
        # runs on the main display labelled as hidden.
        self._hidden_host = (
            hidden_host if hidden_host is not None else HiddenDisplayHost()
        )
        self._lock = threading.RLock()
        self._plans: dict[str, dict[str, Any]] = {}
        self._raised_parallel = False

    def hidden_status(self) -> dict[str, Any]:
        return self._hidden_host.snapshot()

    def session_tape(self, agent_id: Any) -> list[dict[str, Any]]:
        """Metadata-only tape of this agent's own hidden session (never another's)."""
        session = self._hidden_host.session_for(agent_id)
        return session.tape_snapshot() if session is not None else []

    # -- lanes ---------------------------------------------------------------

    def _scope_ok(self, agent_id: str) -> bool:
        try:
            status = self._roster.scope_status(agent_id)
        except Exception:  # noqa: BLE001 - fault fails closed
            return False
        if not isinstance(status, dict):
            return False
        if not status.get("enforced"):
            return True
        if status.get("revoked"):
            return False
        scope = status.get("scope")
        if not isinstance(scope, dict):
            # No grant on a fresh scope book: the lane may be granted the
            # same narrow file/read default it is created with. A revoke
            # (above) is respected and never overridden.
            try:
                granted = self._roster.grant_scope(
                    agent_id,
                    resources=AUTO_SCOPE_RESOURCES,
                    capabilities=AUTO_SCOPE_CAPABILITIES,
                )
            except Exception:  # noqa: BLE001
                return False
            return bool(isinstance(granted, dict) and granted.get("ok"))
        resources = scope.get("resources") or []
        capabilities = scope.get("capabilities") or []
        return RESOURCE in resources and CAPABILITY in capabilities

    def _provision_lane(self, role: str, task: str) -> str:
        roster = self._roster
        name = LANE_NAMES.get(role, "")
        if not name:
            return ""
        for existing in roster.list_agents():
            if existing.get("role") == role and existing.get("name") == name:
                # Owner disabled or revoked this lane: never override it.
                return ""
        added = roster.add_agent(name, role, LANE_MASCOT, [task], instruction="")
        agent = added.get("agent") if isinstance(added, dict) else None
        agent_id = agent.get("agent_id") if isinstance(agent, dict) else ""
        if not added.get("ok") or not agent_id:
            return ""
        enabled = roster.set_enabled(agent_id, True, confirmed_by_owner=True)
        if not (isinstance(enabled, dict) and enabled.get("ok")):
            return ""
        granted = roster.grant_scope(
            agent_id,
            resources=AUTO_SCOPE_RESOURCES,
            capabilities=AUTO_SCOPE_CAPABILITIES,
        )
        if not (isinstance(granted, dict) and granted.get("ok")):
            return ""
        return str(agent_id)

    def _ensure_lanes(self, plan: dict[str, Any]) -> dict[str, str]:
        roster = self._roster
        lanes: dict[str, str] = {}
        for part in plan["parts"]:
            task = part["task"]
            role = part["role"]
            if task in lanes:
                continue
            agent_id = ""
            for candidate in roster.list_agents():
                if not candidate.get("enabled"):
                    continue
                if task not in (candidate.get("tasks") or []):
                    continue
                cid = str(candidate.get("agent_id") or "")
                if cid and self._scope_ok(cid):
                    agent_id = cid
                    break
            if not agent_id:
                agent_id = self._provision_lane(role, task)
            if not agent_id:
                return {}
            lanes[task] = agent_id
        return lanes

    # -- roster concurrency for parallel plans -------------------------------

    def _raise_parallel(self, lanes: int) -> None:
        limit = max(1, min(MAX_PARALLEL_AGENTS, int(lanes or 1)))
        try:
            current = int(self._roster.status_dict().get("max_concurrent", 1) or 1)
        except Exception:  # noqa: BLE001 - fault stays serial
            current = 1
        if current >= limit:
            self._raised_parallel = True
            return
        result = self._roster.set_concurrency_limit(limit)
        if isinstance(result, dict) and result.get("ok"):
            self._raised_parallel = True

    def _parallel_in_flight(self) -> bool:
        for pid, meta in self._plans.items():
            if meta.get("strategy") != STRATEGY_PARALLEL:
                continue
            status = meta["team"].plan_status(pid)
            counts = status.get("counts") if isinstance(status, dict) else None
            if not isinstance(counts, dict):
                continue
            if (counts.get("queued", 0) + counts.get("running", 0)
                    + counts.get("paused", 0)) > 0:
                return True
        return False

    def record_session_event(self, agent_id: Any, task: Any, ok: Any,
                             reason: Any) -> None:
        """Tape one settled sub-task on its own agent's hidden session."""
        session = self._hidden_host.session_for(agent_id)
        if session is not None:
            session.record(task, ok, reason)

    def _release_finished_sessions(self) -> None:
        """Free hidden displays of parallel plans that have nothing left to run."""
        for pid, meta in list(self._plans.items()):
            if meta.get("strategy") != STRATEGY_PARALLEL:
                continue
            if meta.get("sessions_released"):
                continue
            status = meta["team"].plan_status(pid)
            counts = status.get("counts") if isinstance(status, dict) else None
            if not isinstance(counts, dict):
                continue
            if (counts.get("queued", 0) + counts.get("running", 0)
                    + counts.get("paused", 0)) > 0:
                continue
            for agent_id in list(meta.get("agents") or []):
                self._hidden_host.release(agent_id)
            meta["sessions_released"] = True

    def _restore_serial(self) -> None:
        if not self._raised_parallel:
            return
        if self._parallel_in_flight():
            return
        try:
            self._roster.set_concurrency_limit(1)
        except Exception:  # noqa: BLE001 - next call retries
            return
        self._raised_parallel = False

    # -- public: submit / progress / summary / controls ----------------------

    def submit(self, text: Any) -> dict[str, Any]:
        plan = plan_task(text)
        strategy = plan["strategy"]
        if strategy == STRATEGY_SINGLE:
            return _flat(False, "single_agent", strategy=strategy, agent_count=1)
        self._release_finished_sessions()
        if strategy == STRATEGY_PARALLEL and not self._hidden_host.attached:
            # No hidden-display host attached: never provision lanes or fake
            # hidden parallel work on the main display.
            return _flat(
                False, HIDDEN_UNAVAILABLE,
                strategy=strategy, agent_count=plan["agent_count"],
            )
        lanes = self._ensure_lanes(plan)
        if not lanes:
            return _flat(
                False, "lane_unavailable",
                strategy=strategy, agent_count=plan["agent_count"],
            )
        sessions: dict[str, Any] = {}
        if strategy == STRATEGY_PARALLEL:
            # Each lane agent needs its own hidden display session before
            # anything is dispatched; a refused display fails the whole
            # plan closed with zero tasks created.
            lane_agents = list(dict.fromkeys(
                lanes[part["task"]] for part in plan["parts"]
            ))
            for agent_id in lane_agents:
                got = self._hidden_host.acquire(agent_id)
                if not (isinstance(got, dict) and got.get("ok")):
                    for acquired_id in sessions:
                        self._hidden_host.release(acquired_id)
                    reason = str((got or {}).get("reason") or "") if isinstance(got, dict) else ""
                    return _flat(
                        False,
                        reason if is_hidden_reason(reason) else HIDDEN_UNAVAILABLE,
                        strategy=strategy, agent_count=plan["agent_count"],
                    )
                sessions[agent_id] = got.get("session")
        specs = []
        for part in plan["parts"]:
            agent_id = lanes[part["task"]]
            spec: dict[str, Any] = {
                "agent_id": agent_id,
                "task": part["task"],
                "resource": RESOURCE,
                "capability": CAPABILITY,
                "instruction": "",
            }
            session = sessions.get(agent_id)
            if session is not None:
                spec["hidden_session"] = {
                    "session_id": session.session_id,
                    "session_tag": session.session_tag,
                    "display_id": session.display_id,
                }
            specs.append(spec)
        team = (self._team_parallel if strategy == STRATEGY_PARALLEL
                else self._team_sequential)
        pid = _PLAN_PREFIX + uuid.uuid4().hex[:12]
        if strategy == STRATEGY_PARALLEL:
            self._raise_parallel(len(sessions))
        created = team.create_plan(pid, specs)
        if not created.get("ok"):
            for acquired_id in sessions:
                self._hidden_host.release(acquired_id)
            self._restore_serial()
            return _flat(
                False, str(created.get("reason") or "failed"),
                strategy=strategy, plan_id=pid,
                agent_count=plan["agent_count"],
            )
        task_ids = list(created.get("task_ids") or [])
        with self._lock:
            self._plans[pid] = {
                "strategy": strategy,
                "team": team,
                "agent_count": plan["agent_count"],
                "task_ids": task_ids,
                "agents": list(sessions.keys()),
            }
        team.start_plan(pid)
        status = team.plan_status(pid)
        counts = status.get("counts") if isinstance(status, dict) else {}
        return _flat(
            True, "ok",
            strategy=strategy, plan_id=pid,
            task_ids=task_ids,
            counts=counts,
            agent_count=plan["agent_count"],
        )

    def _meta(self, plan_id: Any) -> dict[str, Any] | None:
        pid = str(plan_id or "").strip()
        with self._lock:
            return self._plans.get(pid)

    def progress(self, plan_id: Any) -> dict[str, Any]:
        pid = str(plan_id or "").strip()
        meta = self._meta(pid)
        if meta is None:
            return _flat(False, "plan_not_found", plan_id=pid)
        team = meta["team"]
        status = team.plan_status(pid)
        if not (isinstance(status, dict) and status.get("ok")):
            return _flat(False, "plan_not_found", plan_id=pid,
                         strategy=meta["strategy"])
        counts = status.get("counts") if isinstance(status.get("counts"), dict) else {}
        projection = team.workspace_projection(pid)
        rows = projection.get("tasks") if isinstance(projection, dict) else []
        running = int(counts.get("running", 0) or 0)
        queued = int(counts.get("queued", 0) or 0)
        paused = int(counts.get("paused", 0) or 0)
        lines = [_working_line(running, queued, paused)]
        task_rows = getattr(team, "_tasks", None) or {}
        for row in rows or []:
            if not isinstance(row, dict):
                continue
            name = str(row.get("agent_name") or row.get("agent_id") or "Agent")
            sub = task_rows.get(row.get("task_id"))
            binding = getattr(sub, "hidden_session", None) or {}
            display_id = int(binding.get("display_id", -1) or -1)
            suffix = f" - hidden display {display_id}" if display_id >= 0 else ""
            lines.append(
                f"{name} - {row.get('task', '')} - {row.get('ui_label', '')}{suffix}"
            )
        self._restore_serial()
        return _flat(
            True, "ok",
            strategy=meta["strategy"], plan_id=pid,
            task_ids=list(meta.get("task_ids") or []),
            counts=counts,
            agent_count=meta["agent_count"],
            verified_done=int(projection.get("verified_done", 0) or 0)
            if isinstance(projection, dict) else 0,
            progress_text="\n".join(lines),
        )

    def summary(self, plan_id: Any) -> dict[str, Any]:
        pid = str(plan_id or "").strip()
        meta = self._meta(pid)
        if meta is None:
            return _flat(False, "plan_not_found", plan_id=pid)
        team = meta["team"]
        status = team.plan_status(pid)
        if not (isinstance(status, dict) and status.get("ok")):
            return _flat(False, "plan_not_found", plan_id=pid,
                         strategy=meta["strategy"])
        counts = status.get("counts") if isinstance(status.get("counts"), dict) else {}
        projection = team.workspace_projection(pid)
        rows = projection.get("tasks") if isinstance(projection, dict) else []
        total = int(projection.get("total", 0) or 0) if isinstance(projection, dict) else 0
        verified = (int(projection.get("verified_done", 0) or 0)
                    if isinstance(projection, dict) else 0)
        running = int(counts.get("running", 0) or 0)
        queued = int(counts.get("queued", 0) or 0)
        paused = int(counts.get("paused", 0) or 0)
        failed = int(counts.get("failed", 0) or 0)
        cancelled = int(counts.get("cancelled", 0) or 0)
        merged_res = team.merge_results(pid)
        merged = int(merged_res.get("count", 0) or 0) if isinstance(merged_res, dict) else 0
        finished = (running + queued + paused) == 0
        lines: list[str] = []
        if not finished:
            lines.append("Still working.")
        elif total > 0 and verified == total and failed == 0 and cancelled == 0:
            lines.append(
                f"Done. {verified} of {total} steps verified across "
                f"{meta['agent_count']} agents."
            )
        else:
            tail = f", {cancelled} stopped" if cancelled else ""
            lines.append(
                f"Finished with issues: {verified} of {total} steps verified, "
                f"{failed} failed{tail}."
            )
        for row in rows or []:
            if not isinstance(row, dict):
                continue
            name = str(row.get("agent_name") or row.get("agent_id") or "Agent")
            task = str(row.get("task") or "")
            if row.get("completed"):
                lines.append(f"- {name} - {task}: done")
            elif row.get("state") == "paused":
                lines.append(f"- {name} - {task}: paused")
            else:
                lines.append(f"- {name} - {task}: {plain_reason(row.get('reason'))}")
        self._release_finished_sessions()
        self._restore_serial()
        return _flat(
            True, "ok",
            strategy=meta["strategy"], plan_id=pid,
            task_ids=list(meta.get("task_ids") or []),
            counts=counts,
            agent_count=meta["agent_count"],
            verified_done=verified,
            merged=merged,
            summary_text="\n".join(lines),
        )

    # -- per-task pause / resume / cancel on the owning team -----------------

    def _team_for_task(self, task_id: Any) -> Any:
        tid = str(task_id or "").strip()
        if not tid:
            return None
        for meta in list(self._plans.values()):
            team = meta["team"]
            tasks = getattr(team, "_tasks", None)
            if isinstance(tasks, dict) and tid in tasks:
                return team
        return None

    def _task_control(self, task_id: Any, action: str) -> dict[str, Any]:
        tid = str(task_id or "").strip()
        team = self._team_for_task(tid)
        if team is None:
            return _flat(False, "task_not_found", task_id=tid)
        result = getattr(team, action)(tid)
        ok = bool(isinstance(result, dict) and result.get("ok"))
        reason = str(result.get("reason") or "") if isinstance(result, dict) else "failed"
        self._restore_serial()
        return _flat(ok, reason if reason else ("ok" if ok else "failed"),
                     task_id=tid)

    def pause_task(self, task_id: Any) -> dict[str, Any]:
        return self._task_control(task_id, "pause_task")

    def resume_task(self, task_id: Any) -> dict[str, Any]:
        return self._task_control(task_id, "resume_task")

    def cancel_task(self, task_id: Any) -> dict[str, Any]:
        return self._task_control(task_id, "cancel_task")


def _working_line(running: int, queued: int, paused: int) -> str:
    working = max(0, int(running or 0))
    waiting = max(0, int(queued or 0))
    held = max(0, int(paused or 0))
    if working > 0:
        label = f"{working} agent{'s' if working != 1 else ''} working"
    elif waiting > 0:
        label = f"Waiting for a free agent ({waiting} queued)"
    elif held > 0:
        label = f"{held} paused"
    else:
        label = "No agent working"
    if working > 0 and waiting > 0:
        label += f", {waiting} queued"
    return label
