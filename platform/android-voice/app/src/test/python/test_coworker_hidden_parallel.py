"""Coworker 3-4 agents in parallel on per-agent hidden display sessions.

Owner order (30 Dec 2026): several Coworker agents work at the same time on
hidden screens; each concurrent agent owns its own display session, its own
queue turn and its own metadata-only tape, with no cross-agent leakage. A
display that is unavailable fails closed - never another agent's display,
never the main display labelled as hidden.

These tests drive the real coordinator, roster gate, team scheduler and
hidden-display host over temp-free in-process stacks (the display provider
is the only test double, standing in for the Kotlin bridge object). No
device/Pixel behaviour is claimed.
"""

import json
import os
import sys
import threading
import time

sys.path.insert(
    0,
    os.path.join(os.path.dirname(__file__), "..", "..", "main", "python"),
)

from jumi_runtime import android_bridge as bridge  # noqa: E402
from jumi_runtime import coworker_auto  # noqa: E402
from jumi_runtime.agent_roster import AgentRosterService  # noqa: E402
from jumi_runtime.agent_team import AgentTeamService  # noqa: E402
from jumi_runtime.coworker_auto import CoworkerAutoCoordinator  # noqa: E402
from jumi_runtime.hidden_sessions import (  # noqa: E402
    HiddenDisplayHost,
    MAX_HIDDEN_DISPLAYS,
)
from jumi_runtime.permission_gateway import PermissionGateway  # noqa: E402
from jumi_runtime.specialist_scope import SpecialistScopeRegistry  # noqa: E402

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
OWNER = "owner-hidden"

TWO = "find my photos and search the web"
THREE = "find my photos and search the web and read file notes.txt"
FOUR = "find my photos and search the web and read file notes.txt and draft message hello"
FIVE = (
    "find my photos and search the web and read file notes.txt"
    " and draft message hello and remember my locker code"
)
FOUR_TASKS = ["find-photo", "search-web", "read-file", "draft-message"]
FIVE_TASKS = FOUR_TASKS + ["remember"]


def _wait_until(pred, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return True
        time.sleep(0.005)
    return pred()


class _Displays:
    def __init__(self, fail_for=(), fixed_id=None, reason="virtual_display_create_failed"):
        self.calls = []
        self.closed = []
        self.fail_for = set(fail_for)
        self.fixed_id = fixed_id
        self.reason = reason
        self._next = 0
        self._lock = threading.Lock()

    def open(self, agent_id):
        with self._lock:
            self.calls.append(agent_id)
            if agent_id in self.fail_for:
                return {"ok": False, "reason": self.reason}
            if self.fixed_id is not None:
                return {"ok": True, "display_id": self.fixed_id, "session_tag": agent_id}
            self._next += 1
            return {"ok": True, "display_id": self._next, "session_tag": agent_id}

    def close(self, agent_id):
        with self._lock:
            self.closed.append(agent_id)
        return {"ok": True}


def _ok(_descriptor):
    return {"status": "succeeded", "verified": True, "ok": True,
            "executed": True, "reason": "ok", "result": "verified"}


def _stack(executor, displays=None, provider=None, use_default=True):
    gateway = PermissionGateway(OWNER)
    roster = AgentRosterService(
        gateway_getter=lambda: gateway,
        owner_getter=lambda: OWNER,
        executor=executor,
        scope_registry=SpecialistScopeRegistry(),
        max_concurrent=1,
    )
    if displays is None and use_default:
        displays = _Displays()
    if provider is None and displays is not None:
        provider = displays.open
    host = HiddenDisplayHost(
        provider, release_provider=(displays.close if displays is not None else None)
    )
    coordinator = CoworkerAutoCoordinator(
        roster,
        team_parallel=AgentTeamService(
            roster,
            max_concurrent=coworker_auto.MAX_PARALLEL_AGENTS,
            session_guard=host.gate,
        ),
        team_sequential=AgentTeamService(roster, max_concurrent=1),
        hidden_host=host,
    )
    coordinator._team_parallel._on_session_event = coordinator.record_session_event
    return roster, coordinator, host, displays


def _wait_done(coordinator, plan_id, total, timeout=8.0):
    def finished():
        counts = coordinator.progress(plan_id)["counts"]
        return (counts.get("done", 0) + counts.get("failed", 0)
                + counts.get("cancelled", 0)) >= total
    assert _wait_until(finished, timeout), coordinator.progress(plan_id)


# -- 3 and 4 agents truly concurrent, each on its own display ---------------

def test_three_and_four_independent_agents_run_together_on_own_displays():
    for text, expected_tasks in ((THREE, FOUR_TASKS[:3]), (FOUR, FOUR_TASKS)):
        count = len(expected_tasks)
        barrier = threading.Barrier(count, timeout=5.0)
        seen = {}
        lock = threading.Lock()

        def executor(descriptor):
            with lock:
                seen[descriptor["task"]] = {
                    "agent_id": descriptor["agent_id"],
                    "display_id": descriptor["hidden_session"]["display_id"],
                    "session_id": descriptor["hidden_session"]["session_id"],
                    "session_tag": descriptor["hidden_session"]["session_tag"],
                }
            # Every lane must be inside the executor at the same instant for
            # this barrier to pass: proves real concurrency, not queued work.
            barrier.wait()
            return _ok(descriptor)

        roster, coordinator, host, displays = _stack(executor)
        out = coordinator.submit(text)
        assert out["ok"] is True, out
        assert out["strategy"] == coworker_auto.STRATEGY_PARALLEL
        assert out["agent_count"] == count
        plan_id = out["plan_id"]
        assert roster.status_dict()["max_concurrent"] == count

        _wait_done(coordinator, plan_id, count)
        summary = coordinator.summary(plan_id)
        assert summary["verified_done"] == count and summary["merged"] == count

        assert sorted(seen.keys()) == sorted(expected_tasks)
        display_ids = [row["display_id"] for row in seen.values()]
        agent_ids = [row["agent_id"] for row in seen.values()]
        session_ids = [row["session_id"] for row in seen.values()]
        # One display per agent, never two agents on the same display.
        assert len(set(display_ids)) == count and all(d >= 1 for d in display_ids)
        assert len(set(agent_ids)) == count
        assert len(set(session_ids)) == count
        for row in seen.values():
            assert row["session_tag"] == row["agent_id"]
        assert len(displays.calls) == count
        # Finished: displays released, roster back to the serial default.
        assert host.active_displays() == {}
        assert sorted(displays.closed) == sorted(agent_ids)
        assert roster.status_dict()["max_concurrent"] == 1
        assert coordinator.hidden_status()["active_count"] == 0


def test_each_agent_tape_holds_only_its_own_entries():
    start = threading.Barrier(2, timeout=5.0)
    observed = {}

    def executor(descriptor):
        start.wait()
        return _ok(descriptor)

    roster, coordinator, host, _displays = _stack(executor)
    out = coordinator.submit(TWO)
    plan_id = out["plan_id"]
    _wait_done(coordinator, plan_id, 2)
    rows = coordinator.progress(plan_id)
    assert rows["ok"] is True
    # The workspace projection keeps its seated exact row keys; the display
    # binding lives on the sub-task itself (metadata only).
    team = coordinator._plans[plan_id]["team"]
    for sub in team._tasks.values():
        observed[sub.tname] = (sub.agent_id, sub.hidden_session["display_id"])

    photo_agent, photo_display = observed["find-photo"]
    web_agent, web_display = observed["search-web"]
    # Progress shows the agent's own hidden display next to its lane.
    assert f"hidden display {photo_display}" in coordinator.progress(plan_id)["progress_text"]

    photo_tape = coordinator.session_tape(photo_agent)
    web_tape = coordinator.session_tape(web_agent)
    assert [row["op"] for row in photo_tape] == ["find-photo"]
    assert [row["op"] for row in web_tape] == ["search-web"]
    assert all(row["agent_id"] == photo_agent for row in photo_tape)
    assert all(row["display_id"] == photo_display for row in photo_tape)
    assert all(row["agent_id"] == web_agent for row in web_tape)
    assert all(row["display_id"] == web_display for row in web_tape)
    assert not (set(r["op"] for r in photo_tape) & set(r["op"] for r in web_tape))
    # The final summary releases the sessions and their tapes.
    summary = coordinator.summary(plan_id)
    assert summary["verified_done"] == 2
    assert coordinator.session_tape(photo_agent) == []
    assert coordinator.session_tape(web_agent) == []


# -- dependent parts stay sequential, no hidden display used ----------------

def test_dependent_parts_stay_sequential_and_never_touch_a_hidden_display():
    active = 0
    peak = 0
    order = []
    lock = threading.Lock()

    def executor(descriptor):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
            order.append(descriptor["task"])
        time.sleep(0.03)
        with lock:
            active -= 1
        return _ok(descriptor)

    roster, coordinator, host, displays = _stack(executor)
    out = coordinator.submit("search files then draft message")
    assert out["ok"] is True
    assert out["strategy"] == coworker_auto.STRATEGY_SEQUENTIAL
    _wait_done(coordinator, out["plan_id"], 2)
    assert peak == 1
    assert order == ["search-files", "draft-message"]
    assert displays.calls == []
    assert host.active_displays() == {}


# -- display unavailable fails closed: no fake hidden work ------------------

def test_no_hidden_host_attached_fails_closed_with_zero_tasks():
    called = []
    roster, coordinator, host, _displays = _stack(
        lambda d: called.append(d) or _ok(d), use_default=False,
    )
    out = coordinator.submit(TWO)
    assert out["ok"] is False
    assert out["reason"] == "hidden_display_unavailable"
    assert out["strategy"] == coworker_auto.STRATEGY_PARALLEL
    assert out["task_ids"] == []
    assert called == []
    assert roster.list_agents() == []
    assert roster.status_dict()["max_concurrent"] == 1
    assert host.attached is False


def test_provider_refusal_fails_closed_and_releases_other_acquires():
    called = []
    displays = _Displays()
    roster, coordinator, host, _displays = _stack(
        lambda d: called.append(d) or _ok(d), displays=displays,
    )
    # Warm the lanes once so their agent ids are known, then refuse one.
    first = coordinator.submit(TWO)
    _wait_done(coordinator, first["plan_id"], 2)
    photo_agent = [a for a in roster.list_agents() if a["role"] == "photo"][0]["agent_id"]
    displays.fail_for = {photo_agent}
    displays.calls.clear()
    called.clear()

    out = coordinator.submit(TWO)
    assert out["ok"] is False
    assert out["reason"] == "hidden_display_unavailable"
    assert out["task_ids"] == []
    assert called == []
    assert host.active_displays() == {}
    assert roster.status_dict()["max_concurrent"] == 1


def test_display_owned_by_another_agent_is_a_conflict_and_fails_closed():
    called = []
    displays = _Displays(fixed_id=7)
    roster, coordinator, host, _displays = _stack(
        lambda d: called.append(d) or _ok(d), displays=displays,
    )
    out = coordinator.submit(TWO)
    assert out["ok"] is False
    assert out["reason"] == "hidden_display_conflict"
    assert out["task_ids"] == []
    assert called == []
    assert host.active_displays() == {}


def test_pool_exhaustion_is_reported_honestly():
    host = HiddenDisplayHost(_Displays().open, max_displays=2)
    assert host.acquire("a")["ok"] is True
    assert host.acquire("b")["ok"] is True
    third = host.acquire("c")
    assert third["ok"] is False and third["reason"] == "hidden_display_limit_reached"
    assert host.snapshot()["max_displays"] == 2
    host.release("a")
    assert host.acquire("c")["ok"] is True


# -- per-agent session guard: one agent's lost display stops only it --------

def test_lost_display_session_fails_only_that_agent_closed():
    gateway = PermissionGateway(OWNER)
    roster = AgentRosterService(
        gateway_getter=lambda: gateway,
        owner_getter=lambda: OWNER,
        executor=_ok,
        scope_registry=SpecialistScopeRegistry(),
        max_concurrent=4,
    )
    roster.add_agent("Photo Agent", "photo", "sparklet-dot", ["find-photo"])
    roster.add_agent("Browser Agent", "browser", "sparklet-dot", ["search-web"])
    agents = {a["role"]: a["agent_id"] for a in roster.list_agents()}
    for agent_id in agents.values():
        roster.set_enabled(agent_id, True, confirmed_by_owner=True)
        roster.grant_scope(agent_id, resources=["file"], capabilities=["read"])
    displays = _Displays()
    host = HiddenDisplayHost(displays.open, release_provider=displays.close)
    both = host.acquire(agents["photo"])
    assert both["ok"] is True and host.acquire(agents["browser"])["ok"] is True
    photo_session = both["session"]

    team = AgentTeamService(
        roster, max_concurrent=4, session_guard=host.gate,
        on_session_event=lambda aid, task, ok, reason: (
            host.session_for(aid).record(task, ok, reason)
            if host.session_for(aid) is not None else None
        ),
    )
    # The photo agent's display vanished before its task started.
    host.release(agents["photo"])
    created = team.create_plan("p-guard", [
        {"agent_id": agents["photo"], "task": "find-photo", "resource": "file",
         "capability": "read",
         "hidden_session": {"session_id": photo_session.session_id,
                            "session_tag": agents["photo"], "display_id": 1}},
        {"agent_id": agents["browser"], "task": "search-web", "resource": "file",
         "capability": "read",
         "hidden_session": {"session_id": "hds-b",
                            "session_tag": agents["browser"], "display_id": 2}},
    ])
    assert created["ok"] is True
    team.start_plan("p-guard")
    assert _wait_until(lambda: team.plan_status("p-guard")["counts"].get("done", 0) == 1
                       and team.plan_status("p-guard")["counts"].get("failed", 0) == 1)
    projection = team.workspace_projection("p-guard")
    rows = {row["task"]: row for row in projection["tasks"]}
    subs = {sub.tname: sub for sub in team._tasks.values()}
    assert rows["find-photo"]["state"] == "failed"
    assert rows["find-photo"]["reason"] == "hidden_display_unavailable"
    assert subs["find-photo"].hidden_session["display_id"] == 1
    assert rows["search-web"]["state"] == "done"
    assert rows["search-web"]["completed"] is True
    assert subs["search-web"].hidden_session["display_id"] == 2
    # The surviving agent still has its own tape only.
    browser_tape = host.session_for(agents["browser"]).tape_snapshot()
    assert [r["op"] for r in browser_tape] == ["search-web"]
    assert host.session_for(agents["photo"]) is None


# -- permission block stops only the gated agent ----------------------------

def test_permission_block_stops_only_the_gated_agent():
    barrier = threading.Barrier(3, timeout=5.0)

    def executor(descriptor):
        barrier.wait()
        if descriptor["task"] == "remember":
            return {"status": "needs_confirmation", "verified": False,
                    "ok": False, "reason": "needs_confirmation"}
        return _ok(descriptor)

    roster, coordinator, host, _displays = _stack(executor)
    out = coordinator.submit("find my photos and search the web and remember my locker code")
    assert out["ok"] is True and out["agent_count"] == 3
    plan_id = out["plan_id"]
    _wait_done(coordinator, plan_id, 3)
    summary = coordinator.summary(plan_id)
    assert summary["verified_done"] == 2
    assert summary["merged"] == 2
    assert summary["counts"].get("failed") == 1
    lines = summary["summary_text"].splitlines()
    assert any("needs your approval" in line and "Memory Agent" in line for line in lines)
    assert any("find-photo: done" in line for line in lines)
    assert any("search-web: done" in line for line in lines)


# -- five independent roles: honest sequential fallback, nothing dropped ----

def test_five_independent_roles_run_one_at_a_time_without_dropping_a_part():
    plan = coworker_auto.plan_task(FIVE)
    assert plan["strategy"] == coworker_auto.STRATEGY_SEQUENTIAL
    assert plan["reason"] == "parallel_cap_exceeded"
    assert plan["agent_count"] == 5
    assert [part["task"] for part in plan["parts"]] == FIVE_TASKS

    active = 0
    peak = 0
    order = []
    lock = threading.Lock()

    def executor(descriptor):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
            order.append(descriptor["task"])
        time.sleep(0.01)
        with lock:
            active -= 1
        return _ok(descriptor)

    roster, coordinator, host, displays = _stack(executor)
    out = coordinator.submit(FIVE)
    assert out["ok"] is True
    assert out["strategy"] == coworker_auto.STRATEGY_SEQUENTIAL
    _wait_done(coordinator, out["plan_id"], 5)
    assert peak == 1
    assert order == FIVE_TASKS
    assert displays.calls == []
    assert roster.status_dict()["max_concurrent"] == 1


# -- the same agent's own sub-tasks never overlap ---------------------------

def test_same_agent_tasks_never_overlap_but_another_agent_runs_beside_them():
    active_by_agent = {}
    peak_same = 0
    peak_other = 0
    active_total = 0
    lock = threading.Lock()
    release_first = threading.Event()
    release_second = threading.Event()
    release_web = threading.Event()

    def executor(descriptor):
        nonlocal peak_same, peak_other, active_total
        aid = descriptor["agent_id"]
        with lock:
            active_by_agent[aid] = active_by_agent.get(aid, 0) + 1
            peak_same = max(peak_same, active_by_agent[aid])
            active_total += 1
            peak_other = max(peak_other, active_total)
        if descriptor["task"] == "search-web":
            release_web.wait(timeout=5.0)
        elif descriptor["task"] == "read-file":
            release_first.wait(timeout=5.0)
        elif descriptor["task"] == "search-files":
            release_second.wait(timeout=5.0)
        with lock:
            active_by_agent[aid] -= 1
            active_total -= 1
        return _ok(descriptor)

    gateway = PermissionGateway(OWNER)
    roster = AgentRosterService(
        gateway_getter=lambda: gateway,
        owner_getter=lambda: OWNER,
        executor=executor,
        scope_registry=SpecialistScopeRegistry(),
        max_concurrent=4,
    )
    roster.add_agent("File Agent", "file", "sparklet-dot", ["read-file", "search-files"])
    roster.add_agent("Browser Agent", "browser", "sparklet-dot", ["search-web"])
    agents = {a["role"]: a["agent_id"] for a in roster.list_agents()}
    for agent_id in agents.values():
        roster.set_enabled(agent_id, True, confirmed_by_owner=True)
        roster.grant_scope(agent_id, resources=["file"], capabilities=["read"])
    team = AgentTeamService(roster, max_concurrent=4)
    created = team.create_plan("p-same", [
        {"agent_id": agents["file"], "task": "read-file", "resource": "file",
         "capability": "read"},
        {"agent_id": agents["file"], "task": "search-files", "resource": "file",
         "capability": "read"},
        {"agent_id": agents["browser"], "task": "search-web", "resource": "file",
         "capability": "read"},
    ])
    assert created["ok"] is True
    team.start_plan("p-same")
    assert _wait_until(lambda: team.plan_status("p-same")["counts"].get("running", 0) == 2)
    time.sleep(0.05)
    # File agent's second task is still queued behind its first; browser runs.
    counts = team.plan_status("p-same")["counts"]
    assert counts.get("running") == 2
    assert counts.get("queued") == 1
    assert peak_same == 1
    release_first.set()
    # File agent's first task finished; its second task now runs beside the
    # browser agent, still one file-agent task at a time.
    assert _wait_until(lambda: team.plan_status("p-same")["counts"].get("done", 0) == 1
                       and team.plan_status("p-same")["counts"].get("running", 0) == 2
                       and team.plan_status("p-same")["counts"].get("queued", 0) == 0)
    assert peak_same == 1
    release_second.set()
    release_web.set()
    assert _wait_until(lambda: team.plan_status("p-same")["counts"].get("done", 0) == 3)
    assert peak_same == 1
    assert peak_other >= 2


# -- bridge surface ---------------------------------------------------------

class _KotlinHost:
    """Stands in for JumiHiddenDisplayProvider (JSON strings, like Chaquopy)."""

    def __init__(self):
        self._next = 0
        self.closed = []

    def openDisplay(self, agent_id):
        self._next += 1
        return json.dumps({"ok": True, "display_id": self._next,
                           "session_tag": agent_id, "reason": "ok"})

    def closeDisplay(self, agent_id):
        self.closed.append(agent_id)
        return json.dumps({"ok": True, "reason": "ok", "display_id": -1})


def test_bridge_hidden_surface_flat_and_provider_wiring():
    assert bridge.configure_hidden_display_host(None) is False
    assert bridge.configure_hidden_display_host(object()) is False
    status = bridge.coworker_hidden_status()
    assert status["attached"] is False and status["max_displays"] == 4

    host = _KotlinHost()
    assert bridge.configure_hidden_display_host(host) is True
    status = bridge.coworker_hidden_status()
    assert status["attached"] is True
    assert status["active_count"] == 0

    previous_roster = bridge._AGENT_ROSTER
    previous_gateway = bridge._PERMISSION_GATEWAY
    previous_opt_out = bridge._GATEWAY_OPT_OUT
    previous_auto = bridge._COWORKER_AUTO
    bridge._PERMISSION_GATEWAY = PermissionGateway(bridge._OWNER)
    bridge._GATEWAY_OPT_OUT = False

    def executor(descriptor):
        return {"status": "succeeded", "verified": True, "ok": True,
                "executed": True, "reason": "ok", "result": "verified"}

    try:
        bridge._AGENT_ROSTER = AgentRosterService(
            gateway_getter=lambda: bridge._PERMISSION_GATEWAY,
            owner_getter=lambda: bridge._OWNER,
            executor=executor,
            scope_registry=SpecialistScopeRegistry(),
            max_concurrent=1,
        )
        bridge._COWORKER_AUTO = None
        coordinator = bridge._coworker_auto()
        assert coordinator._team_parallel._max_concurrent == coworker_auto.MAX_PARALLEL_AGENTS
        out = bridge.coworker_task_submit(THREE)
        assert out["ok"] is True and out["strategy"] == "parallel"
        assert out["agent_count"] == 3
        plan_id = out["plan_id"]
        assert _wait_until(lambda: bridge.coworker_task_progress(plan_id)["done"] == 3), (
            bridge.coworker_task_progress(plan_id))
        progress = bridge.coworker_task_progress(plan_id)
        assert "hidden display" in progress["workspace_text"]
        summary = bridge.coworker_task_summary(plan_id)
        assert summary["verified_done"] == 3
        for value in summary.values():
            assert isinstance(value, (str, int, bool)), type(value)
        assert sorted(host.closed) == sorted(out["task_ids"] and host.closed)
        assert len(host.closed) == 3  # each lane display closed on release
        assert bridge.coworker_hidden_status()["active_count"] == 0
    finally:
        bridge._AGENT_ROSTER = previous_roster
        bridge._COWORKER_AUTO = previous_auto
        bridge._PERMISSION_GATEWAY = previous_gateway
        bridge._GATEWAY_OPT_OUT = previous_opt_out
        bridge.configure_hidden_display_host(None)


def test_kotlin_and_transport_source_contracts():
    app = os.path.join(ROOT, "src")
    provider = open(os.path.join(
        app, "main/java/dev/jumi/voice/phonecontrol/JumiHiddenDisplayProvider.kt"
    ), encoding="utf-8").read()
    for token in (
        "class JumiHiddenDisplayProvider",
        "fun openDisplay(agentId: String): String",
        "fun closeDisplay(agentId: String): String",
        'JumiPhoneSessions.execute(',
        '"session_start"',
        '"agent_display_create"',
        '"agent_display_release"',
        'agent_display_created_id=(\\\\d+)',
        'put("session_tag", sessionTag)',
        "MAX_AGENT_ID_CHARS = 96",
    ):
        assert token in provider, token

    transport = open(os.path.join(
        app, "main/java/dev/jumi/voice/ChaquopyVoiceTransport.kt"
    ), encoding="utf-8").read()
    assert '"configure_hidden_display_host"' in transport
    assert "JumiHiddenDisplayProvider()" in transport

    progress = open(os.path.join(
        app, "main/java/dev/jumi/voice/shell/CoworkerProgress.kt"
    ), encoding="utf-8").read()
    for token in (
        '"hidden_display_unavailable" -> "hidden screen unavailable"',
        '"hidden_display_limit_reached" -> "no free hidden screen"',
        '"parallel_cap_exceeded"',
    ):
        assert token in progress, token

    assert MAX_HIDDEN_DISPLAYS == 4
