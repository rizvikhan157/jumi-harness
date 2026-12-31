"""Jumi Flex: bring-your-own-key provider connections for Jumi Harness (30 Dec 2026).

Product name stays Jumi Harness. Jumi Flex lets the user connect whichever API
provider they wish (OpenAI, Anthropic, Google Gemini, DeepSeek, OpenRouter, or
a generic OpenAI-compatible endpoint with a custom base URL). Presets only
fill the base URL + request format; the model name is always typed/edited by
the user (no hard-coded model is locked). Each preset has a small clearly
named adapter with the right wire shape; a format mismatch or unknown provider
returns an honest reason (`endpoint_invalid`, `model_not_found`, ...) - never
a fake success.

Seated rules reused:
  * `capability_routing.py`: Jumi^2 default, bounded local best effort,
    self-check, stop before a bad apply, API suggestion message + reason
    codes; API output only becomes a proposal and still needs the existing
    diff preview -> permission -> test -> postcondition verify gate;
  * `secretfree.py`: `.env*` files, tokens, passwords and relay/GitHub tokens
    are blocked/redacted before any payload leaves; the payload preview lists
    the blocked files;
  * `egress.py` ledger: every Flex API call is recorded key-free; and
  * the Android Keystore custody pattern (the raw key lives in custody /
    Keystore; settings JSON only records a `key_present` flag - never the
    key, not in logs, state, preview, error text or the ledger).

Flex mode: ``off`` (never call the API) / ``ask`` (default: show the redacted
preview first, call only after explicit user confirmation) / ``auto`` (call
within the user's token/time/cost caps; a cap hit stops with
``budget_exceeded`` instead of calling silently).
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .pocket_runtime.capability_routing import (
    API_PROMPT,
    AttemptResult,
    DemandEstimate,
    DemandSignals,
    LocalJumi2Slot,
    RoutingSettings,
    estimate_demand,
    prepare_api_payload,
    route_and_attempt,
)
from .pocket_runtime.egress import EgressLedger
from .pocket_runtime.secretfree import scrub_obj, scrub_text

FLEX_SETTINGS_VERSION = 1
FLEX_MODES = ("off", "ask", "auto")
DEFAULT_FLEX_MODE = "ask"
ACTIVE_MODELS = ("jumi2", "flex")
DEFAULT_ACTIVE_MODEL = "jumi2"
MAX_ENDPOINT_CHARS = 300
MAX_MODEL_CHARS = 120
MAX_KEY_CHARS = 512
MAX_RESPONSE_BYTES = 256 * 1024
MAX_HOPS = 3

_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,119}$")
_PROVIDER_ID_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")


@dataclass(frozen=True)
class ProviderPreset:
    id: str
    label: str
    base_url: str  # "" for generic: the user supplies the custom base URL
    format: str  # "openai" | "anthropic" | "gemini"


#: Exactly the six provider presets; model names are NEVER baked in here.
PROVIDER_PRESETS: tuple[ProviderPreset, ...] = (
    ProviderPreset("openai", "OpenAI", "https://api.openai.com/v1", "openai"),
    ProviderPreset("anthropic", "Anthropic", "https://api.anthropic.com/v1", "anthropic"),
    ProviderPreset("google_gemini", "Google Gemini",
                   "https://generativelanguage.googleapis.com/v1beta", "gemini"),
    ProviderPreset("deepseek", "DeepSeek", "https://api.deepseek.com/v1", "openai"),
    ProviderPreset("openrouter", "OpenRouter", "https://openrouter.ai/api/v1", "openai"),
    ProviderPreset("generic", "Generic OpenAI-compatible (custom base URL)", "", "openai"),
)
PRESET_BY_ID: dict[str, ProviderPreset] = {p.id: p for p in PROVIDER_PRESETS}


class EndpointInvalid(ValueError):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def validate_provider_endpoint(url: Any, *, allow_localhost: bool = False) -> str:
    """Validate a provider base URL; returns the cleaned URL or raises.

    Rules: HTTPS only; no userinfo (`@` trick refused); port must be 443;
    loopback, private, link-local/cloud-metadata (169.254.169.254), reserved,
    multicast and unspecified literals are refused; `.local`/`.internal` style
    hostnames refused; control characters refused. `allow_localhost=True` is
    only for explicit CI/mock transports, never for saved settings.
    """
    if not isinstance(url, str):
        raise EndpointInvalid("endpoint_invalid")
    text = url.strip()
    if not text or len(text) > MAX_ENDPOINT_CHARS:
        raise EndpointInvalid("endpoint_invalid")
    if any(ord(ch) <= 32 or ord(ch) == 127 for ch in text):
        raise EndpointInvalid("endpoint_invalid")
    try:
        parts = urllib.parse.urlsplit(text)
        port = parts.port
    except ValueError:
        raise EndpointInvalid("endpoint_invalid") from None
    if parts.scheme.lower() != "https" or not parts.hostname:
        raise EndpointInvalid("not_https")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise EndpointInvalid("userinfo_not_allowed")
    if port is not None and port != 443:
        raise EndpointInvalid("bad_port")
    if parts.fragment or "?" in text:
        raise EndpointInvalid("endpoint_invalid")
    host = parts.hostname.lower().rstrip(".")
    if allow_localhost and host in ("localhost", "127.0.0.1", "::1"):
        return text.rstrip("/")
    if host == "localhost" or host.endswith(
        (".local", ".internal", ".home", ".lan", ".localhost")
    ):
        raise EndpointInvalid("loopback_blocked")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None:
        if ip.is_loopback:
            raise EndpointInvalid("loopback_blocked")
        if ip.is_link_local or str(ip) == "169.254.169.254":
            raise EndpointInvalid("metadata_or_link_local_blocked")
        if ip.is_private or ip.is_reserved or ip.is_multicast or ip.is_unspecified:
            raise EndpointInvalid("private_address_blocked")
    return text.rstrip("/")


def _host_of(url: str) -> str:
    try:
        return (urllib.parse.urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


class _ValidatedRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Re-validate every redirect hop against the endpoint safety rule."""

    def __init__(self, allow_localhost: bool = False) -> None:
        self._allow_localhost = allow_localhost
        self.hops = 0

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        self.hops += 1
        if self.hops > MAX_HOPS:
            raise EndpointInvalid("redirect_refused")
        try:
            validate_provider_endpoint(newurl, allow_localhost=self._allow_localhost)
        except EndpointInvalid:
            raise
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class FlexHttpTransport:
    """Seated-style HTTPS JSON transport (stdlib only, redirects re-validated).

    With no opener configured it uses urllib with redirect re-validation;
    network errors map to an honest `network_failed` - no dependency added.
    """

    def __init__(self, *, allow_localhost: bool = False, timeout_s: float = 20.0) -> None:
        self._allow_localhost = allow_localhost
        self._timeout = float(timeout_s)

    def __call__(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        body: dict[str, Any] | None,
    ) -> dict[str, Any]:
        try:
            validate_provider_endpoint(url, allow_localhost=self._allow_localhost)
        except EndpointInvalid as exc:
            return {"status": 0, "json": None, "text": "", "error": "endpoint_invalid",
                    "detail": exc.reason}
        data = json.dumps(body).encode("utf-8") if body is not None else None
        clean_headers = {k: v for k, v in headers.items() if k.lower() != "authorization"}
        if data is not None:
            clean_headers.setdefault("Content-Type", "application/json")
        request = urllib.request.Request(url, data=data, headers=clean_headers, method=method)
        # Auth header attached transiently; the handler may not log it.
        for key, value in headers.items():
            if key.lower() == "authorization":
                request.add_header("Authorization", value)
        opener = urllib.request.build_opener(_ValidatedRedirectHandler(self._allow_localhost))
        try:
            with opener.open(request, timeout=self._timeout) as response:
                raw = response.read(MAX_RESPONSE_BYTES)
                text = raw.decode("utf-8", errors="replace")
                parsed = None
                try:
                    parsed = json.loads(text) if text else None
                except ValueError:
                    parsed = None
                return {"status": int(response.status), "json": parsed, "text": text}
        except EndpointInvalid as exc:
            return {"status": 0, "json": None, "text": "", "error": "endpoint_invalid",
                    "detail": exc.reason}
        except urllib.error.HTTPError as exc:
            try:
                raw = exc.read(MAX_RESPONSE_BYTES)
                text = raw.decode("utf-8", errors="replace")
                parsed = None
                try:
                    parsed = json.loads(text) if text else None
                except ValueError:
                    parsed = None
            except Exception:  # noqa: BLE001
                text, parsed = "", None
            return {"status": int(exc.code), "json": parsed, "text": text}
        except Exception as exc:  # noqa: BLE001 - network faults are honest
            return {"status": 0, "json": None, "text": "", "error": "network_failed",
                    "detail": type(exc).__name__}


def _unwrap_provider_reply(reply: Any) -> tuple[int, dict[str, Any] | None, str, str]:
    """(status, json, error, detail) from either a transport reply or raw dict."""
    if not isinstance(reply, dict):
        return 0, None, "network_failed", "bad_reply"
    status = reply.get("status")
    http = int(status) if isinstance(status, int) and not isinstance(status, bool) else 0
    err = str(reply.get("error") or "")
    detail = str(reply.get("detail") or "")
    body = reply.get("json") if isinstance(reply.get("json"), dict) else None
    return http, body, err, detail


def _classify_http(http: int, body: dict[str, Any] | None, raw_text: str) -> str:
    if http in (200, 201):
        return "ok"
    if http in (401, 403):
        return "auth_failed"
    if http == 404:
        return "model_not_found"
    if http == 400:
        message = json.dumps(body or {}).lower() + " " + raw_text.lower()
        if "model" in message:
            return "model_not_found"
        return "endpoint_invalid"
    if http == 429:
        return "rate_limited"
    if http == 0:
        return "network_failed"
    if http >= 500:
        return "network_failed"
    return "endpoint_invalid"


class ProviderAdapter:
    """Base adapter: one preset's request format. Model is always user-typed."""

    provider_id = ""
    format = "openai"

    def __init__(self, *, model: str, base_url: str | None = None) -> None:
        preset = PRESET_BY_ID.get(self.provider_id)
        if preset is None:
            raise EndpointInvalid("provider_unknown")
        base = (base_url if base_url is not None else preset.base_url).strip()
        if preset.id == "generic" and not base:
            raise EndpointInvalid("generic_base_url_required")
        self.preset = preset
        self.base_url = validate_provider_endpoint(base)
        self.model = "" if model is None else str(model).strip()
        if not _MODEL_RE.match(self.model):
            self.model_valid = False
        else:
            self.model_valid = True

    # -- wire shapes ---------------------------------------------------------

    def _path(self) -> str:
        if self.format == "anthropic":
            return "/messages"
        if self.format == "gemini":
            return "/models/" + urllib.parse.quote(self.model, safe=".-_") + ":generateContent"
        return "/chat/completions"

    def _headers(self, api_key: str) -> dict[str, str]:
        if self.format == "anthropic":
            return {
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
                "Content-Type": "application/json",
            }
        if self.format == "gemini":
            return {"x-goog-api-key": api_key, "Content-Type": "application/json"}
        return {
            "Authorization": "Bearer " + api_key,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    def _body(self, prompt: str, max_tokens: int) -> dict[str, Any]:
        if self.format == "anthropic":
            return {
                "model": self.model,
                "max_tokens": max_tokens,
                "messages": [{"role": "user", "content": prompt}],
            }
        if self.format == "gemini":
            return {
                "contents": [{"role": "user", "parts": [{"text": prompt}]}],
                "generationConfig": {"maxOutputTokens": max_tokens},
            }
        return {
            "model": self.model,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": max_tokens,
            "temperature": 0,
        }

    def build_request(self, api_key: str, prompt: str, max_tokens: int = 512) -> dict[str, Any]:
        return {
            "method": "POST",
            "url": self.base_url + self._path(),
            "headers": self._headers(api_key),
            "body": self._body(prompt, max_tokens),
        }

    def parse_reply(self, reply: Any) -> dict[str, Any]:
        http, body, err, detail = _unwrap_provider_reply(reply)
        if err == "endpoint_invalid":
            return {"ok": False, "status": "endpoint_invalid", "reason": detail or "endpoint_invalid",
                    "text": "", "usage": {}}
        if err:
            token = str(err).strip().lower()
            if "json" in token or "decode" in token or "parse" in token or "malformed" in token:
                status, reason = "bad_response", "malformed_json"
            elif "timeout" in token or "timed_out" in token:
                status, reason = "timeout", "timeout"
            else:
                status, reason = "network_failed", (detail or "network_failed")
            return {"ok": False, "status": status, "reason": reason,
                    "text": "", "usage": {}}
        kind = _classify_http(http, body, str((reply or {}).get("text") or ""))
        if kind == "rate_limited":
            retry_after = ""
            headers = (reply or {}).get("headers") if isinstance(reply, dict) else None
            if isinstance(headers, dict):
                for key, value in headers.items():
                    if str(key).lower() == "retry-after":
                        retry_after = str(value)[:32]
            hint = "Provider rate limit. Wait a moment and retry."
            if retry_after:
                hint += " Retry-After: " + retry_after + "s"
            return {"ok": False, "status": "rate_limited", "reason": "rate_limited",
                    "retry_hint": hint, "retry_after_s": retry_after,
                    "text": "", "usage": {}}
        if kind != "ok":
            return {"ok": False, "status": kind, "reason": kind, "text": "", "usage": {}}
        text = ""
        usage: dict[str, Any] = {}
        try:
            if self.format == "anthropic":
                blocks = body.get("content") if isinstance(body, dict) else None
                if isinstance(blocks, list):
                    text = "".join(str(b.get("text") or "") for b in blocks if isinstance(b, dict))
                u = body.get("usage") if isinstance(body, dict) else {}
                if isinstance(u, dict):
                    usage = {"prompt_tokens": int(u.get("input_tokens") or 0),
                             "completion_tokens": int(u.get("output_tokens") or 0)}
            elif self.format == "gemini":
                cands = body.get("candidates") if isinstance(body, dict) else None
                if isinstance(cands, list) and cands and isinstance(cands[0], dict):
                    content = cands[0].get("content")
                    if isinstance(content, dict) and isinstance(content.get("parts"), list):
                        text = "".join(str(p.get("text") or "") for p in content["parts"]
                                       if isinstance(p, dict))
                u = body.get("usageMetadata") if isinstance(body, dict) else {}
                if isinstance(u, dict):
                    usage = {"prompt_tokens": int(u.get("promptTokenCount") or 0),
                             "completion_tokens": int(u.get("candidatesTokenCount") or 0)}
            else:
                choices = body.get("choices") if isinstance(body, dict) else None
                if isinstance(choices, list) and choices and isinstance(choices[0], dict):
                    msg = choices[0].get("message")
                    if isinstance(msg, dict):
                        text = str(msg.get("content") or "")
                u = body.get("usage") if isinstance(body, dict) else {}
                if isinstance(u, dict):
                    usage = {"prompt_tokens": int(u.get("prompt_tokens") or 0),
                             "completion_tokens": int(u.get("completion_tokens") or 0)}
        except Exception:  # noqa: BLE001 - malformed reply never crashes
            return {"ok": False, "status": "endpoint_invalid", "reason": "bad_reply_shape",
                    "text": "", "usage": {}}
        if not text.strip():
            return {"ok": False, "status": "endpoint_invalid", "reason": "empty_reply",
                    "text": "", "usage": {}}
        provider_total = int(usage.get("prompt_tokens", 0)) + int(usage.get("completion_tokens", 0))
        if provider_total <= 0:
            # Provider returned no usage numbers: expose only a labeled local
            # estimate (never invent exact billing).
            estimate = max(1, len(text) // 4)
            usage = {"prompt_tokens": 0, "completion_tokens": estimate,
                     "total_tokens": estimate, "estimated": True}
        else:
            usage["total_tokens"] = provider_total
            usage["estimated"] = False
        return {"ok": True, "status": "connected", "reason": "ok",
                "text": scrub_text(text), "usage": usage}


class OpenAiAdapter(ProviderAdapter):
    provider_id = "openai"
    format = "openai"


class AnthropicAdapter(ProviderAdapter):
    provider_id = "anthropic"
    format = "anthropic"


class GeminiAdapter(ProviderAdapter):
    provider_id = "google_gemini"
    format = "gemini"


class DeepSeekAdapter(ProviderAdapter):
    provider_id = "deepseek"
    format = "openai"


class OpenRouterAdapter(ProviderAdapter):
    provider_id = "openrouter"
    format = "openai"


class GenericOpenAiCompatibleAdapter(ProviderAdapter):
    provider_id = "generic"
    format = "openai"


ADAPTERS: dict[str, type[ProviderAdapter]] = {
    "openai": OpenAiAdapter,
    "anthropic": AnthropicAdapter,
    "google_gemini": GeminiAdapter,
    "deepseek": DeepSeekAdapter,
    "openrouter": OpenRouterAdapter,
    "generic": GenericOpenAiCompatibleAdapter,
}


def adapter_for(provider_id: Any, *, model: Any, base_url: Any = None) -> ProviderAdapter:
    if not isinstance(provider_id, str) or provider_id not in ADAPTERS:
        raise EndpointInvalid("provider_unknown")
    return ADAPTERS[provider_id](model=str(model or ""), base_url=base_url)


# ---------------------------------------------------------------------------
# Settings + key custody interface
# ---------------------------------------------------------------------------


class FlexKeyCustody:
    """Key custody seam: the real key lives in Android Keystore custody."""

    def has_key(self) -> bool:  # pragma: no cover - interface
        return False

    def load_key(self) -> str:  # pragma: no cover - interface
        return ""

    def save_key(self, key: str) -> None:  # pragma: no cover - interface
        raise NotImplementedError

    def delete_key(self) -> None:  # pragma: no cover - interface
        raise NotImplementedError


class NullKeyCustody(FlexKeyCustody):
    """Fail-closed default: no custody attached, no key ever available."""


class MemoryKeyCustody(FlexKeyCustody):
    """TEST ONLY custody: holds the key in memory, never on disk."""

    def __init__(self, key: str = "") -> None:
        self._key = key

    def has_key(self) -> bool:
        return bool(self._key)

    def load_key(self) -> str:
        return self._key

    def save_key(self, key: str) -> None:
        self._key = key

    def delete_key(self) -> None:
        self._key = ""


@dataclass
class FlexSettings:
    active_model: str = DEFAULT_ACTIVE_MODEL  # "jumi2" | "flex"
    flex_mode: str = DEFAULT_FLEX_MODE  # "off" | "ask" | "auto"
    provider_id: str = "openai"
    model: str = ""
    base_url: str = ""
    key_present: bool = False
    verified: bool = False
    verified_signature: str = ""
    token_cap: int = 40_000
    time_cap_s: float = 120.0
    cost_cap_usd: float = 0.50
    spent_tokens: int = 0
    spent_time_s: float = 0.0
    spent_cost_usd: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "active_model": self.active_model,
            "flex_mode": self.flex_mode,
            "provider_id": self.provider_id,
            "model": self.model,
            "base_url": scrub_text(self.base_url, max_chars=MAX_ENDPOINT_CHARS),
            "key_present": bool(self.key_present),
            "verified": bool(self.verified),
            "verified_signature": self.verified_signature,
            "token_cap": self.token_cap,
            "time_cap_s": self.time_cap_s,
            "cost_cap_usd": self.cost_cap_usd,
            "spent_tokens": self.spent_tokens,
            "spent_time_s": self.spent_time_s,
            "spent_cost_usd": self.spent_cost_usd,
        }

    def signature(self) -> str:
        return "|".join([self.provider_id, self.model, self.base_url])


def validate_flex_settings(raw: Any) -> tuple[FlexSettings, list[str]]:
    settings = FlexSettings()
    errors: list[str] = []
    if not isinstance(raw, dict):
        return settings, ["settings_not_object"]
    active = raw.get("active_model", settings.active_model)
    if active not in ACTIVE_MODELS:
        errors.append("unknown_active_model")
        active = DEFAULT_ACTIVE_MODEL
    settings.active_model = active
    mode = raw.get("flex_mode", settings.flex_mode)
    if mode not in FLEX_MODES:
        errors.append("unknown_flex_mode")
        mode = DEFAULT_FLEX_MODE
    settings.flex_mode = mode
    provider = raw.get("provider_id", settings.provider_id)
    if provider not in PRESET_BY_ID:
        errors.append("unknown_provider")
        provider = "openai"
    settings.provider_id = provider
    model = raw.get("model", "")
    settings.model = str(model) if isinstance(model, str) and len(model) <= MAX_MODEL_CHARS else ""
    base_url = raw.get("base_url", "")
    settings.base_url = str(base_url) if isinstance(base_url, str) else ""
    for flag in ("key_present", "verified"):
        value = raw.get(flag, False)
        setattr(settings, flag, bool(value) if isinstance(value, bool) else False)
    sig = raw.get("verified_signature", "")
    settings.verified_signature = str(sig) if isinstance(sig, str) else ""
    for key, minimum in (("token_cap", 1), ("time_cap_s", 1.0), ("cost_cap_usd", 0.01)):
        value = raw.get(key, getattr(settings, key))
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value < minimum:
            errors.append("bad_" + key)
        else:
            setattr(settings, key, type(getattr(settings, key))(value))
    for key in ("spent_tokens", "spent_time_s", "spent_cost_usd"):
        value = raw.get(key, 0)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
            errors.append("bad_" + key)
        else:
            setattr(settings, key, value)
    return settings, errors


class FlexSettingsStore:
    def __init__(self, path: Any) -> None:
        self._path = Path(str(path))

    def load(self) -> FlexSettings:
        if not self._path.exists():
            return FlexSettings()
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or data.get("version") != FLEX_SETTINGS_VERSION:
                return FlexSettings()
            settings, errors = validate_flex_settings(data.get("settings"))
            return settings if not errors else FlexSettings()
        except Exception:  # noqa: BLE001
            return FlexSettings()

    def save(self, settings: FlexSettings) -> dict[str, Any]:
        clean, errors = validate_flex_settings(settings.as_dict())
        if errors:
            return {"ok": False, "reason": errors[0], "reasons": errors}
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(self._path.suffix + ".tmp")
        tmp.write_text(json.dumps({"version": FLEX_SETTINGS_VERSION,
                                   "settings": clean.as_dict()}, sort_keys=True),
                       encoding="utf-8")
        os.replace(tmp, self._path)
        return {"ok": True, "reason": "ok", "settings": clean.as_dict()}


# ---------------------------------------------------------------------------
# Flex service: setup, test connection, key custody, API calls + ledger
# ---------------------------------------------------------------------------


class FlexService:
    def __init__(
        self,
        store: FlexSettingsStore,
        *,
        custody: FlexKeyCustody | None = None,
        transport: Callable[[str, str, dict[str, str], dict[str, Any] | None], dict[str, Any]] | None = None,
        ledger: EgressLedger | None = None,
        clock: Callable[[], float] | None = None,
        allow_localhost: bool = False,
    ) -> None:
        self._store = store
        self._custody = custody or NullKeyCustody()
        self._transport = transport or FlexHttpTransport(allow_localhost=allow_localhost)
        self._ledger = ledger
        self._clock = clock or time.time

    # -- settings / UI status ------------------------------------------------

    def status(self) -> dict[str, Any]:
        s = self._store.load()
        key_present = bool(self._custody.has_key() or s.key_present)
        out = {
            "ok": True,
            "active_model": s.active_model,
            "flex_mode": s.flex_mode,
            "provider_id": s.provider_id,
            "provider_label": PRESET_BY_ID[s.provider_id].label if s.provider_id in PRESET_BY_ID else "",
            "model": s.model,
            "base_url": s.base_url or (PRESET_BY_ID[s.provider_id].base_url
                                       if s.provider_id in PRESET_BY_ID else ""),
            "key_present": key_present,
            "verified": bool(s.verified and s.signature() == s.verified_signature),
            "token_cap": s.token_cap,
            "time_cap_s": s.time_cap_s,
            "cost_cap_usd": s.cost_cap_usd,
            "spent_tokens": s.spent_tokens,
            "spent_time_s": s.spent_time_s,
            "spent_cost_usd": s.spent_cost_usd,
            "presets": [{"id": p.id, "label": p.label, "base_url": p.base_url,
                         "format": p.format} for p in PROVIDER_PRESETS],
        }
        return scrub_obj(out)

    def save_config(
        self,
        provider_id: Any,
        model: Any,
        base_url: Any = "",
        *,
        api_key_input: Any = "",
        remove_key: bool = False,
        key_present: Any = None,
    ) -> dict[str, Any]:
        """Validate + persist provider config; key goes to custody only."""
        if provider_id not in PRESET_BY_ID:
            return {"ok": False, "reason": "unknown_provider", "key_present": False}
        preset = PRESET_BY_ID[provider_id]
        clean_model = str(model or "").strip()
        if not _MODEL_RE.match(clean_model):
            return {"ok": False, "reason": "model_not_found", "key_present": False}
        raw_base = str(base_url or "").strip() or preset.base_url
        if preset.id == "generic" and not raw_base:
            return {"ok": False, "reason": "endpoint_invalid", "key_present": False}
        try:
            clean_base = validate_provider_endpoint(raw_base)
        except EndpointInvalid as exc:
            return {"ok": False, "reason": "endpoint_invalid", "detail": exc.reason,
                    "key_present": False}
        settings = self._store.load()
        key_now = bool(settings.key_present or self._custody.has_key())
        if remove_key is True:
            try:
                self._custody.delete_key()
            except Exception:  # noqa: BLE001
                pass
            key_now = False
        elif isinstance(api_key_input, str) and api_key_input.strip():
            key = api_key_input.strip()
            if len(key) > MAX_KEY_CHARS:
                return {"ok": False, "reason": "api_key_invalid", "key_present": key_now}
            try:
                self._custody.save_key(key)
            except Exception:  # noqa: BLE001 - custody fault keeps previous state
                return {"ok": False, "reason": "custody_unavailable", "key_present": key_now}
            key_now = True
        elif key_present is not None:
            # Host-managed custody (Android Keystore): only the presence flag
            # is recorded here; the raw key never reaches Python settings.
            key_now = bool(key_present)
        settings.provider_id = provider_id
        settings.model = clean_model
        settings.base_url = clean_base
        settings.key_present = key_now
        new_sig = settings.signature()
        if settings.verified and settings.verified_signature != new_sig:
            settings.verified = False
        saved = self._store.save(settings)
        if not saved["ok"]:
            return {"ok": False, "reason": saved["reason"], "key_present": key_now}
        return {"ok": True, "reason": "ok", "provider_id": provider_id,
                "provider_label": preset.label, "model": clean_model,
                "base_url": clean_base, "key_present": key_now,
                "flex_mode": settings.flex_mode, "active_model": settings.active_model}

    def set_mode(self, mode: Any) -> dict[str, Any]:
        if mode not in FLEX_MODES:
            return {"ok": False, "reason": "unknown_flex_mode"}
        settings = self._store.load()
        settings.flex_mode = mode
        saved = self._store.save(settings)
        return {"ok": bool(saved["ok"]), "reason": saved.get("reason", ""), "flex_mode": mode}

    def set_active_model(self, choice: Any) -> dict[str, Any]:
        if choice not in ACTIVE_MODELS:
            return {"ok": False, "reason": "unknown_active_model"}
        settings = self._store.load()
        if choice == "flex":
            ok, reason = self._flex_ready_reason(settings)
            if not ok:
                return {"ok": False, "reason": reason, "active_model": settings.active_model}
        settings.active_model = choice
        saved = self._store.save(settings)
        return {"ok": bool(saved["ok"]), "reason": saved.get("reason", ""),
                "active_model": choice,
                "pill_label": "Jumi Flex" if choice == "flex" else "Jumi^2"}

    def _flex_ready_reason(self, settings: FlexSettings) -> tuple[bool, str]:
        if settings.provider_id not in PRESET_BY_ID:
            return False, "unknown_provider"
        if not _MODEL_RE.match(settings.model or ""):
            return False, "model_not_found"
        key_present = bool(settings.key_present or self._custody.has_key())
        if not key_present:
            return False, "api_key_missing"
        if not (settings.verified and settings.verified_signature == settings.signature()):
            return False, "not_connected"
        return True, "ok"

    # -- test connection -----------------------------------------------------

    def test_connection(
        self,
        provider_id: Any,
        model: Any,
        base_url: Any = "",
        *,
        api_key: Any = None,
        user_tapped: bool = False,
    ) -> dict[str, Any]:
        """Light test request only after a user tap; honest status back."""
        if user_tapped is not True:
            return {"ok": False, "status": "not_tested", "reason": "user_tap_required",
                    "connected": False}
        preset = PRESET_BY_ID.get(provider_id) if isinstance(provider_id, str) else None
        if preset is None:
            return {"ok": False, "status": "endpoint_invalid", "reason": "provider_unknown",
                    "connected": False}
        clean_model = str(model or "").strip()
        raw_base = str(base_url or "").strip() or preset.base_url
        try:
            validate_provider_endpoint(raw_base)
        except EndpointInvalid as exc:
            return {"ok": False, "status": "endpoint_invalid", "reason": exc.reason,
                    "connected": False}
        if not _MODEL_RE.match(clean_model):
            return {"ok": False, "status": "model_not_found", "reason": "model_not_found",
                    "connected": False}
        key = ""
        if isinstance(api_key, str) and api_key.strip():
            key = api_key.strip()
        else:
            try:
                key = str(self._custody.load_key() or "").strip()
            except Exception:  # noqa: BLE001
                key = ""
        if not key:
            return {"ok": False, "status": "api_key_missing", "reason": "api_key_missing",
                    "connected": False}
        try:
            adapter = adapter_for(provider_id, model=clean_model, base_url=raw_base)
        except EndpointInvalid as exc:
            return {"ok": False, "status": "endpoint_invalid", "reason": exc.reason,
                    "connected": False}
        request = adapter.build_request(key, "ping", max_tokens=1)
        host = _host_of(adapter.base_url)
        started = float(self._clock())
        try:
            reply = self._transport(request["method"], request["url"],
                                    request["headers"], request["body"])
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "status": "network_failed",
                    "reason": "network_failed:" + type(exc).__name__, "connected": False}
        elapsed = max(0.0, float(self._clock()) - started)
        parsed = adapter.parse_reply(reply)
        if not parsed["ok"]:
            status = str(parsed.get("status") or "network_failed")
            if status == "connected":
                status = "endpoint_invalid"
            return {"ok": False, "status": status, "reason": str(parsed.get("reason") or status),
                    "connected": False}
        # Connected: record the verified signature + a key-free ledger entry.
        settings = self._store.load()
        settings.provider_id = provider_id
        settings.model = clean_model
        settings.base_url = adapter.base_url
        settings.verified = True
        settings.verified_signature = settings.signature()
        self._store.save(settings)
        self._record_egress(host, purpose="flex_test_connection", detail="model=" + clean_model,
                            bytes_in=0, bytes_out=len(json.dumps(request["body"])))
        return {"ok": True, "status": "connected", "reason": "ok", "connected": True,
                "provider_id": provider_id, "provider_label": preset.label,
                "model": clean_model, "base_url": adapter.base_url,
                "elapsed_s": round(elapsed, 3)}

    def save_and_use(self, flex_mode: Any = None) -> dict[str, Any]:
        settings = self._store.load()
        ok, reason = self._flex_ready_reason(settings)
        if not ok:
            return {"ok": False, "reason": reason, "active_model": settings.active_model}
        if flex_mode is not None:
            if flex_mode not in FLEX_MODES:
                return {"ok": False, "reason": "unknown_flex_mode"}
            settings.flex_mode = flex_mode
        settings.active_model = "flex"
        saved = self._store.save(settings)
        return {"ok": bool(saved["ok"]), "reason": saved.get("reason", ""),
                "active_model": "flex", "pill_label": "Jumi Flex",
                "flex_mode": settings.flex_mode, "provider_id": settings.provider_id,
                "model": settings.model, "key_present": bool(
                    settings.key_present or self._custody.has_key())}

    # -- egress ledger (key-free) --------------------------------------------

    def _record_egress(self, host: str, *, purpose: str, detail: str,
                       bytes_in: int, bytes_out: int, allowed: bool = True,
                       reason: str = "") -> None:
        if self._ledger is None:
            return
        try:
            self._ledger.record(
                destination=host or "unknown",
                port=443,
                purpose=purpose,
                workspace_id="",
                bytes_out=max(0, int(bytes_out)),
                bytes_in=max(0, int(bytes_in)),
                allowed=bool(allowed),
                reason=reason or ("ok" if allowed else "blocked"),
                detail=scrub_text(detail, max_chars=80),
            )
        except Exception:  # noqa: BLE001 - ledger fault never leaks or crashes
            pass

    # -- budget + completion -------------------------------------------------

    def budget_guard(self, *, projected_tokens: int = 0, projected_time_s: float = 0.0,
                     projected_cost_usd: float = 0.0) -> dict[str, Any]:
        s = self._store.load()
        if s.spent_tokens + max(0, projected_tokens) >= s.token_cap:
            return {"ok": False, "reason": "budget_exceeded", "detail": "token_cap"}
        if s.spent_time_s + max(0.0, projected_time_s) >= s.time_cap_s:
            return {"ok": False, "reason": "budget_exceeded", "detail": "time_cap"}
        if s.spent_cost_usd + max(0.0, projected_cost_usd) >= s.cost_cap_usd:
            return {"ok": False, "reason": "budget_exceeded", "detail": "cost_cap"}
        return {"ok": True, "reason": "ok", "detail": ""}

    def build_ask_preview(self, instruction: str, files: dict[str, str] | None = None,
                          *, max_chars: int = 12_000) -> dict[str, Any]:
        """Show exactly what would be sent: task + file list + blocked/redacted."""
        s = self._store.load()
        payload = prepare_api_payload(instruction=instruction, files=files or {},
                                      model=s.model, max_chars=max_chars)
        return {
            "provider_id": s.provider_id,
            "provider_label": PRESET_BY_ID[s.provider_id].label if s.provider_id in PRESET_BY_ID else "",
            "model": s.model,
            "base_url": s.base_url,
            "task": payload["messages"][-1]["content"],
            "files": sorted(payload["files"].keys()),
            "blocked_files": list(payload["blocked_secret_files"]),
            "redacted": True,
            "sent_chars": payload["sent_chars"],
            "key_included": False,
            "payload": payload,
        }

    def complete(
        self,
        instruction: str,
        files: dict[str, str] | None = None,
        *,
        api_key: Any = None,
        user_confirmed: bool = False,
        max_tokens: int = 512,
    ) -> dict[str, Any]:
        """One Flex API call. Caller must already own consent (ask/auto logic)."""
        settings = self._store.load()
        if settings.flex_mode == "off":
            return {"ok": False, "status": "flex_off", "reason": "flex_off", "text": "",
                    "usage": {}, "called": False}
        if settings.flex_mode == "ask" and user_confirmed is not True:
            return {"ok": False, "status": "confirmation_required",
                    "reason": "user_confirmation_required", "text": "", "usage": {},
                    "called": False}
        guard = self.budget_guard(projected_time_s=1.0)
        if not guard["ok"]:
            return {"ok": False, "status": "budget_exceeded",
                    "reason": "budget_exceeded:" + str(guard["detail"]), "text": "",
                    "usage": {}, "called": False}
        key = ""
        if isinstance(api_key, str) and api_key.strip():
            key = api_key.strip()
        else:
            try:
                key = str(self._custody.load_key() or "").strip()
            except Exception:  # noqa: BLE001
                key = ""
        if not key:
            return {"ok": False, "status": "api_key_missing", "reason": "api_key_missing",
                    "text": "", "usage": {}, "called": False}
        try:
            adapter = adapter_for(settings.provider_id, model=settings.model,
                                  base_url=settings.base_url)
        except EndpointInvalid as exc:
            return {"ok": False, "status": "endpoint_invalid", "reason": exc.reason,
                    "text": "", "usage": {}, "called": False}
        payload = prepare_api_payload(instruction=instruction, files=files or {},
                                      model=settings.model)
        prompt = payload["messages"][-1]["content"]
        if payload["files"]:
            prompt += "\n\nFiles:\n" + "\n".join(
                "--- %s ---\n%s" % (k, v) for k, v in sorted(payload["files"].items())
            )
        request = adapter.build_request(key, prompt, max_tokens=max_tokens)
        host = _host_of(adapter.base_url)
        started = float(self._clock())
        try:
            reply = self._transport(request["method"], request["url"],
                                    request["headers"], request["body"])
        except Exception as exc:  # noqa: BLE001
            self._record_egress(host, purpose="flex_api_call", detail="model=" + settings.model,
                                bytes_in=0, bytes_out=len(prompt), allowed=False,
                                reason="network_failed")
            return {"ok": False, "status": "network_failed",
                    "reason": "network_failed:" + type(exc).__name__, "text": "",
                    "usage": {}, "called": True}
        elapsed = max(0.0, float(self._clock()) - started)
        parsed = adapter.parse_reply(reply)
        usage = dict(parsed.get("usage") or {})
        tokens = int(usage.get("total_tokens") or 0)
        self._record_egress(host, purpose="flex_api_call", detail="model=" + settings.model,
                            bytes_in=len(str(parsed.get("text") or "")),
                            bytes_out=len(prompt), allowed=bool(parsed.get("ok")))
        if not parsed.get("ok"):
            return {"ok": False, "status": str(parsed.get("status") or "network_failed"),
                    "reason": str(parsed.get("reason") or "api_failed"), "text": "",
                    "usage": usage, "called": True}
        spent = self._store.load()
        spent.spent_tokens += max(0, tokens)
        spent.spent_time_s += elapsed
        # Cost is unknown for BYOK providers; count it as 0 unless reported.
        self._store.save(spent)
        return {"ok": True, "status": "connected", "reason": "ok",
                "text": parsed["text"], "usage": usage, "called": True,
                "elapsed_s": round(elapsed, 3)}


# ---------------------------------------------------------------------------
# Routing bridge: seated routing + Flex Off/Ask/Auto consent
# ---------------------------------------------------------------------------


def _flex_adapter_for_routing(service: FlexService, *, api_key: Any = None,
                              user_confirmed: bool = False):
    """Wrap FlexService as the seated routing API adapter (duck-typed)."""

    class _FlexRoutingAdapter:
        def key_available(self) -> bool:
            if api_key_is_present(api_key):
                return True
            try:
                return bool(service._custody.load_key().strip())
            except Exception:  # noqa: BLE001
                return False

        def budget_guard(self, *, projected_cost_usd: float = 0.0,
                         projected_tokens: int = 0,
                         projected_time_s: float = 0.0) -> dict[str, Any]:
            return service.budget_guard(projected_cost_usd=projected_cost_usd,
                                        projected_tokens=projected_tokens,
                                        projected_time_s=projected_time_s)

        def complete(self, payload: dict[str, Any]) -> dict[str, Any]:
            # route_and_attempt passes the redacted prepare_api_payload output.
            messages = payload.get("messages") or []
            instruction = str(messages[-1].get("content") or "") if messages else ""
            files = payload.get("files") if isinstance(payload.get("files"), dict) else {}
            reply = service.complete(
                instruction, files, api_key=api_key,
                user_confirmed=user_confirmed,
            )
            if not reply.get("ok"):
                return {"ok": False, "reason": str(reply.get("reason") or "api_failed"),
                        "text": "", "usage": {}}
            usage = reply.get("usage") or {}
            return {"ok": True, "reason": "ok", "text": reply["text"],
                    "usage": {"total_tokens": int(usage.get("total_tokens") or 0)}}

    return _FlexRoutingAdapter()


def api_key_is_present(api_key: Any) -> bool:
    return isinstance(api_key, str) and bool(api_key.strip())


_FLEX_TO_ROUTING_MODE = {
    "off": "local_only",
    "ask": "ask_before_api",
    "auto": "auto_with_key",
}


def flex_route_and_attempt(
    signals: DemandSignals,
    routing_settings: RoutingSettings,
    flex_settings: FlexSettings,
    service: FlexService,
    *,
    local_slot: LocalJumi2Slot | None = None,
    local_attempt: Callable[[DemandEstimate], AttemptResult] | None = None,
    api_parse: Callable[[str], AttemptResult] | None = None,
    verify_gate: Callable[[AttemptResult], bool] | None = None,
    instruction: str = "",
    files: dict[str, str] | None = None,
    user_confirmed: bool = False,
    api_key: Any = None,
) -> dict[str, Any]:
    """Routing + Flex consent: Off / Ask (preview then confirm) / Auto (caps).

    Off never calls the API. Ask never calls before confirmation: the hard
    flow returns the redacted ask preview and ``api_prompt: True`` with zero
    calls; calling again with ``user_confirmed=True`` performs the single
    confirmed call. Auto calls only inside the caps synced from the Flex
    settings; a cap hit stops with ``budget_exceeded`` and no call.
    """
    mode = flex_settings.flex_mode if flex_settings.flex_mode in FLEX_MODES else DEFAULT_FLEX_MODE
    routing_mode = _FLEX_TO_ROUTING_MODE[mode]
    effective = RoutingSettings(
        mode=routing_mode,
        api_cost_cap_usd=float(flex_settings.cost_cap_usd),
        api_token_cap=int(flex_settings.token_cap),
        api_time_cap_s=float(flex_settings.time_cap_s),
        spent_cost_usd=float(flex_settings.spent_cost_usd),
        spent_tokens=int(flex_settings.spent_tokens),
        spent_time_s=float(flex_settings.spent_time_s),
        key_handle=routing_settings.key_handle,
        endpoint=flex_settings.base_url,
        model=flex_settings.model,
    )
    preview = service.build_ask_preview(instruction, files or {})
    ask_preview = {
        "provider_id": preview["provider_id"],
        "provider_label": preview["provider_label"],
        "model": preview["model"],
        "base_url": preview["base_url"],
        "task": preview["task"],
        "files": preview["files"],
        "blocked_files": preview["blocked_files"],
        "redacted": True,
        "sent_chars": preview["sent_chars"],
        "key_included": False,
    }
    if mode == "off":
        out = route_and_attempt(
            signals, effective,
            local_slot=local_slot, local_attempt=local_attempt,
            verify_gate=verify_gate,
        )
        out["flex_mode"] = "off"
        out["api_calls_allowed"] = 0
        out["api_ask_preview"] = ask_preview
        return out

    adapter = _flex_adapter_for_routing(service, api_key=api_key,
                                        user_confirmed=user_confirmed)
    out = route_and_attempt(
        signals, effective,
        local_slot=local_slot, local_attempt=local_attempt,
        api_adapter=adapter,
        api_payload=preview["payload"],
        api_parse=api_parse,
        api_confirmed=(mode == "auto" or user_confirmed),
        verify_gate=verify_gate,
    )
    out["flex_mode"] = mode
    out["api_calls_allowed"] = 0 if mode == "ask" and not user_confirmed else 1
    out["api_ask_preview"] = ask_preview
    if not adapter.key_available():
        # No key / removed / invalid key: the API path fails closed with
        # api_key_missing while verified local work keeps its own result.
        if out.get("api_used"):
            out["api_used"] = False
        if out.get("api_prompt"):
            out["reason_code"] = "api_key_missing"
            out["reason"] = "api_key_missing"
            out["apply_allowed"] = False
    if out.get("api_prompt") and not out.get("api_preview"):
        out["api_preview"] = {
            "model": ask_preview["model"],
            "files": ask_preview["files"],
            "blocked_secret_files": ask_preview["blocked_files"],
            "sent_chars": ask_preview["sent_chars"],
            "redacted": True,
        }
    return out
