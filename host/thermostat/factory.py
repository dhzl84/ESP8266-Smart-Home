#  Copyright (c) 2026 dhzl84
#  Distributed under the terms of the MIT license, see LICENSE in the repository root.
"""The single place that decides which backend runs.

``create_backend()`` is the dependency injection point: the rest of the program
receives a :class:`~thermostat.backend.ThermostatBackend` and cannot tell MQTT
from native. Switching transports is one environment variable, no code change:

    THERMOSTAT_BACKEND=mqtt     # default, today's behaviour
    THERMOSTAT_BACKEND=native   # direct HTTP to the device, no broker

``build_backend()`` never opens the backend; the caller does that (or uses the
object as a context manager). ``get_backend()`` is the process wide instance
for scripts that want the injection done once.

Adapters can also be injected explicitly - that is how the tests run the same
contract suite against a fake broker and a fake device:

    create_backend(settings, mqtt_client=fake_broker)
    create_backend(settings, native_transport=fake_device.transport())
"""

from __future__ import annotations

import threading
from typing import Any

from .backend import ThermostatBackend
from .config import (
    BACKEND_MQTT,
    BACKEND_NATIVE,
    BackendSettings,
    settings_from_env,
)
from .mqtt_backend import MqttDevice, MqttThermostatBackend
from .native_backend import NativeDevice, NativeThermostatBackend

_lock = threading.Lock()
_instance: ThermostatBackend | None = None


def create_backend(
    settings: BackendSettings | None = None,
    *,
    mqtt_client: Any | None = None,
    native_transport: Any | None = None,
    open_backend: bool = False,
) -> ThermostatBackend:
    """Build (and optionally open) the backend ``settings.backend`` selects."""
    settings = settings or settings_from_env()

    if settings.backend == BACKEND_MQTT:
        backend = _create_mqtt(settings, mqtt_client)
    elif settings.backend == BACKEND_NATIVE:
        backend = _create_native(settings, native_transport)
    else:  # pragma: no cover - BackendSettings validates already
        raise ValueError(f"unsupported backend: {settings.backend!r}")

    if open_backend:
        backend.open()
    return backend


def _create_mqtt(settings: BackendSettings, client: Any | None) -> MqttThermostatBackend:
    from .mqtt_backend import default_client

    if client is None:
        client = default_client(settings.mqtt.client_id)
        connect_args: tuple[str, int] | None = (settings.mqtt.host, settings.mqtt.port)
        if settings.mqtt.username:
            client.username_pw_set(settings.mqtt.username, settings.mqtt.password or None)
    else:
        # an injected client is assumed to be connected/configured by the test
        connect_args = None

    devices = [
        MqttDevice(node_id=device.device_id, name=device.name) for device in settings.devices
    ]
    return MqttThermostatBackend(
        client,
        devices,
        prefix=settings.mqtt.prefix,
        qos=settings.mqtt.qos,
        connect_args=connect_args,
        keepalive=settings.mqtt.keepalive,
        owns_client=True,
    )


def _create_native(settings: BackendSettings, transport: Any | None) -> NativeThermostatBackend:
    devices = [
        NativeDevice(
            device_id=device.device_id,
            host=device.require_host(),
            port=device.port,
            name=device.name,
            token=device.token,
        )
        for device in settings.devices
    ]
    return NativeThermostatBackend(
        devices,
        transport=transport,
        timeout=settings.native.timeout,
        poll_interval=settings.native.poll_interval,
        max_state_age=settings.native.max_state_age,
    )


def get_backend(settings: BackendSettings | None = None, *, open_backend: bool = True) -> ThermostatBackend:
    """Process wide backend, created on first use (dependency injection helper)."""
    global _instance
    with _lock:
        if _instance is None:
            _instance = create_backend(settings, open_backend=open_backend)
        return _instance


def reset_backend() -> None:
    """Close and forget the process wide backend (tests, reconfiguration)."""
    global _instance
    with _lock:
        if _instance is not None:
            _instance.close()
            _instance = None
