"""Contract tests for jumi_runtime.fast_actions and the Kotlin wiring it
pairs with. Pattern-only provenance: Eta GPL-3.0, Pinky Apache-2.0,
DroidPilot MIT, Freedive MIT, OpenDive MIT -- zero third-party code copied;
these tests pin Jumi's own behaviour, not upstream behaviour.
"""

import sys
from pathlib import Path

APP = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(APP / "src" / "main" / "python"))

from jumi_runtime.fast_actions import (  # noqa: E402
    ALLOWLISTED_FAST_ACTIONS,
    AccessibilityLease,
    SimpleCommandKillSwitch,
    build_action_preview,
    classify_action_risk,
    compact_ui_tree,
    route_fast_action,
    verify_postcondition,
)

PC = APP / "src/main/java/dev/jumi/voice/phonecontrol"
LAYOUT = APP / "src/main/res/layout/activity_phone_control_settings.xml"


def test_eta_pattern_direct_local_routes():
    alarm = route_fast_action("set alarm 07:30")
    assert alarm.route == "local_tool"
    assert alarm.action == "alarm"
    assert alarm.params["hour"] == 7
    assert alarm.params["minute"] == 30
    assert alarm.params["skip_ui"] is False

    timer = route_fast_action("timer 5 minutes")
    assert timer.route == "local_tool"
    assert timer.action == "timer"
    assert timer.params["length_seconds"] == 300
    assert timer.params["skip_ui"] is False

    calendar = route_fast_action("add calendar meeting tomorrow")
    assert calendar.route == "local_tool"
    assert calendar.action == "calendar"

    note = route_fast_action("take a note: call mama")
    assert note.route == "local_tool"
    assert note.action == "notes"
    assert note.params["storage"] == "local_only"
    assert note.params["content_logged"] is False

    link = route_fast_action("open https://example.com/page")
    assert link.route == "local_tool"
    assert link.action == "link"

    http = route_fast_action("open http://example.com/page")
    assert http.route == "blocked"
    assert http.reason == "https_only"

    settings = route_fast_action("open wireless debugging settings")
    assert settings.route == "local_tool"
    assert settings.action == "settings"
    assert settings.params["target"] == "wireless_debugging"
    assert settings.params["android_intent"] == (
        "android.settings.APPLICATION_DEVELOPMENT_SETTINGS"
    )
    assert settings.params["silent_enable"] is False

    status = route_fast_action("battery status")
    assert status.route == "local_tool"
    assert status.action == "phone_status"
    assert status.params["read_only"] is True
    assert status.params["measured_on_device"] is False

    fallback = route_fast_action("order a pizza")
    assert fallback.route == "screen_or_model"
    assert fallback.requires_screen is True

    assert ALLOWLISTED_FAST_ACTIONS == frozenset({
        "alarm", "timer", "calendar", "notes", "link", "settings",
        "phone_status",
    })


def test_opendive_pattern_kill_switch():
    switch = SimpleCommandKillSwitch()
    stopped = route_fast_action("stop everything", kill_switch=switch)
    assert stopped.route == "stop"
    assert stopped.action == "stop_all"

    blocked = route_fast_action("set alarm 07:30", kill_switch=switch)
    assert blocked.route == "blocked"
    assert blocked.reason == "kill_switch_active"

    switch.reset()
    restored = route_fast_action("set alarm 07:30", kill_switch=switch)
    assert restored.route == "local_tool"

    assert switch.is_stop_command("থামাও") is True
    assert switch.is_stop_command("shob bondho") is True


def test_pinky_pattern_risk_and_lease():
    pay = classify_action_risk("Pay Now")
    assert pay.risk_class == "stop_before_pay"
    assert pay.stop_before_pay is True
    assert pay.requires_approval is True

    pay_bn = classify_action_risk("পেমেন্ট করুন")
    assert pay_bn.stop_before_pay is True

    password = classify_action_risk("Enter password")
    assert password.risk_class == "blocked"
    assert password.reason == "password_or_secret_field_blocked"

    delete = classify_action_risk("Delete item")
    assert delete.risk_class == "confirm_required"
    assert delete.edits_data is True

    safe = classify_action_risk("compact_snapshot", action="compact_snapshot")
    assert safe.risk_class == "safe"
    assert safe.requires_approval is False

    lease = AccessibilityLease()
    ok, _reason = lease.acquire("agent-a", "typed plan")
    assert ok is True
    denied, reason = lease.acquire("agent-b", "typed plan")
    assert denied is False
    assert reason == "accessibility_lease_held_by_other_agent"
    assert lease.release("agent-a") is True
    ok_b, _ = lease.acquire("agent-b", "typed plan")
    assert ok_b is True


def test_droidpilot_pattern_compact_ui_tree_redacts_secrets():
    tree = {
        "role": "root",
        "children": [
            {"ref": "n1", "role": "Button", "text": "Save", "clickable": True},
            {"ref": "n2", "role": "EditText", "text": "hunter2",
             "secret": True, "editable": True},
            {"ref": "n3", "role": "TextView", "text": "Hello"},
        ],
    }
    compact = compact_ui_tree(tree)
    assert compact["ok"] is True
    assert compact["node_count"] == 3
    texts = [node["text"] for node in compact["nodes"]]
    assert "hunter2" not in str(compact)
    assert "[REDACTED]" in texts
    assert "Save" in texts


def test_freedive_pattern_preview_and_postcondition():
    preview = build_action_preview("tap_ref", "Pay Now")
    assert preview.executed is False
    assert preview.risk.stop_before_pay is True
    assert "STOP BEFORE PAY" in preview.summary

    before_tree = {
        "role": "root",
        "children": [
            {"ref": "n1", "role": "Button", "text": "Save", "clickable": True},
        ],
    }
    after_tree = {
        "role": "root",
        "children": [
            {"ref": "n1", "role": "Button", "text": "Save", "clickable": True},
            {"ref": "n2", "role": "TextView", "text": "Turn On"},
        ],
    }
    before = compact_ui_tree(before_tree)
    unchanged = verify_postcondition(before, compact_ui_tree(before_tree))
    assert unchanged.ok_claimed is False
    assert unchanged.status == "unchanged"

    after = compact_ui_tree(after_tree)
    changed = verify_postcondition(before, after)
    assert changed.ok_claimed is True
    assert changed.status == "changed"

    verified = verify_postcondition(before, after, expected_text="On")
    assert verified.status == "verified"
    assert verified.ok_claimed is True

    missing = verify_postcondition(before, after, expected_text="Missing")
    assert missing.status == "mismatch"
    assert missing.ok_claimed is False

    unknown = verify_postcondition(None, None)
    assert unknown.status == "unknown"
    assert unknown.ok_claimed is False


def test_kotlin_hidden_screen_and_wireless_debugging_route_contracts():
    sessions = (PC / "JumiPhoneSessions.kt").read_text()
    for token in (
        "enum class SessionLifecycleState",
        '"session_start"',
        '"session_pause"',
        '"session_resume"',
        '"session_stop"',
        '"session_cancel"',
        '"session_status"',
        '"session_preview_action"',
        '"compact_snapshot"',
        '"session_paused"',
        '"session_cancelled"',
        '"session_stopped"',
        '\"postcondition_mismatch\"',
        "execution_mode=$EXECUTION_MODE",
    ):
        assert token in sessions, token
    assert "deviceMutex" not in sessions

    screen_port = (PC / "JumiScreenPort.kt").read_text()
    assert "suspend fun compactSnapshot(" in screen_port
    assert '"[REDACTED]"' in screen_port

    activity = (PC / "PhoneControlSettingsActivity.kt").read_text()
    assert "pc_open_wireless_debugging_settings" in activity
    assert "JumiRequiredAccess.WIRELESS_DEBUGGING_PAIRING" in activity

    layout = LAYOUT.read_text()
    assert "@+id/pc_open_wireless_debugging_settings" in layout


def test_android_bridge_fast_actions_wiring_end_to_end(tmp_path):
    from jumi_runtime import android_bridge as ab
    from jumi_runtime.tools import LocalNoteWriter

    ab.reset()
    ab.reset_kill_switch()
    ab.configure_fast_action_dispatcher(None)

    # Fallback command still goes to Orchestrator (no_model when _MODEL is None).
    fb = ab.handle("order a pizza", locked=False)
    assert set(fb.keys()) == {"spoken", "status", "pending_token"}
    assert fb["status"] == "unknown"

    # Word-boundary fix: "cancellation policy" must NOT trigger kill switch.
    switch = SimpleCommandKillSwitch()
    assert switch.is_stop_command("cancellation policy") is False
    assert switch.is_stop_command("cancel") is True

    # Read-only phone_status works locally without a model or dispatcher.
    st = ab.handle("battery status", locked=False)
    assert set(st.keys()) == {"spoken", "status", "pending_token"}
    assert st["status"] == "succeeded"
    assert "unmeasured on device" in st["spoken"]

    # Locked device blocks allowlisted local actions.
    lk = ab.handle("set alarm 07:30", locked=True)
    assert lk["status"] == "locked"

    # Unconfigured host dispatcher fails closed (no fake success).
    no_disp = ab.handle("set alarm 07:30", locked=False)
    assert no_disp["status"] == "blocked"

    # Configured host dispatcher runs alarm/timer/calendar/settings locally.
    calls = []

    def fake_dispatcher(action, params):
        calls.append((action, params))
        return True, "ok"

    assert ab.configure_fast_action_dispatcher(fake_dispatcher)["configured"] is True
    try:
        r_alarm = ab.handle("set alarm 07:30", locked=False)
        assert r_alarm["status"] == "succeeded"
        assert calls[-1][0] == "alarm"

        r_timer = ab.handle("timer 5 minutes", locked=False)
        assert r_timer["status"] == "succeeded"
        assert calls[-1][0] == "timer"

        r_cal = ab.handle("add calendar meeting tomorrow", locked=False)
        assert r_cal["status"] == "succeeded"
        assert calls[-1][0] == "calendar"

        r_set = ab.handle("open wireless debugging settings", locked=False)
        assert r_set["status"] == "succeeded"
        assert calls[-1][0] == "settings"
    finally:
        ab.configure_fast_action_dispatcher(None)

    # HTTP link is always blocked.
    r_http = ab.handle("open http://example.com", locked=False)
    assert r_http["status"] == "blocked"

    # HTTPS link uses configured browser opener; fails closed when absent.
    assert ab.handle("open https://example.com", locked=False)["status"] == "blocked"
    opened = []
    ab._BROWSER_OPENER = lambda url: opened.append(url) or True
    try:
        r_https = ab.handle("open https://example.com", locked=False)
        assert r_https["status"] == "succeeded"
        assert opened == ["https://example.com"]
    finally:
        ab._BROWSER_OPENER = None

    # Local note uses configured LocalNoteWriter and never leaks note text.
    assert ab.handle("take a note: secret phrase 123", locked=False)["status"] == "blocked"
    writer = LocalNoteWriter(tmp_path / "notes")
    ab._LOCAL_NOTE_WRITER = writer
    try:
        r_note = ab.handle("take a note: secret phrase 123", locked=False)
        assert r_note["status"] == "succeeded"
        assert "secret phrase" not in r_note["spoken"]
        assert "secret phrase" not in str(writer.audit())
    finally:
        ab._LOCAL_NOTE_WRITER = None

    # Deterministic stop triggers kill switch & releases accessibility lease.
    lease_ok = ab.acquire_accessibility_lease("agent-1", "typed plan")
    assert lease_ok["ok"] is True
    r_stop = ab.handle("stop everything", locked=False)
    assert r_stop["status"] == "succeeded"
    assert ab.kill_switch_status()["active"] is True
    assert ab.accessibility_lease_status()["held"] is False
    r_blocked = ab.handle("battery status", locked=False)
    assert r_blocked["status"] == "blocked"
    ab.reset_kill_switch()
    assert ab.handle("battery status", locked=False)["status"] == "succeeded"

    # Host helper wrappers.
    prev = ab.fast_action_preview("tap_ref", "Enter password")
    assert prev["executed"] is False
    assert prev["risk"]["risk_class"] == "blocked"
    assert ab.fast_action_route("set alarm 08:00")["action"] == "alarm"
    snap = ab.compact_ui_tree_snapshot({"ref": "n1", "text": "pw", "secret": True})
    assert snap["ok"] is True
    assert snap["nodes"][0]["text"] == "[REDACTED]"
    post = ab.verify_fast_postcondition(snap, snap)
    assert post["ok_claimed"] is False


def test_kotlin_wiring_hardening_contracts():
    bridge = (PC / "JumiShellHelperBridge.kt").read_text(encoding="utf-8")
    assert "pairedConfirmed: Boolean = false" in bridge

    provider = (PC / "shell" / "JumiShellHandoffProvider.kt").read_text(encoding="utf-8")
    assert "attachShellHelper(client, pairedConfirmed = true)" in provider
    assert "if (result.first)" in provider

    activity = (PC / "PhoneControlSettingsActivity.kt").read_text(encoding="utf-8")
    assert "attachShellHelper(client, pairedConfirmed = true)" in activity
    assert "if (result.first)" in activity

    sessions = (PC / "JumiPhoneSessions.kt").read_text(encoding="utf-8")
    assert "previewSecretMarkers" in sessions
    assert 'isSecret -> "blocked"' in sessions
    assert '!compact.startsWith("ok=false;")' in sessions

    port = (PC / "JumiScreenPort.kt").read_text(encoding="utf-8")
    assert "isStaleSnapshot(snapshotId)" in port
    assert '"stale_snapshot"' in port


# -- Eta-pattern zero model / zero network proof + postcondition read-back ---

class _SpyModel:
    """A provider that must never be called on the matched local-tool path."""

    def __init__(self):
        self.calls = 0

    def __call__(self, *args, **kwargs):
        self.calls += 1
        raise AssertionError("model must not be called for a local fast action")


class _TamperedWriter:
    """Writer whose write() claims success but read() hands back other text."""

    def __init__(self):
        self.writes = []
        self.reads = []

    def write(self, filename, text):
        self.writes.append((filename, text))
        return "/notes/" + filename

    def read(self, filename):
        self.reads.append(filename)
        return "something else entirely"

    def audit(self):
        return []


def _fast_stack(ab, tmp_path):
    from jumi_runtime.permission_gateway import PermissionGateway

    ab.reset()
    ab.reset_kill_switch()
    ab.configure_fast_action_dispatcher(None)
    gateway = PermissionGateway(ab._OWNER)
    previous_gateway = ab._PERMISSION_GATEWAY
    previous_opt_out = ab._GATEWAY_OPT_OUT
    ab._PERMISSION_GATEWAY = gateway
    ab._GATEWAY_OPT_OUT = False
    return previous_gateway, previous_opt_out


def _restore_fast_stack(ab, previous_gateway, previous_opt_out):
    ab.configure_fast_action_dispatcher(None)
    ab._PERMISSION_GATEWAY = previous_gateway
    ab._GATEWAY_OPT_OUT = previous_opt_out
    ab._LOCAL_NOTE_WRITER = None
    ab._BROWSER_OPENER = None
    ab.set_model(None)


def test_local_tools_succeed_with_model_slot_empty_and_zero_model_calls(tmp_path):
    import socket

    from jumi_runtime import android_bridge as ab
    from jumi_runtime.tools import LocalNoteWriter

    previous_gateway, previous_opt_out = _fast_stack(ab, tmp_path)
    original_socket = socket.socket

    def no_network(*args, **kwargs):
        raise AssertionError("network socket opened during a local fast action")

    spy = _SpyModel()
    calls = []

    def dispatcher(action, params):
        calls.append((action, params))
        return {"ok": True, "reason": "system_tool_verified", "verified": True}

    ab._LOCAL_NOTE_WRITER = LocalNoteWriter(tmp_path / "notes")
    ab._BROWSER_OPENER = lambda url: True
    ab.configure_fast_action_dispatcher(dispatcher)
    socket.socket = no_network
    try:
        for index, model in enumerate((None, spy)):
            # Model slot empty AND a counting model installed: neither is used.
            ab.set_model(model)
            ab.reset_kill_switch()
            commands = [
                "battery status",
                "set alarm 07:30",
                "timer 5 minutes",
                "add calendar meeting tomorrow",
                "open wireless debugging settings",
                "take a note: milk and eggs %d" % index,
                "open https://example.com/docs",
            ]
            for command in commands:
                reply = ab.handle(command, locked=False)
                assert reply["status"] == "succeeded", (command, reply)
            assert (tmp_path / "notes").is_dir()
            note_files = list((tmp_path / "notes").glob("quick_note_*.txt"))
            assert len(note_files) == 1 + index
            assert sorted(f.read_text(encoding="utf-8") for f in note_files) == [
                "milk and eggs 0", "milk and eggs 1",
            ][: index + 1]
        assert spy.calls == 0
        assert [c[0] for c in calls] == ["alarm", "timer", "calendar", "settings", "alarm", "timer", "calendar", "settings"]
        reasons = [row["reason"] for row in ab.fast_action_audit()]
        assert "system_tool_verified" in reasons
        assert "note_verified" in reasons
    finally:
        socket.socket = original_socket
        _restore_fast_stack(ab, previous_gateway, previous_opt_out)


def test_matched_local_action_never_constructs_the_orchestrator(tmp_path):
    from jumi_runtime import android_bridge as ab

    previous_gateway, previous_opt_out = _fast_stack(ab, tmp_path)
    original_orchestrator = ab.Orchestrator

    def forbidden(*args, **kwargs):
        raise AssertionError("Orchestrator constructed for a matched local tool")

    ab.Orchestrator = forbidden
    ab.configure_fast_action_dispatcher(lambda action, params: (True, "confirmation_ui_opened"))
    try:
        reply = ab.handle("set alarm 07:30", locked=False)
        assert reply["status"] == "succeeded"
        assert "not complete yet" in reply["spoken"]
        # A real host that read state back is reported as verified.
        ab.configure_fast_action_dispatcher(
            lambda action, params: {"ok": True, "reason": "alarm_exists", "verified": True}
        )
        reply = ab.handle("set alarm 07:30", locked=False)
        assert reply["status"] == "succeeded"
        assert "verified on the device" in reply["spoken"]
        assert ab.fast_action_audit()[-1]["reason"] == "system_tool_verified"
    finally:
        ab.Orchestrator = original_orchestrator
        _restore_fast_stack(ab, previous_gateway, previous_opt_out)


def test_note_postcondition_is_read_back_and_fails_closed_on_mismatch(tmp_path):
    from jumi_runtime import android_bridge as ab

    previous_gateway, previous_opt_out = _fast_stack(ab, tmp_path)
    writer = _TamperedWriter()
    ab._LOCAL_NOTE_WRITER = writer
    try:
        reply = ab.handle("take a note: call mama", locked=False)
        assert reply["status"] == "blocked"
        assert "not marked as saved" in reply["spoken"]
        assert writer.writes and writer.reads, "write happened and read-back was attempted"
        assert "call mama" not in reply["spoken"]
        assert ab.fast_action_audit()[-1]["reason"] == "note_readback_unverified"
        assert ab.fast_action_audit()[-1]["status"] == "blocked"
    finally:
        _restore_fast_stack(ab, previous_gateway, previous_opt_out)


def test_destructive_note_delete_sub_action_blocks_without_permission(tmp_path):
    from jumi_runtime import android_bridge as ab

    previous_gateway, previous_opt_out = _fast_stack(ab, tmp_path)
    writer = _TamperedWriter()
    ab._LOCAL_NOTE_WRITER = writer
    try:
        route = route_fast_action("delete note quick_note_1234.txt")
        assert route.route == "blocked"
        assert route.action == "notes_delete"
        assert route.reason == "delete_needs_user_permission"
        assert route.requires_permission is True
        assert route.params["destructive"] is True
        blocked = ab.handle("delete note quick_note_1234.txt", locked=False)
        assert blocked["status"] == "blocked"
        assert "delete_needs_user_permission" in blocked["spoken"]
        assert writer.writes == []
        assert ab.fast_action_audit()[-1] == {
            "action": "notes_delete",
            "status": "blocked",
            "reason": "delete_needs_user_permission",
        }
        assert route_fast_action("remove note abc").route == "blocked"
        assert route_fast_action("নোট মুছে ফেলো").route == "blocked"
        # Writing a note whose text merely mentions the word delete still works.
        assert route_fast_action("take a note: delete old password list").action == "notes"
    finally:
        _restore_fast_stack(ab, previous_gateway, previous_opt_out)


def test_unmatched_task_falls_back_to_the_coworker_path_unchanged():
    from jumi_runtime import android_bridge as ab

    ab.reset()
    ab.reset_kill_switch()
    ab.configure_fast_action_dispatcher(None)
    before = len(ab.fast_action_audit())
    route = route_fast_action("order a pizza")
    assert route.route == "screen_or_model"
    assert route.requires_screen is True
    reply = ab.handle("order a pizza", locked=False)
    assert set(reply.keys()) == {"spoken", "status", "pending_token"}
    assert reply["status"] == "unknown"
    # Nothing was recorded as a local fast action.
    assert len(ab.fast_action_audit()) == before
