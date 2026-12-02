#  Copyright (c) 2026 dhzl84
#  Distributed under the terms of the GNU General Public License v3.0, see LICENSE in the repository root.
"""Configuration of the thermostat backends (design section 7.1).

Precedence: environment > config file (`THERMOSTAT_CONFIG`) > default `mqtt`.
An unknown backend value fails loudly - it must never fall back silently.

    THERMOSTAT_BACKEND=native|mqtt|both     default mqtt (today's behaviour)
    THERMOSTAT_CONFIG=/etc/thermostat/config.yaml
    THERMOSTAT_DEVICES='[{"id":"5ccf7f1a2b3c","host":"10.0.0.51"}]'
    THERMOSTAT_MQTT_HOST / _PORT / _USERNAME / _PASSWORD / _PREFIX / _QOS / _KEEPALIVE
    THERMOSTAT_HTTP_TIMEOUT=3      native request timeout, seconds
    THERMOSTAT_POLL_INTERVAL=10    native poll interval, seconds
    THERMOSTAT_OFFLINE_AFTER=3     failed polls before a device counts as offline

The config file is the YAML of the design:

    thermostat:
      backend: native            # native | mqtt | both ; default: mqtt
      poll_interval_s: 10
      offline_after_s: 45
      mqtt:
        host: 10.0.0.10
        port: 1883
      devices:
        - id: 4a1f2c
          host: 10.0.0.52
          backend: mqtt          # per-device override, for a staged rollout
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Mapping, Sequence

BACKEND_MQTT = "mqtt"
BACKEND_NATIVE = "native"
BACKEND_BOTH = "both"
SUPPORTED_BACKENDS = (BACKEND_MQTT, BACKEND_NATIVE, BACKEND_BOTH)
DEFAULT_BACKEND = BACKEND_MQTT

DEFAULT_MQTT_PORT = 1883
DEFAULT_MQTT_PREFIX = "homeassistant"
DEFAULT_MQTT_QOS = 1
DEFAULT_MQTT_KEEPALIVE = 60
DEFAULT_MQTT_CLIENT_ID = "thermostat-host"


@dataclass(frozen=True)
class DeviceConfig:
    """One thermostat in the inventory, transport independent."""

    device_id: str
    name: str | None = None
    host: str | None = None
    port: int = 80
    token: str | None = None
    backend: str | None = None  # per-device override

    def require_host(self) -> str:
        if not self.host:
            raise ValueError(
                f"device {self.device_id!r} has no host; the native backend needs "
                "an inventory entry with host/port"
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
    confirm_timeout: float = 5.0


@dataclass(frozen=True)
class NativeSettings:
    timeout: float = 3.0
    retries: int = 2
    poll_interval: float = 10.0
    #: seconds without a successful poll before a device counts as offline
    offline_after_s: float = 30.0
    confirm_timeout: float = 5.0

    @property
    def offline_after_polls(self) -> int:
        """Translate the design's seconds into the poller's failure count."""
        if self.poll_interval <= 0:
            return 1
        return max(1, int(round(self.offline_after_s / self.poll_interval)))


@dataclass(frozen=True)
class BackendSettings:
    backend: str = DEFAULT_BACKEND
    devices: Sequence[DeviceConfig] = field(default_factory=tuple)
    mqtt: MqttSettings = field(default_factory=MqttSettings)
    native: NativeSettings = field(default_factory=NativeSettings)
    source: str = "default"

    def __post_init__(self) -> None:
        if self.backend not in SUPPORTED_BACKENDS:
            raise ValueError(
                f"THERMOSTAT_BACKEND={self.backend!r} is not supported, "
                f"use one of {', '.join(SUPPORTED_BACKENDS)}"
            )


# --------------------------------------------------------------------------
# parsing
# --------------------------------------------------------------------------
def _get(env: Mapping[str, str], key: str, default: str | None = None) -> str | None:
    value = env.get(key)
    if value is None or value.strip() == "":
        return default
    return value.strip()


def _int(value: str, key: str) -> int:
    try:
        return int(value)
    except ValueError as exc:
        raise ValueError(f"{key}={value!r} is not an integer") from exc


def _float(value: str, key: str) -> float:
    try:
        return float(value)
    except ValueError as exc:
        raise ValueError(f"{key}={value!r} is not a number") from exc


def parse_devices(raw: str | Sequence[Any] | None) -> tuple[DeviceConfig, ...]:
    """Parse a device list from JSON text or from already decoded data."""
    if raw is None or raw == "":
        return ()
    if isinstance(raw, str):
        try:
            data: Any = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"the device list is not valid JSON: {exc}") from exc
    else:
        data = list(raw)
    if not isinstance(data, list):
        raise ValueError("the device list must be a JSON array")
    devices: list[DeviceConfig] = []
    seen: set[str] = set()
    for entry in data:
        if isinstance(entry, str):
            device = DeviceConfig(device_id=entry.strip())
        elif isinstance(entry, Mapping):
            device_id = str(entry.get("id") or entry.get("device_id") or "").strip()
            if not device_id:
                raise ValueError(f"device entry without id: {entry!r}")
            override = entry.get("backend")
            if override is not None and str(override).lower() not in SUPPORTED_BACKENDS:
                raise ValueError(f"device {device_id!r} has an unsupported backend {override!r}")
            device = DeviceConfig(
                device_id=device_id,
                name=entry.get("name"),
                host=entry.get("host"),
                port=int(entry.get("port", 80)),
                token=entry.get("token"),
                backend=str(override).lower() if override is not None else None,
            )
        else:
            raise ValueError(f"device entry must be an object or a string: {entry!r}")
        if device.device_id in seen:
            raise ValueError(f"duplicate device id in the inventory: {device.device_id!r}")
        seen.add(device.device_id)
        devices.append(device)
    return tuple(devices)


def _load_file(path: str | os.PathLike[str]) -> dict[str, Any]:
    """Read the YAML (or JSON) config file, section ``thermostat``."""
    file_path = Path(path)
    if not file_path.is_file():
        raise ValueError(f"THERMOSTAT_CONFIG={str(file_path)!r} does not exist")
    text = file_path.read_text(encoding="utf-8")
    data: Any
    if file_path.suffix.lower() in (".yaml", ".yml"):
        try:
            import yaml  # type: ignore[import-not-found]
        except ImportError as exc:  # pragma: no cover - depends on the environment
            raise ValueError(
                "PyYAML is required to read a YAML config file; install 'esp8266-thermostat-host[yaml]' "
                "or use a JSON file"
            ) from exc
        data = yaml.safe_load(text)
    else:
        data = json.loads(text)
    if not isinstance(data, Mapping):
        raise ValueError(f"{file_path} does not contain a mapping")
    section = data.get("thermostat", data)
    if not isinstance(section, Mapping):
        raise ValueError(f"{file_path}: 'thermostat' is not a mapping")
    return dict(section)


def settings_from_mapping(data: Mapping[str, Any], source: str = "config") -> BackendSettings:
    backend = str(data.get("backend", DEFAULT_BACKEND)).strip().lower()
    mqtt_data = data.get("mqtt") or {}
    mqtt = MqttSettings(
        host=str(mqtt_data.get("host", "localhost")),
        port=int(mqtt_data.get("port", DEFAULT_MQTT_PORT)),
        username=mqtt_data.get("username"),
        password=mqtt_data.get("password"),
        prefix=str(mqtt_data.get("prefix", DEFAULT_MQTT_PREFIX)),
        qos=int(mqtt_data.get("qos", DEFAULT_MQTT_QOS)),
        keepalive=int(mqtt_data.get("keepalive", DEFAULT_MQTT_KEEPALIVE)),
        client_id=str(mqtt_data.get("client_id", DEFAULT_MQTT_CLIENT_ID)),
        confirm_timeout=float(mqtt_data.get("confirm_timeout", 5.0)),
    )
    native = NativeSettings(
        timeout=float(data.get("http_timeout_s", 3.0)),
        retries=int(data.get("retries", 2)),
        poll_interval=float(data.get("poll_interval_s", 10.0)),
        offline_after_s=float(data.get("offline_after_s", 30.0)),
        confirm_timeout=float(data.get("confirm_timeout_s", 5.0)),
    )
    return BackendSettings(
        backend=backend,
        devices=parse_devices(data.get("devices")),
        mqtt=mqtt,
        native=native,
        source=source,
    )


def settings_from_env(env: Mapping[str, str] | None = None) -> BackendSettings:
    """Environment over a config file over the defaults."""
    source_env = os.environ if env is None else env
    settings = BackendSettings()

    config_path = _get(source_env, "THERMOSTAT_CONFIG")
    if config_path:
        settings = settings_from_mapping(_load_file(config_path), source=str(config_path))

    backend = _get(source_env, "THERMOSTAT_BACKEND")
    mqtt = settings.mqtt
    native = settings.native

    if _get(source_env, "THERMOSTAT_MQTT_HOST"):
        mqtt = replace(mqtt, host=_get(source_env, "THERMOSTAT_MQTT_HOST") or mqtt.host)
    if _get(source_env, "THERMOSTAT_MQTT_PORT"):
        mqtt = replace(mqtt, port=_int(_get(source_env, "THERMOSTAT_MQTT_PORT") or "", "THERMOSTAT_MQTT_PORT"))
    if _get(source_env, "THERMOSTAT_MQTT_USERNAME"):
        mqtt = replace(mqtt, username=_get(source_env, "THERMOSTAT_MQTT_USERNAME"))
    if _get(source_env, "THERMOSTAT_MQTT_PASSWORD"):
        mqtt = replace(mqtt, password=_get(source_env, "THERMOSTAT_MQTT_PASSWORD"))
    if _get(source_env, "THERMOSTAT_MQTT_PREFIX"):
        mqtt = replace(mqtt, prefix=_get(source_env, "THERMOSTAT_MQTT_PREFIX") or DEFAULT_MQTT_PREFIX)
    if _get(source_env, "THERMOSTAT_MQTT_QOS"):
        mqtt = replace(mqtt, qos=_int(_get(source_env, "THERMOSTAT_MQTT_QOS") or "", "THERMOSTAT_MQTT_QOS"))
    if _get(source_env, "THERMOSTAT_MQTT_KEEPALIVE"):
        mqtt = replace(
            mqtt, keepalive=_int(_get(source_env, "THERMOSTAT_MQTT_KEEPALIVE") or "", "THERMOSTAT_MQTT_KEEPALIVE")
        )
    if _get(source_env, "THERMOSTAT_HTTP_TIMEOUT"):
        native = replace(
            native, timeout=_float(_get(source_env, "THERMOSTAT_HTTP_TIMEOUT") or "", "THERMOSTAT_HTTP_TIMEOUT")
        )
    if _get(source_env, "THERMOSTAT_POLL_INTERVAL"):
        native = replace(
            native,
            poll_interval=_float(_get(source_env, "THERMOSTAT_POLL_INTERVAL") or "", "THERMOSTAT_POLL_INTERVAL"),
        )
    if _get(source_env, "THERMOSTAT_OFFLINE_AFTER"):
        native = replace(
            native,
            offline_after_s=_float(
                _get(source_env, "THERMOSTAT_OFFLINE_AFTER") or "", "THERMOSTAT_OFFLINE_AFTER"
            ),
        )

    devices = settings.devices
    if _get(source_env, "THERMOSTAT_DEVICES"):
        devices = parse_devices(_get(source_env, "THERMOSTAT_DEVICES"))

    return BackendSettings(
        backend=(backend or settings.backend).lower(),
        devices=devices,
        mqtt=mqtt,
        native=native,
        source=settings.source if not backend and devices is settings.devices else "environment",
    )
