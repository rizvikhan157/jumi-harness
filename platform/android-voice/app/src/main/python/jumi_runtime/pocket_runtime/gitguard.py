"""Fail-closed secret guard for Pocket Git commit previews.

Only file names and stable reason codes leave this module. Matched secret
values are never returned, logged, stored, or echoed in errors.
"""

from __future__ import annotations

import re

_PRIVATE_KEY_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".jks", ".keystore", ".ppk")
_PRIVATE_KEY_NAMES = frozenset(
    {
        "id_rsa",
        "id_rsa.pub",
        "id_dsa",
        "id_ecdsa",
        "id_ed25519",
        "id_ed25519_sk",
        "id_ecdsa_sk",
    }
)
_SECRET_FILE_NAMES = frozenset(
    {
        ".npmrc",
        ".pypirc",
        ".netrc",
        ".git-credentials",
        "credentials.json",
        "secrets.json",
        "secret.json",
        "service-account.json",
        "key.properties",
    }
)
_TOKEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("private_key_block", re.compile(r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----")),
    ("github_token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{20,})\b")),
    ("provider_api_key", re.compile(r"\bsk-(?:proj-|live-|test-)?[A-Za-z0-9_-]{20,}\b")),
    ("stripe_key", re.compile(r"\b(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{16,}\b")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("slack_token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}\b")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    (
        "jwt_token",
        re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),
    ),
    (
        "generic_secret_assignment",
        re.compile(
            r"(?i)\b(?:password|passwd|secret|token|api[_-]?key|access[_-]?key|private[_-]?key)\b"
            r"\s*[:=]\s*[\"'][^\"'\n]{8,}[\"']"
        ),
    ),
    ("bearer_token", re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._-]{20,}")),
)


def filename_finding(path: str) -> str:
    normalized = str(path or "").replace("\\", "/")
    parts = [part for part in normalized.split("/") if part]
    if not parts:
        return ""
    base = parts[-1].lower()
    if base == ".env" or base.startswith(".env."):
        return "env_file"
    if base in _SECRET_FILE_NAMES:
        return "secret_file"
    if base in _PRIVATE_KEY_NAMES or base.startswith(("id_rsa", "id_ed25519", "id_ecdsa", "id_dsa")):
        return "private_key_file"
    if base.endswith(_PRIVATE_KEY_SUFFIXES):
        return "private_key_file"
    if any(part.lower() == ".ssh" for part in parts[:-1]):
        return "private_key_file"
    return ""


def added_lines(diff_text: str) -> list[str]:
    lines: list[str] = []
    for raw in str(diff_text or "").splitlines():
        if raw.startswith("+++ ") or raw.startswith("--- ") or raw.startswith("diff --git "):
            continue
        if raw.startswith("+"):
            lines.append(raw[1:])
    return lines


def content_finding(diff_text: str) -> str:
    added = "\n".join(added_lines(diff_text))
    if not added:
        return ""
    for reason, pattern in _TOKEN_PATTERNS:
        if pattern.search(added):
            return reason
    return ""


def analyze_candidate(path: str, diff_text: str) -> str:
    return filename_finding(path) or content_finding(diff_text)
