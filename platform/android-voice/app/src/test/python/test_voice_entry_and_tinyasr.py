"""Coworker voice entry (tile / assistant / light PiP) + TinyASR packs tests.

Code-side and CI-only proof: no device, Pixel or phone claim, and no ASR
accuracy claim (the TinyASR native engine is not seated and the transcript
fixtures are hand-written, not ASR recordings).

Covered:
  * TinyASR packs: bn/en/hi only, pinned commit + exact size + SHA-256,
    download-on-demand only after explicit permission + confirmation,
    unverified/corrupt pack rejected with nothing partial kept, missing pack
    fail-closed, one pack active at a time, no network ASR fallback.
  * Voice entry intents: tile / assistant / PiP / app reach the voice flow
    without opening the app first; microphone-denied path stops; missing or
    unsupported pack fails closed; manifest + tile + PiP source contracts.
  * SafetyGate seated inside the existing PhoneControlGate: password field
    and secret typing hard-blocked, payment / destructive / send need
    confirmation and the confirm path works, stale-screen proof refused.
  * Transcript routing: bn, en, hi and bn/en mixed fixtures reach the
    existing plan layer unchanged; wrong/no transcript fails closed; the
    real permission gate still denies unapproved actions through the voice
    path (Orchestrator integration, Ask & Act confirmation).
  * Bridge functions for the Kotlin host (voice_entry_intent + pack calls).
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "main" / "python"))

from jumi_runtime import android_bridge as bridge  # noqa: E402
from jumi_runtime import tinyasr_packs  # noqa: E402
from jumi_runtime.jumi_hub import JumiHub  # noqa: E402
from jumi_runtime.model import Proposal  # noqa: E402
from jumi_runtime.orchestrator import Orchestrator  # noqa: E402
from jumi_runtime.phone_control import (  # noqa: E402
    ActionRisk,
    ActionType,
    PermissionState,
    PhoneControlGate,
    SafetyContext,
    TypedPlan,
    VoiceEntryIntent,
    VoiceTurnFlow,
    evaluate_action,
    evaluate_context,
    is_private_field,
    map_plan_result,
    plan_voice_entry,
    status_label,
    validate_transcript,
)
from jumi_runtime.phone_control.audit import HashChainAuditLog, verify_chain  # noqa: E402
from jumi_runtime.phone_control.bridge import PhoneControlBridge  # noqa: E402
from jumi_runtime.providers import ScriptedProvider  # noqa: E402
from jumi_runtime.tinyasr_packs import (  # noqa: E402
    PACKS,
    SUPPORTED_PACK_IDS,
    VAD_ASSET,
    PackSpec,
    TinyAsrPackStore,
    VadSpec,
    engine_status,
    require_engine,
    resolve_pack,
)

APP_DIR = Path(__file__).resolve().parents[3] / "app" if (Path(__file__).resolve().parents[3] / "app").is_dir() else Path(__file__).resolve().parents[2]
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "voice_transcripts.json"


def _repo_root() -> Path:
    for p in Path(__file__).resolve().parents:
        if (p / "THIRD_PARTY_NOTICES.md").exists():
            return p
    raise AssertionError("repo root")


def _android() -> Path:
    return _repo_root() / "platform/android-voice"


@contextlib.contextmanager
def _small_pack(pack_id: str, payload: bytes, file_name: str | None = None):
    """Temporarily register a tiny verified pack AND a tiny VAD asset.

    Both use the same payload so one fake fetch serves the pack download and
    the shared Silero VAD download; nothing touches the network.
    """
    digest = hashlib.sha256(payload).hexdigest()
    spec = PackSpec(
        lang=pack_id,
        file=file_name or (pack_id + ".tzf.gz"),
        size_bytes=len(payload),
        sha256=digest,
        label=pack_id.upper(),
        pack_languages=(pack_id,),
    )
    old = PACKS.get(pack_id)
    old_vad = tinyasr_packs.VAD_ASSET
    PACKS[pack_id] = spec
    tinyasr_packs.VAD_ASSET = VadSpec(
        file="silero_vad.onnx.gz", size_bytes=len(payload), sha256=digest
    )
    try:
        yield spec
    finally:
        if old is None:
            PACKS.pop(pack_id, None)
        else:
            PACKS[pack_id] = old
        tinyasr_packs.VAD_ASSET = old_vad


# ---------------------------------------------------------------------------
# TinyASR packs
# ---------------------------------------------------------------------------


class TestTinyAsrPackRegistry(unittest.TestCase):
    def test_exactly_three_packs_with_pinned_commit_size_and_hash(self) -> None:
        self.assertEqual(SUPPORTED_PACK_IDS, ("bn", "en", "hi"))
        self.assertEqual(set(PACKS.keys()), {"bn", "en", "hi"})
        self.assertEqual(tinyasr_packs.TINYASR_COMMIT,
                         "c2e03f26442ab2e4b9e14c3919a85eede2f86d84")
        self.assertEqual(tinyasr_packs.TINYASR_LICENSE, "Apache-2.0")
        expected = {
            "bn": ("bn.tzf.gz", 35_834_382,
                   "acf676cdf33b97072f83224a5af7af105f1a4d86d7e448b6a4afc5d387cba791"),
            "en": ("en-ru-uk.tzf.gz", 33_400_935,
                   "5215d4e6c90b9c119f1267862d83833ba5b6ea9c28c5df4ebefe4265e26f2f53"),
            "hi": ("hi-mr-ur.tzf.gz", 31_845_599,
                   "5f537351717b1770462a9d5b5c073e02a8f861b7610afcf517f7b7127cff3840"),
        }
        for pack_id, (file_name, size, sha) in expected.items():
            spec = PACKS[pack_id]
            self.assertEqual(spec.file, file_name)
            self.assertEqual(spec.size_bytes, size)
            self.assertEqual(spec.sha256, sha)
            self.assertIn(tinyasr_packs.TINYASR_COMMIT, spec.url)
            self.assertIn("dkaraush/tinyasr", spec.url)

    def test_language_selection_is_locked_to_bn_en_hi(self) -> None:
        self.assertEqual(resolve_pack("bn"), "bn")
        self.assertEqual(resolve_pack("bn-BD"), "bn")
        self.assertEqual(resolve_pack("en_US"), "en")
        self.assertEqual(resolve_pack("hi-IN"), "hi")
        for other in ("ru", "uk", "mr", "ur", "fr", "ar", "", None, "bnn"):
            self.assertIsNone(resolve_pack(other), other)

    def test_engine_is_seated_and_ready_only_with_library_and_pack(self) -> None:
        self.assertTrue(tinyasr_packs.TINYASR_ENGINE_SEATED)
        self.assertEqual(tinyasr_packs.TINYASR_WRAPPER_API, 1001)
        self.assertEqual(tinyasr_packs.TINYASR_COMMIT,
                         "c2e03f26442ab2e4b9e14c3919a85eede2f86d84")
        self.assertEqual(VAD_ASSET.file, "silero_vad.onnx.gz")
        self.assertEqual(VAD_ASSET.size_bytes, 1_936_861)
        self.assertEqual(
            VAD_ASSET.sha256,
            "4f4fd094f7d05a852d037c5c190c91fd2c0b87047f4f788da63ad7322e7fbc13",
        )
        # No pack installed yet -> seated but not ready, honest reason.
        idle = engine_status()
        self.assertTrue(idle["seated"])
        self.assertFalse(idle["ready"])
        self.assertEqual(idle["reason"], "tinyasr_pack_missing")
        self.assertEqual(idle["provider"], "tinyasr")
        # Missing native library -> not ready even with a pack.
        no_lib = engine_status(pack_ready=True, native_library_present=False)
        self.assertFalse(no_lib["ready"])
        self.assertEqual(no_lib["reason"], "tinyasr_native_library_missing")
        # Pack + library -> ready (not tinyasr_engine_unavailable).
        ready = engine_status(pack_ready=True, native_library_present=True)
        self.assertTrue(ready["ready"])
        self.assertEqual(ready["reason"], "ok")
        self.assertEqual(ready["provider"], "tinyasr")
        self.assertTrue(require_engine(pack_ready=True, native_library_present=True)["ok"])
        self.assertFalse(require_engine(pack_ready=False)["ok"])
        self.assertEqual(require_engine(pack_ready=False)["reason"], "tinyasr_pack_missing")
        self.assertEqual(
            require_engine(pack_ready=True, native_library_present=False)["reason"],
            "tinyasr_native_library_missing",
        )


class TestTinyAsrPackStore(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "packs"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_download_requires_permission_and_confirmation_and_fetches_nothing(self) -> None:
        calls: list[tuple[str, int]] = []

        def fake_fetch(url: str, max_bytes: int) -> bytes:
            calls.append((url, max_bytes))
            return b"should-not-be-fetched"

        payload = b"TZF-PACK-BYTES"
        with _small_pack("bn", payload):
            store = TinyAsrPackStore(self.root)
            for perm, conf in ((False, False), (True, False), (False, True)):
                res = store.download("bn", permission_granted=perm, user_confirmed=conf,
                                     fetch=fake_fetch)
                self.assertFalse(res["ok"])
                self.assertEqual(res["reason"], "download_permission_required")
                self.assertFalse(res["fetched"])
            # install_bytes is gated the same way
            res = store.install_bytes("bn", payload, permission_granted=True, user_confirmed=False)
            self.assertFalse(res["ok"])
            self.assertEqual(res["reason"], "download_permission_required")
        self.assertEqual(calls, [])
        self.assertFalse(self.root.exists())

    def test_unlisted_pack_id_refused_even_with_consent(self) -> None:
        store = TinyAsrPackStore(self.root)
        res = store.download("ru", permission_granted=True, user_confirmed=True,
                             fetch=lambda url, cap: b"x")
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "language_pack_not_allowed")
        self.assertFalse(store.download("ja", permission_granted=True,
                                        user_confirmed=True)["ok"])
        self.assertEqual(store.load("ru")["reason"], "language_pack_not_allowed")

    def test_verified_download_installs_and_loads_one_pack_at_a_time(self) -> None:
        payload = b"VERIFIED-PACK-AND-VAD-DATA"
        with _small_pack("bn", payload), _small_pack("en", payload):
            store = TinyAsrPackStore(self.root)
            fetched: list[str] = []

            def fake_fetch(url: str, cap: int) -> bytes:
                fetched.append(url)
                return payload

            res = store.download("bn", permission_granted=True, user_confirmed=True,
                                 fetch=fake_fetch)
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["sha256"], hashlib.sha256(payload).hexdigest())
            self.assertEqual(store.state("bn"), "verified")
            # pack + shared Silero VAD were both fetched and verified
            self.assertEqual(len(fetched), 2)
            self.assertTrue(any("bn.tzf.gz" in u for u in fetched))
            self.assertTrue(any("silero_vad.onnx.gz" in u for u in fetched))
            self.assertEqual(store.vad_state(), "verified")
            loaded = store.load("bn")
            self.assertTrue(loaded["ok"])
            self.assertEqual(store.active, "bn")
            self.assertTrue(loaded["vad_path"].endswith("silero_vad.onnx.gz"))
            # second download of the same verified pack is reused, not refetched
            again = store.download("bn", permission_granted=True, user_confirmed=True,
                                   fetch=fake_fetch)
            self.assertEqual(again["reason"], "already_installed")
            self.assertEqual(len(fetched), 2)

            res_en = store.download("en", permission_granted=True, user_confirmed=True,
                                    fetch=fake_fetch)
            self.assertTrue(res_en["ok"], res_en)
            # VAD is shared and already verified: only the en pack is fetched
            self.assertEqual(len(fetched), 3)
            loaded_en = store.load("en")
            self.assertTrue(loaded_en["ok"])
            self.assertTrue(loaded_en["only_one_active"])
            self.assertEqual(store.active, "en")
            status = store.status()
            self.assertEqual(status["installed"], ["bn", "en"])
            self.assertEqual(status["active"], "en")
            self.assertEqual(status["vad"]["state"], "verified")
            self.assertTrue(status["engine"]["seated"])
            self.assertTrue(status["engine"]["ready"])
            self.assertEqual(status["engine"]["reason"], "ok")

    def test_corrupt_and_truncated_download_keeps_nothing(self) -> None:
        payload = b"REAL-PACK-BYTES-123"
        with _small_pack("bn", payload):
            store = TinyAsrPackStore(self.root)
            corrupt = store.download(
                "bn", permission_granted=True, user_confirmed=True,
                fetch=lambda url, cap: b"TAMPERED-PACK-BYTES"[: len(payload)],
            )
            self.assertFalse(corrupt["ok"])
            self.assertEqual(corrupt["reason"], "pack_hash_mismatch")
            self.assertFalse(corrupt["installed"])
            self.assertFalse(self.root.exists() and any(self.root.iterdir()))
            truncated = store.download(
                "bn", permission_granted=True, user_confirmed=True,
                fetch=lambda url, cap: payload[:-2],
            )
            self.assertFalse(truncated["ok"])
            self.assertEqual(truncated["reason"], "pack_size_mismatch")
            self.assertFalse(self.root.exists() and any(self.root.iterdir()))
            self.assertEqual(store.load("bn")["reason"], "pack_missing")

    def test_corrupt_installed_pack_is_removed_and_fails_closed(self) -> None:
        payload = b"CORRUPT-ME-LATER"
        with _small_pack("hi", payload, file_name="hi-mr-ur.tzf.gz"):
            store = TinyAsrPackStore(self.root)
            ok = store.download("hi", permission_granted=True, user_confirmed=True,
                                fetch=lambda url, cap: payload)
            self.assertTrue(ok["ok"])
            target = self.root / "hi-mr-ur.tzf.gz"
            target.write_bytes(b"x" * len(payload))
            loaded = store.load("hi")
            self.assertFalse(loaded["ok"])
            self.assertEqual(loaded["reason"], "pack_hash_mismatch")
            self.assertIn("next_step", loaded)
            self.assertFalse(target.exists())
            self.assertEqual(store.load("hi")["reason"], "pack_missing")

    def test_missing_pack_fails_closed_with_exact_next_step(self) -> None:
        store = TinyAsrPackStore(self.root)
        loaded = store.load("bn")
        self.assertFalse(loaded["ok"])
        self.assertEqual(loaded["reason"], "pack_missing")
        self.assertIn("Bengali", loaded["next_step"])
        status = store.status()
        self.assertFalse(status["bundled_in_apk"])
        self.assertFalse(status["network_asr_fallback"])
        self.assertFalse(status["cloud_speech"])
        self.assertTrue(status["one_pack_active_at_a_time"])
        self.assertEqual(status["installed"], [])
        self.assertEqual(status["vad"]["state"], "missing")
        self.assertTrue(status["engine"]["seated"])
        self.assertFalse(status["engine"]["ready"])
        self.assertEqual(status["engine"]["reason"], "tinyasr_pack_missing")
        self.assertEqual([p["size_bytes"] for p in
                          (status["packs"][k] for k in SUPPORTED_PACK_IDS)],
                         [35_834_382, 33_400_935, 31_845_599])

    def test_remove_clears_active_pack(self) -> None:
        payload = b"REMOVE-ME"
        with _small_pack("bn", payload):
            store = TinyAsrPackStore(self.root)
            store.download("bn", permission_granted=True, user_confirmed=True,
                           fetch=lambda url, cap: payload)
            self.assertTrue(store.load("bn")["ok"])
            res = store.remove("bn")
            self.assertTrue(res["ok"])
            self.assertEqual(store.active, "")
            self.assertEqual(store.state("bn"), "missing")


# ---------------------------------------------------------------------------
# Voice entry intentions + source contracts
# ---------------------------------------------------------------------------


class TestVoiceEntryIntent(unittest.TestCase):
    def test_tile_assistant_pip_start_voice_without_app_open(self) -> None:
        for source, pipeline, ui in (
            ("tile", "tile_foreground_mic", "JumiVoiceEntryActivity"),
            ("assistant", "assistant_session", "assistant_session"),
            ("pip", "pip_foreground_mic", "JumiVoiceEntryActivity"),
        ):
            plan = plan_voice_entry(VoiceEntryIntent(
                source=source, record_audio_granted=True, asr_pack_ready=True))
            self.assertTrue(plan["ok"], source)
            self.assertTrue(plan["allowed"], source)
            self.assertTrue(plan["starts_voice_flow"], source)
            self.assertTrue(plan["starts_mic"], source)
            self.assertFalse(plan["needs_app_open"], source)
            self.assertEqual(plan["pipeline"], pipeline, source)
            self.assertEqual(plan["entry_ui"], ui, source)
            self.assertEqual(plan["pack_id"], "bn")

    def test_app_entry_still_uses_foreground_rule(self) -> None:
        ok = plan_voice_entry(VoiceEntryIntent(
            source="app", record_audio_granted=True, app_in_foreground=True,
            asr_pack_ready=True))
        self.assertTrue(ok["allowed"])
        self.assertTrue(ok["needs_app_open"])
        self.assertEqual(ok["pipeline"], "foreground_session")
        bg = plan_voice_entry(VoiceEntryIntent(
            source="app", record_audio_granted=True, app_in_foreground=False,
            asr_pack_ready=True))
        self.assertFalse(bg["allowed"])
        self.assertFalse(bg["starts_mic"])
        self.assertEqual(bg["reason"], "android_blocks_background_mic")

    def test_permission_denied_stops_honestly(self) -> None:
        for source in ("tile", "assistant", "pip", "app"):
            plan = plan_voice_entry(VoiceEntryIntent(
                source=source, record_audio_granted=False, asr_pack_ready=True,
                app_in_foreground=True))
            self.assertFalse(plan["allowed"], source)
            self.assertFalse(plan["starts_mic"], source)
            self.assertFalse(plan["starts_voice_flow"], source)
            self.assertEqual(plan["reason"], "record_audio_permission_missing")
            self.assertIn("Microphone permission", plan["user_explanation"])

    def test_missing_or_unsupported_pack_fails_closed(self) -> None:
        missing = plan_voice_entry(VoiceEntryIntent(
            source="tile", record_audio_granted=True, asr_pack_ready=False))
        self.assertFalse(missing["allowed"])
        self.assertFalse(missing["starts_mic"])
        self.assertEqual(missing["reason"], "asr_pack_unavailable")
        self.assertIn("Download", missing["user_explanation"])
        for bad in ("ru", "fr", "", "bnn"):
            plan = plan_voice_entry(VoiceEntryIntent(
                source="tile", record_audio_granted=True, asr_pack_ready=True,
                asr_pack_id=bad))
            self.assertFalse(plan["allowed"], bad)
            self.assertEqual(plan["reason"], "language_pack_not_allowed", bad)

    def test_blocked_tile_and_unknown_source_fail_closed(self) -> None:
        blocked = plan_voice_entry(VoiceEntryIntent(
            source="tile", record_audio_granted=True, tile_start_allowed=False,
            asr_pack_ready=True))
        self.assertFalse(blocked["allowed"])
        self.assertEqual(blocked["reason"], "tile_start_blocked")
        unknown = plan_voice_entry(VoiceEntryIntent(
            source="widget", record_audio_granted=True, asr_pack_ready=True))
        self.assertFalse(unknown["allowed"])
        self.assertEqual(unknown["reason"], "unknown_entry_source")

    def test_tile_and_pip_source_contracts(self) -> None:
        manifest = (_android() / "app/src/main/AndroidManifest.xml").read_text(encoding="utf-8")
        self.assertIn('android:name=".JumiTileService"', manifest)
        self.assertIn("android.permission.BIND_QUICK_SETTINGS_TILE", manifest)
        self.assertIn("android.service.quicksettings.action.QS_TILE", manifest)
        self.assertIn('android:name=".JumiVoiceEntryActivity"', manifest)
        self.assertIn('android:supportsPictureInPicture="true"', manifest)
        self.assertNotIn("FOREGROUND_SERVICE_SPECIAL_USE", manifest)
        java = _android() / "app/src/main/java/dev/jumi/voice"
        tile = (java / "JumiTileService.kt").read_text(encoding="utf-8")
        self.assertIn("JumiVoiceEntry.requestFromTile", tile)
        self.assertNotIn("MainActivity", tile)
        launcher = (java / "JumiVoiceEntry.kt").read_text(encoding="utf-8")
        self.assertIn("JumiVoiceInteractionService.requestSession", launcher)
        self.assertIn("JumiVoiceEntryActivity", launcher)
        self.assertNotIn("MainActivity", launcher)
        entry = (java / "JumiVoiceEntryActivity.kt").read_text(encoding="utf-8")
        self.assertIn("enterPictureInPictureMode", entry)
        self.assertIn("JumiVoiceEntry.hasMicrophonePermission", entry)
        self.assertIn("coreBridge.handle", entry)
        self.assertIn("coreBridge.confirm", entry)
        self.assertIn("voice_entry_confirm", entry)
        self.assertNotIn("MainActivity", entry)
        policy = (java / "voiceentry/JumiVoiceEntryPolicy.kt").read_text(encoding="utf-8")
        self.assertIn('listOf("bn", "en", "hi")', policy)


# ---------------------------------------------------------------------------
# SafetyGate inside the existing permission gate
# ---------------------------------------------------------------------------


class TestSafetyGate(unittest.TestCase):
    def test_private_fields_are_hard_blocked(self) -> None:
        self.assertTrue(is_private_field(is_password=True))
        self.assertTrue(is_private_field(field_labels=("Confirm password",)))
        self.assertTrue(is_private_field(field_labels=("পাসওয়ার্ড লিখুন",)))
        self.assertTrue(is_private_field(resource_name="edit_text_pin"))
        self.assertFalse(is_private_field(field_labels=("Search",)))
        v = evaluate_action(action="type_text", is_password_field=True,
                            text_to_type="hunter2")
        self.assertFalse(v.allowed)
        self.assertTrue(v.blocked_hard)
        self.assertFalse(v.requires_confirmation)
        self.assertEqual(v.rule, "private_field")
        v2 = evaluate_action(action="read_screen", field_labels=("OTP code",))
        self.assertTrue(v2.blocked_hard)
        self.assertEqual(v2.rule, "private_field")
        # Confirmed does NOT unlock a password field.
        v3 = evaluate_action(action="type_text", is_password_field=True, confirmed=True)
        self.assertFalse(v3.allowed)
        self.assertTrue(v3.blocked_hard)

    def test_secret_typing_is_hard_blocked(self) -> None:
        v = evaluate_action(action="type_text", text_to_type="my password is 1234")
        self.assertFalse(v.allowed)
        self.assertTrue(v.blocked_hard)
        self.assertEqual(v.rule, "secret_typing")

    def test_payment_destructive_send_need_confirm_and_confirm_works(self) -> None:
        cases = [
            ("Pay 500 taka for the order", "payment"),
            ("Delete all chats permanently", "destructive"),
        ]
        for label, rule in cases:
            v = evaluate_action(action="tap", target_label=label)
            self.assertFalse(v.allowed, label)
            self.assertTrue(v.requires_confirmation, label)
            self.assertFalse(v.blocked_hard, label)
            self.assertEqual(v.rule, rule)
            self.assertTrue(v.confirm_prompt)
            ok = evaluate_action(action="tap", target_label=label, confirmed=True)
            self.assertTrue(ok.allowed, label)
            self.assertFalse(ok.requires_confirmation, label)
            self.assertEqual(ok.rule, rule + "_confirmed")
        send = evaluate_action(action="tap", target_label="Send message to Rahim")
        self.assertTrue(send.requires_confirmation)
        self.assertEqual(send.rule, "send")
        self.assertTrue(evaluate_action(action="tap", target_label="Send message to Rahim",
                                        confirmed=True).allowed)

    def test_stale_screen_proof_blocks(self) -> None:
        fresh = evaluate_action(
            action="tap", target_label="Save", screen_fingerprint="abc",
            expected_screen_fingerprint="abc")
        self.assertTrue(fresh.allowed)
        stale = evaluate_action(
            action="tap", target_label="Save", screen_fingerprint="different",
            expected_screen_fingerprint="abc")
        self.assertFalse(stale.allowed)
        self.assertTrue(stale.blocked_hard)
        self.assertEqual(stale.rule, "stale_screen")
        missing = evaluate_action(
            action="tap", target_label="Save", screen_fingerprint="",
            expected_screen_fingerprint="abc")
        self.assertEqual(missing.rule, "stale_screen")

    def _gate(self, tmp: Path) -> tuple[PhoneControlGate, PermissionState]:
        audit = HashChainAuditLog(tmp / "audit.jsonl", app_private_root=tmp)
        perms = PermissionState(accessibility_enabled=True)
        return PhoneControlGate(audit), perms

    def test_gate_blocks_without_confirm_and_confirm_path_executes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            gate, perms = self._gate(tmp_path)
            plan = TypedPlan(
                action_type=ActionType.ACCESSIBILITY_TAP,
                target_package="com.example.shop",
                reason="Tap pay button",
                risk=ActionRisk.HIGH,
                expected_postcondition="paid",
            )
            calls = {"n": 0}

            def executor(_p: TypedPlan) -> dict:
                calls["n"] += 1
                return {"tapped": True}

            def verifier(_p: TypedPlan, result: dict) -> tuple[bool, str]:
                return bool(result.get("tapped")), "tapped"

            blocked = gate.execute_plan(
                plan=plan, permissions=perms, executor=executor, verifier=verifier,
                safety_context=SafetyContext(action="tap", target_label="Pay 500 taka"),
            )
            self.assertFalse(blocked.allowed)
            self.assertFalse(blocked.executed)
            self.assertEqual(blocked.status, "needs_confirmation")
            self.assertEqual(blocked.detail, "payment")
            self.assertEqual(calls["n"], 0)
            self.assertTrue(blocked.result["requires_confirmation"])

            confirmed = gate.execute_plan(
                plan=plan, permissions=perms, executor=executor, verifier=verifier,
                safety_context=SafetyContext(action="tap", target_label="Pay 500 taka",
                                             confirmed=True),
            )
            self.assertTrue(confirmed.allowed)
            self.assertTrue(confirmed.executed)
            self.assertTrue(confirmed.verified)
            self.assertEqual(calls["n"], 1)
            self.assertTrue(verify_chain(tmp_path / "audit.jsonl")[0])

    def test_gate_hard_blocks_password_field_and_never_executes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            gate, perms = self._gate(tmp_path)
            plan = TypedPlan(
                action_type=ActionType.ACCESSIBILITY_TEXT_INPUT,
                target_package="com.example.bank",
                reason="Type into field",
                risk=ActionRisk.HIGH,
                expected_postcondition="typed",
            )
            calls = {"n": 0}

            def executor(_p: TypedPlan) -> dict:
                calls["n"] += 1
                return {"typed": True}

            verdict = evaluate_context(
                SafetyContext(action="type_text", field_labels=("Password",),
                              text_to_type="secret", confirmed=True))
            self.assertTrue(verdict.blocked_hard)
            denied = gate.execute_plan(
                plan=plan, permissions=perms, executor=executor,
                verifier=lambda _p, _r: (True, "ok"),
                safety_context=SafetyContext(action="type_text",
                                             field_labels=("Password",),
                                             text_to_type="secret", confirmed=True),
            )
            self.assertFalse(denied.allowed)
            self.assertFalse(denied.executed)
            self.assertEqual(denied.status, "denied_safety_gate")
            self.assertEqual(denied.detail, "private_field")
            self.assertEqual(calls["n"], 0)

    def test_existing_permission_gate_still_denies_unapproved(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            gate, _ = self._gate(tmp_path)
            default_perms = PermissionState()  # accessibility disabled by default
            plan = TypedPlan(
                action_type=ActionType.ACCESSIBILITY_TAP,
                target_package="com.example.notes",
                reason="Tap save",
                risk=ActionRisk.MEDIUM,
                expected_postcondition="saved",
            )
            called = {"n": 0}
            denied = gate.execute_plan(
                plan=plan, permissions=default_perms,
                executor=lambda _p: called.__setitem__("n", called["n"] + 1) or {},
                verifier=lambda _p, _r: (True, "ok"),
                safety_context=SafetyContext(action="tap", target_label="Save",
                                             confirmed=True),
            )
            self.assertFalse(denied.allowed)
            self.assertEqual(denied.status, "denied_permission")
            self.assertEqual(denied.detail, "accessibility_service_disabled_enable_in_settings")
            self.assertEqual(called["n"], 0)


# ---------------------------------------------------------------------------
# Transcript routing + real permission gate integration
# ---------------------------------------------------------------------------


@contextlib.contextmanager
def _verified_store(tmp: Path, pack_id: str):
    """A store with one tiny verified pack, patched for the whole block.

    The tiny payload is identical for every language so nested `_small_pack`
    patches keep one shared VAD spec (same size + SHA-256).
    """
    payload = b"PACK-AND-VAD-FIXTURE"
    with _small_pack(pack_id, payload):
        store = TinyAsrPackStore(tmp / "packs")
        res = store.download(pack_id, permission_granted=True, user_confirmed=True,
                             fetch=lambda url, cap: payload)
        assert res["ok"], res
        yield store


class TestVoiceTranscriptRouting(unittest.TestCase):
    def test_recorded_shape_fixtures_reach_plan_layer_unchanged(self) -> None:
        data = json.loads(FIXTURES.read_text(encoding="utf-8"))
        self.assertIn("NOT ASR recordings", data["note"])
        fixtures = data["fixtures"]
        kinds = {f["kind"] for f in fixtures}
        self.assertEqual(kinds, {"bn", "en", "hi", "bn_en_mixed"})
        pure = [f for f in fixtures if f["kind"] != "bn_en_mixed"]
        mixed = [f for f in fixtures if f["kind"] == "bn_en_mixed"]
        self.assertEqual(len(pure), 3)
        self.assertEqual(len(mixed), 1)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            with contextlib.ExitStack() as stack:
                stores: dict[str, TinyAsrPackStore] = {}
                for lang in ("bn", "en", "hi"):
                    store = stack.enter_context(_verified_store(tmp_path / lang, lang))
                    stores[lang] = store
                for fixture in fixtures:
                    lang = fixture["language"]
                    seen: list[str] = []

                    def plan_handler(text: str, seen=seen) -> dict:
                        seen.append(text)
                        return {"status": "succeeded", "verified": True,
                                "spoken": "Done.", "tool": "fast_note"}

                    flow = VoiceTurnFlow(packs=stores[lang], plan_handler=plan_handler)
                    res = flow.handle_transcript(fixture["text"], language=lang)
                    self.assertTrue(res["ok"], fixture["id"])
                    self.assertEqual(res["status"], "done", fixture["id"])
                    self.assertTrue(res["verified"], fixture["id"])
                    self.assertEqual(res["status_label"], "Done (verified)")
                    self.assertEqual(res["pack_id"], lang)
                    # Raw transcript reaches the plan layer exactly as recognised.
                    self.assertEqual(seen, [" ".join(fixture["text"].split())],
                                     fixture["id"])
                    self.assertEqual(res["transcript"], seen[0])

    def test_wrong_or_empty_transcript_fails_closed_without_plan(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with _verified_store(Path(tmp), "bn") as store:
                called: list[str] = []
                flow = VoiceTurnFlow(
                    packs=store,
                    plan_handler=lambda t: called.append(t) or {"status": "succeeded",
                                                                 "verified": True},
                )
                for raw, reason in (("", "transcript_empty"), ("   ", "transcript_empty"),
                                    ("... ???", "transcript_unusable"),
                                    (None, "transcript_missing"),
                                    ("x" * 501, "transcript_too_long")):
                    res = flow.handle_transcript(raw, language="bn")
                    self.assertFalse(res["ok"], raw)
                    self.assertEqual(res["status"], "not_done")
                    self.assertEqual(res["reason"], reason, raw)
                    self.assertFalse(res["verified"])
                    self.assertEqual(res["status_label"], "Not done")
                    self.assertIsNone(res["pending_token"])
                self.assertEqual(called, [])
            self.assertEqual(validate_transcript("  hello   world ")[0], "hello world")

    def test_missing_or_corrupt_pack_fails_closed_without_plan(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            called: list[str] = []
            store = TinyAsrPackStore(tmp_path / "packs")
            flow = VoiceTurnFlow(
                packs=store,
                plan_handler=lambda t: called.append(t) or {"status": "succeeded",
                                                             "verified": True},
            )
            missing = flow.handle_transcript("hello jumi", language="en")
            self.assertFalse(missing["ok"])
            self.assertEqual(missing["status"], "not_done")
            self.assertEqual(missing["reason"], "pack_missing")
            self.assertIn("Download", missing["spoken"])
            self.assertTrue(missing["next_step"])

            payload = b"EN-PACK"
            with _small_pack("en", payload):
                store.download("en", permission_granted=True, user_confirmed=True,
                               fetch=lambda url, cap: payload)
                (tmp_path / "packs" / "en.tzf.gz").write_bytes(b"X" * len(payload))
                corrupt = flow.handle_transcript("hello jumi", language="en")
                self.assertFalse(corrupt["ok"])
                self.assertEqual(corrupt["reason"], "pack_hash_mismatch")
                self.assertFalse((tmp_path / "packs" / "en.tzf.gz").exists())
            self.assertEqual(called, [])
            unsupported = flow.handle_transcript("bonjour jumi", language="fr")
            self.assertFalse(unsupported["ok"])
            self.assertEqual(unsupported["reason"], "language_pack_not_allowed")

    def test_unverified_success_is_not_claimed_done(self) -> None:
        mapped = map_plan_result({"status": "succeeded", "spoken": "Saved",
                                  "verified": False, "tool": "send_note"})
        self.assertFalse(mapped["ok"])
        self.assertEqual(mapped["status"], "not_done")
        self.assertEqual(mapped["reason"], "unverified_result")
        self.assertEqual(mapped["status_label"], "Not done")
        self.assertEqual(status_label("done", True), "Done (verified)")
        self.assertEqual(status_label("done", False), "Not done")

    def test_voice_path_uses_real_orchestrator_gate_and_ask_act_confirm(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with _verified_store(Path(tmp), "bn") as store:
                orch = Orchestrator(provider=ScriptedProvider([
                    Proposal(kind="tool", tool="send_note", args={"text": "kal 5pm meeting"}),
                    Proposal(kind="tool", tool="send_note", args={"text": "kal 5pm meeting"}),
                    Proposal(kind="answer", answer="Saved the note."),
                ]))
                flow = VoiceTurnFlow(
                    packs=store,
                    plan_handler=lambda text: orch.handle(text).as_dict(),
                    confirm_handler=lambda token: orch.confirm(token).as_dict(),
                    decline_handler=lambda token: orch.decline(token).as_dict(),
                )
                first = flow.handle_transcript("kal 5pm meeting note koro", language="bn")
                self.assertTrue(first["ok"])
                self.assertEqual(first["status"], "needs_confirmation")
                self.assertFalse(first["verified"])
                self.assertEqual(first["status_label"], "Needs confirmation")
                token = first["pending_token"]
                self.assertTrue(token)

                # decline path executes nothing
                declined = flow.handle_confirmation(token, confirmed=False)
                self.assertEqual(declined["status"], "cancelled")
                self.assertFalse(declined["verified"])

                # fresh confirm path produces verified done
                second = flow.handle_transcript("kal 5pm meeting note koro", language="bn")
                token2 = second["pending_token"]
                self.assertTrue(token2)
                done = flow.handle_confirmation(token2, confirmed=True)
                self.assertTrue(done["ok"], done)
                self.assertEqual(done["status"], "done")
                self.assertTrue(done["verified"])
                self.assertEqual(done["tool"], "send_note")

                # an action the gate refuses never becomes done
                denied_orch = Orchestrator(provider=ScriptedProvider([
                    Proposal(kind="tool", tool="hacked_tool", args={}),
                ]))
                denied_flow = VoiceTurnFlow(
                    packs=store,
                    plan_handler=lambda text: denied_orch.handle(text).as_dict(),
                )
                denied = denied_flow.handle_transcript("do the bad thing", language="bn")
                self.assertFalse(denied["ok"])
                self.assertEqual(denied["status"], "not_done")
                self.assertEqual(denied["reason"], "blocked")
                self.assertEqual(denied["status_label"], "Not done")

    def test_bridge_voice_and_pack_functions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            hub = JumiHub(tmp_path / "hub")
            old = bridge._HUB
            bridge._HUB = hub
            try:
                status = bridge.tinyasr_pack_status()
                self.assertTrue(status["ok"])
                self.assertEqual(status["supported"], "bn,en,hi")
                self.assertEqual(status["installed"], "")
                self.assertTrue(status["engine_seated"])
                self.assertFalse(status["engine_ready"])
                self.assertEqual(status["engine_provider"], "tinyasr")
                self.assertEqual(status["engine_reason"], "tinyasr_pack_missing")
                self.assertEqual(status["vad_state"], "missing")
                self.assertFalse(status["network_asr_fallback"])
                self.assertFalse(status["cloud_speech"])
                packs = json.loads(status["packs_json"])
                self.assertEqual([p["id"] for p in packs], ["bn", "en", "hi"])
                self.assertEqual([p["size_bytes"] for p in packs],
                                 [35_834_382, 33_400_935, 31_845_599])

                # no pack installed -> entry denied fail-closed
                res = bridge.voice_entry_intent("tile", True, asr_pack_id="bn")
                self.assertFalse(res["allowed"])
                self.assertFalse(res["starts_mic"])
                self.assertEqual(res["reason"], "asr_pack_unavailable")

                # download without permission/confirm never fetches
                dl = bridge.tinyasr_pack_download("bn", False, False)
                self.assertFalse(dl["ok"])
                self.assertEqual(dl["reason"], "download_permission_required")

                payload = b"BRIDGE-BN-PACK"
                with _small_pack("bn", payload):
                    ok = hub.voice_packs.download(
                        "bn", permission_granted=True, user_confirmed=True,
                        fetch=lambda url, cap: payload)
                    self.assertTrue(ok["ok"])
                    entry = bridge.voice_entry_intent("tile", True, asr_pack_id="bn")
                    self.assertTrue(entry["allowed"], entry)
                    self.assertEqual(entry["pipeline"], "tile_foreground_mic")
                    self.assertFalse(entry["needs_app_open"])
                    self.assertEqual(entry["entry_ui"], "JumiVoiceEntryActivity")
                    denied = bridge.voice_entry_intent("tile", False, asr_pack_id="bn")
                    self.assertFalse(denied["allowed"])
                    self.assertEqual(denied["reason"], "record_audio_permission_missing")
                    ready_status = bridge.tinyasr_pack_status()
                    self.assertEqual(ready_status["installed"], "bn")
                    self.assertTrue(ready_status["engine_ready"])
                    self.assertEqual(ready_status["engine_reason"], "ok")
                    self.assertEqual(ready_status["vad_state"], "verified")
                    no_lib = bridge.tinyasr_pack_status(False)
                    self.assertFalse(no_lib["engine_ready"])
                    self.assertEqual(no_lib["engine_reason"],
                                     "tinyasr_native_library_missing")
                    verified = bridge.tinyasr_pack_verify("bn")
                    self.assertTrue(verified["ok"])
            finally:
                bridge._HUB = old


if __name__ == "__main__":
    unittest.main()
