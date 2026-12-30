"""Jumi Deep Phone Control (permission-gated, on-device only).

All actions must traverse:
    TypedPlan -> PermissionChecker -> LocalExecutor -> PostconditionVerifier -> HashChainAuditLog
"""

from .audit import HashChainAuditLog, redact_payload, verify_chain
from .context import ScreenContextRecord, ScreenContextStore
from .distraction import DistractionBlockEngine, DistractionDecision, DistractionRule, SessionOverride
from .gate import (
    ActionRisk,
    ActionType,
    GateDecision,
    PermissionState,
    PhoneControlGate,
    TypedPlan,
)
from .safety_gate import (
    SafetyContext,
    SafetyVerdict,
    evaluate_action,
    evaluate_context,
    is_private_field,
)
from .voice_entry import VoiceEntryRequest, VoiceEntryResult, evaluate_voice_entry
from .voice_flow import (
    VoiceEntryIntent,
    VoiceTurnFlow,
    map_plan_result,
    plan_voice_entry,
    status_label,
    validate_transcript,
)

__all__ = [
    "ActionRisk",
    "ActionType",
    "DistractionBlockEngine",
    "DistractionDecision",
    "DistractionRule",
    "GateDecision",
    "HashChainAuditLog",
    "PermissionState",
    "PhoneControlGate",
    "SafetyContext",
    "SafetyVerdict",
    "ScreenContextRecord",
    "ScreenContextStore",
    "SessionOverride",
    "TypedPlan",
    "VoiceEntryIntent",
    "VoiceEntryRequest",
    "VoiceEntryResult",
    "VoiceTurnFlow",
    "evaluate_action",
    "evaluate_context",
    "evaluate_voice_entry",
    "is_private_field",
    "map_plan_result",
    "plan_voice_entry",
    "redact_payload",
    "status_label",
    "validate_transcript",
    "verify_chain",
]
