#  Copyright (c) 2026 dhzl84
#  Distributed under the terms of the MIT license, see LICENSE in the repository root.
"""Backend agnostic value objects shared by every thermostat backend.

The numbers and enums mirror the firmware (src/c_thermostat.h, src/helpers.cpp):

* the setpoint is stored and reported with one decimal, i.e. scaled by 10 ppm
  of a degree (365 -> "36.5"),
* the firmware clamps the setpoint to MINIMUM_TARGET_TEMP..MAXIMUM_TARGET_TEMP
  (150..250 scaled by 10, i.e. 15.0..25.0 degC),
* only two modes exist, "heat" and "off",
* an unreadable value is "None" on the wire and ``None`` in Python.

Keep this module dependency free: both adapters and their fakes import it.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Mapping

#: Firmware limits, src/c_thermostat.h. A command outside this range is clamped
#: by the firmware, so the adapters clamp as well and both backends agree.
TARGET_TEMP_MIN = 15.0
TARGET_TEMP_MAX = 25.0

#: The firmware reports and accepts the setpoint with one decimal only.
TARGET_TEMP_STEP = 0.1


class Mode(str, Enum):
    """Thermostat mode, the two values the firmware knows."""

    HEAT = "heat"
    OFF = "off"

    @classmethod
    def parse(cls, value: object) -> "Mode":
        """Map a wire value to a mode, raising ValueError on anything else."""
        if isinstance(value, Mode):
            return value
        if isinstance(value, bool):
            return cls.HEAT if value else cls.OFF
        if isinstance(value, str):
            text = value.strip().lower()
            if text in ("heat", "on", "1", "true"):
                return cls.HEAT
            if text in ("off", "0", "false", "idle"):
                return cls.OFF
        if isinstance(value, int) and value in (0, 1):
            return cls.HEAT if value else cls.OFF
        raise ValueError(f"unknown thermostat mode: {value!r}")

    @property
    def is_on(self) -> bool:
        return self is Mode.HEAT


@dataclass(frozen=True)
class DeviceInfo:
    """Identity and reachability of one thermostat.

    ``device_id`` is the firmware's node id: the ESP chip id in hex, the same
    string the firmware uses as MQTT node id and in the ``dev`` field of its
    state payload.
    """

    device_id: str
    name: str
    available: bool = False
    model: str = "ESP8266 Thermostat"
    address: str | None = None
    firmware: str | None = None


@dataclass(frozen=True)
class ThermostatState:
    """One immutable snapshot of a thermostat.

    ``available`` is the transport independent liveness flag: MQTT takes it from
    the retained availability topic (last will), native from the last HTTP poll.
    A value the device could not measure is ``None``, never 0 and never a
    sentinel, so business logic does not have to know THERMOSTAT_SENSOR_INIT_VALUE.
    """

    device_id: str
    available: bool = False
    mode: Mode = Mode.OFF
    heating: bool = False
    current_temp: float | None = None
    target_temp: float | None = None
    humidity: float | None = None
    sensor_ok: bool = True
    hysteresis: float | None = None
    name: str | None = None
    ip: str | None = None
    firmware: str | None = None
    backend: str = ""
    updated_at: float = field(default_factory=time.time)
    raw: Mapping[str, Any] = field(default_factory=dict, repr=False, compare=False)

    def with_updates(self, **changes: Any) -> "ThermostatState":
        import dataclasses

        return dataclasses.replace(self, updated_at=time.time(), **changes)


def clamp_setpoint(value: float) -> float:
    """Clamp a setpoint to the firmware range and round it to its 0.1 step.

    The firmware does exactly this in C_THERMOSTAT::setTargetTemperature(), so
    an out of range command is not an error, it is a clamped command - both
    adapters must behave the same here.
    """
    number = float(value)
    if number != number:  # NaN
        raise ValueError("setpoint must be a number")
    number = round(number, 1)
    return max(TARGET_TEMP_MIN, min(TARGET_TEMP_MAX, number))


def parse_optional_float(value: object) -> float | None:
    """Parse a firmware value: numbers, ``None``, the string ``"None"``, nan."""
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        if text == "" or text.lower() in ("none", "null", "nan", "unknown", "unavailable"):
            return None
        try:
            number = float(text.replace(",", "."))
        except ValueError:
            return None
        return None if number != number else number
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        return None if number != number else number
    return None


def quantize_temperature(value: float | None) -> float | None:
    """Normalize to the device resolution of 0.1 degC.

    The firmware stores every temperature as an int16 scaled by 10 and prints it
    with one decimal (formatScaled()), so finer values cannot exist on the MQTT
    path. A native JSON reply could carry more decimals; quantizing here keeps
    both backends reporting the same numbers for the same device.
    """
    if value is None:
        return None
    return round(float(value), 1)
