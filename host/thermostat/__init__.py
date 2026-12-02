#  Copyright (c) 2026 dhzl84
#  Distributed under the terms of the GNU General Public License v3.0, see LICENSE in the repository root.
"""Backend agnostic thermostat access - MQTT or native, one interface.

    import asyncio
    import thermostat

    async def main() -> None:
        async with await thermostat.get_started_backend() as backend:   # THERMOSTAT_BACKEND decides
            for device in await backend.list_devices():
                state = await backend.get_state(device.device_id)
                print(device.name, state.mode, state.target_c, state.available)
            await backend.set_setpoint(device.device_id, 21.5)
            await backend.set_mode(device.device_id, thermostat.Mode.HEAT)

    asyncio.run(main())

The interface is section 6 of `docs/thermostat-native-design.md`; which adapter
serves those calls is `THERMOSTAT_BACKEND` (`mqtt` by default, `native`, `both`).
"""

from .backend import (
    ALL_CAPABILITIES,
    BackendBase,
    Subscription,
    ThermostatBackend,
)
from .composite import CompositeBackend
from .config import (
    BACKEND_BOTH,
    BACKEND_MQTT,
    BACKEND_NATIVE,
    SUPPORTED_BACKENDS,
    BackendSettings,
    DeviceConfig,
    MqttSettings,
    NativeSettings,
    parse_devices,
    settings_from_env,
)
from .errors import (
    AuthRejected,
    CommandTimeout,
    DeviceError,
    DeviceOffline,
    DeviceUnreachable,
    InvalidArgument,
    ProtocolError,
    RateLimited,
    ThermostatError,
    UnknownDevice,
    UnsupportedCommand,
)
from .factory import build_backend, get_backend, get_started_backend, reset_backend
from .mqtt_backend import MqttDevice, MqttThermostatBackend
from .native_backend import NativeDevice, NativeThermostatBackend
from .types import (
    DEFAULT_HYSTERESIS,
    TARGET_TEMP_MAX,
    TARGET_TEMP_MIN,
    Calibration,
    CommandResult,
    DeviceInfo,
    Mode,
    RelayState,
    SensorStatus,
    StateChange,
    ThermostatState,
)

__all__ = [
    "ALL_CAPABILITIES",
    "AuthRejected",
    "BACKEND_BOTH",
    "BACKEND_MQTT",
    "BACKEND_NATIVE",
    "SUPPORTED_BACKENDS",
    "BackendBase",
    "BackendSettings",
    "Calibration",
    "CommandResult",
    "CommandTimeout",
    "CompositeBackend",
    "DEFAULT_HYSTERESIS",
    "DeviceConfig",
    "DeviceError",
    "DeviceInfo",
    "DeviceOffline",
    "DeviceUnreachable",
    "InvalidArgument",
    "Mode",
    "MqttDevice",
    "MqttSettings",
    "MqttThermostatBackend",
    "NativeDevice",
    "NativeSettings",
    "NativeThermostatBackend",
    "ProtocolError",
    "RateLimited",
    "RelayState",
    "SensorStatus",
    "StateChange",
    "Subscription",
    "TARGET_TEMP_MAX",
    "TARGET_TEMP_MIN",
    "ThermostatBackend",
    "ThermostatError",
    "ThermostatState",
    "UnknownDevice",
    "UnsupportedCommand",
    "build_backend",
    "get_backend",
    "get_started_backend",
    "parse_devices",
    "reset_backend",
    "settings_from_env",
]

__version__ = "0.2.0"
