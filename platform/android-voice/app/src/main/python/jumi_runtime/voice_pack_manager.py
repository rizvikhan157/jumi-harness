"""Auto-managed TinyASR voice pack (no manual download, no storage fill).

First launch / first tile tap / assistant entry checks engine readiness and -
only when the needed pack (+ shared Silero VAD) is missing - fetches exactly
ONE pack in the background through the seated `TinyAsrPackStore` (pinned
upstream URLs, exact size + SHA-256 verified, temp download + atomic
activate). The seated tile/PiP entry, TinyASR native engine, SafetyGate and
bn/en/hi pack lifecycle are reused; there is no download page or button.

Rules enforced here:

  * already ready (native library + verified target pack + verified VAD) ->
    no download and no network call; only stale temp files and other packs are
    cleaned.
  * language: user-selected language (when bn/en/hi) else device locale (when
    bn/en/hi) else last selected language else ``bn`` - exactly one pack.
  * network consent is taken once at first-entry setup (persisted in the job
    state); per-download no prompt. No consent -> ``needs_consent``, nothing
    fetched or written.
  * only the pinned pack/VAD URLs in `tinyasr_packs` are ever requested (the
    store computes them); no other network call exists in this module.
  * concurrent triggers (tile taps) join the same job through a process-wide
    lock per state file and the verified-installed re-check, so the fetch
    never runs twice.
  * job state persists atomically; after an app kill the next trigger resumes
    or retries with bounded backoff (30 s doubling, capped at 30 min).
  * storage rule: before any download estimate peak space (compressed pack +
    extracted pack + compressed/extracted VAD when missing + the old pack
    until it is replaced + a small margin). If free space is below that, do
    not download, clear temp files and return one honest status line
    (``voice pack er jayga nai``).
  * exactly one active pack: verify in temp, atomic activate, then delete the
    previous pack and every temp file. A language switch replaces, never
    accumulates.
  * corrupt/truncated/hash mismatch: temp files removed, the previous verified
    pack stays usable; with no verified pack the state fails closed.
  * ``ready`` is true only when the native library is present AND the target
    pack and VAD are verified; missing parts keep the honest reason codes
    (``tinyasr_native_library_missing`` / ``tinyasr_pack_missing`` /
    ``low_storage`` / ``offline``).
"""

from __future__ import annotations

import json
import math
import os
import shutil
import threading
import time
from pathlib import Path
from typing import Any, Callable

from .tinyasr_packs import (
    PACKS,
    SUPPORTED_PACK_IDS,
    TinyAsrPackStore,
    engine_status,
    resolve_pack,
)

STATE_VERSION = 1
PEAK_MARGIN_BYTES = 4 * 1024 * 1024
RETRY_BASE_SECONDS = 30.0
RETRY_MAX_SECONDS = 30 * 60.0
DEFAULT_LANGUAGE = "bn"

PREPARING_TEXT = "voice ready hocche..."
READY_TEXT = "Voice ready."
STORAGE_TEXT = "voice pack er jayga nai"
OFFLINE_TEXT = "Offline - voice pack retry cholbe."
FAILED_TEXT = "Voice pack download failed; retry cholbe."
CONSENT_TEXT = "Voice pack network permission needed (first-entry setup)."
UNAVAILABLE_TEXT = "TinyASR engine is not available on this build."

_LOCKS: dict[str, threading.RLock] = {}
_LOCKS_GUARD = threading.Lock()


def _lock_for(path: Path) -> threading.RLock:
    key = str(path.resolve()) if path.parent.exists() else str(path)
    with _LOCKS_GUARD:
        lock = _LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _LOCKS[key] = lock
        return lock


def _disk_free_bytes(root: Any) -> int:
    try:
        target = Path(str(root))
        target.mkdir(parents=True, exist_ok=True)
        return int(shutil.disk_usage(target).free)
    except OSError:
        return 0


def choose_pack_language(
    *,
    requested: Any = None,
    device_locale: Any = None,
    last_language: Any = None,
) -> str:
    """Pick the one pack to fetch: selected/lang locale/last when valid, else bn."""
    for candidate in (requested, device_locale, last_language):
        pack_id = resolve_pack(candidate)
        if pack_id is not None:
            return pack_id
    return DEFAULT_LANGUAGE


class VoicePackAutoManager:
    """One auto job for the TinyASR voice pack; state persists on disk."""

    def __init__(
        self,
        store: TinyAsrPackStore,
        state_path: Any,
        *,
        free_bytes: Callable[[], int] | None = None,
        clock: Callable[[], float] | None = None,
        fetch: Callable[[str, int], bytes] | None = None,
        native_library_present: bool = True,
        retry_base_seconds: float = RETRY_BASE_SECONDS,
        retry_max_seconds: float = RETRY_MAX_SECONDS,
        margin_bytes: int = PEAK_MARGIN_BYTES,
    ) -> None:
        self._store = store
        self._state_path = Path(str(state_path))
        self._free = free_bytes if callable(free_bytes) else (lambda: _disk_free_bytes(store.root))
        self._clock = clock or time.time
        self._fetch = fetch
        self._native = bool(native_library_present)
        self._retry_base = float(retry_base_seconds)
        self._retry_max = float(retry_max_seconds)
        self._margin = int(margin_bytes)
        self._lock = _lock_for(self._state_path)

    def set_native_library_present(self, present: Any) -> None:
        """Host reports whether libjumi_tinyasr.so loaded in this build."""
        self._native = bool(present)

    # -- persisted state -----------------------------------------------------

    def _load_state(self) -> dict[str, Any]:
        if not self._state_path.exists():
            return {"version": STATE_VERSION, "consent": False,
                    "last_language": "", "job": {}}
        try:
            data = json.loads(self._state_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or data.get("version") != STATE_VERSION:
                raise ValueError("bad state")
            if not isinstance(data.get("job"), dict):
                data["job"] = {}
            return data
        except Exception:  # noqa: BLE001 - corrupt state starts a fresh job
            return {"version": STATE_VERSION, "consent": False,
                    "last_language": "", "job": {}}

    def _save_state(self, state: dict[str, Any]) -> None:
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._state_path.with_suffix(self._state_path.suffix + ".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=True, sort_keys=True), encoding="utf-8")
        os.replace(tmp, self._state_path)

    # -- planning helpers ----------------------------------------------------

    def _peak_bytes(
        self, pack_id: str, *, pack_installed: bool, vad_installed: bool
    ) -> int:
        spec = PACKS[pack_id]
        required = 0
        if not pack_installed:
            required += spec.size_bytes + spec.extracted_bytes
        if not vad_installed:
            vad = self._store.vad_asset
            required += vad.size_bytes + vad.extracted_bytes
        for other in SUPPORTED_PACK_IDS:
            if other != pack_id and self._store.state(other) == "verified":
                # the old pack stays until the new one is verified, then deleted
                required += PACKS[other].size_bytes
        if required:
            required += self._margin
        return required

    def _delete_other_packs(self, keep: str) -> list[str]:
        removed: list[str] = []
        for other in SUPPORTED_PACK_IDS:
            if other == keep:
                continue
            res = self._store.remove(other)
            if res.get("ok"):
                removed.append(other)
        return removed

    def _result(
        self,
        *,
        status: str,
        ready: bool,
        reason: str,
        pack_id: str,
        language: str,
        fetched: bool,
        attempts: int,
        next_retry_in: int,
        required_bytes: int,
        free_bytes: int,
        previous_pack_usable: bool,
        user_status: str,
    ) -> dict[str, Any]:
        engine = engine_status(
            pack_ready=ready, native_library_present=self._native
        )
        return {
            "ok": bool(ready),
            "ready": bool(ready),
            "status": status,
            "reason": reason,
            "pack_id": pack_id,
            "language": language,
            "fetched": bool(fetched),
            "attempts": int(attempts),
            "next_retry_in": int(next_retry_in),
            "required_bytes": int(required_bytes),
            "free_bytes": int(free_bytes),
            "previous_pack_usable": bool(previous_pack_usable),
            "user_status": user_status,
            "engine_ready": bool(engine.get("ready")),
            "engine_reason": str(engine.get("reason") or ""),
            "engine_seated": bool(engine.get("seated")),
            "provider": "tinyasr",
        }

    def _previous_usable(self, exclude: str) -> bool:
        return any(
            other != exclude and self._store.state(other) == "verified"
            for other in SUPPORTED_PACK_IDS
        )

    # -- main entry ----------------------------------------------------------

    def trigger(
        self,
        *,
        language: Any = None,
        device_locale: Any = None,
        first_entry_consent: bool = False,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Ensure the one needed pack; safe to call on every tile/assistant entry."""
        with self._lock:
            now_ts = float(self._clock() if now is None else now)
            state = self._load_state()
            if first_entry_consent is True:
                state["consent"] = True
            consent = state.get("consent") is True
            pack_id = choose_pack_language(
                requested=language,
                device_locale=device_locale,
                last_language=state.get("last_language"),
            )
            job = state.get("job") or {}
            same_job = job.get("pack_id") == pack_id
            attempts = int(job.get("attempts") or 0) if same_job else 0
            self._store.cleanup_temp()
            # A corrupt installed pack/VAD is removed (nothing corrupt kept);
            # a verified one is left untouched and stays usable.
            if self._store.state(pack_id) == "corrupt":
                self._store.verify(pack_id)
            if self._store.vad_state() == "corrupt":
                self._store.verify_vad()

            # 1. Native library absent -> nothing to fetch, fail closed honestly.
            if not self._native:
                state["job"] = {
                    "status": "unavailable", "pack_id": pack_id, "language": pack_id,
                    "attempts": 0, "next_retry_at": 0.0,
                    "last_error": "tinyasr_native_library_missing",
                    "updated_at": now_ts,
                }
                self._save_state(state)
                return self._result(
                    status="unavailable", ready=False,
                    reason="tinyasr_native_library_missing",
                    pack_id=pack_id, language=pack_id, fetched=False, attempts=0,
                    next_retry_in=0, required_bytes=0, free_bytes=int(self._free()),
                    previous_pack_usable=self._previous_usable(pack_id),
                    user_status=UNAVAILABLE_TEXT,
                )

            pack_installed = self._store.state(pack_id) == "verified"
            vad_installed = self._store.vad_state() == "verified"

            # 2. Already ready -> no download, no network; cleanup only.
            if pack_installed and vad_installed:
                loaded = self._store.load(pack_id)
                if loaded.get("ok"):
                    removed = self._delete_other_packs(pack_id)
                    state["last_language"] = pack_id
                    state["job"] = {
                        "status": "ready", "pack_id": pack_id, "language": pack_id,
                        "attempts": 0, "next_retry_at": 0.0, "last_error": "",
                        "updated_at": now_ts,
                    }
                    self._save_state(state)
                    result = self._result(
                        status="ready", ready=True, reason="ok",
                        pack_id=pack_id, language=pack_id, fetched=False, attempts=0,
                        next_retry_in=0, required_bytes=0,
                        free_bytes=int(self._free()),
                        previous_pack_usable=False, user_status=READY_TEXT,
                    )
                    result["removed_other_packs"] = removed
                    return result

            # 3. Consent: taken once at first-entry setup, never per download.
            if not consent:
                state["job"] = {
                    "status": "needs_consent", "pack_id": pack_id, "language": pack_id,
                    "attempts": attempts, "next_retry_at": 0.0,
                    "last_error": "network_consent_missing", "updated_at": now_ts,
                }
                self._save_state(state)
                return self._result(
                    status="needs_consent", ready=False,
                    reason="network_consent_missing",
                    pack_id=pack_id, language=pack_id, fetched=False, attempts=attempts,
                    next_retry_in=0,
                    required_bytes=self._peak_bytes(
                        pack_id, pack_installed=pack_installed, vad_installed=vad_installed
                    ),
                    free_bytes=int(self._free()),
                    previous_pack_usable=self._previous_usable(pack_id),
                    user_status=CONSENT_TEXT,
                )

            # 4. Bounded backoff gate for the same pack after a failure/offline.
            retry_at = float(job.get("next_retry_at") or 0.0) if same_job else 0.0
            prev_status = str(job.get("status") or "")
            if same_job and prev_status in ("offline", "failed") and retry_at > now_ts:
                wait = int(math.ceil(retry_at - now_ts))
                return self._result(
                    status=prev_status, ready=False,
                    reason=str(job.get("last_error") or "retry_wait"),
                    pack_id=pack_id, language=pack_id, fetched=False, attempts=attempts,
                    next_retry_in=wait, required_bytes=0,
                    free_bytes=int(self._free()),
                    previous_pack_usable=self._previous_usable(pack_id),
                    user_status=OFFLINE_TEXT if prev_status == "offline" else FAILED_TEXT,
                )

            # 5. Storage rule: estimate peak and check free space first.
            required = self._peak_bytes(
                pack_id, pack_installed=pack_installed, vad_installed=vad_installed
            )
            free = int(self._free())
            if required > 0 and free < required:
                self._store.cleanup_temp()
                state["job"] = {
                    "status": "blocked_storage", "pack_id": pack_id, "language": pack_id,
                    "attempts": attempts, "next_retry_at": 0.0,
                    "last_error": "low_storage", "updated_at": now_ts,
                }
                self._save_state(state)
                return self._result(
                    status="blocked_storage", ready=False, reason="low_storage",
                    pack_id=pack_id, language=pack_id, fetched=False, attempts=attempts,
                    next_retry_in=0, required_bytes=required, free_bytes=free,
                    previous_pack_usable=self._previous_usable(pack_id),
                    user_status=STORAGE_TEXT,
                )

            # 6. Persist the in-flight job, then fetch exactly this one pack.
            state["job"] = {
                "status": "downloading", "pack_id": pack_id, "language": pack_id,
                "attempts": attempts, "next_retry_at": 0.0, "last_error": "",
                "updated_at": now_ts,
            }
            self._save_state(state)

            downloaded = self._store.download(
                pack_id,
                permission_granted=True,
                user_confirmed=True,
                fetch=self._fetch,
            )
            if downloaded.get("ok"):
                loaded = self._store.load(pack_id)
                if loaded.get("ok"):
                    removed = self._delete_other_packs(pack_id)
                    self._store.cleanup_temp()
                    state["last_language"] = pack_id
                    state["job"] = {
                        "status": "ready", "pack_id": pack_id, "language": pack_id,
                        "attempts": 0, "next_retry_at": 0.0, "last_error": "",
                        "updated_at": now_ts,
                    }
                    self._save_state(state)
                    result = self._result(
                        status="ready", ready=True, reason="ok",
                        pack_id=pack_id, language=pack_id, fetched=True, attempts=0,
                        next_retry_in=0, required_bytes=required, free_bytes=free,
                        previous_pack_usable=False, user_status=READY_TEXT,
                    )
                    result["removed_other_packs"] = removed
                    return result
                reason = str(loaded.get("reason") or "pack_unverified")
            else:
                reason = str(downloaded.get("reason") or "download_failed")

            # 7. Failure: temp removed, previous verified pack stays usable.
            self._store.cleanup_temp()
            attempts += 1
            delay = min(self._retry_base * (2 ** (attempts - 1)), self._retry_max)
            status = (
                "offline" if reason.startswith(("download_failed", "vad_download_failed"))
                else "failed"
            )
            state["job"] = {
                "status": status, "pack_id": pack_id, "language": pack_id,
                "attempts": attempts, "next_retry_at": now_ts + delay,
                "last_error": reason, "updated_at": now_ts,
            }
            self._save_state(state)
            return self._result(
                status=status, ready=False, reason=reason,
                pack_id=pack_id, language=pack_id, fetched=True, attempts=attempts,
                next_retry_in=int(math.ceil(delay)), required_bytes=required,
                free_bytes=free,
                previous_pack_usable=self._previous_usable(pack_id),
                user_status=OFFLINE_TEXT if status == "offline" else FAILED_TEXT,
            )

    def status(self) -> dict[str, Any]:
        """Current persisted job snapshot (no network, no fetch)."""
        with self._lock:
            state = self._load_state()
            job = state.get("job") or {}
            pack_id = str(job.get("pack_id") or state.get("last_language") or DEFAULT_LANGUAGE)
            pack_id = resolve_pack(pack_id) or DEFAULT_LANGUAGE
            ready = (
                self._native
                and self._store.state(pack_id) == "verified"
                and self._store.vad_state() == "verified"
            )
            engine = engine_status(pack_ready=ready, native_library_present=self._native)
            return {
                "ok": True,
                "consent": state.get("consent") is True,
                "last_language": str(state.get("last_language") or ""),
                "status": str(job.get("status") or ("ready" if ready else "idle")),
                "reason": str(job.get("last_error") or ("ok" if ready else "")),
                "pack_id": pack_id,
                "attempts": int(job.get("attempts") or 0),
                "ready": bool(ready),
                "engine_ready": bool(engine.get("ready")),
                "engine_reason": str(engine.get("reason") or ""),
                "user_status": READY_TEXT if ready else PREPARING_TEXT,
            }
