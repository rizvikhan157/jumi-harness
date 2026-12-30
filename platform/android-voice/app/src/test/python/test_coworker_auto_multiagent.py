"""Coworker auto multi-agent tests (30 Dec 2026).

Owner order: inside Coworker, multi-agent is the default; the system
decides how many agents a task needs from the work type and divides
the work; there is no manual agent-setup screen. These tests pin the
deterministic planner and the real coordinator over the seated roster
gate (no mocks for the gate, scope, roster or team):

  * simple task -> single agent, nothing provisioned;
  * independent-part task -> fans out in parallel within the bounded
    max (4, each lane on its own hidden display session) and merges
    only verified results;
  * dependent parts -> stay sequential (never concurrent);
  * same work type -> one lane, sequential (no useless agents);
  * a confirm-only tool still fails closed with needs-approval (nothing
    is claimed as done without the gate);
  * an owner-disabled lane is never re-enabled or duplicated;
  * the consolidated summary is honest about failures;
  * the bridge surface stays flat-scalar and never raises.

No device/Pixel claim. Nothing here copies upstream code; no new
dependency is added.
"""

import os
import sys
import threading
import time

sys.path.insert(
    0,
    os.path.join(os.path.dirname(__file__), "..", "..", "main", "python"),
)

from jumi_runtime import android_bridge as bridge  # noqa: E402
from jumi_runtime.agent_roster import AgentRosterService  # noqa: E402
from jumi_runtime.agent_team import AgentTeamService  # noqa: E402
from jumi_runtime import coworker_auto  # noqa: E402
from jumi_runtime.coworker_auto import CoworkerAutoCoordinator  # noqa: E402
from jumi_runtime.hidden_sessions import HiddenDisplayHost  # noqa: E402
from jumi_runtime.permission_gateway import PermissionGateway  # noqa: E402
from jumi_runtime.specialist_scope import SpecialistScopeRegistry  # noqa: E402

OWNER = "owner-coworker"
CONFIRM_TASKS = frozenset({"remember", "draft-message"})


def _wait_until(pred, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return True
        time.sleep(0.005)
    return pred()


class _FakeDisplays:
    """Deterministic hidden-display host: one display id per lane agent."""

    def __init__(self, fail_for=(), fail_reason="virtual_display_create_failed"):
        self.calls = []
        self.fail_for = set(fail_for)
        self.fail_reason = fail_reason
        self.released = []
        self._next = 0
        self._lock = threading.Lock()

    def open(self, agent_id):
        with self._lock:
            self.calls.append(agent_id)
            if agent_id in self.fail_for:
                return {"ok": False, "reason": self.fail_reason}
            self._next += 1
            return {"ok": True, "display_id": self._next, "session_tag": agent_id}

    def close(self, agent_id):
        self.released.append(agent_id)
        return {"ok": True}


_DEFAULT_PROVIDER = object()


def _stack(executor, provider=_DEFAULT_PROVIDER):
    gateway = PermissionGateway(OWNER)
    registry = SpecialistScopeRegistry()
    roster = AgentRosterService(
        gateway_getter=lambda: gateway,
        owner_getter=lambda: OWNER,
        executor=executor,
        scope_registry=registry,
        max_concurrent=1,
    )
    displays = None
    if provider is _DEFAULT_PROVIDER:
        displays = _FakeDisplays()
        provider = displays.open
    host = HiddenDisplayHost(
        provider, release_provider=(displays.close if displays else None)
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
    coordinator.test_displays = displays
    return roster, coordinator


def _ok_executor(calls=None, lock=None):
    calls = calls if calls is not None else []
    lock = lock or threading.Lock()

    def run(descriptor):
        with lock:
            calls.append(dict(descriptor))
        return {"status": "succeeded", "verified": True, "ok": True,
                "executed": True, "reason": "ok", "result": "verified"}

    return run


# -- planner ---------------------------------------------------------------

def test_planner_simple_task_is_one_agent():
    plan = coworker_auto.plan_task("read file notes.txt")
    assert plan["strategy"] == coworker_auto.STRATEGY_SINGLE
    assert plan["agent_count"] == 1
    assert plan["parts"][0]["task"] == "read-file"


def test_planner_independent_parts_fan_out_within_bound():
    plan = coworker_auto.plan_task("find my photos and search the web")
    assert plan["strategy"] == coworker_auto.STRATEGY_PARALLEL
    assert plan["agent_count"] == 2
    assert [p["task"] for p in plan["parts"]] == ["find-photo", "search-web"]
    assert coworker_auto.MAX_PARALLEL_AGENTS == 4


def test_planner_dependent_parts_stay_sequential():
    plan = coworker_auto.plan_task("search files then draft message")
    assert plan["strategy"] == coworker_auto.STRATEGY_SEQUENTIAL
    assert plan["reason"] == "dependent_parts"
    assert [p["task"] for p in plan["parts"]] == ["search-files", "draft-message"]
    assert plan["parts"][1]["depends_on_prev"] is True
    assert plan["parts"][0]["depends_on_prev"] is False


def test_planner_same_work_type_never_spawns_useless_agents():
    plan = coworker_auto.plan_task("read file notes.txt and read file todo.txt")
    assert plan["strategy"] == coworker_auto.STRATEGY_SEQUENTIAL
    assert plan["reason"] == "same_work_type"
    assert plan["agent_count"] == 1


def test_planner_unmapped_clause_fails_to_single_agent():
    plan = coworker_auto.plan_task(
        "read file notes.txt and tell me a joke about cats"
    )
    assert plan["strategy"] == coworker_auto.STRATEGY_SINGLE
    assert plan["reason"] == "unmapped_part"


def test_planner_too_many_parts_is_single():
    text = " and ".join(["read file note%d.txt" % i for i in range(10)])
    plan = coworker_auto.plan_task(text)
    assert plan["strategy"] == coworker_auto.STRATEGY_SINGLE
    assert plan["reason"] == "too_many_parts"


def test_split_parts_never_drops_text():
    parts = coworker_auto.split_parts(
        "search files; find my photos\nthen search the web and also recall notes"
    )
    texts = [p["text"] for p in parts]
    assert texts == [
        "search files", "find my photos", "search the web", "recall notes",
    ]
    assert [p["depends_on_prev"] for p in parts] == [False, False, True, False]


# -- coordinator over the real gate ---------------------------------------

def test_simple_task_runs_single_agent_path_and_provisions_nothing():
    calls = []
    roster, coordinator = _stack(_ok_executor(calls))
    out = coordinator.submit("read file notes.txt")
    assert out["ok"] is False
    assert out["reason"] == "single_agent"
    assert out["strategy"] == coworker_auto.STRATEGY_SINGLE
    assert out["agent_count"] == 1
    assert roster.list_agents() == []
    assert calls == []


def test_parallel_parts_really_run_together_and_merge_verified():
    gate = threading.Barrier(2, timeout=5.0)
    seen = []
    lock = threading.Lock()

    def executor(descriptor):
        with lock:
            seen.append(descriptor["task"])
        # Both independent parts must be in flight at the same time for
        # this barrier to pass: proves real bounded fan-out.
        gate.wait()
        return {"status": "succeeded", "verified": True, "ok": True,
                "executed": True, "reason": "ok", "result": "verified"}

    roster, coordinator = _stack(executor)
    out = coordinator.submit("find my photos and search the web")
    assert out["ok"] is True
    assert out["strategy"] == coworker_auto.STRATEGY_PARALLEL
    assert out["agent_count"] == 2
    plan_id = out["plan_id"]
    assert plan_id.startswith("cw-")
    assert len(out["task_ids"]) == 2
    # Auto-provisioned one lane per work type, scope narrow (file/read).
    agents = roster.list_agents()
    assert sorted(a["role"] for a in agents) == ["browser", "photo"]
    assert all(a["enabled"] for a in agents)
    for agent in agents:
        status = roster.scope_status(agent["agent_id"])
        assert status["scope"]["resources"] == ["file"]
        assert status["scope"]["capabilities"] == ["read"]
    # Raised to exactly this plan's lane count (2), never more.
    assert roster.status_dict()["max_concurrent"] == 2

    assert _wait_until(
        lambda: coordinator.progress(plan_id)["counts"].get("done", 0) == 2
    ), coordinator.progress(plan_id)
    assert sorted(seen) == ["find-photo", "search-web"]

    summary = coordinator.summary(plan_id)
    assert summary["ok"] is True
    assert summary["verified_done"] == 2
    assert summary["merged"] == 2
    assert summary["summary_text"].splitlines()[0] == (
        "Done. 2 of 2 steps verified across 2 agents."
    )
    # Back to the seated serial default once the parallel plan is done.
    assert roster.status_dict()["max_concurrent"] == 1


def test_dependent_parts_never_overlap():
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
        time.sleep(0.05)
        with lock:
            active -= 1
        return {"status": "succeeded", "verified": True, "ok": True,
                "executed": True, "reason": "ok", "result": "verified"}

    roster, coordinator = _stack(executor)
    out = coordinator.submit("search files then draft message")
    assert out["ok"] is True
    assert out["strategy"] == coworker_auto.STRATEGY_SEQUENTIAL
    plan_id = out["plan_id"]
    assert roster.status_dict()["max_concurrent"] == 1
    assert _wait_until(
        lambda: coordinator.progress(plan_id)["counts"].get("done", 0) == 2
    ), coordinator.progress(plan_id)
    assert peak == 1
    assert order == ["search-files", "draft-message"]
    summary = coordinator.summary(plan_id)
    assert summary["verified_done"] == 2 and summary["merged"] == 2
    assert roster.status_dict()["max_concurrent"] == 1


def test_permission_gate_still_blocks_without_approval():
    def executor(descriptor):
        if descriptor["task"] in CONFIRM_TASKS:
            return {"status": "needs_confirmation", "verified": False,
                    "ok": False, "reason": "needs_confirmation"}
        return {"status": "succeeded", "verified": True, "ok": True,
                "executed": True, "reason": "ok", "result": "verified"}

    roster, coordinator = _stack(executor)
    out = coordinator.submit("find my photos and remember my locker code")
    assert out["ok"] is True
    assert out["strategy"] == coworker_auto.STRATEGY_PARALLEL
    plan_id = out["plan_id"]
    assert _wait_until(
        lambda: (
            coordinator.progress(plan_id)["counts"].get("done", 0)
            + coordinator.progress(plan_id)["counts"].get("failed", 0)
        ) == 2
    ), coordinator.progress(plan_id)
    summary = coordinator.summary(plan_id)
    # Only the verified step is merged; the confirm-only tool is not.
    assert summary["verified_done"] == 1
    assert summary["merged"] == 1
    assert summary["counts"].get("failed") == 1
    lines = summary["summary_text"].splitlines()
    assert lines[0] == (
        "Finished with issues: 1 of 2 steps verified, 1 failed."
    )
    assert any("needs your approval" in line for line in lines), lines


def test_owner_disabled_lane_falls_back_without_re_enabling():
    roster, coordinator = _stack(_ok_executor())
    first = coordinator.submit("find my photos and search the web")
    assert first["ok"] is True
    assert _wait_until(
        lambda: coordinator.progress(first["plan_id"])["counts"].get("done", 0) == 2
    )
    lanes = roster.list_agents()
    assert len(lanes) == 2
    photo_lane = [a for a in lanes if a["role"] == "photo"][0]
    assert roster.set_enabled(photo_lane["agent_id"], False)["ok"] is True

    second = coordinator.submit("find my photos and search the web")
    assert second["ok"] is False
    assert second["reason"] == "lane_unavailable"
    # Nothing re-enabled and no duplicate lane was created.
    after = roster.list_agents()
    assert len(after) == len(lanes)
    assert roster.get_agent(photo_lane["agent_id"])["enabled"] is False


def test_progress_and_summary_are_plain_word_lines():
    hold = threading.Event()

    def executor(descriptor):
        hold.wait(timeout=5.0)
        return {"status": "succeeded", "verified": True, "ok": True,
                "executed": True, "reason": "ok", "result": "verified"}

    roster, coordinator = _stack(executor)
    out = coordinator.submit("find my photos and search the web")
    plan_id = out["plan_id"]
    assert _wait_until(lambda: coordinator.progress(plan_id)["counts"].get("running", 0) == 2)

    progress = coordinator.progress(plan_id)
    lines = progress["progress_text"].splitlines()
    assert lines[0] == "2 agents working"
    assert any("Photo Agent - find-photo - RUNNING" in line for line in lines)
    assert any("Browser Agent - search-web - RUNNING" in line for line in lines)

    # While still running the summary must stay honest.
    running_summary = coordinator.summary(plan_id)
    assert running_summary["summary_text"].splitlines()[0] == "Still working."
    assert running_summary["verified_done"] == 0
    assert running_summary["merged"] == 0

    # Pause both tasks, then cancel them through the real controls.
    for task_id in progress["task_ids"]:
        paused = coordinator.pause_task(task_id)
        assert paused["ok"] is True
    assert coordinator.progress(plan_id)["counts"].get("paused", 0) == 2
    for task_id in progress["task_ids"]:
        assert coordinator.cancel_task(task_id)["ok"] is True
    hold.set()
    assert _wait_until(
        lambda: coordinator.summary(plan_id)["counts"].get("cancelled", 0) == 2
    ), coordinator.summary(plan_id)
    stopped = coordinator.summary(plan_id)
    assert stopped["merged"] == 0
    assert "stopped" in stopped["summary_text"]
    assert roster.status_dict()["max_concurrent"] == 1


def test_unknown_plan_and_task_are_honest():
    _, coordinator = _stack(_ok_executor())
    assert coordinator.progress("cw-missing")["ok"] is False
    assert coordinator.progress("cw-missing")["reason"] == "plan_not_found"
    assert coordinator.summary("cw-missing")["ok"] is False
    assert coordinator.pause_task("nope")["reason"] == "task_not_found"
    assert coworker_auto.plain_reason("") == "did not finish"
    assert coworker_auto.plain_reason("executor_needs_confirmation") == "needs your approval"
    assert coworker_auto.plain_reason("something_new") == "did not finish"


# -- bridge flat contract ---------------------------------------------------

def test_bridge_coworker_surface_is_flat_and_never_raises():
    roster, coordinator = _stack(_ok_executor())
    previous = bridge._COWORKER_AUTO
    bridge._COWORKER_AUTO = coordinator
    try:
        single = bridge.coworker_task_submit("read file notes.txt")
        assert single["ok"] is False and single["reason"] == "single_agent"
        assert single["strategy"] == "single"
        assert single["gate_required"] is True
        assert isinstance(single["task_ids"], str)

        out = bridge.coworker_task_submit("find my photos and search the web")
        assert out["ok"] is True and out["strategy"] == "parallel"
        assert out["agent_count"] == 2
        plan_id = out["plan_id"]
        assert _wait_until(
            lambda: bridge.coworker_task_progress(plan_id)["done"] == 2
        ), bridge.coworker_task_progress(plan_id)
        progress = bridge.coworker_task_progress(plan_id)
        assert "Photo Agent - find-photo - COMPLETED" in progress["workspace_text"]
        summary = bridge.coworker_task_summary(plan_id)
        assert summary["verified_done"] == 2
        assert summary["count"] == 2
        assert summary["summary_text"].startswith("Done. 2 of 2 steps verified")
        # Every value crossing the boundary is a flat scalar.
        for value in summary.values():
            assert isinstance(value, (str, int, bool)), type(value)
        missing = bridge.coworker_task_summary("cw-nope")
        assert missing["ok"] is False and missing["reason"] == "plan_not_found"
        assert bridge.coworker_task_pause("nope")["ok"] is False
        assert bridge.coworker_task_resume("nope")["ok"] is False
        assert bridge.coworker_task_cancel("nope")["ok"] is False
    finally:
        bridge._COWORKER_AUTO = previous


def test_default_bridge_coworker_team_is_separate_from_seated_team():
    bridge.reset()
    try:
        assert bridge._COWORKER_AUTO is None
        # The seated dev-panel team stays sequential-first, untouched.
        status = bridge.agent_team_status("missing-plan")
        assert status["ok"] is False
        assert bridge._AGENT_TEAM._max_concurrent == 1
        assert bridge._AGENT_ROSTER._max_concurrent == 1
        coordinator = bridge._coworker_auto()
        assert coordinator._roster is bridge._AGENT_ROSTER
        assert coordinator._team_parallel._max_concurrent == 4
        assert coordinator._team_sequential._max_concurrent == 1
        # A single simple sentence via the real bridge: no agents spawn.
        out = bridge.coworker_task_submit("read file notes.txt")
        assert out["ok"] is False and out["reason"] == "single_agent"
        assert bridge._AGENT_ROSTER.list_agents() == []
    finally:
        bridge._COWORKER_AUTO = None
        bridge._AGENT_TEAM = None
