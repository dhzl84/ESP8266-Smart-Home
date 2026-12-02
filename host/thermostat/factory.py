#  Copyright (c) 2026 dhzl84
#  Distributed under the terms of the GNU General Public License v3.0, see LICENSE in the repository root.
"""The one place that decides which backend runs (design section 7.1).

    backend = build_backend(settings)      # THERMOSTAT_BACKEND decides
    await backend.start()
    state = await backend.get_state(device_id)

`build_backend` resolves the name in a registry, so a third transport is a new
entry there and nothing else. With `both`, the MQTT backend writes and the
native backend runs in shadow mode (read-only) - the design's staged rollout /
M1 phase. Per-device `backend:` overrides route single devices, which is M2.

Adapters can be injected, which is how the tests run the same contract suite
against a fake broker and a fake device:

    build_backend(settings, mqtt_client=fake_broker)
    build_backend(settings, native_client_factory=fake_client_factory)
"""

from __future__ import annotations

import threading
from typing import Any, Callable, Sequence

from .backend import BackendBase
from .composite import CompositeBackend
from .config import (
    BACKEND_BOTH,
    BACKEND_MQTT,
    BACKEND_NATIVE,
    BackendSettings,
    DeviceConfig,
    settings_from_env,
)
from .mqtt_backend import MqttDevice, MqttThermostatBackend
from .native_backend import NativeDevice, NativeThermostatBackend

_lock = threading.Lock()
_instance: BackendBase | None = None

ClientFactory = Callable[[NativeDevice], Any]

#: the only place a backend name is resolved (design 7.1); a further transport
#: is one more entry here plus its adapter module
BACKEND_REGISTRY: dict[str, Callable[..., BackendBase]] = {}


def _mqtt_backend(settings: BackendSettings, devices: Sequence[DeviceConfig], client: Any = None) -> BackendBase:
    if not devices:
        raise ValueError("no devices configured for the MQTT backend")
    if client is None:
        client = _default_mqtt_client(settings)
    return MqttThermostatBackend(
        client,
        [MqttDevice(node_id=d.device_id, name=d.name) for d in devices],
        prefix=settings.mqtt.prefix,
        qos=settings.mqtt.qos,
        connect_args=(settings.mqtt.host, settings.mqtt.port),
        keepalive=settings.mqtt.keepalive,
        confirm_timeout=settings.mqtt.confirm_timeout,
    )


def _default_mqtt_client(settings: BackendSettings) -> Any:
    from .mqtt_backend import default_client

    client = default_client(settings.mqtt.client_id)
    if settings.mqtt.username:
        client.username_pw_set(settings.mqtt.username, settings.mqtt.password or None)
    return client


def _native_backend(
    settings: BackendSettings,
    devices: Sequence[DeviceConfig],
    *,
    client_factory: ClientFactory | None = None,
    poller_factory: Any = None,
    poll_interval: float | None = None,
) -> BackendBase:
    native_devices = [
        NativeDevice(
            device_id=d.device_id,
            host=d.require_host(),
            port=d.port,
            name=d.name,
            token=d.token,
        )
        for d in devices
    ]
    return NativeThermostatBackend(
        native_devices,
        poll_interval=settings.native.poll_interval if poll_interval is None else poll_interval,
        offline_after=settings.native.offline_after_polls,
        timeout=settings.native.timeout,
        retries=settings.native.retries,
        confirm_timeout=settings.native.confirm_timeout,
        client_factory=client_factory,
        poller_factory=poller_factory,
    )


def build_backend(
    settings: BackendSettings | None = None,
    *,
    mqtt_client: Any = None,
    native_client_factory: ClientFactory | None = None,
    native_poller_factory: Any = None,
    native_poll_interval: float | None = None,
) -> BackendBase:
    """Build the backend(s) the configuration selects. Does not start them."""
    settings = settings or settings_from_env()

    def build(name: str, devices: Sequence[DeviceConfig], *, shadow: bool = False) -> BackendBase:
        factory = BACKEND_REGISTRY.get(name)
        if factory is None:
            raise ValueError(f"no backend registered under {name!r}; known: {sorted(BACKEND_REGISTRY)}")
        if name == BACKEND_MQTT:
            return factory(settings, devices, client=mqtt_client)
        return factory(
            settings,
            devices,
            client_factory=native_client_factory,
            poller_factory=native_poller_factory,
            poll_interval=native_poll_interval,
        )

    # which backend writes which device
    writes: dict[str, list[DeviceConfig]] = {name: [] for name in BACKEND_REGISTRY}
    for device in settings.devices:
        if settings.backend == BACKEND_BOTH:
            target = device.backend or BACKEND_MQTT
        else:
            target = device.backend or settings.backend
        if target == BACKEND_BOTH:  # a per-device "both" makes no sense; it writes
            target = settings.backend if settings.backend != BACKEND_BOTH else BACKEND_MQTT
        if target not in writes:
            raise ValueError(f"device {device.device_id!r} names an unsupported backend {target!r}")
        writes[target].append(device)

    if not settings.devices and settings.backend != BACKEND_BOTH:
        # an empty inventory is legal (discovery may fill it later), but a
        # backend without devices cannot do anything useful
        raise ValueError("no thermostats configured: set THERMOSTAT_DEVICES or the inventory in the config file")

    backends: dict[str, BackendBase] = {}
    for name, devices in writes.items():
        if devices:
            backends[name] = build(name, devices)

    shadows: list[BackendBase] = []
    if settings.backend == BACKEND_BOTH and writes[BACKEND_MQTT]:
        # native polls the devices MQTT writes, compares states, never writes
        shadows.append(build(BACKEND_NATIVE, writes[BACKEND_MQTT], shadow=True))

    if len(backends) == 1 and not shadows:
        return next(iter(backends.values()))

    routes: dict[str, BackendBase] = {}
    for name, devices in writes.items():
        backend = backends.get(name)
        if backend is None:
            continue
        for device in devices:
            routes[device.device_id] = backend
    return CompositeBackend(routes, shadows=shadows)


def get_backend(settings: BackendSettings | None = None, *, start: bool = False) -> BackendBase:
    """Process wide backend, created on first use (dependency injection helper)."""
    global _instance
    with _lock:
        if _instance is None:
            _instance = build_backend(settings)
        return _instance


async def get_started_backend(settings: BackendSettings | None = None) -> BackendBase:
    backend = get_backend(settings)
    await backend.start()
    return backend


def reset_backend() -> None:
    """Forget the process wide backend (tests, reconfiguration)."""
    global _instance
    with _lock:
        _instance = None


def register_backend(name: str, factory: Callable[..., BackendBase]) -> None:
    """Add a transport: `{name: factory}` is the only place a name is resolved."""
    key = name.strip().lower()
    if not key:
        raise ValueError("a backend name must not be empty")
    BACKEND_REGISTRY[key] = factory


BACKEND_REGISTRY.update({BACKEND_MQTT: _mqtt_backend, BACKEND_NATIVE: _native_backend})
