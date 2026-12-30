"""Capability-aware model routing for Jumi Pocket code jobs (30 Dec 2026).

Jumi^2 (the local slot) is the default for normal/medium coding. Before a
code job runs, the demand is estimated (scope/file count, context size,
ambiguity, tested capability, token/time budget):

  * easy/normal demand -> local Jumi^2, no API prompt (never over-escalate);
  * clearly over-sized/hard-core demand -> recommend the API up front with an
    honest reason while still allowing a bounded local plan/partial view;
  * hard but not obvious demand -> bounded local best effort first, self-check
    after it (tool schema valid, diff scope within demand, confidence,
    tests/postconditions), then the API prompt if the demand is not met.

No silent cloud call ever happens. Settings: ``local_only`` /
``ask_before_api`` (default) / ``auto_with_key`` with an own-key cost cap.
What would be sent is shown redacted (prompt + files pass through
`secretfree.scrub_text`/`scrub_obj`; `.env`-style files and tokens never
leave). Provider interfaces are model-independent: a local Jumi^2 slot
adapter and an OpenAI-compatible API adapter whose key comes transiently from
a custody handle provider and is never logged or stored.

An API (or local) result is NEVER applied directly: the output carries a
candidate only; the existing plan preview -> permission gate -> diff/hunk
approve -> isolated test -> postcondition verify gates remain the only apply
path, and ``apply_allowed`` is false whenever a self-check fails or tests
fail (stop before apply). Reason codes: ``capability_limit``,
``low_confidence``, ``test_failed``, ``budget_exceeded``, ``scope_too_large``.
"""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .secretfree import scrub_obj, scrub_text

SETTINGS_VERSION = 1
MODES = ("local_only", "ask_before_api", "auto_with_key")
DEFAULT_MODE = "ask_before_api"
REASON_CODES = (
    "ok",
    "capability_limit",
    "low_confidence",
    "test_failed",
    "budget_exceeded",
    "scope_too_large",
)

API_PROMPT = "amar limit e demand puron hocche na, API use korle better result somvab."
API_PROMPT_EN = ("This demand is beyond my local limit; using the API would give a "
                 "better result.")

_HARD_SCOPE_KINDS = frozenset({"architecture", "refactor", "design_decision",
                               "multi_file_refactor", "cross_file_bug"})
_SECRET_ENV_RE = re.compile(r"(^|/)(\.env(\..+)?)$", re.IGNORECASE)
_SECRET_FIELD_RE = re.compile(
    r"(?i)\b(password|passwd|secret|token|api[_-]?key|authorization|bearer|"
    r"private[_-]?key|passphrase|credential)\b\s*[:=]\s*\S+"
)
_SECRET_VALUE_RE = re.compile(
    r"\b(?:ghp|gho|ghu|ghs|ghr|github_pat|sk|sk-ant|xoxb|xoxp)[_-][A-Za-z0-9_-]{8,}\b"
)
_DEFAULT_CONTEXT_LIMIT = 60_000
_DEFAULT_SCOPE_FILE_LIMIT = 6
_OBVIOUS_BIG_FILES = 12
_OBVIOUS_BIG_CONTEXT = 150_000


@dataclass(frozen=True)
class DemandSignals:
    scope_files: int = 0
    context_chars: int = 0
    ambiguity: float = 0.0
    capability: float = 1.0
    token_budget: int = 0
    time_budget_s: float = 0.0
    remaining_tokens: int | None = None
    remaining_time_s: float | None = None
    scope_kind: str = "edit"


@dataclass(frozen=True)
class DemandEstimate:
    scope_files: int
    context_chars: int
    ambiguity: float
    capability: float
    token_budget: int
    time_budget_s: float
    scope_kind: str
    hard: bool
    obvious_big: bool
    reasons: tuple[str, ...]
    primary_reason: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "scope_files": self.scope_files,
            "context_chars": self.context_chars,
            "ambiguity": round(self.ambiguity, 2),
            "capability": round(self.capability, 2),
            "token_budget": self.token_budget,
            "time_budget_s": self.time_budget_s,
            "scope_kind": self.scope_kind,
            "hard": self.hard,
            "obvious_big": self.obvious_big,
            "reasons": list(self.reasons),
            "primary_reason": self.primary_reason,
        }


def estimate_demand(signals: DemandSignals) -> DemandEstimate:
    """Estimate whether local Jumi^2 can realistically satisfy the job."""
    reasons: list[str] = []
    files = max(0, int(signals.scope_files or 0))
    chars = max(0, int(signals.context_chars or 0))
    ambiguity = min(1.0, max(0.0, float(signals.ambiguity or 0.0)))
    capability = min(1.0, max(0.0, float(signals.capability if signals.capability is not None else 1.0)))
    kind = str(signals.scope_kind or "edit").strip().lower()

    if files >= _DEFAULT_SCOPE_FILE_LIMIT:
        reasons.append("scope_too_large")
    if chars > _DEFAULT_CONTEXT_LIMIT:
        reasons.append("scope_too_large")
    if kind in _HARD_SCOPE_KINDS:
        reasons.append("capability_limit")
    if capability < 0.55:
        reasons.append("capability_limit")
    if ambiguity >= 0.6:
        reasons.append("low_confidence")
    if signals.remaining_tokens is not None and signals.token_budget > 0:
        if signals.token_budget > int(signals.remaining_tokens):
            reasons.append("budget_exceeded")
    if signals.remaining_time_s is not None and signals.time_budget_s > 0:
        if float(signals.time_budget_s) > float(signals.remaining_time_s):
            reasons.append("budget_exceeded")

    ordered: list[str] = []
    for reason in reasons:
        if reason not in ordered:
            ordered.append(reason)
    hard = bool(ordered)
    obvious_big = (
        files >= _OBVIOUS_BIG_FILES
        or chars > _OBVIOUS_BIG_CONTEXT
        or kind == "architecture"
        or ambiguity >= 0.85
    )
    primary = ordered[0] if ordered else "ok"
    return DemandEstimate(
        scope_files=files,
        context_chars=chars,
        ambiguity=ambiguity,
        capability=capability,
        token_budget=int(signals.token_budget or 0),
        time_budget_s=float(signals.time_budget_s or 0.0),
        scope_kind=kind,
        hard=hard,
        obvious_big=obvious_big,
        reasons=tuple(ordered),
        primary_reason=primary,
    )


@dataclass
class RoutingSettings:
    mode: str = DEFAULT_MODE
    api_cost_cap_usd: float = 0.50
    api_token_cap: int = 40_000
    api_time_cap_s: float = 120.0
    spent_cost_usd: float = 0.0
    spent_tokens: int = 0
    spent_time_s: float = 0.0
    # Optional reference to a custody handle (never the raw key itself).
    key_handle: str = ""
    endpoint: str = ""
    model: str = ""

    def as_dict(self, *, include_preview: bool = True) -> dict[str, Any]:
        out = {
            "mode": self.mode,
            "api_cost_cap_usd": self.api_cost_cap_usd,
            "api_token_cap": self.api_token_cap,
            "api_time_cap_s": self.api_time_cap_s,
            "spent_cost_usd": self.spent_cost_usd,
            "spent_tokens": self.spent_tokens,
            "spent_time_s": self.spent_time_s,
            "key_handle": self.key_handle,
            "endpoint": scrub_text(self.endpoint, max_chars=200) if include_preview else "",
            "model": self.model,
        }
        return out


def validate_settings(raw: Any) -> tuple[RoutingSettings, list[str]]:
    errors: list[str] = []
    settings = RoutingSettings()
    if not isinstance(raw, dict):
        return settings, ["settings_not_object"]
    mode = raw.get("mode", settings.mode)
    if mode not in MODES:
        errors.append("unknown_mode")
        mode = settings.mode
    settings.mode = str(mode)
    for key in ("api_cost_cap_usd", "api_time_cap_s"):
        value = raw.get(key, getattr(settings, key))
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
            errors.append("bad_" + key)
        else:
            setattr(settings, key, float(value))
    tokens = raw.get("api_token_cap", settings.api_token_cap)
    if isinstance(tokens, bool) or not isinstance(tokens, int) or tokens <= 0:
        errors.append("bad_api_token_cap")
    else:
        settings.api_token_cap = int(tokens)
    for key in ("spent_cost_usd", "spent_time_s"):
        value = raw.get(key, getattr(settings, key))
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
            errors.append("bad_" + key)
        else:
            setattr(settings, key, float(value))
    spent_tokens = raw.get("spent_tokens", settings.spent_tokens)
    if isinstance(spent_tokens, bool) or not isinstance(spent_tokens, int) or spent_tokens < 0:
        errors.append("bad_spent_tokens")
    else:
        settings.spent_tokens = int(spent_tokens)
    handle = raw.get("key_handle", "")
    if not isinstance(handle, str) or len(handle) > 64:
        errors.append("bad_key_handle")
    else:
        settings.key_handle = handle
    for key in ("endpoint", "model"):
        value = raw.get(key, "")
        if not isinstance(value, str) or len(value) > 200:
            errors.append("bad_" + key)
        else:
            setattr(settings, key, value)
    return settings, errors


class RoutingSettingsStore:
    """Persisted routing settings (atomic JSON; never stores a raw API key)."""

    def __init__(self, path: Any) -> None:
        self._path = Path(str(path))

    def load(self) -> RoutingSettings:
        if not self._path.exists():
            return RoutingSettings()
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or data.get("version") != SETTINGS_VERSION:
                return RoutingSettings()
            settings, errors = validate_settings(data.get("settings"))
            return settings if not errors else RoutingSettings()
        except Exception:  # noqa: BLE001 - corrupt settings fail closed to default
            return RoutingSettings()

    def save(self, settings: RoutingSettings) -> dict[str, Any]:
        settings, errors = validate_settings(settings.as_dict())
        if errors:
            return {"ok": False, "reason": errors[0], "reasons": errors}
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"version": SETTINGS_VERSION, "settings": settings.as_dict()}
        tmp = self._path.with_suffix(self._path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
        os.replace(tmp, self._path)
        return {"ok": True, "reason": "ok", "settings": settings.as_dict()}


# ---------------------------------------------------------------------------
# Redaction: exactly what would be sent to an API
# ---------------------------------------------------------------------------


def _redact_text(text: str) -> str:
    cleaned = scrub_text(text)
    cleaned = _SECRET_VALUE_RE.sub("[REDACTED]", cleaned)
    cleaned = _SECRET_FIELD_RE.sub(lambda m: m.group(1) + "=[REDACTED]", cleaned)
    return cleaned


def _is_secret_file(path: str) -> bool:
    return bool(_SECRET_ENV_RE.search(str(path or "").replace("\\", "/")))


def prepare_api_payload(
    *,
    instruction: str,
    files: dict[str, str] | None = None,
    model: str = "",
    max_chars: int = 12_000,
) -> dict[str, Any]:
    """Build the redacted API request preview. Secrets never leave."""
    clean_instruction = _redact_text(str(instruction or ""))[:max_chars]
    blocked: list[str] = []
    sent_files: dict[str, str] = {}
    for path, content in sorted((files or {}).items()):
        rel = str(path)
        if _is_secret_file(rel):
            blocked.append(rel)
            continue
        sent_files[rel] = _redact_text(str(content or ""))[:max_chars]
    allowed_keys = ("instruction", "files")
    messages = [
        {"role": "system", "content": "You are a coding assistant returning a JSON tool call."},
        {"role": "user", "content": clean_instruction},
    ]
    return {
        "model": str(model or ""),
        "messages": messages,
        "files": sent_files,
        "blocked_secret_files": blocked,
        "redacted": True,
        "metadata": {"keys_sent": list(allowed_keys)},
        "sent_chars": len(clean_instruction) + sum(len(v) for v in sent_files.values()),
    }


# ---------------------------------------------------------------------------
# Provider adapters (model-independent)
# ---------------------------------------------------------------------------


class LocalJumi2Slot:
    """Adapter for the seated local Jumi^2 slot (provider seam / on-device)."""

    def __init__(self, provider: Any = None) -> None:
        self._provider = provider

    def availability(self) -> tuple[bool, str]:
        provider = self._provider
        if provider is None:
            return False, "jumi2_slot_not_loaded"
        if not hasattr(provider, "propose") and callable(provider):
            try:
                provider = provider()
            except Exception:  # noqa: BLE001
                return False, "jumi2_slot_unavailable"
        if provider is None or not hasattr(provider, "propose"):
            return False, "jumi2_slot_unavailable"
        try:
            from ..model import UnconfiguredModel

            if isinstance(provider, UnconfiguredModel):
                return False, "jumi2_slot_not_loaded"
        except Exception:  # noqa: BLE001
            pass
        try:
            from ..on_device_llm import OnDeviceLLM

            if isinstance(provider, OnDeviceLLM) and not provider.loaded:
                return False, "jumi2_slot_not_loaded"
        except Exception:  # noqa: BLE001
            pass
        return True, "ok"


class OpenAiCompatibleAdapter:
    """Model-independent OpenAI-compatible chat completions adapter.

    The API key is fetched transiently by ``key_provider`` per call; it is
    never stored on the adapter, returned, logged or included in any state.
    With no transport configured the adapter fails closed (no silent network).
    """

    def __init__(
        self,
        *,
        endpoint: str = "",
        model: str = "",
        key_provider: Callable[[], str] | None = None,
        transport: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        settings: RoutingSettings | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._endpoint = str(endpoint or "").strip().rstrip("/")
        self._model = str(model or "").strip()
        self._key_provider = key_provider
        self._transport = transport
        self._settings = settings or RoutingSettings()
        self._clock = clock or time.time

    def key_available(self) -> bool:
        if not callable(self._key_provider):
            return False
        try:
            key = self._key_provider()
        except Exception:  # noqa: BLE001 - custody faults fail closed
            return False
        return isinstance(key, str) and bool(key.strip())

    def budget_guard(self, *, projected_cost_usd: float = 0.0,
                     projected_tokens: int = 0, projected_time_s: float = 0.0) -> dict[str, Any]:
        s = self._settings
        if s.spent_cost_usd + max(0.0, projected_cost_usd) >= s.api_cost_cap_usd:
            return {"ok": False, "reason": "budget_exceeded", "detail": "cost_cap"}
        if s.spent_tokens + max(0, projected_tokens) >= s.api_token_cap:
            return {"ok": False, "reason": "budget_exceeded", "detail": "token_cap"}
        if s.spent_time_s + max(0.0, projected_time_s) >= s.api_time_cap_s:
            return {"ok": False, "reason": "budget_exceeded", "detail": "time_cap"}
        return {"ok": True, "reason": "ok", "detail": ""}

    def complete(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not self._endpoint or not self._model:
            return {"ok": False, "reason": "api_not_configured", "text": "", "usage": {}}
        if not callable(self._transport):
            return {"ok": False, "reason": "api_transport_unavailable", "text": "", "usage": {}}
        if not self.key_available():
            return {"ok": False, "reason": "api_key_missing", "text": "", "usage": {}}
        guard = self.budget_guard()
        if not guard["ok"]:
            return {"ok": False, "reason": guard["reason"], "detail": guard["detail"],
                    "text": "", "usage": {}}
        try:
            key = str(self._key_provider() or "")  # transient, never logged
        except Exception:  # noqa: BLE001
            return {"ok": False, "reason": "api_key_missing", "text": "", "usage": {}}
        request = {
            "url": self._endpoint + "/chat/completions",
            "method": "POST",
            "headers": {"Authorization": "Bearer " + key, "Content-Type": "application/json"},
            "body": {
                "model": self._model,
                "messages": payload.get("messages") or [],
                "temperature": 0,
            },
        }
        started = float(self._clock())
        try:
            reply = self._transport(request)
        except Exception as exc:  # noqa: BLE001 - transport faults are scrubbed
            return {"ok": False, "reason": "api_failed:" + type(exc).__name__,
                    "text": "", "usage": {}}
        elapsed = max(0.0, float(self._clock()) - started)
        if not isinstance(reply, dict):
            return {"ok": False, "reason": "api_bad_reply", "text": "", "usage": {}}
        status = reply.get("status")
        if status != 200:
            reason = "api_permission_denied" if status in (401, 403) else "api_failed"
            return {"ok": False, "reason": reason, "status": status, "text": "", "usage": {}}
        body = reply.get("json") if isinstance(reply.get("json"), dict) else {}
        choices = body.get("choices") if isinstance(body.get("choices"), list) else []
        text = ""
        if choices and isinstance(choices[0], dict):
            message = choices[0].get("message")
            if isinstance(message, dict):
                text = str(message.get("content") or "")
        usage = body.get("usage") if isinstance(body.get("usage"), dict) else {}
        prompt_tokens = int(usage.get("prompt_tokens") or 0)
        completion_tokens = int(usage.get("completion_tokens") or 0)
        total_tokens = prompt_tokens + completion_tokens
        cost = float(body.get("cost_usd") or 0.0)
        s = self._settings
        s.spent_tokens += max(0, total_tokens)
        s.spent_cost_usd += max(0.0, cost)
        s.spent_time_s += elapsed
        return {
            "ok": True,
            "reason": "ok",
            "text": scrub_text(text),
            "usage": {"prompt_tokens": prompt_tokens,
                      "completion_tokens": completion_tokens,
                      "total_tokens": total_tokens,
                      "cost_usd": cost,
                      "elapsed_s": round(elapsed, 3)},
        }


# ---------------------------------------------------------------------------
# Self-check + routing decision
# ---------------------------------------------------------------------------


@dataclass
class AttemptResult:
    """One bounded local/API candidate. Never applied by routing itself."""

    source: str = "local"  # "local" | "api"
    candidate: dict[str, Any] = field(default_factory=dict)
    summary: str = ""
    tool_schema_valid: bool = True
    diff_files: int = 0
    confidence: float = 1.0
    tests_passed: bool = False
    postcondition_verified: bool = False
    tokens_used: int = 0
    elapsed_s: float = 0.0
    available: bool = True
    error: str = ""


def self_check(attempt: AttemptResult, estimate: DemandEstimate) -> dict[str, Any]:
    """Validate a candidate before anything may be applied."""
    issues: list[str] = []
    if isinstance(attempt, FailureAttempt) or not attempt.available:
        issues.append(attempt.error or "attempt_unavailable")
        return {"ok": False, "reason_code": "capability_limit", "issues": issues}
    if attempt.tool_schema_valid is not True:
        issues.append("tool_schema_invalid")
    scope_limit = max(1, estimate.scope_files) + 2
    if attempt.diff_files > scope_limit:
        issues.append("diff_scope_exceeded")
    if float(attempt.confidence) < 0.5:
        issues.append("low_confidence")
    if attempt.tests_passed is not True:
        issues.append("tests_not_passed")
    if attempt.postcondition_verified is not True:
        issues.append("postcondition_not_verified")
    if issues:
        if "tests_not_passed" in issues or "postcondition_not_verified" in issues:
            code = "test_failed"
        elif "low_confidence" in issues:
            code = "low_confidence"
        elif "diff_scope_exceeded" in issues:
            code = "scope_too_large"
        else:
            code = "capability_limit"
        return {"ok": False, "reason_code": code, "issues": issues}
    return {"ok": True, "reason_code": "ok", "issues": []}


class FailureAttempt(AttemptResult):
    def __init__(self, reason: str = "attempt_unavailable") -> None:
        super().__init__(available=False, error=reason)


def decide_route(
    estimate: DemandEstimate,
    settings: RoutingSettings,
    *,
    api_key_available: bool = False,
    api_confirmed: bool = False,
) -> dict[str, Any]:
    """Choose local / bounded-local-then-API / API, with reason codes."""
    mode = settings.mode if settings.mode in MODES else DEFAULT_MODE
    if not estimate.hard:
        return {
            "route": "local",
            "api_prompt": False,
            "api_allowed": False,
            "reason_code": "ok",
            "reason": "",
            "message": "",
            "bounded_local_plan_allowed": True,
            "apply_allowed": False,
        }
    message = API_PROMPT + " (" + API_PROMPT_EN + ")"
    if mode == "local_only":
        return {
            "route": "local_bounded",
            "api_prompt": False,
            "api_allowed": False,
            "reason_code": estimate.primary_reason,
            "reason": "cloud_disabled_local_only",
            "message": "",
            "bounded_local_plan_allowed": True,
            "apply_allowed": False,
        }
    if mode == "ask_before_api":
        if estimate.obvious_big:
            return {
                "route": "api_recommended",
                "api_prompt": True,
                "api_allowed": bool(api_confirmed and api_key_available),
                "reason_code": estimate.primary_reason,
                "reason": estimate.primary_reason,
                "message": message,
                "bounded_local_plan_allowed": True,
                "apply_allowed": False,
            }
        return {
            "route": "local_bounded_then_api_prompt",
            "api_prompt": False,  # prompt only after bounded attempt fails self-check
            "api_allowed": bool(api_confirmed and api_key_available),
            "reason_code": estimate.primary_reason,
            "reason": estimate.primary_reason,
            "message": message,
            "bounded_local_plan_allowed": True,
            "apply_allowed": False,
        }
    # auto_with_key
    if not api_key_available:
        return {
            "route": "local_bounded",
            "api_prompt": False,
            "api_allowed": False,
            "reason_code": "api_key_missing",
            "reason": "api_key_missing",
            "message": "",
            "bounded_local_plan_allowed": True,
            "apply_allowed": False,
        }
    guard = OpenAiCompatibleAdapter(settings=settings).budget_guard()
    if not guard["ok"]:
        return {
            "route": "stop",
            "api_prompt": True,
            "api_allowed": False,
            "reason_code": "budget_exceeded",
            "reason": "budget_exceeded:" + str(guard.get("detail") or ""),
            "message": message,
            "bounded_local_plan_allowed": True,
            "apply_allowed": False,
        }
    return {
        "route": "api",
        "api_prompt": False,
        "api_allowed": True,
        "reason_code": estimate.primary_reason,
        "reason": estimate.primary_reason,
        "message": "",
        "bounded_local_plan_allowed": True,
        "apply_allowed": False,
    }


def route_and_attempt(
    signals: DemandSignals,
    settings: RoutingSettings,
    *,
    local_slot: LocalJumi2Slot | None = None,
    local_attempt: Callable[[DemandEstimate], AttemptResult] | None = None,
    api_adapter: OpenAiCompatibleAdapter | None = None,
    api_payload: dict[str, Any] | None = None,
    api_parse: Callable[[str], AttemptResult] | None = None,
    api_confirmed: bool = False,
    verify_gate: Callable[[AttemptResult], bool] | None = None,
) -> dict[str, Any]:
    """Run routing + bounded attempts; never applies a candidate itself.

    ``verify_gate`` is the existing apply gate (plan preview -> permission ->
    diff/hunk approve -> isolated test -> postcondition verify). It is called
    only for a candidate that passed the self-check, and ``apply_allowed`` is
    true only when it returns True; this module never writes project files.
    """
    estimate = estimate_demand(signals)
    slot = local_slot or LocalJumi2Slot(None)
    local_ok, local_reason = slot.availability()
    api_key = bool(api_adapter and api_adapter.key_available())
    decision = decide_route(
        estimate, settings, api_key_available=api_key, api_confirmed=api_confirmed
    )
    out: dict[str, Any] = {
        "estimate": estimate.as_dict(),
        "settings_mode": settings.mode,
        "route": decision["route"],
        "reason_code": decision["reason_code"],
        "reason": decision["reason"],
        "api_prompt": bool(decision["api_prompt"]),
        "api_message": decision["message"] if decision["api_prompt"] else "",
        "bounded_local_plan_allowed": bool(decision["bounded_local_plan_allowed"]),
        "best_effort": {},
        "api_used": False,
        "api_preview": {},
        "final_source": "",
        "verified": False,
        "apply_allowed": False,
        "stopped_before_apply": False,
        "local_available": local_ok,
        "local_reason": local_reason,
    }

    def _run_local() -> AttemptResult:
        if not local_ok or not callable(local_attempt):
            return FailureAttempt(local_reason or "local_attempt_unavailable")
        try:
            result = local_attempt(estimate)
        except Exception as exc:  # noqa: BLE001 - local fault fails closed
            return FailureAttempt("local_failed:" + type(exc).__name__)
        if not isinstance(result, AttemptResult):
            return FailureAttempt("local_bad_result")
        return result

    def _try_api() -> dict[str, Any]:
        if api_adapter is None or not callable(api_parse):
            return {"ok": False, "reason": "api_not_configured"}
        payload = api_payload or {"messages": [], "files": {}, "model": ""}
        out["api_preview"] = {
            "model": payload.get("model", ""),
            "files": sorted((payload.get("files") or {}).keys()),
            "blocked_secret_files": list(payload.get("blocked_secret_files") or []),
            "sent_chars": int(payload.get("sent_chars") or 0),
            "redacted": True,
        }
        reply = api_adapter.complete(payload)
        if not reply.get("ok"):
            return {"ok": False, "reason": str(reply.get("reason") or "api_failed")}
        attempt = api_parse(str(reply.get("text") or ""))
        if not isinstance(attempt, AttemptResult):
            return {"ok": False, "reason": "api_bad_result"}
        attempt.source = "api"
        out["api_used"] = True
        return {"ok": True, "attempt": attempt}

    def _finish(attempt: AttemptResult, *, source: str) -> None:
        check = self_check(attempt, estimate)
        out["best_effort"] = {
            "source": source,
            "summary": scrub_text(attempt.summary, max_chars=200),
            "schema_valid": bool(attempt.tool_schema_valid),
            "diff_files": int(attempt.diff_files),
            "confidence": float(attempt.confidence),
            "tests_passed": bool(attempt.tests_passed),
            "postcondition_verified": bool(attempt.postcondition_verified),
        }
        out["final_source"] = source
        if not check["ok"]:
            out["reason_code"] = check["reason_code"]
            out["issues"] = check["issues"]
            out["verified"] = False
            out["apply_allowed"] = False
            out["stopped_before_apply"] = True
            return
        gate_ok = True
        if callable(verify_gate):
            try:
                gate_ok = bool(verify_gate(attempt))
            except Exception:  # noqa: BLE001 - gate fault fails closed
                gate_ok = False
        if not gate_ok:
            out["reason_code"] = "test_failed"
            out["verified"] = False
            out["apply_allowed"] = False
            out["stopped_before_apply"] = True
            return
        out["reason_code"] = "ok"
        out["verified"] = True
        out["apply_allowed"] = True

    route = decision["route"]
    if route == "local":
        attempt = _run_local()
        if not attempt.available:
            # Even an easy job cannot be faked when the local slot is missing.
            out["reason_code"] = "capability_limit"
            out["reason"] = attempt.error
            out["verified"] = False
            out["apply_allowed"] = False
            out["stopped_before_apply"] = True
            return out
        _finish(attempt, source="local")
        return out

    if route == "api_recommended":
        # Up-front recommendation: a bounded local plan may be shown, never applied.
        plan_attempt = _run_local() if callable(local_attempt) else None
        if isinstance(plan_attempt, AttemptResult) and plan_attempt.available:
            out["best_effort"] = {
                "source": "local_plan",
                "summary": scrub_text(plan_attempt.summary, max_chars=200),
                "schema_valid": bool(plan_attempt.tool_schema_valid),
                "diff_files": int(plan_attempt.diff_files),
                "confidence": float(plan_attempt.confidence),
                "tests_passed": bool(plan_attempt.tests_passed),
                "postcondition_verified": bool(plan_attempt.postcondition_verified),
            }
        if api_confirmed and decision["api_allowed"]:
            api_result = _try_api()
            if api_result.get("ok"):
                _finish(api_result["attempt"], source="api")
                return out
            out["reason"] = str(api_result.get("reason"))
        out["api_prompt"] = True
        out["api_message"] = decision["message"]
        out["verified"] = False
        out["apply_allowed"] = False
        out["stopped_before_apply"] = True
        return out

    if route == "stop":
        out["api_prompt"] = True
        out["api_message"] = decision["message"]
        out["stopped_before_apply"] = True
        return out

    if route == "api":
        api_result = _try_api()
        if api_result.get("ok"):
            _finish(api_result["attempt"], source="api")
            return out
        out["reason_code"] = str(api_result.get("reason") or "capability_limit")
        if out["reason_code"] == "budget_exceeded":
            out["api_prompt"] = True
            out["api_message"] = decision["message"] or API_PROMPT
        out["stopped_before_apply"] = True
        return out

    # local_bounded / local_bounded_then_api_prompt (ask mode, hard but smaller,
    # or local_only, or auto without key).
    attempt = _run_local()
    _finish(attempt, source="local") if attempt.available else None
    if not attempt.available:
        check = self_check(attempt, estimate)
        out["reason_code"] = check["reason_code"]
        out["issues"] = check["issues"]
        out["best_effort"] = {"source": "local", "summary": "", "schema_valid": False,
                              "diff_files": 0, "confidence": 0.0,
                              "tests_passed": False, "postcondition_verified": False}
    if out["verified"]:
        return out
    if route == "local_bounded_then_api_prompt":
        out["api_prompt"] = True
        out["api_message"] = decision["message"]
        out["stopped_before_apply"] = True
        if api_confirmed and decision["api_allowed"]:
            api_result = _try_api()
            if api_result.get("ok"):
                _finish(api_result["attempt"], source="api")
                return out
            out["api_prompt"] = True
            out["reason"] = str(api_result.get("reason"))
        return out
    if decision["reason_code"] == "api_key_missing":
        out["reason_code"] = "api_key_missing"
    out["stopped_before_apply"] = True
    return out
