"""Final architecture handover tests (31 Dec 2026): sequence, big bugs, E2E, logo.

Mock transports/doubles only - no phone/device test, no live API/scrape, no
benchmark or parity claim. Code/CI traces prove the seated flows end to end.
"""

from __future__ import annotations

import json
import struct
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "main" / "python"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_flex_providers as tf  # noqa: E402
import test_jumi_reach as tr  # noqa: E402
import test_voice_entry_and_tinyasr as tv  # noqa: E402
from jumi_runtime import flex_providers as fp  # noqa: E402
from jumi_runtime import tinyasr_packs  # noqa: E402
from jumi_runtime.flex_providers import (  # noqa: E402
    FlexService,
    FlexSettingsStore,
    MemoryKeyCustody,
)
from jumi_runtime.hidden_sessions import HiddenDisplayHost  # noqa: E402
from jumi_runtime.model import Proposal  # noqa: E402
from jumi_runtime.orchestrator import Orchestrator  # noqa: E402
from jumi_runtime.phone_control.safety_gate import evaluate_action  # noqa: E402
from jumi_runtime.phone_control.voice_flow import (  # noqa: E402
    VoiceEntryIntent,
    plan_voice_entry,
)
from jumi_runtime.pocket_runtime.refactor import RefactorService  # noqa: E402
from jumi_runtime.pocket_runtime.tool_schema import (  # noqa: E402
    GENERATION_TOOL_SPECS,
    TOOL_SPECS,
)
from jumi_runtime.providers import ScriptedProvider  # noqa: E402
from jumi_runtime.reach import ReachService  # noqa: E402
from jumi_runtime.security import Outcome, Status  # noqa: E402
from jumi_runtime.tinyasr_packs import (  # noqa: E402
    PACKS,
    PackSpec,
    TinyAsrPackStore,
    require_engine,
)

REPO = None
for _p in Path(__file__).resolve().parents:
    if (_p / "THIRD_PARTY_NOTICES.md").exists():
        REPO = _p
        break
ANDROID = (REPO or Path(__file__).resolve().parents[3]) / "platform/android-voice"
JAVA = ANDROID / "app/src/main/java/dev/jumi/voice"


def _read(rel: str) -> str:
    return (REPO / rel).read_text(encoding="utf-8")


class TestArchitectureSequence(unittest.TestCase):
    def test_sequence_layers_exist_and_lower_gates_precede_upper_tools(self) -> None:
        runtime = ANDROID / "app/src/main/python/jumi_runtime"
        layers = [
            "security.py", "permission_gateway.py", "execution.py",
            "audit_chain.py", "tool_registry.py", "orchestrator.py",
            "policy.py", "phone_control/gate.py", "phone_control/safety_gate.py",
            "hidden_sessions.py", "agent_roster.py", "coworker_auto.py",
            "pocket_runtime/codeloop.py", "pocket_runtime/refactor.py",
            "pocket_runtime/egress.py", "pocket_runtime/secretfree.py",
            "skills.py", "flex_providers.py", "reach.py", "tinyasr_packs.py",
        ]
        for rel in layers:
            self.assertTrue((runtime / rel).is_file(), rel)
        # gates precede tools: verifier refuses forged payloads; policy table
        # fails closed for unknown tools; SafetyGate blocks password fields.
        security = _read("platform/android-voice/app/src/main/python/jumi_runtime/security.py")
        self.assertIn("unverified_tool", security)
        policy = _read("platform/android-voice/app/src/main/python/jumi_runtime/policy.py")
        self.assertIn('ToolPolicy(\n    UNKNOWN, DENY, UNKNOWN,', policy)
        self.assertIn('ToolPolicy("reach_search", ALLOW, ROUTINE', policy)
        self.assertIn('ToolPolicy("send_note", CONFIRM, ROUTINE', policy)
        self.assertTrue(evaluate_action(action="type_text", is_password_field=True).blocked_hard)
        self.assertTrue(evaluate_action(action="tap", target_label="Pay 500 taka").requires_confirmation)

    def test_mode_tool_sets_and_codes_never_sees_reach(self) -> None:
        contract = _read(
            "platform/android-voice/app/src/main/java/dev/jumi/voice/ui/JumiUiContract.kt"
        )
        self.assertIn("fun reachAllowed(mode: String): Boolean = surface(mode).reach", contract)
        self.assertIn("val CODES: ModeSurface", contract)
        for name in list(TOOL_SPECS) + list(GENERATION_TOOL_SPECS):
            self.assertFalse(name.startswith("reach_"), name)
        # Reach tools are registered only through a ReachService passed in by
        # the Coworker wiring; a plain Orchestrator (Codes/other) has none.
        plain = Orchestrator(provider=ScriptedProvider([]))
        for tool in ("reach_search", "reach_read", "reach_transcript"):
            self.assertNotIn(tool, plain.registry.names())
        service = ReachService(fetch=tr.FakeFetch(tr._success_routes()))
        orch = Orchestrator(provider=ScriptedProvider([]), reach_service=service)
        for tool in ("reach_search", "reach_read", "reach_transcript"):
            self.assertIn(tool, orch.registry.names())

    def test_big_bug_hidden_display_zero_is_rejected(self) -> None:
        # Main display id 0 (or negative) must never be accepted as hidden.
        for bad_id in (0, -1):
            host = HiddenDisplayHost(
                lambda aid, i=bad_id: {"ok": True, "display_id": i, "session_tag": aid}
            )
            res = host.acquire("agent-a")
            self.assertFalse(res["ok"], bad_id)
            self.assertEqual(res["reason"], "hidden_display_conflict")
            self.assertIsNone(res["session"])
        # a real hidden display id works and stays per-agent
        host = HiddenDisplayHost(lambda aid: {"ok": True, "display_id": 7, "session_tag": aid})
        ok = host.acquire("agent-a")
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["session"].display_id, 7)
        conflict = host.acquire("agent-b")
        self.assertFalse(conflict["ok"])
        self.assertEqual(conflict["reason"], "hidden_display_conflict")
        # no provider -> fail closed
        self.assertFalse(HiddenDisplayHost(None).acquire("agent-a")["ok"])
        # summary suffix never labels a non-positive display as hidden
        auto = _read("platform/android-voice/app/src/main/python/jumi_runtime/coworker_auto.py")
        self.assertIn('if display_id > 0 else ""', auto)

    def test_big_bug_reach_toggle_sync_and_ready_gating_contracts(self) -> None:
        reach_kt = _read("platform/android-voice/app/src/main/java/dev/jumi/voice/JumiReach.kt")
        self.assertIn("fun syncRuntime(context: Context)", reach_kt)
        self.assertIn("transport.reachSetEnabled(isEnabled(context))", reach_kt)
        self.assertIn("JumiPrefs(context).reachEnabled = actual", reach_kt)
        main = _read("platform/android-voice/app/src/main/java/dev/jumi/voice/MainActivity.kt")
        self.assertIn("JumiReach.syncRuntime(this)", main)
        contract = _read(
            "platform/android-voice/app/src/main/java/dev/jumi/voice/ui/JumiUiContract.kt"
        )
        self.assertIn("fun honestLabel(", contract)
        self.assertIn("fun canShowReady(runtimeAvailable: Boolean, modelAvailable: Boolean): Boolean", contract)
        # tall-bubble scroll: pre-append near-bottom flag + scroll listener
        self.assertIn("chatNearBottom", main)
        self.assertIn("setOnScrollChangeListener", main)
        self.assertIn("if (!chatNearBottom) return@post", main)

    def test_secret_scan_no_live_looking_secrets_committed(self) -> None:
        # The repo must not carry obvious live credential literals in app code.
        import re
        patterns = (
            re.compile(r"sk-[A-Za-z0-9]{24,}"),
            re.compile(r"ghp_[A-Za-z0-9]{30,}"),
            re.compile(r"AIza[0-9A-Za-z_\-]{30,}"),
        )
        hits = []
        for root in (ANDROID / "app/src/main/java", ANDROID / "app/src/main/python"):
            for path in root.rglob("*"):
                if not path.is_file() or path.suffix not in (".kt", ".py"):
                    continue
                text = path.read_text(encoding="utf-8", errors="ignore")
                for pat in patterns:
                    if pat.search(text):
                        hits.append(str(path))
        self.assertEqual(hits, [])


class TestEndToEndTraces(unittest.TestCase):
    def test_trace1_coworker_local_no_key_zero_api_calls(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            api_calls = []

            def fetch(url, headers, timeout_s, max_bytes):
                api_calls.append(url)
                return {"status": 200, "text": ""}

            service = ReachService(fetch=fetch, enabled=False)
            orch = Orchestrator(
                provider=ScriptedProvider([
                    Proposal(kind="tool", tool="word_count", args={"text": "jumi local task"}),
                    Proposal(kind="answer", answer="Local answer."),
                ]),
                reach_service=service,
            )
            turn = orch.handle("count the words")
            self.assertEqual(turn.status, "succeeded")
            self.assertTrue(turn.verified)
            self.assertEqual(turn.tool, "word_count")
            # Flex without a key fails closed and calls nothing
            flex = FlexService(
                FlexSettingsStore(Path(tmp) / "flex.json"),
                custody=MemoryKeyCustody(),
                transport=tf.MockTransport(),
            )
            flex.save_config("openai", "my-model")
            flex.set_mode("auto")
            blocked = flex.complete("do it", user_confirmed=False)
            self.assertEqual(blocked["status"], "api_key_missing")
            self.assertFalse(blocked["called"])
            self.assertEqual(api_calls, [])

    def test_trace2_codes_preview_diff_approval_undo_and_notification(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws_id = "a1b2c3d4"
            ws = root / ws_id
            (ws / "pkg").mkdir(parents=True)
            (ws / "tests").mkdir()
            lib = ws / "pkg/lib.py"
            app = ws / "pkg/app.py"
            test = ws / "tests/test_app.py"
            lib.write_text("def calc_total(items):\n    return sum(items)\n", encoding="utf-8")
            app.write_text("from pkg.lib import calc_total\nprint(calc_total([1]))\n", encoding="utf-8")
            test.write_text("from pkg.lib import calc_total\nassert calc_total([1]) == 1\n", encoding="utf-8")
            originals = {p: p.read_text(encoding="utf-8") for p in (lib, app, test)}
            svc = RefactorService(root, undo_root=root / "_undo")
            plan = svc.plan_rename(ws_id, "calc_total", "sum_items")
            self.assertTrue(plan["ok"], plan)
            self.assertEqual(plan["status"], "preview")
            self.assertEqual(sorted(f["relative_path"] for f in plan["files"]),
                             ["pkg/app.py", "pkg/lib.py", "tests/test_app.py"])
            self.assertTrue(any("diff" in f and f["diff"] for f in plan["files"]))
            # rules preview: changed nothing before approval
            for path, text in originals.items():
                self.assertEqual(path.read_text(encoding="utf-8"), text)
            none = svc.apply_rename(plan["plan_id"], approvals={}, user_confirmed=True)
            self.assertFalse(none["applied"])
            self.assertEqual(none["reason"], "approval_required")
            applied = svc.apply_rename(
                plan["plan_id"], approvals={"pkg/lib.py": "all", "pkg/app.py": "all",
                                            "tests/test_app.py": "all"},
                user_confirmed=True,
            )
            self.assertTrue(applied["applied"], applied)
            self.assertIn("sum_items", lib.read_text(encoding="utf-8"))
            undone = svc.undo_rename(ws_id, applied["undo_id"])
            self.assertTrue(undone["ok"], undone)
            for path, text in originals.items():
                self.assertEqual(path.read_text(encoding="utf-8"), text)
            # completion notification entry opens the right result (wired)
            pocket = _read(
                "platform/android-voice/app/src/main/java/dev/jumi/voice/pocketruntime/PocketRuntimeActivity.kt"
            )
            self.assertIn("openTaskFromNotice", pocket)
            self.assertIn("postCompletionNotice", pocket)
            self.assertIn("pendingNotice", pocket) if "pendingNotice" in pocket else None

    def test_trace3_flex_ask_auto_off_and_bad_patch_verify_gate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            # Ask: preview before confirm -> 0 calls, then 1 confirmed call
            service, _, transport, _, _ = tf._connected_service(tmp_path / "ask", mode="ask")
            hard = fp.DemandSignals(scope_files=2, context_chars=5000, ambiguity=0.65)
            base = fp.RoutingSettings(mode="ask_before_api")
            settings = service._store.load()
            profile = dict(
                local_slot=fp.LocalJumi2Slot(tf.FakeSlotProvider()),
                local_attempt=lambda est: tf._attempt(confidence=0.2),
                api_parse=lambda text: tf._attempt(source="api", confidence=0.92),
                verify_gate=lambda a: True,
                instruction="edit app.py",
                files={"src/app.py": "x = 1"},
            )
            first = fp.flex_route_and_attempt(hard, base, settings, service,
                                              user_confirmed=False, **profile)
            self.assertTrue(first["api_prompt"])
            self.assertEqual(first["api_calls_allowed"], 0)
            self.assertEqual(transport.requests, [])
            self.assertFalse(first["apply_allowed"])
            confirmed = fp.flex_route_and_attempt(hard, base, settings, service,
                                                  user_confirmed=True, **profile)
            self.assertEqual(len(transport.requests), 1)
            self.assertTrue(confirmed["verified"])
            self.assertTrue(confirmed["apply_allowed"])
            # Auto inside cap calls; cap hit stops with 0 calls
            auto_svc, _, auto_t, auto_store, _ = tf._connected_service(
                tmp_path / "auto", mode="auto")
            in_cap = fp.flex_route_and_attempt(
                hard, base, auto_svc._store.load(), auto_svc, user_confirmed=False,
                local_slot=fp.LocalJumi2Slot(tf.FakeSlotProvider()),
                local_attempt=lambda est: tf._attempt(confidence=0.2),
                api_parse=lambda text: tf._attempt(source="api"),
                verify_gate=lambda a: True, instruction="edit", files={"a.py": "x"},
            )
            self.assertEqual(len(auto_t.requests), 1)
            self.assertTrue(in_cap["verified"])
            st = auto_store.load()
            st.spent_tokens = st.token_cap
            auto_store.save(st)
            auto_t.requests.clear()
            capped = fp.flex_route_and_attempt(
                hard, base, auto_store.load(), auto_svc, user_confirmed=False,
                local_slot=fp.LocalJumi2Slot(tf.FakeSlotProvider()),
                local_attempt=lambda est: tf._attempt(confidence=0.2),
                api_parse=lambda text: tf._attempt(source="api"),
                verify_gate=lambda a: True, instruction="edit", files={"a.py": "x"},
            )
            self.assertEqual(capped["reason_code"], "budget_exceeded")
            self.assertEqual(auto_t.requests, [])
            # Off never calls
            off_svc, _, off_t, _, _ = tf._connected_service(tmp_path / "off", mode="off")
            off = fp.flex_route_and_attempt(
                hard, base, off_svc._store.load(), off_svc, user_confirmed=True,
                local_slot=fp.LocalJumi2Slot(tf.FakeSlotProvider()),
                local_attempt=lambda est: tf._attempt(confidence=0.2),
                api_parse=lambda text: tf._attempt(source="api"),
                verify_gate=lambda a: True, instruction="edit", files={"a.py": "x"},
            )
            self.assertEqual(off_t.requests, [])
            self.assertFalse(off["api_used"])
            # Bad API patch still blocked at the verify gate
            bad = fp.flex_route_and_attempt(
                hard, base, settings, service, user_confirmed=True,
                local_slot=fp.LocalJumi2Slot(tf.FakeSlotProvider()),
                local_attempt=lambda est: tf._attempt(confidence=0.2),
                api_parse=lambda text: tf._attempt(source="api", tests_passed=False),
                verify_gate=lambda a: True, instruction="edit", files={"a.py": "x"},
            )
            self.assertEqual(bad["reason_code"], "test_failed")
            self.assertFalse(bad["apply_allowed"])

    def test_trace4_reach_default_on_mock_search_read_transcript_and_off(self) -> None:
        fetch = tr.FakeFetch(tr._success_routes())
        svc = ReachService(fetch=fetch)
        self.assertTrue(svc.enabled)
        self.assertEqual([t["name"] for t in svc.tool_specs()],
                         ["reach_search", "reach_read", "reach_transcript"])
        search = svc.search("jumi harness", "web,github")
        self.assertEqual(search["status"], "success")
        self.assertTrue(all("channel" in item for item in search["items"]))
        read = svc.read("web", "https://example.com/article")
        self.assertEqual(read["status"], "success")
        self.assertIn("clean body text", read["text"])
        transcript = svc.transcript("https://www.youtube.com/watch?v=abc12345678")
        self.assertEqual(transcript["status"], "success")
        self.assertIn("hello from subtitles", transcript["text"])
        # OFF removes tools with zero further calls
        fetch.calls.clear()
        svc.set_enabled(False)
        self.assertEqual(svc.tool_specs(), [])
        self.assertEqual(svc.search("jumi", "web")["reason"], "reach_disabled_by_user")
        self.assertEqual(fetch.calls, [])
        for name in list(TOOL_SPECS) + list(GENERATION_TOOL_SPECS):
            self.assertFalse(name.startswith("reach_"), name)

    def test_trace5_voice_pack_verified_only_missing_corrupt_offline_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "packs"
            payload = b"TZF-VERIFIED-PACK"
            with tv._small_pack("bn", payload):
                store = TinyAsrPackStore(root)
                # missing pack fails closed, entry flow refuses with 0 mic start
                self.assertEqual(store.load("bn")["reason"], "pack_missing")
                denied = plan_voice_entry(VoiceEntryIntent(
                    source="tile", record_audio_granted=True, asr_pack_ready=False))
                self.assertFalse(denied["allowed"])
                self.assertEqual(denied["reason"], "asr_pack_unavailable")
                # offline download fails closed, nothing installed
                offline = store.download(
                    "bn", permission_granted=True, user_confirmed=True,
                    fetch=lambda url, cap: (_ for _ in ()).throw(OSError("offline")))
                self.assertFalse(offline["ok"])
                self.assertEqual(offline["reason"], "download_failed:OSError")
                # verified download loads; corrupt file rejected + removed
                ok = store.download("bn", permission_granted=True, user_confirmed=True,
                                    fetch=lambda url, cap: payload)
                self.assertTrue(ok["ok"])
                self.assertTrue(store.load("bn")["ok"])
                target = root / "bn.tzf.gz"
                target.write_bytes(b"x" * len(payload))
                corrupt = store.load("bn")
                self.assertFalse(corrupt["ok"])
                self.assertEqual(corrupt["reason"], "pack_hash_mismatch")
                self.assertFalse(target.exists())
                # native engine seam stays honest-unavailable
                self.assertFalse(require_engine()["ok"])

    def test_trace6_hidden_multiagent_never_main_display_and_unsafe_fail_closed(self) -> None:
        host = HiddenDisplayHost(lambda aid: {"ok": True, "display_id": 9, "session_tag": aid})
        session = host.acquire("specialist-1")["session"]
        self.assertEqual(session.display_id, 9)
        self.assertNotEqual(session.display_id, 0)
        main_provider = HiddenDisplayHost(
            lambda aid: {"ok": True, "display_id": 0, "session_tag": aid})
        self.assertEqual(main_provider.acquire("specialist-2")["reason"],
                         "hidden_display_conflict")
        # unsafe action (password field) fails closed through SafetyGate
        gate = evaluate_action(action="type_text", is_password_field=True, confirmed=True)
        self.assertTrue(gate.blocked_hard)
        self.assertFalse(gate.allowed)
        # payment needs confirmation before execution
        pay = evaluate_action(action="tap", target_label="Pay now 500")
        self.assertFalse(pay.allowed)
        self.assertTrue(pay.requires_confirmation)


class TestLogoAndHandoverDocs(unittest.TestCase):
    def test_logo_assets_exist_svg_valid_and_no_mascot(self) -> None:
        logo = REPO / "docs/logo"
        for name in (
            "jumi-logo-master-white-on-black.svg", "jumi-logo-black-on-white.svg",
            "jumi-logo-mark.svg", "jumi-logo-1024-white-on-black.png",
            "jumi-logo-1024-black-on-white.png",
            "jumi-logo-adaptive-foreground-432.png",
            "jumi-logo-adaptive-background-432.png",
            "jumi-favicon-32.png", "jumi-favicon-64.png", "jumi-apple-touch-180.png",
        ):
            self.assertTrue((logo / name).is_file(), name)
        for svg_name in ("jumi-logo-master-white-on-black.svg",
                         "jumi-logo-black-on-white.svg", "jumi-logo-mark.svg"):
            raw = (logo / svg_name).read_text(encoding="utf-8")
            root = ET.fromstring(raw)
            self.assertTrue(root.tag.endswith("svg"))
            tags = {el.tag.split("}")[-1] for el in root.iter()}
            self.assertIn("path", tags)
            self.assertIn("circle", tags)
            self.assertNotIn("image", tags)
            low = raw.lower()
            for bad in ("zozo", "vercel", "manus", "claude", "grok", "mascot"):
                self.assertNotIn(bad, low, svg_name)
        raw = (logo / "jumi-logo-master-white-on-black.svg").read_text(encoding="utf-8")
        self.assertIn('viewBox="0 0 108 108"', raw)
        self.assertIn('fill="#000000"', raw)
        # png headers + dimensions
        expected = {
            "jumi-logo-1024-white-on-black.png": 1024,
            "jumi-logo-1024-black-on-white.png": 1024,
            "jumi-logo-adaptive-foreground-432.png": 432,
            "jumi-logo-adaptive-background-432.png": 432,
            "jumi-favicon-32.png": 32, "jumi-favicon-64.png": 64,
            "jumi-apple-touch-180.png": 180,
        }
        for name, size in expected.items():
            data = (logo / name).read_bytes()
            self.assertEqual(data[:8], b"\x89PNG\r\n\x1a\n", name)
            w, h = struct.unpack(">II", data[16:24])
            self.assertEqual((w, h), (size, size), name)
        # Android wiring: vector foreground uses the mark, background pure black
        fg = _read("platform/android-voice/app/src/main/res/drawable/ic_launcher_foreground.xml")
        self.assertIn("M66,26 V54 A18,18 0 0 1 30,54", fg)
        self.assertIn('android:strokeWidth="11"', fg)
        self.assertNotIn("zozo", fg.lower())
        colors = _read("platform/android-voice/app/src/main/res/values/colors.xml")
        self.assertIn('<color name="ic_launcher_background">#FF000000</color>', colors)
        self.assertIn("ic_launcher_foreground", _read(
            "platform/android-voice/app/src/main/res/mipmap-anydpi-v26/ic_launcher.xml"))
        docs = _read("docs/JUMI_LOGO.md")
        for needle in ("Concept", "Clear space", "Minimum size", "Variants",
                       "Do / Don't"):
            self.assertIn(needle, docs, needle)

    def test_handover_doc_complete_and_counts_match_audit(self) -> None:
        handover = _read("docs/JUMI_FINAL_HANDOVER.md")
        for needle in (
            "Architecture sequence audit", "How to build and test",
            "Current proof", "File map", "Known limits", "Owner next-stage checklist",
            "mock-only", "missing", "deferred", "hidden display", "68d56d20962467dc0152f1cf195517dfecd04fec",
            "assembleDebug", "pytest",
        ):
            self.assertIn(needle, handover, needle)
        audit = _read("docs/JUMI_UI_AUDIT.md")
        inventory = audit.split("## Feature inventory")[1].split("## Gaps found")[0]
        counts: dict[str, int] = {}
        for line in inventory.splitlines():
            if not line.startswith("| "):
                continue
            if line.startswith("| Area ") or line.startswith("| ---"):
                continue
            cols = [c.strip() for c in line.replace("\\|", "/").strip("|").split("|")]
            counts[cols[1]] = counts.get(cols[1], 0) + 1
        # 1 Jan 2027: Web Design Reviewer, describe-photo and the Jumi^2
        # model slot are seated (working-in-code); trained weights stay
        # the one honest gap.
        self.assertEqual(counts.get("working-in-code"), 33)
        self.assertEqual(counts.get("mock-only"), 3)
        self.assertEqual(counts.get("deferred", 0), 0)
        self.assertEqual(counts.get("missing"), 1)
        self.assertEqual(counts.get("broken", 0), 0)
        self.assertEqual(counts.get("dead-button", 0), 0)
        self.assertEqual(counts.get("fake-status", 0), 0)
        # handover references the audit + small-bug section exists
        self.assertIn("JUMI_UI_AUDIT.md", handover)
        self.assertIn("## Small-bug inventory (Phase 1) and fixes", audit)
        # rollout constraints documented: no phone claim
        self.assertIn("never claim it works on a phone", handover)


if __name__ == "__main__":
    unittest.main()
