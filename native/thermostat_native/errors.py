"""Typed errors of the native thermostat client.

Every failure the client can observe maps to exactly one type here, so a caller
can branch on the failure class instead of catching ``OSError``/``ValueError``
and guessing.  Nothing in this package lets a transport exception escape as a
bare ``URLError``/``socket.timeout``.

Hierarchy (``retryable`` says whether the transport already retried it)::

    ThermostatError
    |-- TransportError                     request produced no usable response
    |   |-- DeviceUnreachable              connection refused, DNS, reset, ...
    |   +-- ThermostatTimeout              connect or read timed out
    |-- ProtocolError                      unexpected status or endpoint (404, 400, ...)
    |   +-- DeviceBusy                     retryable status (429/5xx) after all retries
    |-- AuthRejected                       401/403 from the device
    |-- MalformedPayload                   body is not the documented JSON
    |-- DeviceRejected                     device answered but did not apply the change
    |-- SetpointOutOfRange                 requested setpoint outside the device range
    +-- UnsupportedCommand                 this firmware has no such command (fan)
"""

from __future__ import annotations

from typing import Any, Dict, Optional

__all__ = [
    "ThermostatError",
    "TransportError",
    "DeviceUnreachable",
    "ThermostatTimeout",
    "ProtocolError",
    "DeviceBusy",
    "AuthRejected",
    "MalformedPayload",
    "DeviceRejected",
    "SetpointOutOfRange",
    "UnsupportedCommand",
]


class ThermostatError(Exception):
    """Base class of every error this package raises on purpose.

    ``details`` carries machine readable context (HTTP status, url, raw body
    prefix) for logs, without forcing callers to parse the message.
    """

    retryable = False
    kind = "thermostat_error"

    def __init__(self, message: str, **details: Any) -> None:
        super().__init__(message)
        self.message = message
        self.details: Dict[str, Any] = {k: v for k, v in details.items() if v is not None}

    def __str__(self) -> str:  # pragma: no cover - trivial
        if not self.details:
            return self.message
        extra = ", ".join("%s=%r" % (k, v) for k, v in sorted(self.details.items()))
        return "%s (%s)" % (self.message, extra)

    def as_dict(self) -> Dict[str, Any]:
        """Serialisable form for logs, metrics or an API error envelope."""
        return {"kind": self.kind, "message": self.message, "details": self.details}


class TransportError(ThermostatError):
    """The request never produced an HTTP response the client could use."""

    retryable = True
    kind = "transport_error"


class DeviceUnreachable(TransportError):
    """The device could not be reached (refused, DNS, connection reset)."""

    kind = "device_unreachable"


class ThermostatTimeout(TransportError):
    """Connecting or reading from the device exceeded the timeout."""

    kind = "timeout"


class ProtocolError(ThermostatError):
    """The device answered, but not the way the protocol says it must."""

    kind = "protocol_error"

    def __init__(self, message: str, status: Optional[int] = None, body: Any = None) -> None:
        super().__init__(message, status=status, body=body)
        self.status = status


class DeviceBusy(ProtocolError):
    """A retryable HTTP status (429, 5xx) that survived every retry attempt."""

    retryable = True
    kind = "device_busy"


class AuthRejected(ThermostatError):
    """The device rejected the credentials (HTTP 401 or 403).

    The current firmware web server is unauthenticated (src/main.cpp:745 calls
    the status page "unauthenticated"), so this fires only when a reverse proxy
    or a future firmware adds auth and the configured token does not match.
    """

    kind = "auth_rejected"


class MalformedPayload(ThermostatError):
    """The response body is not the JSON object the firmware contract defines."""

    kind = "malformed_payload"

    def __init__(self, message: str, body: Any = None) -> None:
        super().__init__(message, body=body)


class DeviceRejected(ThermostatError):
    """The command was accepted (2xx/303) but the device state did not change."""

    kind = "device_rejected"


class SetpointOutOfRange(ThermostatError):
    """The requested setpoint is outside the range the device can represent.

    The firmware clamps silently (src/c_thermostat.cpp:192-205), so the client
    refuses the value up front instead of pretending 30.0 C was applied.
    """

    kind = "setpoint_out_of_range"

    def __init__(self, message: str, requested: Any = None, minimum: Any = None, maximum: Any = None) -> None:
        super().__init__(message, requested=requested, minimum=minimum, maximum=maximum)
        self.requested = requested
        self.minimum = minimum
        self.maximum = maximum


class UnsupportedCommand(ThermostatError):
    """The command has no equivalent in this firmware (e.g. a fan)."""

    kind = "unsupported_command"
