"""Thermal and charge aware pacing for Pocket Runtime heavy work.

The Android host feeds the platform's thermal status (PowerManager thermal
constants, API 29+) and battery state.  The decision is deterministic and
visible to the user: never silently keep grinding while the phone cooks.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

THERMAL_NONE = 0
THERMAL_LIGHT = 1
THERMAL_MODERATE = 2
THERMAL_SEVERE = 3
THERMAL_CRITICAL = 4
THERMAL_EMERGENCY = 5
THERMAL_SHUTDOWN = 6

_ACTION_RANK = {"run": 0, "throttle": 1, "pause": 2, "stop": 3}


@dataclass(frozen=True)
class DeviceState:
    thermal_status: int = THERMAL_NONE
    battery_percent: int = 100
    charging: bool = False
    source: str = "unknown"

    @staticmethod
    def from_value(value: Any) -> "DeviceState":
        if isinstance(value, DeviceState):
            return value
        if isinstance(value, dict):
            try:
                return DeviceState(
                    thermal_status=int(value.get("thermal_status", 0)),
                    battery_percent=int(value.get("battery_percent", 100)),
                    charging=bool(value.get("charging", False)),
                    source=str(value.get("source", "host"))[:32],
                )
            except (TypeError, ValueError):
                return DeviceState(source="invalid_host_state")
        return DeviceState(source="unknown")


@dataclass(frozen=True)
class PacingDecision:
    action: str
    delay_seconds: float
    reason: str
    visible: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "delay_seconds": self.delay_seconds,
            "reason": self.reason,
            "visible": self.visible,
        }


class ThermalPacer:
    def __init__(
        self,
        *,
        pause_battery_percent: int = 10,
        throttle_battery_percent: int = 20,
        severe_delay_seconds: float = 2.0,
        moderate_delay_seconds: float = 0.5,
        battery_delay_seconds: float = 1.0,
    ) -> None:
        self.pause_battery_percent = int(pause_battery_percent)
        self.throttle_battery_percent = int(throttle_battery_percent)
        self.severe_delay_seconds = float(severe_delay_seconds)
        self.moderate_delay_seconds = float(moderate_delay_seconds)
        self.battery_delay_seconds = float(battery_delay_seconds)

    def decide(self, state: Any) -> PacingDecision:
        ds = DeviceState.from_value(state)
        thermal = max(0, min(6, int(ds.thermal_status)))
        battery = max(0, min(100, int(ds.battery_percent)))
        actions: list[tuple[str, float, str]] = []

        if thermal >= THERMAL_EMERGENCY:
            actions.append(("stop", 0.0, "thermal_emergency"))
        elif thermal == THERMAL_CRITICAL:
            actions.append(("pause", 0.0, "thermal_critical"))
        elif thermal == THERMAL_SEVERE:
            actions.append(("throttle", self.severe_delay_seconds, "thermal_severe"))
        elif thermal == THERMAL_MODERATE:
            if ds.charging:
                actions.append(("run", 0.0, "thermal_moderate_ok_charging"))
            else:
                actions.append(("throttle", self.moderate_delay_seconds, "thermal_moderate"))
        elif thermal == THERMAL_LIGHT:
            actions.append(("run", 0.0, "thermal_light"))
        else:
            actions.append(("run", 0.0, "thermal_normal"))

        if not ds.charging and battery <= self.pause_battery_percent:
            actions.append(("pause", 0.0, "battery_low"))
        elif not ds.charging and battery <= self.throttle_battery_percent:
            actions.append(("throttle", self.battery_delay_seconds, "battery_saver"))
        if ds.source != "android_host":
            actions.append(("run", 0.0, "host_state_unknown"))

        worst = max(actions, key=lambda item: _ACTION_RANK[item[0]])
        visible = (
            f"thermal={thermal} battery={battery}% charging={'yes' if ds.charging else 'no'} "
            f"-> {worst[0]} ({worst[2]})"
        )
        return PacingDecision(
            action=worst[0],
            delay_seconds=round(float(worst[1]), 3),
            reason=worst[2],
            visible=visible,
        )


def parse_device_state_payload(thermal_status: Any, battery_percent: Any, charging: Any) -> DeviceState:
    try:
        thermal = int(thermal_status)
    except (TypeError, ValueError):
        thermal = -1
    try:
        battery = int(battery_percent)
    except (TypeError, ValueError):
        battery = -1
    if thermal < 0 or thermal > 6 or battery < 0 or battery > 100:
        return DeviceState(source="invalid_host_state")
    return DeviceState(
        thermal_status=thermal,
        battery_percent=battery,
        charging=bool(charging),
        source="android_host",
    )
