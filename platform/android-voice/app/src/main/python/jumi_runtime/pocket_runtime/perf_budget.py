"""Adaptive performance budget for Jumi Codes heavy work (gap #8, code-side).

Extends the seated thermal/battery pacing seam (`pacing.ThermalPacer`,
`service.set_device_state`, the `#7` `recovery.py` journal, `#3` build timeouts
and the `#1` index caps) instead of running a parallel system.

One seam: pressure signals (thermal, battery level/charging, memory) arrive
through a provider interface; `PerfBudget.evaluate()` maps them to a
deterministic profile with explicit caps and a visible reason.  A missing
signal is ``unknown`` - never 0, never an invented number - and unknown means
the conservative profile, not full speed.

Profiles (worst rule wins):
  normal       full caps, no delay, heavy work still serialized
  conservative caps unchanged, heavy work serialized and delayed, never "full
               speed" (unknown signals, moderate thermal while unplugged)
  throttled    index/search caps shrunk + honest truncation flags (severe
               thermal, battery saver, constrained memory)
  paused       background heavy work is deferred with the exact reason and a
               recovery.py checkpoint (critical thermal, low battery, low or
               critical memory)

No ms / % / benchmark claim is made here: this is code-side pacing only.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .pacing import DeviceState, ThermalPacer
from .secretfree import scrub_obj

SIGNAL_UNKNOWN = "unknown"

PROFILE_NORMAL = "normal"
PROFILE_CONSERVATIVE = "conservative"
PROFILE_THROTTLED = "throttled"
PROFILE_PAUSED = "paused"

# Memory: available fraction of total RAM.
MEMORY_CRITICAL_RATIO = 0.08
MEMORY_CONSTRAINED_RATIO = 0.20

# Conservative profile still paces heavy work instead of running at full speed.
CONSERVATIVE_DELAY_SECONDS = 0.5

# Heavy work kinds that are serialized and deferred under pressure.
HEAVY_KINDS = ("build", "test", "index")

# Caps: STANDARD is exactly the seated #1 / service defaults.
IDE_SAVE_BYTES = 512 * 1024
STANDARD_CAPS: dict[str, int] = {
    "index_max_files": 5000,
    "index_max_symbols_per_file": 200,
    "index_max_references": 4000,
    "search_index_limit": 200,
    "search_code_page": 100,
    "ide_save_bytes": IDE_SAVE_BYTES,
}
REDUCED_CAPS: dict[str, int] = {
    "index_max_files": 1200,
    "index_max_symbols_per_file": 80,
    "index_max_references": 800,
    "search_index_limit": 60,
    "search_code_page": 25,
    # Light local tools (#Q2 fast path, IDE save gate) keep their caps.
    "ide_save_bytes": IDE_SAVE_BYTES,
}

# Perf records are stored like build records, bounded.
MAX_PERF_RECORDS = 200
DEFAULT_PERF_LIST_LIMIT = 20


def _int_in_range(value: Any, low: int, high: int) -> int | None:
    if value is None:
        return None
    if type(value) is bool or type(value) is not int:
        return None
    if value < low or value > high:
        return None
    return int(value)


def _ratio(value: Any) -> float | None:
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if number != number or number < 0.0 or number > 1.0:
        return None
    return round(number, 4)


@dataclass(frozen=True)
class PressureSignals:
    """Pressure inputs from a provider.  ``None`` means the signal is unknown."""

    thermal_status: int | None = None
    battery_percent: int | None = None
    charging: bool | None = None
    memory_low: bool | None = None
    memory_avail_ratio: float | None = None
    source: str = SIGNAL_UNKNOWN

    @staticmethod
    def from_value(value: Any) -> "PressureSignals":
        if isinstance(value, PressureSignals):
            return value
        if isinstance(value, DeviceState):
            source = value.source
            if source in ("unknown", "invalid_host_state"):
                return PressureSignals(source=SIGNAL_UNKNOWN)
            return PressureSignals(
                thermal_status=_int_in_range(value.thermal_status, 0, 6),
                battery_percent=_int_in_range(value.battery_percent, 0, 100),
                charging=bool(value.charging),
                memory_low=value.memory_low if isinstance(value.memory_low, bool) else None,
                memory_avail_ratio=_ratio(value.memory_avail_ratio),
                source=str(source),
            )
        if isinstance(value, dict):
            source = str(value.get("source") or SIGNAL_UNKNOWN)[:32]
            if source in ("unknown", "invalid_host_state"):
                return PressureSignals(source=SIGNAL_UNKNOWN)
            charging = value.get("charging")
            memory_low = value.get("memory_low")
            memory_avail = value.get("memory_avail_ratio")
            if memory_avail is None and "memory_avail_bytes" in value and "memory_total_bytes" in value:
                avail = value.get("memory_avail_bytes")
                total = value.get("memory_total_bytes")
                if isinstance(avail, (int, float)) and isinstance(total, (int, float)) and total > 0:
                    memory_avail = float(avail) / float(total)
            return PressureSignals(
                thermal_status=_int_in_range(value.get("thermal_status"), 0, 6),
                battery_percent=_int_in_range(value.get("battery_percent"), 0, 100),
                charging=charging if isinstance(charging, bool) else None,
                memory_low=memory_low if isinstance(memory_low, bool) else None,
                memory_avail_ratio=_ratio(memory_avail),
                source=source,
            )
        return PressureSignals()

    def as_dict(self) -> dict[str, Any]:
        """Per-signal values with ``unknown`` for anything unavailable (never 0)."""

        def show(value: Any) -> Any:
            return SIGNAL_UNKNOWN if value is None else value

        return {
            "source": self.source or SIGNAL_UNKNOWN,
            "thermal_status": show(self.thermal_status),
            "battery_percent": show(self.battery_percent),
            "charging": show(self.charging),
            "memory_low": show(self.memory_low),
            "memory_avail_ratio": show(self.memory_avail_ratio),
        }


class PressureProvider:
    """Provider interface: returns pressure signals without ever raising."""

    def read(self) -> PressureSignals:  # pragma: no cover - interface
        return PressureSignals()


class CallablePressureProvider(PressureProvider):
    """Adapts a callable (fake in tests, host bridge on device) to a provider."""

    def __init__(self, fn: Callable[[], Any]) -> None:
        self._fn = fn

    def read(self) -> PressureSignals:
        try:
            return PressureSignals.from_value(self._fn())
        except Exception:  # noqa: BLE001 - a broken provider means unknown, never a crash
            return PressureSignals()


@dataclass(frozen=True)
class BudgetPlan:
    profile: str
    pause_reason: str
    delay_seconds: float
    caps: dict[str, int]
    caps_reduced: bool
    reasons: tuple[str, ...]
    signals: PressureSignals

    @property
    def truncated_by_budget(self) -> bool:
        return bool(self.caps_reduced)

    def as_dict(self) -> dict[str, Any]:
        return {
            "profile": self.profile,
            "pause_reason": self.pause_reason,
            "delay_seconds": self.delay_seconds,
            "caps": dict(self.caps),
            "caps_reduced": self.caps_reduced,
            "truncated_by_budget": self.caps_reduced,
            "reasons": list(self.reasons),
            "signals": self.signals.as_dict(),
        }


class PerfBudget:
    """Deterministic mapping from pressure signals to a profile + caps."""

    def __init__(self, pacer: ThermalPacer | None = None) -> None:
        self.pacer = pacer or ThermalPacer()
        self.conservative_delay_seconds = CONSERVATIVE_DELAY_SECONDS

    def evaluate(self, signals: Any) -> BudgetPlan:
        s = PressureSignals.from_value(signals)
        reasons: list[str] = []
        pause_reason = ""
        throttle_reason = ""
        delay = 0.0
        conservative = False

        thermal_known = s.thermal_status is not None
        battery_known = s.battery_percent is not None and s.charging is not None
        if thermal_known and battery_known:
            device = DeviceState(
                thermal_status=int(s.thermal_status),
                battery_percent=int(s.battery_percent),
                charging=bool(s.charging),
                source="android_host",
                memory_low=s.memory_low,
                memory_avail_ratio=s.memory_avail_ratio,
            )
            decision = self.pacer.decide(device)
            reasons.append(decision.reason)
            if decision.action in ("pause", "stop"):
                pause_reason = decision.reason
            elif decision.action == "throttle":
                throttle_reason = decision.reason
                delay = max(delay, float(decision.delay_seconds))
        else:
            conservative = True
            if not thermal_known:
                reasons.append("thermal_unknown")
            if not battery_known:
                reasons.append("battery_unknown")

        if s.memory_low is True:
            pause_reason = pause_reason or "memory_low"
            reasons.append("memory_low")
        elif s.memory_avail_ratio is None:
            conservative = True
            reasons.append("memory_unknown")
        elif s.memory_avail_ratio <= MEMORY_CRITICAL_RATIO:
            pause_reason = pause_reason or "memory_critical"
            reasons.append("memory_critical")
        elif s.memory_avail_ratio <= MEMORY_CONSTRAINED_RATIO:
            throttle_reason = throttle_reason or "memory_constrained"
            reasons.append("memory_constrained")
        else:
            reasons.append("memory_ok")

        if pause_reason:
            return BudgetPlan(
                profile=PROFILE_PAUSED,
                pause_reason=pause_reason,
                delay_seconds=0.0,
                caps=dict(REDUCED_CAPS),
                caps_reduced=True,
                reasons=tuple(dict.fromkeys(reasons)),
                signals=s,
            )
        if throttle_reason:
            return BudgetPlan(
                profile=PROFILE_THROTTLED,
                pause_reason="",
                delay_seconds=round(delay, 3),
                caps=dict(REDUCED_CAPS),
                caps_reduced=True,
                reasons=tuple(dict.fromkeys(reasons)),
                signals=s,
            )
        if conservative:
            return BudgetPlan(
                profile=PROFILE_CONSERVATIVE,
                pause_reason="",
                delay_seconds=self.conservative_delay_seconds,
                caps=dict(STANDARD_CAPS),
                caps_reduced=False,
                reasons=tuple(dict.fromkeys(reasons or ["signals_unknown"])),
                signals=s,
            )
        return BudgetPlan(
            profile=PROFILE_NORMAL,
            pause_reason="",
            delay_seconds=0.0,
            caps=dict(STANDARD_CAPS),
            caps_reduced=False,
            reasons=tuple(dict.fromkeys(reasons)),
            signals=s,
        )


class PerfRecordStore:
    """Bounded structured perf records under ``_state/perf/<record_id>.json``."""

    def __init__(self, root: Path, *, max_records: int = MAX_PERF_RECORDS) -> None:
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.max_records = max(1, int(max_records))

    def _path(self, record_id: str) -> Path:
        if not record_id or any(ch not in "0123456789abcdef" for ch in record_id):
            raise ValueError("invalid_perf_record_id")
        target = (self.root / f"{record_id}.json").resolve()
        if not target.is_relative_to(self.root):
            raise ValueError("invalid_perf_record_id")
        return target

    def save(self, record: dict[str, Any]) -> dict[str, Any]:
        record_id = str(record.get("record_id") or "")
        payload = scrub_obj(record)
        path = self._path(record_id)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
        os.replace(tmp, path)
        self._prune()
        return payload

    def _prune(self) -> None:
        entries = sorted(
            ((p.stat().st_mtime, p) for p in self.root.glob("*.json")),
            key=lambda item: (item[0], item[1].name),
        )
        overflow = len(entries) - self.max_records
        for _mtime, path in entries[: max(0, overflow)]:
            try:
                path.unlink()
            except OSError:
                continue

    def load(self, record_id: str) -> dict[str, Any] | None:
        try:
            path = self._path(record_id)
        except ValueError:
            return None
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def list(self, limit: int = DEFAULT_PERF_LIST_LIMIT) -> list[dict[str, Any]]:
        cap = max(1, min(int(limit), self.max_records))
        entries = sorted(
            self.root.glob("*.json"), key=lambda p: (p.stat().st_mtime, p.name), reverse=True
        )[:cap]
        out: list[dict[str, Any]] = []
        for path in entries:
            loaded = self.load(path.stem)
            if loaded is not None:
                out.append(loaded)
        return out

    def count(self) -> int:
        return len(list(self.root.glob("*.json")))


def new_perf_record(
    *,
    record_id: str,
    workspace_id: str,
    kind: str,
    task: str,
    outcome: str,
    duration_seconds: float,
    signals_before: Any,
    signals_after: Any,
    plan: BudgetPlan,
    pause_reason: str = "",
    events: list[dict[str, Any]] | None = None,
    resumed_by_user: bool = False,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any]:
    before = PressureSignals.from_value(signals_before)
    after = PressureSignals.from_value(signals_after)
    return {
        "record_id": record_id,
        "workspace_id": workspace_id,
        "kind": kind,
        "task": task,
        "created_ts": time.time(),
        "profile": plan.profile,
        "caps": dict(plan.caps),
        "caps_reduced": plan.caps_reduced,
        "reasons": list(plan.reasons),
        "signals_before": before.as_dict(),
        "signals_after": after.as_dict(),
        "duration_seconds": round(float(duration_seconds), 3),
        "outcome": outcome,
        "pause_reason": pause_reason,
        "pause_resume_events": list(events or []),
        "resumed_by_user": bool(resumed_by_user),
        "detail": scrub_obj(dict(detail or {})),
    }
