"""Coworker voice entry without opening the app (tile / assistant / light PiP).

Flow fixed by the owner order (30 Dec 2026):

    entry intent (tile / assistant / PiP / app)
      -> foreground + microphone permission policy (fail closed)
      -> offline ASR pack (verified, one at a time; missing = unavailable)
      -> transcript (untrusted input, validated)
      -> existing Jumi plan pipeline (handler injected; never reimplemented)
      -> existing permission gate + SafetyGate
      -> Ask & Act confirm (never auto-confirmed by voice)
      -> execute -> postcondition verify
      -> honest done / not-done status

Nothing here executes a tool, constructs a plan or widens a permission: the
plan handler is the existing bridge/Orchestrator seam, and the gate/audit
used to execute is `PhoneControlGate` with its permission check first and
`SafetyGate` second. No network ASR fallback and no cloud speech service
exist on this path.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Mapping

from ..tinyasr_packs import TinyAsrPackStore, resolve_pack
from .voice_entry import VoiceEntryRequest, evaluate_voice_entry

ENTRY_SOURCES = ("tile", "assistant", "pip", "app")
#: Which surface shows the voice state. Tile and PiP use the light activity
#: (no MainActivity first screen); assistant uses the system voice session.
ENTRY_UI = {
    "tile": "JumiVoiceEntryActivity",
    "assistant": "assistant_session",
    "pip": "JumiVoiceEntryActivity",
    "app": "MainActivity",
}
MAX_TRANSCRIPT_CHARS = 500

_REASON_MIC = "record_audio_permission_missing"
_MIC_EXPLANATION = (
    "Microphone permission is not granted. Allow the microphone for Jumi in "
    "Android Settings, then try the voice entry again."
)
_REASON_PACK_MISSING = "asr_pack_unavailable"


@dataclass(frozen=True)
class VoiceEntryIntent:
    source: str
    record_audio_granted: bool
    app_in_foreground: bool = False
    wake_service_running: bool = False
    android_background_mic_allowed: bool = False
    tile_start_allowed: bool = True
    asr_pack_id: str = "bn"
    asr_pack_ready: bool = False


def _deny(reason: str, explanation: str, *, source: str) -> dict[str, Any]:
    return {
        "ok": False,
        "allowed": False,
        "starts_voice_flow": False,
        "starts_mic": False,
        "needs_app_open": False,
        "pipeline": "none",
        "reason": reason,
        "user_explanation": explanation,
        "entry_ui": "",
        "source": source,
        "pack_id": "",
    }


def plan_voice_entry(intent: VoiceEntryIntent) -> dict[str, Any]:
    """Decide whether a voice entry intent may start the mic + ASR flow."""
    source = str(intent.source or "").strip().lower()
    if source not in ENTRY_SOURCES:
        return _deny(
            "unknown_entry_source",
            "That voice entry is not supported.",
            source=source[:24],
        )
    if intent.record_audio_granted is not True:
        return _deny(_REASON_MIC, _MIC_EXPLANATION, source=source)

    if source == "tile":
        if intent.tile_start_allowed is not True:
            return _deny(
                "tile_start_blocked",
                "Android did not allow the tile to start the microphone. Open Jumi once, then tap the tile again.",
                source=source,
            )
        pipeline = "tile_foreground_mic"
    elif source == "assistant":
        # Assistant sessions are started by the platform for a user request.
        assessed = evaluate_voice_entry(
            VoiceEntryRequest(
                app_in_foreground=True,
                wake_service_running=bool(intent.wake_service_running),
                record_audio_granted=True,
                android_background_mic_allowed=True,
            )
        )
        if not assessed.allowed:
            return _deny(assessed.reason, assessed.user_explanation, source=source)
        pipeline = "assistant_session"
    elif source == "pip":
        pipeline = "pip_foreground_mic"
    else:
        # Source "app": the existing foreground rule still applies.
        assessed = evaluate_voice_entry(
            VoiceEntryRequest(
                app_in_foreground=bool(intent.app_in_foreground),
                wake_service_running=bool(intent.wake_service_running),
                record_audio_granted=True,
                android_background_mic_allowed=bool(
                    intent.android_background_mic_allowed
                ),
            )
        )
        if not assessed.allowed:
            return _deny(assessed.reason, assessed.user_explanation, source=source)
        pipeline = assessed.pipeline

    pack_id = resolve_pack(intent.asr_pack_id)
    if pack_id is None:
        return _deny(
            "language_pack_not_allowed",
            "Only Bengali, English and Hindi voice packs are supported right now.",
            source=source,
        )
    if intent.asr_pack_ready is not True:
        return _deny(
            _REASON_PACK_MISSING,
            "The offline voice pack is not installed yet. Download the %s pack "
            "in Jumi voice settings, then try again." % pack_id,
            source=source,
        )
    return {
        "ok": True,
        "allowed": True,
        "starts_voice_flow": True,
        "starts_mic": True,
        "needs_app_open": source == "app",
        "pipeline": pipeline,
        "reason": "ok",
        "user_explanation": "Listening offline...",
        "entry_ui": ENTRY_UI[source],
        "source": source,
        "pack_id": pack_id,
    }


def validate_transcript(text: Any) -> tuple[str, str]:
    """Whitespace-normalise one transcript; empty/garbled input fails closed."""
    if not isinstance(text, str):
        return "", "transcript_missing"
    clean = " ".join(text.split())
    if not clean:
        return "", "transcript_empty"
    if len(clean) > MAX_TRANSCRIPT_CHARS:
        return "", "transcript_too_long"
    if any(ord(ch) < 32 for ch in clean):
        return "", "transcript_unusable"
    if not any(ch.isalnum() for ch in clean):
        return "", "transcript_unusable"
    return clean, ""


def map_plan_result(
    result: Mapping[str, Any] | None,
    *,
    pack_id: str = "",
    transcript: str = "",
) -> dict[str, Any]:
    """Map an existing plan/turn reply into an honest voice status.

    ``done`` requires both the succeeded status AND verified=True (the
    postcondition was checked). An unverified success is reported as
    ``not_done`` rather than claimed done.
    """
    if not isinstance(result, Mapping):
        return _result(
            ok=False, status="not_done", verified=False, spoken="",
            token=None, tool="", reason="plan_unavailable",
            pack_id=pack_id, transcript=transcript,
        )
    raw = str(result.get("status") or "").strip().lower()
    spoken = str(result.get("spoken") or "")
    token = result.get("pending_token")
    tool = str(result.get("tool") or "")
    verified = result.get("verified") is True
    if raw == "needs_confirmation" and isinstance(token, str) and token:
        return _result(
            ok=True, status="needs_confirmation", verified=False,
            spoken=spoken or "This needs your confirmation.",
            token=token, tool=tool, reason="ask_and_act_confirm_required",
            pack_id=pack_id, transcript=transcript,
        )
    if raw == "succeeded" and verified:
        return _result(
            ok=True, status="done", verified=True,
            spoken=spoken or "Done.", token=None, tool=tool, reason="ok",
            pack_id=pack_id, transcript=transcript,
        )
    if raw == "succeeded":
        return _result(
            ok=False, status="not_done", verified=False,
            spoken=spoken or "That ran, but it was not verified.",
            token=None, tool=tool, reason="unverified_result",
            pack_id=pack_id, transcript=transcript,
        )
    return _result(
        ok=False, status="not_done", verified=False,
        spoken=spoken or "I could not do that.",
        token=None, tool=tool, reason=raw or "plan_refused",
        pack_id=pack_id, transcript=transcript,
    )


def _result(
    *,
    ok: bool,
    status: str,
    verified: bool,
    spoken: str,
    token: str | None,
    tool: str,
    reason: str,
    pack_id: str,
    transcript: str,
) -> dict[str, Any]:
    return {
        "ok": bool(ok),
        "status": status,
        "verified": bool(verified),
        "spoken": spoken,
        "pending_token": token,
        "tool": tool,
        "reason": reason,
        "pack_id": pack_id,
        "transcript": transcript,
        "status_label": status_label(status, verified),
    }


def status_label(status: str, verified: bool) -> str:
    """Honest short label shown on the tile/PiP surface."""
    if status == "done" and verified:
        return "Done (verified)"
    if status == "needs_confirmation":
        return "Needs confirmation"
    if status == "cancelled":
        return "Cancelled"
    return "Not done"


class VoiceTurnFlow:
    """One voice turn: transcript -> pack check -> plan -> confirm -> status.

    ``plan_handler(text)`` is the existing Jumi plan seam (the same bridge /
    Orchestrator path typed text uses) and must return a mapping with
    ``status``, ``spoken``, optional ``pending_token``, ``tool`` and
    ``verified``. ``confirm_handler(token)`` / ``decline_handler(token)`` are
    the existing Ask & Act confirmation seams (never auto-confirmed).
    """

    def __init__(
        self,
        *,
        packs: TinyAsrPackStore,
        plan_handler: Callable[[str], Mapping[str, Any]],
        confirm_handler: Callable[[str], Mapping[str, Any]] | None = None,
        decline_handler: Callable[[str], Mapping[str, Any]] | None = None,
    ) -> None:
        self._packs = packs
        self._plan = plan_handler
        self._confirm = confirm_handler
        self._decline = decline_handler

    def handle_transcript(self, text: Any, *, language: str = "bn") -> dict[str, Any]:
        clean, bad = validate_transcript(text)
        if bad:
            return {
                "ok": False, "status": "not_done", "verified": False,
                "spoken": "I did not catch a usable command.",
                "pending_token": None, "tool": "", "reason": bad,
                "pack_id": "", "transcript": "",
                "status_label": status_label("not_done", False),
            }
        pack_id = resolve_pack(language)
        if pack_id is None:
            return {
                "ok": False, "status": "not_done", "verified": False,
                "spoken": "That language is not supported yet.",
                "pending_token": None, "tool": "",
                "reason": "language_pack_not_allowed", "pack_id": "",
                "transcript": clean,
                "status_label": status_label("not_done", False),
            }
        loaded = self._packs.load(pack_id)
        if not loaded.get("ok"):
            return {
                "ok": False, "status": "not_done", "verified": False,
                "spoken": "The offline voice pack is not ready. Download the %s pack "
                          "in Jumi voice settings." % pack_id,
                "pending_token": None, "tool": "",
                "reason": str(loaded.get("reason") or _REASON_PACK_MISSING),
                "pack_id": pack_id, "transcript": clean,
                "next_step": str(loaded.get("next_step") or ""),
                "status_label": status_label("not_done", False),
            }
        try:
            result = self._plan(clean)
        except Exception as exc:  # noqa: BLE001 - plan fault fails closed
            return {
                "ok": False, "status": "not_done", "verified": False,
                "spoken": "Sorry, something went wrong. Nothing was changed.",
                "pending_token": None, "tool": "",
                "reason": "plan_failed:%s" % type(exc).__name__,
                "pack_id": pack_id, "transcript": clean,
                "status_label": status_label("not_done", False),
            }
        return map_plan_result(result, pack_id=pack_id, transcript=clean)

    def handle_confirmation(self, token: Any, *, confirmed: bool) -> dict[str, Any]:
        if not isinstance(token, str) or not token.strip():
            return _result(
                ok=False, status="not_done", verified=False,
                spoken="There is nothing to confirm.", token=None, tool="",
                reason="missing_confirmation_token", pack_id="", transcript="",
            )
        token = token.strip()
        if confirmed is not True:
            handler = self._decline
            if not callable(handler):
                return {
                    "ok": True, "status": "cancelled", "verified": False,
                    "spoken": "Okay, cancelled.", "pending_token": None, "tool": "",
                    "reason": "declined", "pack_id": "", "transcript": "",
                    "status_label": status_label("cancelled", False),
                }
            try:
                result = handler(token)
            except Exception as exc:  # noqa: BLE001
                result = None
                reason = "decline_failed:%s" % type(exc).__name__
            else:
                reason = ""
            if reason:
                return _result(ok=False, status="not_done", verified=False,
                               spoken="Okay, cancelled.", token=None, tool="",
                               reason=reason, pack_id="", transcript="")
            return {
                "ok": True, "status": "cancelled", "verified": False,
                "spoken": "Okay, cancelled.", "pending_token": None, "tool": "",
                "reason": "declined", "pack_id": "", "transcript": "",
                "status_label": status_label("cancelled", False),
            }
        handler = self._confirm
        if not callable(handler):
            return _result(
                ok=False, status="not_done", verified=False,
                spoken="Confirmation is not available right now.", token=None,
                tool="", reason="confirmation_unavailable", pack_id="", transcript="",
            )
        try:
            result = handler(token)
        except Exception as exc:  # noqa: BLE001
            return _result(
                ok=False, status="not_done", verified=False,
                spoken="Sorry, something went wrong. Nothing was changed.",
                token=None, tool="", reason="confirm_failed:%s" % type(exc).__name__,
                pack_id="", transcript="",
            )
        return map_plan_result(result)
