"""Secret scrubbing for Pocket Runtime logs, reports and persisted state.

Test output and error strings can echo tokens, passwords, auth headers or
private keys from a project.  Every log line, job step result and reported
message passes through these helpers before it is persisted or returned so
credentials never land in plain text on disk or in the UI payload.
"""

from __future__ import annotations

import re
from typing import Any

REDACTED = "[REDACTED]"
MAX_LOG_CHARS = 32768

_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{16,}\b", re.IGNORECASE),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b", re.IGNORECASE),
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b", re.IGNORECASE),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b", re.IGNORECASE),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-]{6,}"),
    re.compile(r"(?i)\b(?:x-access-token)\s*[:=]\s*\S+"),
    re.compile(
        r"(?i)\b(?:password|passwd|secret|token|api[_-]?key|credential|authorization)"
        r"\b\s*[:=]\s*['\"]?[^\s'\";,]{3,}"
    ),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"),
)


def scrub_text(text: Any, *, max_chars: int = MAX_LOG_CHARS) -> str:
    """Return text with token-like secrets redacted and length bounded."""
    value = str(text or "")
    for pattern in _PATTERNS:
        value = pattern.sub(REDACTED, value)
    if max_chars > 0 and len(value) > max_chars:
        value = value[:max_chars]
    return value


def scrub_obj(value: Any, *, max_chars: int = MAX_LOG_CHARS) -> Any:
    """Recursively scrub dict/list/str payloads (non-strings pass through)."""
    if isinstance(value, str):
        return scrub_text(value, max_chars=max_chars)
    if isinstance(value, dict):
        return {str(k): scrub_obj(v, max_chars=max_chars) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [scrub_obj(v, max_chars=max_chars) for v in value]
    return value
