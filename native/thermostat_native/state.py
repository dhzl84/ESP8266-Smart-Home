"""Decoding of the thermostat state payload and the state value object.

The wire format is produced by ``handleApiState()`` in ``src/website.cpp:717``
and is the only state the firmware exposes without MQTT::

    {"target":20.0,"current":20.5,"humidity":45.2,"heat":1,"relay":1,
     "sensor":0,"angle":90,"log":1234,"rssi":-60,"ch":6,"drops":2}

Field semantics, straight from the firmware:

``target``    setpoint in degrees C, one decimal (stored internally in tenths,
              clamped to MINIMUM_TARGET_TEMP..MAXIMUM_TARGET_TEMP, 15.0..25.0
              unless the build overrides it).
``current``   filtered temperature in degrees C, one decimal, or ``null`` while
              the sensor has not produced a usable value (``THERMOSTAT_SENSOR_INIT_VALUE``).
``humidity``  filtered relative humidity in %, one decimal, or ``null`` when the
              sensor is not ready.  The ESP8266 BME280 build reports it; a board
              without a humidity sensor reports ``null`` permanently.
``heat``      thermostat mode: 1 = heat enabled, 0 = off.  This is the only
              "mode" the firmware has - there is no cooling, auto or fan stage.
``relay``     relay output (1 = heating right now), i.e. the hysteresis result.
``sensor``    1 = sensor failure latched.
``angle``     dial angle of the on-device knob, 0..360.
``log``       console line counter; it changes when new console text exists.
``rssi``/``ch``  WiFi signal, ``null`` when the link is down.
``drops``     total WiFi disconnects since boot (ESP8266 builds only).

A body that does not satisfy these rules raises :class:`MalformedPayload`; a
field the firmware did not send (a proxy that cut the response, an older image)
leaves the attribute ``None`` and is listed in ``ThermostatState.missing``.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, Mapping, Optional, Tuple

from .errors import MalformedPayload

__all__ = ["Mode", "ThermostatState", "parse_api_state"]

#: fields the firmware always writes; a payload without them is not a state
REQUIRED_FIELDS = ("target", "heat", "sensor")

#: the firmware clamps the setpoint here; used as the default client range.
#: Keep in sync with MINIMUM_TARGET_TEMP / MAXIMUM_TARGET_TEMP (src/c_thermostat.h)
DEFAULT_MIN_SETPOINT = 15.0
DEFAULT_MAX_SETPOINT = 25.0


class Mode(str, Enum):
    """Thermostat mode.  The firmware has exactly two (``ThermostatMode=0|1``)."""

    HEAT = "heat"
    OFF = "off"

    @classmethod
    def parse(cls, value: Any) -> "Mode":
        """Accept the enum, the wire strings and the booleans callers use."""
        if isinstance(value, Mode):
            return value
        if isinstance(value, bool):
            return cls.HEAT if value else cls.OFF
        if isinstance(value, int) and value in (0, 1):
            return cls.HEAT if value == 1 else cls.OFF
        if isinstance(value, str):
            text = value.strip().lower()
            if text in ("heat", "on", "1", "true", "auto"):
                return cls.HEAT
            if text in ("off", "idle", "0", "false"):
                return cls.OFF
        raise ValueError("unknown thermostat mode %r (expected heat/off or True/False)" % (value,))

    @property
    def wire(self) -> str:
        """The value of the ``ThermostatMode`` form argument."""
        return "1" if self is Mode.HEAT else "0"


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _scaled(payload: Mapping[str, Any], key: str) -> Tuple[Optional[float], bool]:
    """Return (value, present). ``None`` is a legal value for optional fields."""
    if key not in payload:
        return None, False
    raw = payload[key]
    if raw is None:
        return None, True
    if not _is_number(raw):
        raise MalformedPayload("field %r is not a number: %r" % (key, raw), body=payload)
    value = float(raw)
    if not math.isfinite(value):
        raise MalformedPayload("field %r is not finite: %r" % (key, raw), body=payload)
    return round(value, 1), True


def _flag(payload: Mapping[str, Any], key: str) -> Tuple[Optional[bool], bool]:
    if key not in payload:
        return None, False
    raw = payload[key]
    if raw is None:
        return None, True
    if isinstance(raw, bool):
        return raw, True
    if isinstance(raw, int) and raw in (0, 1):
        return raw == 1, True
    raise MalformedPayload("field %r is not 0/1: %r" % (key, raw), body=payload)


def _integer(payload: Mapping[str, Any], key: str) -> Tuple[Optional[int], bool]:
    if key not in payload:
        return None, False
    raw = payload[key]
    if raw is None:
        return None, True
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise MalformedPayload("field %r is not an integer: %r" % (key, raw), body=payload)
    return int(raw), True


@dataclass(frozen=True)
class ThermostatState:
    """One decoded snapshot of a thermostat.

    ``online`` is not a device field: it is the client's verdict.  A state that
    came out of the transport is always ``online=True``; the poller flips it to
    ``False`` when the device stops answering (see ``polling.PollSnapshot``).
    """

    target_c: float
    heat: bool
    sensor_error: bool
    current_c: Optional[float] = None
    humidity: Optional[float] = None
    relay: Optional[bool] = None
    angle: Optional[int] = None
    log_lines: Optional[int] = None
    rssi: Optional[int] = None
    channel: Optional[int] = None
    wifi_drops: Optional[int] = None
    fetched_at: float = 0.0
    online: bool = True
    missing: Tuple[str, ...] = ()
    raw: Mapping[str, Any] = field(default_factory=dict, repr=False, compare=False)

    # ------------------------------------------------------------------ views
    @property
    def mode(self) -> Mode:
        return Mode.HEAT if self.heat else Mode.OFF

    @property
    def temperature_ready(self) -> bool:
        return (not self.sensor_error) and self.current_c is not None

    @property
    def heating_active(self) -> bool:
        """The relay is closed right now (the hysteresis decision, not the mode)."""
        return bool(self.relay)

    @property
    def stale_fields(self) -> Tuple[str, ...]:
        """Optional fields this payload did not carry."""
        return self.missing

    def with_online(self, online: bool) -> "ThermostatState":
        """Copy with the connectivity verdict changed (used by the poller)."""
        return ThermostatState(
            target_c=self.target_c,
            heat=self.heat,
            sensor_error=self.sensor_error,
            current_c=self.current_c,
            humidity=self.humidity,
            relay=self.relay,
            angle=self.angle,
            log_lines=self.log_lines,
            rssi=self.rssi,
            channel=self.channel,
            wifi_drops=self.wifi_drops,
            fetched_at=self.fetched_at,
            online=online,
            missing=self.missing,
            raw=self.raw,
        )

    def age(self, now: float) -> float:
        """Seconds since the snapshot was taken."""
        return max(0.0, float(now) - float(self.fetched_at))

    def as_dict(self) -> Dict[str, Any]:
        """JSON-friendly form for dashboards, logs and API responses."""
        return {
            "target_c": self.target_c,
            "current_c": self.current_c,
            "humidity": self.humidity,
            "mode": self.mode.value,
            "heat": self.heat,
            "relay": self.relay,
            "heating_active": self.heating_active,
            "sensor_error": self.sensor_error,
            "temperature_ready": self.temperature_ready,
            "angle": self.angle,
            "log_lines": self.log_lines,
            "rssi": self.rssi,
            "channel": self.channel,
            "wifi_drops": self.wifi_drops,
            "online": self.online,
            "fetched_at": self.fetched_at,
            "missing": list(self.missing),
        }


def parse_api_state(payload: Any, *, fetched_at: float = 0.0) -> ThermostatState:
    """Validate one ``/api/state`` body and build a :class:`ThermostatState`.

    A target outside any plausible range means the payload belongs to another
    device or was mangled: that is a protocol violation, not a user error (the
    client raises :class:`SetpointOutOfRange` for user errors, before talking to
    the device).
    """
    if not isinstance(payload, Mapping):
        raise MalformedPayload("state payload is not a JSON object: %r" % (type(payload).__name__,), body=payload)
    if "error" in payload:
        # handleApiState() emits {"error":"payload truncated"} on overflow
        raise MalformedPayload("device reported an error instead of a state", body=payload)

    missing = tuple(name for name in REQUIRED_FIELDS if name not in payload)
    if missing:
        raise MalformedPayload("state payload is missing %s" % (", ".join(missing),), body=payload)

    target, _ = _scaled(payload, "target")
    current, _ = _scaled(payload, "current")
    humidity, _ = _scaled(payload, "humidity")
    heat, _ = _flag(payload, "heat")
    sensor_error, _ = _flag(payload, "sensor")
    relay, _ = _flag(payload, "relay")
    angle, _ = _integer(payload, "angle")
    log_lines, _ = _integer(payload, "log")
    rssi, _ = _integer(payload, "rssi")
    channel, _ = _integer(payload, "ch")
    drops, _ = _integer(payload, "drops")

    # target/heat/sensor are required: None here means null on the wire, which
    # the firmware never sends for them and the client cannot act on.
    if target is None:
        raise MalformedPayload("state payload has a null target", body=payload)
    if heat is None or sensor_error is None:
        raise MalformedPayload("state payload has a null heat/sensor flag", body=payload)

    # plausible device range, not the setpoint policy: a device flashed with
    # different MINIMUM/MAXIMUM_TARGET_TEMP build flags is legitimate
    if not (-10.0 <= target <= 60.0):
        raise MalformedPayload("target %r is outside any plausible range" % (target,), body=payload)
    if current is not None and not (-50.0 <= current <= 120.0):
        raise MalformedPayload("current %r is outside any plausible range" % (current,), body=payload)
    if humidity is not None and not (0.0 <= humidity <= 100.0):
        raise MalformedPayload("humidity %r is outside 0..100" % (humidity,), body=payload)


    absent = tuple(
        name
        for name, present in (
            ("current", current is not None),
            ("humidity", humidity is not None),
            ("relay", relay is not None),
            ("angle", angle is not None),
            ("log", log_lines is not None),
            ("rssi", rssi is not None),
            ("ch", channel is not None),
            ("drops", drops is not None),
        )
        if not present
    )

    return ThermostatState(
        target_c=target,
        heat=heat,
        sensor_error=sensor_error,
        current_c=current,
        humidity=humidity,
        relay=relay,
        angle=angle,
        log_lines=log_lines,
        rssi=rssi,
        channel=channel,
        wifi_drops=drops,
        fetched_at=float(fetched_at),
        online=True,
        missing=absent,
        raw=dict(payload),
    )
