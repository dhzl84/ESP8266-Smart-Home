#  Copyright (c) 2026 dhzl84
#  Distributed under the terms of the MIT license, see LICENSE in the repository root.
"""Typed errors of the thermostat backends.

Every failure a caller can observe is one of these; no adapter lets a socket
error, a JSON error or a KeyError escape. That is what makes the two backends
interchangeable: the caller handles ``ThermostatError``, not ``ConnectionReset``
for one backend and ``OSError`` for the other.
"""

from __future__ import annotations


class ThermostatError(Exception):
    """Base class of every backend error."""

    def __init__(self, message: str, *, device_id: str | None = None) -> None:
        super().__init__(message)
        self.device_id = device_id


class UnknownDeviceError(ThermostatError):
    """The device id is not configured / not known to this backend."""


class DeviceUnreachableError(ThermostatError):
    """The transport could not deliver the command - the device is offline."""


class ThermostatTimeoutError(DeviceUnreachableError):
    """The device did not answer inside the configured timeout."""


class ProtocolError(ThermostatError):
    """The device answered, but the payload could not be understood."""


class CommandRejectedError(ThermostatError):
    """The device or the transport refused the command."""
