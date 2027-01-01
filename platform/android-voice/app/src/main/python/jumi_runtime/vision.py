"""describe-photo vision seam: owner-configured provider, fail-closed.

Original Jumi code, stdlib only. No vision endpoint, model or API key is
invented here: the provider exists only when the owner (or the host on the
owner's behalf) configures a validated public https endpoint AND the host
injects a transport callable that actually performs the request (the shipped
phone has no such transport wired yet, so the tool is simply not registered
and `describe-photo` stays honestly unmapped).

Trust rules, enforced before any provider call:

  * Endpoint: https only, public host (same `validate_https_url` discipline
    as the link opener), no credentials, no query/fragment, bounded length.
  * Photo input: ONLY one bare image filename inside the app's confined
    photos folder, read through the confined reader (`photo_payload`). No
    MediaStore, no picker, no arbitrary path, no symlink, size-capped, and
    the magic bytes must agree with the extension.
  * Explicit confirmation: the tool is CONFIRM/EXTERNAL in `policy.py` and
    risky in the registry, so the permission gate asks the user before the
    photo is sent. This module never auto-confirms.
  * Logs are metadata only: filename, sniffed format, byte count, sha256
    prefix, provider host and response length. Photo bytes (and base64 of
    them) never enter the audit trail, the returned payload's metadata or
    any error string.
  * Fail-closed: unconfigured provider, transport fault, malformed response
    or empty description all refuse; no description is fabricated.
"""

from __future__ import annotations

import hashlib
from typing import Any, Callable
from urllib.parse import urlsplit

from .security import PermissionDenied
from .tools import validate_https_url

MAX_ENDPOINT_CHARS = 512
MAX_MODEL_CHARS = 120
MAX_IMAGE_BYTES = 32 * 1024 * 1024
MAX_DESCRIPTION_CHARS = 1200

MIME_BY_FORMAT = {
    "jpeg": "image/jpeg",
    "png": "image/png",
    "webp": "image/webp",
    "gif": "image/gif",
}


def validate_vision_endpoint(endpoint: Any) -> str:
    """Return the stripped endpoint or raise ValueError(fail-closed)."""
    if not isinstance(endpoint, str):
        raise ValueError("vision_endpoint_refused")
    text = endpoint.strip()
    if not text or len(text) > MAX_ENDPOINT_CHARS:
        raise ValueError("vision_endpoint_refused")
    if any(ord(ch) <= 32 or ord(ch) == 127 for ch in text):
        raise ValueError("vision_endpoint_refused")
    parts = urlsplit(text)
    if parts.scheme != "https" or not parts.netloc:
        raise ValueError("vision_endpoint_refused")
    if parts.username or parts.password or "@" in parts.netloc:
        raise ValueError("vision_endpoint_refused")
    if parts.query or parts.fragment:
        raise ValueError("vision_endpoint_refused")
    try:
        # Public-host discipline (no loopback/private/reserved hosts).
        validate_https_url(text)
    except Exception:  # noqa: BLE001 - any refusal fails closed
        raise ValueError("vision_endpoint_refused") from None
    return text


class VisionProvider:
    """Fail-closed describe-photo provider over an owner-configured endpoint.

    `transport(endpoint, model, mime, data) -> str` is the host-supplied
    callable that performs the actual request (the host keeps any provider
    key in its own custody). No default transport exists and none is
    invented; without one the provider is unconfigured.
    """

    def __init__(self, endpoint: str = "", transport: Callable[..., Any] | None = None,
                 model: str = "") -> None:
        self._endpoint = ""
        self._model = ""
        self._transport = transport if callable(transport) else None
        self._cache: dict[str, str] = {}
        self._audit: list[dict[str, Any]] = []
        if endpoint:
            self.configure(endpoint, transport=transport, model=model)

    @property
    def configured(self) -> bool:
        return bool(self._endpoint) and self._transport is not None

    def configure(self, endpoint: Any, *, transport: Any = None,
                  model: Any = "") -> tuple[bool, str]:
        """Set the endpoint/transport; refusal keeps the previous config."""
        try:
            clean = validate_vision_endpoint(endpoint)
        except ValueError:
            return False, "vision_endpoint_refused"
        if transport is not None and not callable(transport):
            return False, "vision_transport_refused"
        model_text = str(model or "").strip()
        if len(model_text) > MAX_MODEL_CHARS or any(ord(c) < 32 for c in model_text):
            return False, "vision_model_refused"
        self._endpoint = clean
        self._model = model_text
        if transport is not None:
            self._transport = transport
        self._cache = {}
        return True, "ok"

    def reset(self) -> None:
        self._endpoint = ""
        self._model = ""
        self._transport = None
        self._cache = {}
        self._audit = []

    def host(self) -> str:
        if not self._endpoint:
            return ""
        try:
            return urlsplit(self._endpoint).hostname or ""
        except Exception:  # noqa: BLE001 - unconfigured shape fails closed
            return ""

    def status(self) -> dict[str, Any]:
        return {
            "configured": self.configured,
            "endpoint_set": bool(self._endpoint),
            "transport_injected": self._transport is not None,
            "model_set": bool(self._model),
            "host": self.host(),
            "envelope": "owner_configured_https_endpoint_only",
        }

    def cached(self, filename: Any) -> str | None:
        if not isinstance(filename, str):
            return None
        return self._cache.get(filename)

    def audit(self) -> list[dict[str, Any]]:
        return [dict(row) for row in self._audit]

    def describe(self, filename: str, fmt: str, data: bytes) -> str:
        """Send one confined photo to the configured provider. Metadata-only logs."""
        if not self.configured:
            raise PermissionDenied("vision provider is not configured")
        mime = MIME_BY_FORMAT.get(str(fmt or "").lower())
        if mime is None:
            raise PermissionDenied("unsupported photo format")
        if not isinstance(data, (bytes, bytearray)) or not data or len(data) > MAX_IMAGE_BYTES:
            raise PermissionDenied("photo bytes refused")
        payload = bytes(data)
        host = self.host()
        assert self._transport is not None
        try:
            raw = self._transport(self._endpoint, self._model, mime, payload)
        except PermissionDenied:
            raise
        except Exception:  # noqa: BLE001 - transport fault fails closed
            raise PermissionDenied("vision request failed") from None
        if not isinstance(raw, str):
            raise PermissionDenied("vision response invalid")
        cleaned = "".join(ch if ord(ch) >= 32 else " " for ch in raw.replace("\x00", " "))
        text = " ".join(cleaned.split())[:MAX_DESCRIPTION_CHARS]
        if not text:
            raise PermissionDenied("vision returned an empty description")
        formatted = "vision description of %s (%s) via %s: %s" % (
            filename, mime, host, text)
        self._cache[filename] = formatted
        self._audit.append({
            "filename": filename,
            "format": fmt,
            "bytes": len(payload),
            "sha256": hashlib.sha256(payload).hexdigest()[:12],
            "host": host,
            "response_chars": len(text),
        })
        return formatted


class PhotoDescribeTool:
    """Gated tool handler: confined photo -> owner-configured vision provider.

    Registered as `local_photo_describe` only when a confined reader AND a
    configured provider exist. The handler reads the confined photo bytes
    (via the reader's underscore-private `_photo_payload`) only to hand them
    to the provider call; bytes are never returned, logged or audited (the
    audit rows carry metadata only).
    """

    def __init__(self, reader: Any, provider: VisionProvider) -> None:
        self.reader = reader
        self.provider = provider
        self._audit: list[dict[str, Any]] = []

    def audit(self) -> list[dict[str, Any]]:
        return [dict(row) for row in self._audit]

    def describe(self, filename: str) -> str:
        if not getattr(self.provider, "configured", False):
            raise PermissionDenied("vision provider is not configured")
        payload = self.reader._photo_payload(filename)
        output = self.provider.describe(
            payload["filename"], payload["format"], payload["data"])
        self._audit.append({
            "filename": payload["filename"],
            "format": payload["format"],
            "bytes": payload["bytes"],
            "sha256": payload["sha256"],
        })
        return output


__all__ = [
    "MIME_BY_FORMAT",
    "PhotoDescribeTool",
    "VisionProvider",
    "validate_vision_endpoint",
]
