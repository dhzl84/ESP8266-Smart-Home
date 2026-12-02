#  Copyright (c) 2026 dhzl84
#  Distributed under the terms of the GNU General Public License v3.0, see LICENSE in the repository root.
"""Exceptions of the thermostat interface - section 6.4 of the design.

Callers catch :class:`ThermostatError`; no adapter lets an ``OSError``, a
``json`` error, a paho return code or an HTTP status escape as anything else.
"""

from __future__ import annotations

from typing import Any


class ThermostatError(Exception):
    """Base class; carries the device id when one is known."""

    def __init__(self, message: str, *, device_id: str | None = None, **details: Any) -> None:
        super().__init__(message)
        self.device_id = device_id
        self.details = details

    def __str__(self) -> str:
        if self.device_id:
            return f"[{self.device_id}] {super().__str__()}"
        return super().__str__()


class DeviceUnreachable(ThermostatError):
    """Connect refused or reset after the transport's retries."""


class DeviceOffline(ThermostatError):
    """Device is known to be unavailable; the command is refused, never queued."""


class CommandTimeout(ThermostatError):
    """The transport accepted the command but the resulting state was not observed."""


class AuthRejected(ThermostatError):
    """401/403 - a configuration error, never retried."""


class RateLimited(ThermostatError):
    """429 with a retry hint."""

    def __init__(self, message: str, *, retry_after: float | None = None, **kwargs: Any) -> None:
        super().__init__(message, **kwargs)
        self.retry_after = retry_after


class ProtocolError(ThermostatError):
    """Malformed JSON, truncated body, unexpected HTTP status."""


class InvalidArgument(ThermostatError):
    """Caller bug: wrong type, wrong enum, non-finite number."""


class UnknownDevice(ThermostatError):
    """The device id is not in the inventory."""


class DeviceError(ThermostatError):
    """The device refused a command (4xx/5xx with a code, or no convergence)."""


class UnsupportedCommand(ThermostatError):
    """This transport/firmware combination cannot carry the command.

    Example: the native firmware has no hysteresis or outside-temperature
    endpoint yet (design section 5.6 is a firmware addition), while the MQTT
    topic exists today. The interface allows the call; the adapter says why.
    """
