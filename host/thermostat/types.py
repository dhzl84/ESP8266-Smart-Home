#  Copyright (c) 2026 dhzl84
#  Distributed under the terms of the GNU General Public License v3.0, see LICENSE in the repository root.
"""Types of the backend agnostic thermostat interface.

Mirrors section 6.1 of `docs/thermostat-native-design.md`. Both adapters produce
these objects and nothing else: no wire strings, no topic names, no JSON keys
escape into the application.

Fields the current firmware cannot report yet (``revision``, ``uptime_s``,
``storage``, ``outside_c`` and a per-device ``rssi`` on the MQTT path) are
carried with their documented default so the type is stable when the
``/api/v1/*`` firmware lands - see design sections 5.4 and 5.12.
"""

from __future__ import annotations

import dataclasses
import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Mapping

#: Firmware limits, src/c_thermostat.h (150..250 tenths of a degree).
TARGET_TEMP_MIN = 15.0
TARGET_TEMP_MAX = 25.0

#: The firmware resolves 0.1 degC (int16 scaled by 10).
TARGET_TEMP_STEP = 0.1

#: Default hysteresis of a device that cannot report one, src/config.h.
DEFAULT_HYSTERESIS = 0.5


def utcnow() -> datetime:
    """Timezone aware UTC timestamp; the interface never hands out naive times."""
    return datetime.now(timezone.utc)


class Mode(str, Enum):
    """Thermostat mode - the firmware has exactly two."""

    HEAT = "heat"
    OFF = "off"

    @classmethod
    def parse(cls, value: object) -> "Mode":
        """Accept the enum, the wire strings and the booleans callers use."""
        if isinstance(value, Mode):
            return value
        if isinstance(value, bool):
            return cls.HEAT if value else cls.OFF
        if isinstance(value, int) and value in (0, 1):
            return cls.HEAT if value else cls.OFF
        if isinstance(value, str):
            text = value.strip().lower()
            if text in ("heat", "on", "1", "true"):
                return cls.HEAT
            if text in ("off", "idle", "0", "false"):
                return cls.OFF
        raise ValueError(f"unknown thermostat mode {value!r} (expected heat/off)")

    @property
    def is_on(self) -> bool:
        return self is Mode.HEAT

    @property
    def wire(self) -> str:
        """The value of the firmware's ``ThermostatMode`` form argument."""
        return "1" if self is Mode.HEAT else "0"


class RelayState(str, Enum):
    """What the relay does right now (the hysteresis result), not the mode."""

    HEATING = "heating"
    OFF = "off"

    @classmethod
    def parse(cls, value: object) -> "RelayState":
        if isinstance(value, RelayState):
            return value
        if isinstance(value, bool):
            return cls.HEATING if value else cls.OFF
        if isinstance(value, str):
            return cls.HEATING if value.strip().lower() in ("heating", "1", "true", "on") else cls.OFF
        return cls.HEATING if value == 1 else cls.OFF


class SensorStatus(str, Enum):
    OK = "ok"
    ERROR = "error"

    @classmethod
    def parse(cls, value: object) -> "SensorStatus":
        if isinstance(value, SensorStatus):
            return value
        text = str(value).strip().lower()
        return cls.ERROR if text in ("error", "1", "true", "failed") else cls.OK


@dataclass(frozen=True, slots=True)
class Calibration:
    """Temperature sensor calibration: linearity factor in %, offset in degC."""

    factor: int = 100
    offset: float = 0.0


@dataclass(frozen=True, slots=True)
class ThermostatState:
    """One immutable snapshot of a thermostat."""

    device_id: str
    name: str = ""
    mode: Mode = Mode.OFF
    relay: RelayState = RelayState.OFF
    target_c: float = TARGET_TEMP_MIN
    current_c: float | None = None
    humidity_pct: float | None = None
    hysteresis_c: float = DEFAULT_HYSTERESIS
    sensor: SensorStatus = SensorStatus.OK
    calibration: Calibration = field(default_factory=Calibration)
    outside_c: float | None = None
    firmware: str = ""
    ip: str = ""
    rssi: int | None = None
    uptime_s: int = 0
    revision: int = 0
    storage: str = "ok"
    source: str = "mqtt"
    available: bool = False
    last_seen: datetime = field(default_factory=utcnow)
    updated_at: datetime = field(default_factory=utcnow)

    def with_updates(self, **changes: Any) -> "ThermostatState":
        return dataclasses.replace(self, updated_at=utcnow(), **changes)

    @property
    def heating(self) -> bool:
        """Convenience: the relay is closed and the mode allows heating."""
        return self.relay is RelayState.HEATING and self.mode is Mode.HEAT


@dataclass(frozen=True, slots=True)
class DeviceInfo:
    """Inventory entry: identity and capabilities, not live values."""

    device_id: str
    name: str = ""
    host: str = ""
    firmware: str = ""
    backend: str = ""
    capabilities: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class CommandResult:
    """Outcome of a mutation.

    ``accepted`` is only True when the resulting state was observed, never
    because a transport accepted the bytes (design section 6.3.6).
    """

    accepted: bool
    state: ThermostatState | None = None
    requested: Mapping[str, object] = field(default_factory=dict)
    latency_ms: int = 0
    clamped_fields: tuple[str, ...] = ()
    deferred: bool = False


@dataclass(frozen=True, slots=True)
class StateChange:
    """What ``subscribe()`` delivers."""

    previous: ThermostatState | None
    current: ThermostatState
    changed: frozenset[str] = frozenset()
    kind: str = "update"  # "initial" | "update" | "online" | "offline" | "reboot"


def clamp_setpoint(value: float) -> tuple[float, bool]:
    """Clamp to the firmware range and round to its 0.1 step.

    Returns the value to send and whether it had to be clamped - the caller
    reports that in ``CommandResult.clamped_fields`` (design section 6.3.3).
    """
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"setpoint must be a finite number, got {value!r}")
    rounded = round(number, 1)
    clamped = max(TARGET_TEMP_MIN, min(TARGET_TEMP_MAX, rounded))
    return clamped, clamped != rounded


def quantize_temperature(value: float | None) -> float | None:
    """Normalize to the device resolution of 0.1 degC."""
    if value is None:
        return None
    return round(float(value), 1)


def parse_optional_float(value: object) -> float | None:
    """Parse a firmware value: number, ``None``, ``"None"``, ``nan`` -> None."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        text = value.strip()
        if text == "" or text.lower() in ("none", "null", "nan", "unknown", "unavailable"):
            return None
        try:
            number = float(text.replace(",", "."))
        except ValueError:
            return None
        return None if math.isnan(number) else number
    if isinstance(value, (int, float)):
        number = float(value)
        return None if math.isnan(number) else number
    return None


#: fields that never make a state "changed"
_VOLATILE_FIELDS = frozenset({"updated_at", "last_seen", "revision"})


def changed_fields(previous: ThermostatState | None, current: ThermostatState) -> frozenset[str]:
    """Field names that differ between two snapshots (for ``StateChange.changed``)."""
    if previous is None:
        return frozenset()
    changed = set()
    for f in dataclasses.fields(ThermostatState):
        if f.name in _VOLATILE_FIELDS:
            continue
        if getattr(previous, f.name) != getattr(current, f.name):
            changed.add(f.name)
    return frozenset(changed)


def state_kind(previous: ThermostatState | None, current: ThermostatState) -> str:
    """Classify a transition: initial, online, offline, reboot or update."""
    if previous is None:
        return "initial"
    if previous.available != current.available:
        return "online" if current.available else "offline"
    if current.uptime_s and previous.uptime_s and current.uptime_s < previous.uptime_s:
        return "reboot"
    if current.revision and previous.revision and current.revision < previous.revision:
        return "reboot"
    return "update"
