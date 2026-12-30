"""SafetyGate for phone actions, seated inside Jumi's permission gate.

Adapted from two upstream safety layers (text/rules adapted, no code copied):

  * `salahtarek404/skydive-andriod` `core/safety/.../SafetyGate.kt` and
    `PrivateFields.kt` (Apache-2.0, commit
    `d06ed333bdffa7e2d1fc96f571149f9e0783037e`) - private-field phrase list,
    payment / destructive / send / security rules and stale-screen check.
  * `irrfanworldwide-rgb/SkydivePhone` `safety/SafetyGate.kt`
    (MIT, commit `b1d008cfe2b9fb5a8c3c19f3a0c177bcf86f44ad`) - hard refusal to
    type into password fields, confirmation before payment/destructive/send.

This module is NOT a parallel bypass: `PhoneControlGate.execute_plan` calls
it only after its own permission check and before the executor, so the
existing permission gate, allowlist, password-field check and audit chain
still decide. A hard block here can only make the decision stricter.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# Private-field phrases: labels or resource names that must never be read or
# typed into. Adapted from skydive-andriod PrivateFields (Apache-2.0).
PRIVATE_FIELD_PHRASES: tuple[str, ...] = (
    "password", "passwords", "passcode", "passphrase", "passwort", "kennwort",
    "contrasena", "clave", "mot de passe", "senha", "كلمة المرور", "كلمة السر",
    "الرقم السري", "pin", "pin code", "pincode", "رمز pin", "card number",
    "credit card", "debit card", "cardnumber", "ccnumber", "cc number",
    "numero de tarjeta", "numero de carte", "kartennummer", "numero do cartao",
    "رقم البطاقة", "cvv", "cvc", "cvv2", "security code",
    "codigo de seguridad", "expiry date", "expiration date", "otp", "totp",
    "2fa", "one time code", "one time password", "verification code",
    "authentication code", "codigo de verificacion", "code de verification",
    "bestatigungscode", "codigo de verificacao", "رمز التحقق", "sms code",
    "backup code", "recovery code", "recovery phrase", "seed phrase",
    "private key", "secret key", "api key", "iban", "routing number",
    "account number", "social security number", "ssn",
    # Jumi additions for the Bangla/Hindi voice path
    "পাসওয়ার্ড", "পিন", "पासवर्ड", "पिन",
)

_PAYMENT_WORDS = (
    "pay", "buy", "purchase", "checkout", "place order", "confirm order",
    "transfer", "send money", "upi", "bank", "card", "subscribe", "billing",
    "withdraw", "donate", "tip",
)
_DESTRUCTIVE_WORDS = (
    "delete", "remove permanently", "erase", "wipe", "factory reset",
    "uninstall", "format", "clear data", "empty trash",
)
_SEND_WORDS = (
    "send", "post", "publish", "tweet", "reply", "submit", "share publicly",
    "call", "dial", "hang up",
)
_SECURITY_WORDS = (
    "password", "passcode", "pin", "otp", "2fa", "two-factor", "biometric",
    "recovery key", "seed phrase", "disable security", "grant admin",
    "allow all",
)

_PAYMENT_RE = re.compile(r"\b(" + "|".join(_PAYMENT_WORDS) + r")\b", re.IGNORECASE)
_DESTRUCTIVE_RE = re.compile(r"\b(" + "|".join(_DESTRUCTIVE_WORDS) + r")\b", re.IGNORECASE)
_SEND_RE = re.compile(r"\b(" + "|".join(_SEND_WORDS) + r")\b", re.IGNORECASE)
_SECURITY_RE = re.compile(r"\b(" + "|".join(_SECURITY_WORDS) + r")\b", re.IGNORECASE)

#: Actions that touch a field or the screen.
_FIELD_ACTIONS = frozenset({
    "tap", "type_text", "read_screen", "read_screen_context",
    "accessibility_tap", "accessibility_text_input",
})
_TAP_ACTIONS = frozenset({"tap", "accessibility_tap"})

HARD_BLOCK = "hard_block"
NEEDS_CONFIRM = "needs_confirmation"
ALLOWED = "allowed"


@dataclass(frozen=True)
class SafetyVerdict:
    allowed: bool
    requires_confirmation: bool
    blocked_hard: bool
    risk: str
    rule: str
    reason: str
    confirm_prompt: str = ""

    def as_dict(self) -> dict:
        return {
            "allowed": self.allowed,
            "requires_confirmation": self.requires_confirmation,
            "blocked_hard": self.blocked_hard,
            "risk": self.risk,
            "rule": self.rule,
            "reason": self.reason,
            "confirm_prompt": self.confirm_prompt,
        }


@dataclass(frozen=True)
class SafetyContext:
    """Caller-supplied action context judged by the gate. Text only."""

    action: str = ""
    target_label: str = ""
    text_to_type: str = ""
    field_labels: tuple[str, ...] = ()
    resource_name: str = ""
    active_package: str = ""
    screen_fingerprint: str = ""
    expected_screen_fingerprint: str = ""
    confirmed: bool = False


def is_private_field(
    *,
    is_password: bool = False,
    field_labels: tuple[str, ...] | list[str] = (),
    resource_name: str = "",
) -> bool:
    if is_password:
        return True
    haystack = " ".join(list(field_labels) + [resource_name]).lower()
    if not haystack.strip():
        return False
    return any(phrase in haystack for phrase in PRIVATE_FIELD_PHRASES)


def evaluate_action(
    *,
    action: str,
    target_package: str = "",
    target_label: str = "",
    text_to_type: str = "",
    is_password_field: bool = False,
    field_labels: tuple[str, ...] | list[str] = (),
    resource_name: str = "",
    active_package: str = "",
    screen_fingerprint: str = "",
    expected_screen_fingerprint: str = "",
    confirmed: bool = False,
) -> SafetyVerdict:
    """Evaluate one proposed phone action. Pure; fail-closed; text only."""
    act = str(action or "").strip().lower()
    combined = ("%s %s" % (target_label or "", text_to_type or "")).strip()

    private = is_private_field(
        is_password=is_password_field,
        field_labels=field_labels,
        resource_name=resource_name,
    )
    if private and act in _FIELD_ACTIONS:
        return SafetyVerdict(
            allowed=False, requires_confirmation=False, blocked_hard=True,
            risk="critical", rule="private_field",
            reason="Password, PIN, card and recovery fields are protected - "
                   "please type credentials yourself.",
        )

    if _SECURITY_RE.search(combined) and act in ("type_text", "accessibility_text_input"):
        return SafetyVerdict(
            allowed=False, requires_confirmation=False, blocked_hard=True,
            risk="critical", rule="secret_typing",
            reason="Jumi never enters passwords, OTPs or recovery codes.",
        )

    if _PAYMENT_RE.search(combined):
        if confirmed:
            return SafetyVerdict(
                allowed=True, requires_confirmation=False, blocked_hard=False,
                risk="critical", rule="payment_confirmed",
                reason="Payment-related action confirmed by the user.",
            )
        return SafetyVerdict(
            allowed=False, requires_confirmation=True, blocked_hard=False,
            risk="critical", rule="payment",
            reason="This looks like a payment, purchase or money transfer.",
            confirm_prompt="Confirm this payment action?",
        )

    if _DESTRUCTIVE_RE.search(combined):
        if confirmed:
            return SafetyVerdict(
                allowed=True, requires_confirmation=False, blocked_hard=False,
                risk="high", rule="destructive_confirmed",
                reason="Destructive action confirmed by the user.",
            )
        return SafetyVerdict(
            allowed=False, requires_confirmation=True, blocked_hard=False,
            risk="high", rule="destructive",
            reason="This action may permanently delete data or uninstall an app.",
            confirm_prompt="Confirm this destructive action?",
        )

    if _SEND_RE.search(combined) and act in _TAP_ACTIONS:
        if confirmed:
            return SafetyVerdict(
                allowed=True, requires_confirmation=False, blocked_hard=False,
                risk="high", rule="send_confirmed",
                reason="Send/call action confirmed by the user.",
            )
        return SafetyVerdict(
            allowed=False, requires_confirmation=True, blocked_hard=False,
            risk="high", rule="send",
            reason="This action sends, posts, calls or submits something externally.",
            confirm_prompt="Confirm sending this?",
        )

    # Screen-proof check (adapted from skydive-andriod stale-screen check):
    # a tap/type must act on the screen the plan was built from.
    if act in ("tap", "type_text", "accessibility_tap",
               "accessibility_text_input") and expected_screen_fingerprint:
        if (not screen_fingerprint
                or screen_fingerprint != expected_screen_fingerprint):
            return SafetyVerdict(
                allowed=False, requires_confirmation=False, blocked_hard=True,
                risk="high", rule="stale_screen",
                reason="The screen changed since the plan was made; take a fresh "
                       "snapshot before acting.",
            )

    return SafetyVerdict(
        allowed=True, requires_confirmation=False, blocked_hard=False,
        risk="low", rule="allowed", reason="No safety rule matched.",
    )


def evaluate_context(ctx: SafetyContext, *, target_package: str = "") -> SafetyVerdict:
    return evaluate_action(
        action=ctx.action,
        target_package=target_package,
        target_label=ctx.target_label,
        text_to_type=ctx.text_to_type,
        field_labels=ctx.field_labels,
        resource_name=ctx.resource_name,
        active_package=ctx.active_package,
        screen_fingerprint=ctx.screen_fingerprint,
        expected_screen_fingerprint=ctx.expected_screen_fingerprint,
        confirmed=ctx.confirmed,
    )
