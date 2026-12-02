"""Native (no-MQTT) client for the ESP8266/ESP32 thermostats of this project.

Public API, stable for the backend abstraction that wraps MQTT and native::

    from thermostat_native import (
        ThermostatClient,        # absolute setpoint/mode with read-back verification
        EspHttpThermostat,       # one device over HTTP (the wire contract)
        StatePoller,             # background freshness + online/offline
        ThermostatState, Mode,   # value objects
        ThermostatError, ...     # typed errors
    )

Wire contract (implemented by the firmware on ``main``, no broker involved):

* ``GET  /api/state``  -> JSON snapshot (``src/website.cpp:717``)
* ``POST /``           -> form ``TargetStep`` / ``ThermostatMode``, answers 303
* ``GET  /restart``    -> persist config and reboot

Nothing in this package imports an MQTT library or needs a broker.
"""

from __future__ import annotations

from .client import ThermostatClient
from .device import (
    COMMAND_PATH,
    CONSOLE_PATH,
    MAX_STEP_TENTHS,
    RESTART_PATH,
    STATE_PATH,
    EspHttpThermostat,
)
from .errors import (
    AuthRejected,
    DeviceBusy,
    DeviceRejected,
    DeviceUnreachable,
    MalformedPayload,
    ProtocolError,
    SetpointOutOfRange,
    ThermostatError,
    ThermostatTimeout,
    TransportError,
    UnsupportedCommand,
)
from .polling import DEFAULT_INTERVAL, PollSnapshot, StatePoller
from .state import DEFAULT_MAX_SETPOINT, DEFAULT_MIN_SETPOINT, Mode, ThermostatState, parse_api_state
from .transport import HttpResponse, HttpTransport

__version__ = "1.0.0"

__all__ = [
    "__version__",
    # client / device
    "ThermostatClient",
    "EspHttpThermostat",
    "HttpTransport",
    "HttpResponse",
    "STATE_PATH",
    "COMMAND_PATH",
    "RESTART_PATH",
    "CONSOLE_PATH",
    "MAX_STEP_TENTHS",
    # freshness
    "StatePoller",
    "PollSnapshot",
    "DEFAULT_INTERVAL",
    # values
    "ThermostatState",
    "Mode",
    "parse_api_state",
    "DEFAULT_MIN_SETPOINT",
    "DEFAULT_MAX_SETPOINT",
    # errors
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
