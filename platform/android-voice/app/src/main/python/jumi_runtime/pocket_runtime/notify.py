"""Codes completion notification state (pattern-only Jumi code).

Pattern-only: no upstream notification code was copied. The Android side reuses
the already-bundled AndroidX Core library (``NotificationCompat`` /
``NotificationManagerCompat`` via ``androidx.core:core-ktx``) for posting, and
this module implements Jumi's own record/wording rules in stdlib Python:

- one notification per resting point of a Codes task: done (tests passed),
  failed (budget / repeated error / blocked / generation unavailable) or
  needs_approval (a change set or run approval is waiting for the user);
- plain-words title/body only: no code, no diff, no secret can reach the text;
- deterministic ids so duplicate completion events collapse to one record, and
  a delivered record is never pending again (resume cannot re-notify).

The records live under ``_state/notifications/<notification_id>.json`` next to
the existing task patches/undo checkpoint state.
"""

from __future__ import annotations

import hashlib
from typing import Any

from .codeloop import MAX_TASK_ROUNDS, now_ts

OUTCOME_DONE = "done"
OUTCOME_FAILED = "failed"
OUTCOME_NEEDS_APPROVAL = "needs_approval"
OUTCOMES = (OUTCOME_DONE, OUTCOME_FAILED, OUTCOME_NEEDS_APPROVAL)

MAX_TITLE_CHARS = 60
MAX_BODY_CHARS = 160

# Plain words only; unknown reasons fall back to a generic phrase so no
# exception text, path or code fragment can leak into a notification.
_REASON_WORDS = {
    "tests_passed": "tests passed",
    "round_budget_exhausted": f"tests still failing after {MAX_TASK_ROUNDS} rounds",
    "model_call_budget_exhausted": "model call budget used up",
    "repeated_error": "the same failure happened again",
    "tests_blocked": "the tests could not run",
    "generation_unavailable": "no model is available on this phone",
    "no_patch_proposed": "the model did not propose a change",
    "fix_generation_unavailable": "no model is available on this phone",
    "fix_failed": "the model did not propose a fix",
    "stale_preview": "the files changed since the preview",
    "awaiting_hunk_approval": "a change set is ready to review",
    "run_approval_required": "run approval is needed before tests",
}

_RESULT_WORDS = {
    OUTCOME_DONE: "done",
    OUTCOME_FAILED: "failed",
    OUTCOME_NEEDS_APPROVAL: "needs your approval",
}

_PUBLIC_KEYS = (
    "notification_id",
    "task_id",
    "workspace_id",
    "outcome",
    "result",
    "reason",
    "round",
    "round_limit",
    "patch_id",
    "title",
    "body",
    "status",
    "created_ts",
    "delivered_ts",
    "delivered_via",
)


def notification_id(task_id: str, event_key: str) -> str:
    raw = f"pocket-task:{task_id}:{event_key}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def _plain(text: str, max_chars: int) -> str:
    return " ".join(str(text or "").split())[:max_chars]


def completion_wording(outcome: str, reason: str = "") -> tuple[str, str]:
    """Plain-words title + body for a completion result (never code, diffs or secrets)."""
    detail = _REASON_WORDS.get(str(reason or ""), "")
    if outcome == OUTCOME_DONE:
        body = "Coding task done — tests passed."
    elif outcome == OUTCOME_NEEDS_APPROVAL:
        body = "Coding task needs your approval — " + (detail or "a change set is ready to review") + "."
    else:
        body = "Coding task failed" + (f" — {detail}." if detail else ".")
    return _plain("Jumi Codes", MAX_TITLE_CHARS), _plain(body, MAX_BODY_CHARS)


def build_notification(
    task: dict[str, Any],
    outcome: str,
    reason: str,
    *,
    event_key: str,
    round_no: int = 0,
    patch_id: str = "",
) -> dict[str, Any]:
    task_id = str(task.get("task_id") or "")
    safe_outcome = outcome if outcome in OUTCOMES else OUTCOME_FAILED
    title, body = completion_wording(safe_outcome, reason)
    return {
        "notification_id": notification_id(task_id, event_key),
        "task_id": task_id,
        "workspace_id": str(task.get("workspace_id") or ""),
        "outcome": safe_outcome,
        "result": _RESULT_WORDS[safe_outcome],
        "reason": str(reason or ""),
        "round": int(round_no) + 1,
        "round_limit": MAX_TASK_ROUNDS,
        "patch_id": str(patch_id or ""),
        "title": title,
        "body": body,
        "status": "pending",
        "created_ts": now_ts(),
        "delivered_ts": 0.0,
        "delivered_via": "",
    }


def public_notification(record: dict[str, Any]) -> dict[str, Any]:
    return {key: record.get(key) for key in _PUBLIC_KEYS}
