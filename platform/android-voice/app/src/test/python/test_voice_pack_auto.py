"""Auto-managed TinyASR voice pack tests (30 Dec 2026).

Code-side / CI proof only: no device, phone, microphone or accuracy claim.
All downloads use an injected fake transport; no test touches the network.

Covered:
  * first tile tap auto-triggers exactly one pack (+ shared VAD) with the
    bn/en/hi selection rule (device locale / selected / last -> else bn);
  * already-ready -> no download, no network, only cleanup;
  * concurrent tile taps join one job (single fetch, no duplicate);
  * exactly one active pack: language switch replaces and deletes the old
    pack and every temp file;
  * corrupt / truncated / hash-mismatch -> temp removed, previous verified
    pack stays usable, otherwise fail closed;
  * low-storage block: peak (compressed + extracted + temp + margin) checked
    before download, temp cleared, honest "voice pack er jayga nai" status;
  * offline retry with bounded backoff + persisted resume after app kill;
  * network consent taken once at first-entry setup, never per download;
  * pinned allowlist URLs only (bn/en/hi pack + Silero VAD from the pinned
    tinyasr commit), no other network call;
  * ready only when native library + verified pack + verified VAD;
  * Kotlin surfaces show "voice ready hocche..." and never start the mic
    before ready.
"""

from __future__ import annotations

import contextlib
import hashlib
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "main" / "python"))

from jumi_runtime import android_bridge as bridge  # noqa: E402
from jumi_runtime import tinyasr_packs  # noqa: E402
from jumi_runtime.jumi_hub import JumiHub  # noqa: E402
from jumi_runtime.tinyasr_packs import (  # noqa: E402
    PACKS,
    VAD_ASSET,
    PackSpec,
    TinyAsrPackStore,
    VadSpec,
)
from jumi_runtime.voice_pack_manager import (  # noqa: E402
    OFFLINE_TEXT,
    PEAK_MARGIN_BYTES,
    READY_TEXT,
    STORAGE_TEXT,
    VoicePackAutoManager,
    choose_pack_language,
)

REAL_FILES = {
    "bn": "bn.tzf.gz",
    "en": "en-ru-uk.tzf.gz",
    "hi": "hi-mr-ur.tzf.gz",
}
SMALL_PAYLOAD = b"VOICE-PACK-AUTO-FIXTURE"


@contextlib.contextmanager
def _small_assets(payload: bytes = SMALL_PAYLOAD, extracted: int = 1234):
    """Patch all three packs + VAD to tiny specs with one identical payload."""
    digest = hashlib.sha256(payload).hexdigest()
    old_packs = dict(PACKS)
    old_vad = tinyasr_packs.VAD_ASSET
    for pid in ("bn", "en", "hi"):
        PACKS[pid] = PackSpec(
            lang=pid, file=REAL_FILES[pid], size_bytes=len(payload),
            sha256=digest, label=pid.upper(), pack_languages=(pid,),
            extracted_bytes=extracted,
        )
    tinyasr_packs.VAD_ASSET = VadSpec(
        file="silero_vad.onnx.gz", size_bytes=len(payload), sha256=digest,
        extracted_bytes=257,
    )
    try:
        yield digest
    finally:
        PACKS.clear()
        PACKS.update(old_packs)
        tinyasr_packs.VAD_ASSET = old_vad


class FakeNet:
    """Deterministic fake pack transport: records URLs, can fail/corrupt/sleep."""

    def __init__(self, payload: bytes = SMALL_PAYLOAD, *, fail: Exception | None = None,
                 delay: float = 0.0) -> None:
        self.payload = payload
        self.fail = fail
        self.delay = delay
        self.corrupt_for: str | None = None
        self.truncate_for: str | None = None
        self.calls: list[str] = []
        self._lock = threading.Lock()

    def __call__(self, url: str, max_bytes: int) -> bytes:
        with self._lock:
            self.calls.append(url)
        if self.delay:
            time.sleep(self.delay)
        if self.fail is not None:
            raise self.fail
        if self.corrupt_for and self.corrupt_for in url:
            return b"X" * len(self.payload)
        if self.truncate_for and self.truncate_for in url:
            return self.payload[:-1]
        return self.payload

    def count(self, needle: str) -> int:
        return sum(1 for u in self.calls if needle in u)


class _Clock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def _make(tmp: Path, net: FakeNet, *, free=lambda: 100_000_000, clock=None,
          native: bool = True, base: float = 30.0, cap: float = 1800.0,
          name: str = "state.json"):
    store = TinyAsrPackStore(tmp / "packs")
    mgr = VoicePackAutoManager(
        store, tmp / name,
        free_bytes=free,
        clock=clock or _Clock(),
        fetch=net,
        native_library_present=native,
        retry_base_seconds=base,
        retry_max_seconds=cap,
        margin_bytes=PEAK_MARGIN_BYTES,
    )
    return store, mgr


class TestAutoPackTrigger(unittest.TestCase):
    def test_first_tile_tap_fetches_exactly_one_pack_and_vad(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            net = FakeNet()
            with _small_assets():
                store, mgr = _make(tmp_path, net)
                res = mgr.trigger(first_entry_consent=True)
                self.assertTrue(res["ready"], res)
                self.assertEqual(res["status"], "ready")
                self.assertTrue(res["fetched"])
                self.assertEqual(res["pack_id"], "bn")  # default when no hint
                self.assertEqual(res["attempts"], 0)
                self.assertEqual(res["user_status"], READY_TEXT)
                self.assertTrue(res["engine_ready"])
                self.assertEqual(res["engine_reason"], "ok")
                # exactly one pack + shared VAD fetched from pinned URLs
                self.assertEqual(len(net.calls), 2)
                self.assertEqual(
                    sorted(net.calls),
                    sorted([PACKS["bn"].url, VAD_ASSET.url]),
                )
                self.assertIn("c2e03f26442ab2e4b9e14c3919a85eede2f86d84", net.calls[0])
                # one active pack on disk, others never fetched
                files = sorted(p.name for p in (tmp_path / "packs").iterdir())
                self.assertEqual(files, ["bn.tzf.gz", "silero_vad.onnx.gz"])
                self.assertEqual(store.active, "bn")
                self.assertFalse((tmp_path / "packs" / REAL_FILES["en"]).exists())
                self.assertFalse((tmp_path / "packs" / REAL_FILES["hi"]).exists())
                self.assertEqual(store.state("bn"), "verified")

    def test_already_ready_does_not_download_or_touch_network(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            net = FakeNet()
            with _small_assets():
                _store, mgr = _make(tmp_path, net)
                self.assertTrue(mgr.trigger(first_entry_consent=True)["ready"])
                calls_after_first = list(net.calls)
                again = mgr.trigger(language="bn-BD", first_entry_consent=True)
                self.assertTrue(again["ready"])
                self.assertFalse(again["fetched"])
                self.assertEqual(net.calls, calls_after_first)
                # a fresh manager with a network that would raise still stays offline-free
                class Boom:
                    calls: list[str] = []

                    def __call__(self, url, cap):
                        self.calls.append(url)
                        raise AssertionError("network must not be called when ready")

                boom = Boom()
                _store2, mgr2 = _make(tmp_path, boom, name="state2.json")
                ready = mgr2.trigger(language="bn", first_entry_consent=True)
                self.assertTrue(ready["ready"])
                self.assertFalse(ready["fetched"])
                self.assertEqual(boom.calls, [])

    def test_language_selection_rule(self) -> None:
        self.assertEqual(choose_pack_language(requested="en-US"), "en")
        self.assertEqual(choose_pack_language(requested="hi_IN"), "hi")
        self.assertEqual(choose_pack_language(requested="fr", device_locale="hi-IN"), "hi")
        self.assertEqual(choose_pack_language(requested="fr", device_locale="de-DE",
                                              last_language="en"), "en")
        self.assertEqual(choose_pack_language(requested="", device_locale="",
                                              last_language=""), "bn")
        self.assertEqual(choose_pack_language(requested="ru", device_locale="ur"), "bn")

    def test_consent_taken_once_at_first_entry_not_per_download(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            net = FakeNet()
            with _small_assets():
                _store, mgr = _make(tmp_path, net)
                no = mgr.trigger(language="bn")
                self.assertFalse(no["ready"])
                self.assertEqual(no["status"], "needs_consent")
                self.assertEqual(no["reason"], "network_consent_missing")
                self.assertEqual(net.calls, [])
                self.assertFalse((tmp_path / "packs").exists())

                first = mgr.trigger(language="bn", first_entry_consent=True)
                self.assertTrue(first["ready"])
                self.assertTrue(first["fetched"])
                # consent persisted: a later language switch needs no new consent
                net.payload = SMALL_PAYLOAD
                switch = mgr.trigger(language="hi")
                self.assertTrue(switch["ready"])
                self.assertTrue(switch["fetched"])
                self.assertEqual(switch["pack_id"], "hi")
                # a new manager instance reads the persisted consent too
                new_mgr = _make(tmp_path, net, name="state2.json")[1]
                later = new_mgr.trigger(language="hi")
                self.assertTrue(later["ready"])

    def test_native_library_missing_fails_closed_without_fetch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            net = FakeNet()
            with _small_assets():
                _store, mgr = _make(tmp_path, net, native=False)
                res = mgr.trigger(first_entry_consent=True)
                self.assertFalse(res["ready"])
                self.assertEqual(res["status"], "unavailable")
                self.assertEqual(res["reason"], "tinyasr_native_library_missing")
                self.assertFalse(res["engine_ready"])
                self.assertEqual(net.calls, [])
                self.assertFalse((tmp_path / "packs").exists())


class TestOneActivePackAndCleanup(unittest.TestCase):
    def test_language_switch_replaces_and_deletes_old_pack(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            net = FakeNet()
            with _small_assets():
                store, mgr = _make(tmp_path, net)
                self.assertTrue(mgr.trigger(language="en-US",
                                            first_entry_consent=True)["ready"])
                self.assertTrue((tmp_path / "packs" / REAL_FILES["en"]).exists())
                switched = mgr.trigger(device_locale="hi-IN")
                self.assertTrue(switched["ready"], switched)
                self.assertEqual(switched["pack_id"], "hi")
                self.assertIn("en", switched.get("removed_other_packs", []))
                # old pack deleted, only the new pack + shared VAD remain
                files = sorted(p.name for p in (tmp_path / "packs").iterdir())
                self.assertEqual(files, [REAL_FILES["hi"], "silero_vad.onnx.gz"])
                self.assertEqual(store.active, "hi")
                self.assertEqual(store.state("en"), "missing")
                self.assertEqual(store.state("hi"), "verified")
                # hi download reused the shared VAD (only the hi pack fetched)
                self.assertEqual(net.count("hi-mr-ur.tzf.gz"), 1)
                self.assertEqual(net.count("silero_vad.onnx.gz"), 1)
                # last language persisted: unknown locale keeps the last pack
                calls = list(net.calls)
                again = mgr.trigger(device_locale="fr-FR")
                self.assertTrue(again["ready"])
                self.assertFalse(again["fetched"])
                self.assertEqual(again["pack_id"], "hi")
                self.assertEqual(net.calls, calls)

    def test_corrupt_and_truncated_failures_leave_no_temp_and_keep_previous(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            net = FakeNet()
            with _small_assets():
                store, mgr = _make(tmp_path, net)
                # no previous pack -> corrupt download fails closed
                net.corrupt_for = "bn.tzf.gz"
                bad = mgr.trigger(language="bn", first_entry_consent=True)
                self.assertFalse(bad["ready"])
                self.assertEqual(bad["status"], "failed")
                self.assertEqual(bad["reason"], "pack_hash_mismatch")
                self.assertEqual(bad["attempts"], 1)
                self.assertEqual(bad["next_retry_in"], 30)
                self.assertFalse(bad["previous_pack_usable"])
                pack_dir = tmp_path / "packs"
                leftovers = [p.name for p in pack_dir.iterdir()] if pack_dir.is_dir() else []
                self.assertEqual(leftovers, [])
                self.assertFalse(bad["engine_ready"])
                self.assertEqual(bad["engine_reason"], "tinyasr_pack_missing")

                # truncated payload -> size mismatch, nothing kept
                net.corrupt_for = None
                net.truncate_for = "hi-mr-ur.tzf.gz"
                trunc = VoicePackAutoManager(
                    store, tmp_path / "state_trunc.json",
                    free_bytes=lambda: 100_000_000, clock=_Clock(),
                    fetch=net, retry_base_seconds=10,
                ).trigger(language="hi", first_entry_consent=True)
                self.assertEqual(trunc["reason"], "pack_size_mismatch")
                self.assertFalse(trunc["ready"])

                # install a verified pack first, then a corrupt switch must keep it usable
                net.truncate_for = None
                ok = mgr.trigger(language="bn", first_entry_consent=True, now=1031.0)
                self.assertTrue(ok["ready"], ok)
                net.corrupt_for = "en-ru-uk.tzf.gz"
                failed = mgr.trigger(language="en", now=1031.0)
                self.assertFalse(failed["ready"])
                self.assertEqual(failed["reason"], "pack_hash_mismatch")
                self.assertTrue(failed["previous_pack_usable"])
                self.assertEqual(store.state("bn"), "verified")
                self.assertTrue(store.load("bn")["ok"])
                leftovers = sorted(p.name for p in pack_dir.iterdir())
                self.assertEqual(leftovers, ["bn.tzf.gz", "silero_vad.onnx.gz"])

    def test_corrupt_installed_pack_is_replaced_only_after_verify(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            net = FakeNet()
            with _small_assets():
                store, mgr = _make(tmp_path, net)
                pack_dir = tmp_path / "packs"
                pack_dir.mkdir(parents=True, exist_ok=True)
                # same size, wrong bytes at the expected path -> corrupt state
                (pack_dir / REAL_FILES["bn"]).write_bytes(b"Z" * len(SMALL_PAYLOAD))
                self.assertEqual(store.state("bn"), "corrupt")
                net.corrupt_for = "bn.tzf.gz"
                first = mgr.trigger(language="bn", first_entry_consent=True)
                self.assertFalse(first["ready"])
                self.assertEqual(first["reason"], "pack_hash_mismatch")
                self.assertEqual(store.state("bn"), "missing")
                # retry after backoff with a good payload -> verified, then ready
                net.corrupt_for = None
                second = mgr.trigger(language="bn", now=1031.0)
                self.assertTrue(second["ready"], second)
                self.assertTrue(second["fetched"])
                self.assertTrue(second["engine_ready"])
                self.assertEqual(store.state("bn"), "verified")


class TestStorageRule(unittest.TestCase):
    def test_low_storage_blocks_download_cleans_temp_and_reports_honestly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)

            class NoNet:
                calls: list[str] = []

                def __call__(self, url, cap):
                    self.calls.append(url)
                    raise AssertionError("no download when storage is low")

            net = NoNet()
            # real registry sizes: bn gz+extracted + vad gz+extracted + margin
            required = (
                PACKS["bn"].size_bytes + PACKS["bn"].extracted_bytes
                + VAD_ASSET.size_bytes + VAD_ASSET.extracted_bytes
                + PEAK_MARGIN_BYTES
            )
            self.assertEqual(required, 84_285_138)
            pack_dir = tmp_path / "packs"
            pack_dir.mkdir(parents=True)
            stale = pack_dir / "bn.tzf.gz.part"
            stale.write_bytes(b"stale temp")
            store = TinyAsrPackStore(pack_dir)
            mgr = VoicePackAutoManager(
                store, tmp_path / "state.json",
                free_bytes=lambda: required - 1,
                clock=_Clock(),
                fetch=net,
            )
            res = mgr.trigger(language="bn", first_entry_consent=True)
            self.assertFalse(res["ready"])
            self.assertEqual(res["status"], "blocked_storage")
            self.assertEqual(res["reason"], "low_storage")
            self.assertEqual(res["user_status"], STORAGE_TEXT)
            self.assertEqual(res["user_status"], "voice pack er jayga nai")
            self.assertEqual(res["required_bytes"], required)
            self.assertEqual(res["free_bytes"], required - 1)
            self.assertFalse(res["fetched"])
            self.assertEqual(net.calls, [])
            # temp cleaned and nothing downloaded
            self.assertFalse(stale.exists())
            self.assertEqual([p.name for p in pack_dir.iterdir()], [])
            self.assertEqual(res["engine_reason"], "tinyasr_pack_missing")

    def test_exact_peak_allows_download(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            net = FakeNet()
            with _small_assets():
                required = (
                    len(SMALL_PAYLOAD) + 1234 + len(SMALL_PAYLOAD) + 257
                    + PEAK_MARGIN_BYTES
                )
                _store, mgr = _make(tmp_path, net, free=lambda: required)
                res = mgr.trigger(language="bn", first_entry_consent=True)
                self.assertTrue(res["ready"], res)
                self.assertEqual(res["required_bytes"], required)
                self.assertEqual(res["free_bytes"], required)

    def test_peak_estimate_counts_old_pack_until_replaced(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            net = FakeNet()
            with _small_assets():
                _store, mgr = _make(tmp_path, net)
                self.assertTrue(mgr.trigger(language="bn", first_entry_consent=True)["ready"])
                # switching bn -> en: en gz+extracted + old bn gz + margin (vad present)
                expected = (len(SMALL_PAYLOAD) + 1234 + len(SMALL_PAYLOAD)
                            + PEAK_MARGIN_BYTES)
                _s, mgr2 = _make(tmp_path, net, free=lambda: expected - 1, name="s2.json")
                blocked = mgr2.trigger(language="en", first_entry_consent=True)
                self.assertEqual(blocked["status"], "blocked_storage")
                self.assertEqual(blocked["required_bytes"], expected)
                self.assertEqual(blocked["free_bytes"], expected - 1)
                # previous verified bn pack stays usable
                self.assertTrue(blocked["previous_pack_usable"])


class TestRetryAndResume(unittest.TestCase):
    def test_offline_backoff_gate_and_auto_retry_after_wait(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            clock = _Clock(1000.0)
            net = FakeNet(fail=OSError("network down"))
            with _small_assets():
                _store, mgr = _make(tmp_path, net, clock=clock, base=30.0, cap=120.0)
                first = mgr.trigger(language="bn", first_entry_consent=True)
                self.assertFalse(first["ready"])
                self.assertEqual(first["status"], "offline")
                self.assertEqual(first["reason"], "download_failed:OSError")
                self.assertEqual(first["attempts"], 1)
                self.assertEqual(first["next_retry_in"], 30)
                self.assertEqual(first["user_status"], OFFLINE_TEXT)
                calls = len(net.calls)
                self.assertEqual(calls, 1)

                # too early: backoff gate, no fetch
                clock.now = 1010.0
                early = mgr.trigger(language="bn")
                self.assertFalse(early["fetched"])
                self.assertEqual(early["status"], "offline")
                self.assertEqual(early["next_retry_in"], 20)
                self.assertEqual(len(net.calls), calls)

                # persisted across a fresh manager (app restart)
                fresh = _make(tmp_path, net, clock=clock, base=30.0, cap=120.0,
                              name="state.json")[1]
                still = fresh.trigger(language="bn")
                self.assertFalse(still["fetched"])
                self.assertEqual(still["next_retry_in"], 20)

                # due again, still offline -> attempts 2, delay doubles (60)
                clock.now = 1031.0
                second = fresh.trigger(language="bn")
                self.assertEqual(second["attempts"], 2)
                self.assertEqual(second["next_retry_in"], 60)
                self.assertEqual(len(net.calls), 2)  # one fetch per download attempt

                # due again -> attempts 3 delay capped at 120
                clock.now = 1031.0 + 61.0
                third = fresh.trigger(language="bn")
                self.assertEqual(third["attempts"], 3)
                self.assertEqual(third["next_retry_in"], 120)

                # network back: retry at due time succeeds and resets attempts
                net.fail = None
                clock.now = clock.now + 121.0
                ok = fresh.trigger(language="bn")
                self.assertTrue(ok["ready"], ok)
                self.assertTrue(ok["fetched"])
                self.assertEqual(ok["attempts"], 0)

    def test_app_kill_during_download_resumes_and_cleans_stale_part(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            net = FakeNet()
            with _small_assets():
                store, mgr = _make(tmp_path, net)
                # simulate state left by a killed process mid-download
                state = {
                    "version": 1, "consent": True, "last_language": "bn",
                    "job": {"status": "downloading", "pack_id": "bn",
                            "language": "bn", "attempts": 1,
                            "next_retry_at": 0.0, "last_error": "",
                            "updated_at": 999.0},
                }
                import json
                (tmp_path / "state.json").write_text(json.dumps(state), encoding="utf-8")
                pack_dir = tmp_path / "packs"
                pack_dir.mkdir(parents=True, exist_ok=True)
                stale = pack_dir / "bn.tzf.gz.part"
                stale.write_bytes(b"half-downloaded")
                res = mgr.trigger(language="bn")
                self.assertTrue(res["ready"], res)
                self.assertFalse(stale.exists())
                self.assertEqual(store.state("bn"), "verified")

    def test_bounded_backoff_cap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            clock = _Clock(0.0)
            net = FakeNet(fail=OSError("down"))
            with _small_assets():
                _s, mgr = _make(tmp_path, net, clock=clock, base=30.0, cap=50.0)
                r1 = mgr.trigger(language="bn", first_entry_consent=True)
                self.assertEqual(r1["next_retry_in"], 30)
                clock.now = 30.0
                r2 = mgr.trigger(language="bn")
                self.assertEqual(r2["next_retry_in"], 50)  # 60 capped to 50
                clock.now = 80.0
                r3 = mgr.trigger(language="bn")
                self.assertEqual(r3["next_retry_in"], 50)


class TestConcurrencyAndBridge(unittest.TestCase):
    def test_concurrent_tile_taps_join_one_job_no_duplicate_fetch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            net = FakeNet(delay=0.08)
            with _small_assets():
                _store, mgr = _make(tmp_path, net)
                results: list[dict] = []
                threads = [
                    threading.Thread(
                        target=lambda: results.append(
                            mgr.trigger(language="bn", first_entry_consent=True)),
                    )
                    for _ in range(3)
                ]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(10)
                self.assertEqual(len(results), 3)
                self.assertTrue(all(r["ready"] for r in results))
                self.assertEqual(net.count("bn.tzf.gz"), 1)
                self.assertEqual(net.count("silero_vad.onnx.gz"), 1)
                self.assertEqual(sum(1 for r in results if r["fetched"]), 1)

    def test_only_pinned_urls_and_no_other_network_in_module(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            net = FakeNet()
            with _small_assets():
                _store, mgr = _make(tmp_path, net)
                mgr.trigger(language="hi", first_entry_consent=True)
                self.assertEqual(sorted(net.calls),
                                 sorted([PACKS["hi"].url, VAD_ASSET.url]))
        source = (Path(__file__).resolve().parents[2] / "main" / "python"
                  / "jumi_runtime" / "voice_pack_manager.py").read_text(encoding="utf-8")
        for token in ("http://", "https://", "urllib", "requests", "socket"):
            self.assertNotIn(token, source, token)

    def test_bridge_flat_reply_and_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            net = FakeNet()
            with _small_assets():
                hub = JumiHub(tmp_path / "hub")
                hub.voice_packs = TinyAsrPackStore(hub.root / "tinyasr_packs")
                hub.voice_pack_manager = VoicePackAutoManager(
                    hub.voice_packs, hub.root / "voice_pack_job.json",
                    free_bytes=lambda: 100_000_000, clock=_Clock(), fetch=net,
                )
                old = bridge._HUB
                bridge._HUB = hub
                try:
                    pending = bridge.voice_pack_auto_status()
                    self.assertFalse(pending["ready"])
                    self.assertEqual(pending["user_status"], "voice ready hocche...")
                    need = bridge.voice_pack_auto_ensure("bn", "bn-BD", False, True)
                    self.assertEqual(need["status"], "needs_consent")
                    ready = bridge.voice_pack_auto_ensure("bn", "bn-BD", True, True)
                    for key, value in ready.items():
                        self.assertIsInstance(value, (str, bool, int), key)
                    self.assertTrue(ready["ready"], ready)
                    self.assertEqual(ready["status"], "ready")
                    self.assertEqual(ready["user_status"], READY_TEXT)
                    self.assertTrue(ready["engine_ready"])
                    snap = bridge.voice_pack_auto_status()
                    self.assertTrue(snap["ready"])
                    self.assertEqual(snap["pack_id"], "bn")
                    no_lib = bridge.voice_pack_auto_ensure("bn", "bn-BD", True, False)
                    self.assertFalse(no_lib["ready"])
                    self.assertEqual(no_lib["reason"], "tinyasr_native_library_missing")
                finally:
                    bridge._HUB = old


class TestUxSurfaceContracts(unittest.TestCase):
    def test_kotlin_surfaces_show_preparing_and_never_fake_listening(self) -> None:
        app = Path(__file__).resolve().parents[3] / "app"
        if not (app / "src/main").is_dir():
            app = _root_android()
        strings = (app / "src/main/res/values/strings.xml").read_text(encoding="utf-8")
        self.assertIn("voice ready hocche...", strings)
        self.assertIn("voice pack er jayga nai", strings)
        pack_kt = (app / "src/main/java/dev/jumi/voice/JumiVoicePack.kt").read_text(encoding="utf-8")
        self.assertIn("voicePackEnsure", pack_kt)
        self.assertIn("ensureWithRetry", pack_kt)
        self.assertIn("\"offline\", \"failed\"", pack_kt)
        self.assertIn("deviceLocale", pack_kt)
        transport = (app / "src/main/java/dev/jumi/voice/ChaquopyVoiceTransport.kt").read_text(encoding="utf-8")
        self.assertIn("voice_pack_auto_ensure", transport)
        entry = (app / "src/main/java/dev/jumi/voice/JumiVoiceEntryActivity.kt").read_text(encoding="utf-8")
        self.assertIn("prepareVoicePackAndCapture", entry)
        self.assertIn("voice_preparing", entry)
        self.assertIn("voice_pack_no_storage", entry)
        # mic capture only in the ready branch of the pack-only helper
        self.assertIn("if (state.ready) {\n                JumiStateHolder.set(JumiState.LISTENING)\n                showStatus(\"Listening...\")\n                startCapture()", entry)
        session = (app / "src/main/java/dev/jumi/voice/JumiVoiceInteractionSession.kt").read_text(encoding="utf-8")
        self.assertIn("prepareVoicePackAndCapture", session)
        self.assertIn("voice_preparing", session)
        self.assertIn("if (state.ready) {\n                JumiStateHolder.set(JumiState.LISTENING)\n                updateSessionUi(\"Listening...\")\n                captureCommand()", session)
        engine_kt = (app / "src/main/java/dev/jumi/voice/tinyasr/TinyAsrEngine.kt").read_text(encoding="utf-8")
        self.assertIn("Exactly one unpacked pack at a time", engine_kt)
        bridge_src = (app / "src/main/python/jumi_runtime/android_bridge.py").read_text(encoding="utf-8")
        self.assertIn("def voice_pack_auto_ensure(", bridge_src)
        self.assertIn("def voice_pack_auto_status(", bridge_src)

    def test_bridge_functions_do_not_download_without_consent_via_hub(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hub = JumiHub(Path(tmp) / "hub")
            old = bridge._HUB
            bridge._HUB = hub
            try:
                res = bridge.voice_pack_auto_ensure("bn", "", False, True)
                # fresh hub has no consent -> nothing fetched, no network touched
                self.assertEqual(res["status"], "needs_consent")
                self.assertFalse(res["fetched"])
            finally:
                bridge._HUB = old


def _root_android() -> Path:
    for p in Path(__file__).resolve().parents:
        if (p / "THIRD_PARTY_NOTICES.md").exists():
            return p / "platform/android-voice" / "app"
    raise AssertionError("repo root")


if __name__ == "__main__":
    unittest.main()
