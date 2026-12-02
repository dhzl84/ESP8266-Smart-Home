#  Copyright (c) 2026 dhzl84
#  Distributed under the terms of the MIT license, see LICENSE in the repository root.
"""Configuration of the thermostat backends, read once from the environment.

This is the only place that knows about ``THERMOSTAT_*``. Call sites ask
:func:`thermostat.factory.create_backend` for a backend and never read an
environment variable themselves.

    THERMOSTAT_BACKEND=mqtt|native     default mqtt  (safe: today's behaviour)
    THERMOSTAT_DEVICES='[...]'         the thermostats, see below
    THERMOSTAT_MQTT_HOST=...           broker address (mqtt only)
    THERMOSTAT_MQTT_PORT=1883
    THERMOSTAT_MQTT_USERNAME / _PASSWORD
    THERMOSTAT_MQTT_PREFIX=homeassistant
    THERMOSTAT_MQTT_QOS=1
    THERMOSTAT_MQTT_KEEPALIVE=60
    THERMOSTAT_MQTT_CLIENT_ID=thermostat-host
    THERMOSTAT_HTTP_TIMEOUT=5          seconds, native only
    THERMOSTAT_POLL_INTERVAL=10        seconds, native only (0 disables polling)
    THERMOSTAT_MAX_STATE_AGE=0         seconds a cached snapshot is reused

``THERMOSTAT_DEVICES`` is a JSON array; each entry is either an object or a
string. The same list drives both backends, which is what makes the switch a
configuration change instead of a code change:

    [{"id": "5ccf7f1a2b3c", "name": "Living room",
      "host": "10.0.0.51", "port": 80, "token": "..."},
     "5ccf7f445566"]

A plain string is a device id; for the native backend such an entry needs a
host, so the object form is the one to use there. ``name`` is optional and only
used when the device has not reported one itself.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

BACKEND_MQTT = "mqtt"
BACKEND_NATIVE = "native"
SUPPORTED_BACKENDS = (BACKEND_MQTT, BACKEND_NATIVE)
DEFAULT_BACKEND = BACKEND_MQTT  # safety: an unset variable keeps the MQTT path

DEFAULT_MQTT_PORT = 1883
DEFAULT_MQTT_PREFIX = "homeassistant"
DEFAULT_MQTT_QOS = 1
DEFAULT_MQTT_KEEPALIVE = 60
DEFAULT_MQTT_CLIENT_ID = "thermostat-host"


@dataclass(frozen=True)
class DeviceConfig:
    """One thermostat, transport independent."""

    device_id: str
    name: str | None = None
    host: str | None = None
    port: int = 80
    token: str | None = None

    def require_host(self) -> str:
        if not self.host:
            raise ValueError(
                f"device {self.device_id!r} has no host; the native backend needs "
                "THERMOSTAT_DEVICES entries with a host"
            )
        return self.host


@dataclass(frozen=True)
class MqttSettings:
    host: str = "localhost"
    port: int = DEFAULT_MQTT_PORT
    username: str | None = None
    password: str | None = None
    prefix: str = DEFAULT_MQTT_PREFIX
    qos: int = DEFAULT_MQTT_QOS
    keepalive: int = DEFAULT_MQTT_KEEPALIVE
    client_id: str = DEFAULT_MQTT_CLIENT_ID


@dataclass(frozen=True)
class NativeSettings:
    timeout: float = 5.0
    poll_interval: float = 10.0
    max_state_age: float = 0.0


@dataclass(frozen=True)
class BackendSettings:
    backend: str = DEFAULT_BACKEND
    devices: Sequence[DeviceConfig] = field(default_factory=tuple)
    mqtt: MqttSettings = field(default_factory=MqttSettings)
    native: NativeSettings = field(default_factory=NativeSettings)

    def __post_init__(self) -> None:
        if self.backend not in SUPPORTED_BACKENDS:
            raise ValueError(
                f"THERMOSTAT_BACKEND={self.backend!r} is not supported, "
                f"use one of {', '.join(SUPPORTED_BACKENDS)}"
            )


def _get(env: Mapping[str, str], key: str, default: str | None = None) -> str | None:
    value = env.get(key)
    if value is None or value.strip() == "":
        return default
    return value.strip()


def _int(env: Mapping[str, str], key: str, default: int) -> int:
    raw = _get(env, key)
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"{key}={raw!r} is not an integer") from exc


def _float(env: Mapping[str, str], key: str, default: float) -> float:
    raw = _get(env, key)
    if raw is None:
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise ValueError(f"{key}={raw!r} is not a number") from exc


def parse_devices(raw: str | Sequence[Any] | None) -> tuple[DeviceConfig, ...]:
    """Parse ``THERMOSTAT_DEVICES``: JSON array of objects and/or ids."""
    if raw is None or raw == "":
        return ()
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"THERMOSTAT_DEVICES is not valid JSON: {exc}") from exc
    else:
        data = list(raw)
    if not isinstance(data, list):
        raise ValueError("THERMOSTAT_DEVICES must be a JSON array")
    devices: list[DeviceConfig] = []
    seen: set[str] = set()
    for entry in data:
        if isinstance(entry, str):
            device = DeviceConfig(device_id=entry.strip())
        elif isinstance(entry, Mapping):
            device_id = str(entry.get("id") or entry.get("device_id") or "").strip()
            if not device_id:
                raise ValueError(f"THERMOSTAT_DEVICES entry without id: {entry!r}")
            device = DeviceConfig(
                device_id=device_id,
                name=entry.get("name"),
                host=entry.get("host"),
                port=int(entry.get("port", 80)),
                token=entry.get("token"),
            )
        else:
            raise ValueError(f"THERMOSTAT_DEVICES entry must be an object or a string: {entry!r}")
        if not device.device_id:
            raise ValueError(f"THERMOSTAT_DEVICES entry with empty id: {entry!r}")
        if device.device_id in seen:
            raise ValueError(f"duplicate device id in THERMOSTAT_DEVICES: {device.device_id!r}")
        seen.add(device.device_id)
        devices.append(device)
    return tuple(devices)


def settings_from_env(env: Mapping[str, str] | None = None) -> BackendSettings:
    """Build the settings from the process environment (or an explicit mapping)."""
    source = os.environ if env is None else env
    backend = (_get(source, "THERMOSTAT_BACKEND", DEFAULT_BACKEND) or DEFAULT_BACKEND).lower()
    mqtt = MqttSettings(
        host=_get(source, "THERMOSTAT_MQTT_HOST", "localhost") or "localhost",
        port=_int(source, "THERMOSTAT_MQTT_PORT", DEFAULT_MQTT_PORT),
        username=_get(source, "THERMOSTAT_MQTT_USERNAME"),
        password=_get(source, "THERMOSTAT_MQTT_PASSWORD"),
        prefix=_get(source, "THERMOSTAT_MQTT_PREFIX", DEFAULT_MQTT_PREFIX) or DEFAULT_MQTT_PREFIX,
        qos=_int(source, "THERMOSTAT_MQTT_QOS", DEFAULT_MQTT_QOS),
        keepalive=_int(source, "THERMOSTAT_MQTT_KEEPALIVE", DEFAULT_MQTT_KEEPALIVE),
        client_id=_get(source, "THERMOSTAT_MQTT_CLIENT_ID", DEFAULT_MQTT_CLIENT_ID) or DEFAULT_MQTT_CLIENT_ID,
    )
    native = NativeSettings(
        timeout=_float(source, "THERMOSTAT_HTTP_TIMEOUT", 5.0),
        poll_interval=_float(source, "THERMOSTAT_POLL_INTERVAL", 10.0),
        max_state_age=_float(source, "THERMOSTAT_MAX_STATE_AGE", 0.0),
    )
    return BackendSettings(
        backend=backend,
        devices=parse_devices(_get(source, "THERMOSTAT_DEVICES")),
        mqtt=mqtt,
        native=native,
    )
