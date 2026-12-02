#  Copyright (c) 2026 dhzl84
#  Distributed under the terms of the MIT license, see LICENSE in the repository root.
"""Backend agnostic thermostat access.

    import thermostat

    backend = thermostat.create_backend(open_backend=True)
    for device in backend.list_devices():
        print(device.name, backend.get_state(device.device_id).target_temp)

    backend.set_setpoint(device.device_id, 21.5)
    backend.set_mode(device.device_id, thermostat.Mode.HEAT)

Which transport serves those calls is decided by ``THERMOSTAT_BACKEND``
(``mqtt`` by default, ``native`` for direct HTTP), see :mod:`thermostat.config`.
"""

from .backend import Subscription, ThermostatBackend
from .config import (
    BACKEND_MQTT,
    BACKEND_NATIVE,
    BackendSettings,
    DeviceConfig,
    MqttSettings,
    NativeSettings,
    parse_devices,
    settings_from_env,
)
from .errors import (
    CommandRejectedError,
    DeviceUnreachableError,
    ProtocolError,
    ThermostatError,
    ThermostatTimeoutError,
    UnknownDeviceError,
)
from .factory import create_backend, get_backend, reset_backend
from .types import (
    TARGET_TEMP_MAX,
    TARGET_TEMP_MIN,
    DeviceInfo,
    Mode,
    ThermostatState,
)

__all__ = [
    "BACKEND_MQTT",
    "BACKEND_NATIVE",
    "BackendSettings",
    "CommandRejectedError",
    "DeviceConfig",
    "DeviceInfo",
    "DeviceUnreachableError",
    "Mode",
    "MqttSettings",
    "NativeSettings",
    "ProtocolError",
    "Subscription",
    "TARGET_TEMP_MAX",
    "TARGET_TEMP_MIN",
    "ThermostatBackend",
    "ThermostatError",
    "ThermostatState",
    "ThermostatTimeoutError",
    "UnknownDeviceError",
    "create_backend",
    "get_backend",
    "parse_devices",
    "reset_backend",
    "settings_from_env",
]

__version__ = "0.1.0"
