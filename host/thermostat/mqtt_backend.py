#  Copyright (c) 2026 dhzl84
#  Distributed under the terms of the MIT license, see LICENSE in the repository root.
"""MQTT adapter: keeps the firmware's MQTT contract exactly as it is today.

The firmware (src/c_mqtt.cpp, src/c_thermostat.cpp) publishes and subscribes
these topics, all retained, QoS 1:

``homeassistant/climate/<chip id>/thermostat/state``
    state JSON, all values as strings; ``"None"`` means "not measured"
``homeassistant/climate/<chip id>/thermostat/availability``
    ``online`` / ``offline`` - last will, so an ungraceful disconnect is visible
``homeassistant/climate/<chip id>/thermostat/targetTempCmd``
    setpoint as a decimal string, e.g. ``21.5`` (firmware: ``floatToInt(toFloat())``)
``homeassistant/climate/<chip id>/thermostat/thermostatModeCmd``
    ``heat`` / ``off``

State payload fields: name, dev, mode, state, target_temp, current_temp,
humidity, hysteresis, sens_status, sens_scale, sens_offs, fw, ip. The payload
is byte for byte the one ``mqttHelper::buildStateJSON()`` produces; nothing in
this adapter changes it. Commands are byte for byte what Home Assistant sends
today, so an existing broker and an existing automation keep working when
``THERMOSTAT_BACKEND=mqtt`` is selected.

The adapter takes any object with the paho-mqtt client surface
(``connect``/``loop_start``/``publish``/``subscribe``/``is_connected`` and the
``on_connect``/``on_message``/``on_disconnect`` attributes), so the tests drive
it with an in-process fake broker instead of a real one.
"""

from __future__ import annotations

import json
import logging
import threading
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Protocol, Sequence

from .backend import (
    Subscription,
    ThermostatBackend,
    normalize_mode,
    normalize_setpoint,
)
from .errors import DeviceUnreachableError, ProtocolError, ThermostatError
from .types import DeviceInfo, Mode, ThermostatState, parse_optional_float

log = logging.getLogger(__name__)

DEFAULT_PREFIX = "homeassistant"
DEFAULT_COMPONENT = "climate"
DEFAULT_OBJECT_ID = "thermostat"
DEFAULT_QOS = 1

SUFFIX_STATE = "/state"
SUFFIX_AVAILABILITY = "/availability"
SUFFIX_TARGET_TEMP_CMD = "/targetTempCmd"
SUFFIX_MODE_CMD = "/thermostatModeCmd"


@dataclass(frozen=True)
class MqttDevice:
    """A thermostat as the broker sees it.

    ``node_id`` is the ESP chip id in hex - the firmware's MQTT node id, the
    ``dev`` field of its payload and the unique id Home Assistant uses.
    """

    node_id: str
    name: str | None = None


def device_base_topic(node_id: str, prefix: str = DEFAULT_PREFIX) -> str:
    """``homeassistant/climate/<node id>/thermostat`` - as buildBaseTopic() does."""
    return f"{prefix}/{DEFAULT_COMPONENT}/{node_id}/{DEFAULT_OBJECT_ID}"


def state_topic(node_id: str, prefix: str = DEFAULT_PREFIX) -> str:
    return device_base_topic(node_id, prefix) + SUFFIX_STATE


def availability_topic(node_id: str, prefix: str = DEFAULT_PREFIX) -> str:
    return device_base_topic(node_id, prefix) + SUFFIX_AVAILABILITY


def target_temp_cmd_topic(node_id: str, prefix: str = DEFAULT_PREFIX) -> str:
    return device_base_topic(node_id, prefix) + SUFFIX_TARGET_TEMP_CMD


def mode_cmd_topic(node_id: str, prefix: str = DEFAULT_PREFIX) -> str:
    return device_base_topic(node_id, prefix) + SUFFIX_MODE_CMD


class PahoClientLike(Protocol):  # pragma: no cover - structural typing only
    on_connect: Any
    on_message: Any
    on_disconnect: Any

    def connect(self, host: str, port: int, keepalive: int = 60) -> Any: ...
    def loop_start(self) -> Any: ...
    def loop_stop(self) -> Any: ...
    def is_connected(self) -> bool: ...
    def publish(self, topic: str, payload: Any, qos: int = 0, retain: bool = False) -> Any: ...
    def subscribe(self, topic: str, qos: int = 0) -> Any: ...
    def disconnect(self) -> Any: ...


def parse_state_payload(payload: bytes | str, device_id: str) -> dict[str, Any]:
    """Decode the firmware state JSON.

    Raises :class:`ProtocolError` for anything that is not a JSON object, so a
    broken payload is a typed failure instead of a KeyError deep in the caller.
    """
    if isinstance(payload, bytes):
        try:
            text = payload.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ProtocolError(f"state payload is not UTF-8: {exc}", device_id=device_id) from exc
    else:
        text = payload
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ProtocolError(f"state payload is not JSON: {exc}", device_id=device_id) from exc
    if not isinstance(data, dict):
        raise ProtocolError("state payload is not a JSON object", device_id=device_id)
    return data


def state_from_payload(
    data: Mapping[str, Any], device_id: str, available: bool, backend: str = "mqtt"
) -> ThermostatState:
    """Map a firmware state payload onto the backend agnostic snapshot."""
    try:
        mode = Mode.parse(data.get("mode"))
    except ValueError:
        mode = Mode.OFF
    sensor_status = str(data.get("sens_status", "")).strip().lower()
    return ThermostatState(
        device_id=str(data.get("dev") or device_id),
        available=available,
        mode=mode,
        heating=str(data.get("state", "")).strip().lower() == "heating",
        current_temp=parse_optional_float(data.get("current_temp")),
        target_temp=parse_optional_float(data.get("target_temp")),
        humidity=parse_optional_float(data.get("humidity")),
        sensor_ok=sensor_status != "error",
        hysteresis=parse_optional_float(data.get("hysteresis")),
        name=data.get("name") or None,
        ip=data.get("ip") or None,
        firmware=data.get("fw") or None,
        backend=backend,
        raw=dict(data),
    )


class MqttThermostatBackend(ThermostatBackend):
    """Thermostat backend over the existing MQTT broker connection."""

    backend_name = "mqtt"

    def __init__(
        self,
        client: PahoClientLike,
        devices: Iterable[MqttDevice | str],
        *,
        prefix: str = DEFAULT_PREFIX,
        qos: int = DEFAULT_QOS,
        connect_args: tuple[str, int] | None = None,
        keepalive: int = 60,
        owns_client: bool = False,
    ) -> None:
        parsed = [MqttDevice(d) if isinstance(d, str) else d for d in devices]
        super().__init__(d.node_id for d in parsed)
        self._client = client
        self._prefix = prefix.rstrip("/")
        self._qos = qos
        self._connect_args = connect_args
        self._keepalive = keepalive
        self._owns_client = owns_client
        self._devices = {d.node_id: d for d in parsed}
        self._states: dict[str, ThermostatState] = {}
        self._availability: dict[str, bool] = {d.node_id: False for d in parsed}
        self._subscribed = False
        self._lock = threading.Lock()
        self._topic_index = {
            topic: (node_id, kind)
            for node_id in self._devices
            for topic, kind in (
                (state_topic(node_id, self._prefix), "state"),
                (availability_topic(node_id, self._prefix), "availability"),
            )
        }

    # -- lifecycle ------------------------------------------------------
    def open(self) -> None:
        if self.is_open:
            return
        super().open()
        self._client.on_connect = self._on_connect
        self._client.on_message = self._on_message
        self._client.on_disconnect = self._on_disconnect
        if self._connect_args is not None and not self._client.is_connected():
            host, port = self._connect_args
            self._client.connect(host, port, self._keepalive)
        self._client.loop_start()
        if self._client.is_connected():
            self._subscribe_all()

    def close(self) -> None:
        if self._closed:
            return
        try:
            if self._client.is_connected():
                self._client.disconnect()
            self._client.loop_stop()
        except Exception:  # closing must not raise
            log.debug("mqtt client shutdown raised", exc_info=True)
        super().close()

    # -- queries --------------------------------------------------------
    def list_devices(self) -> Sequence[DeviceInfo]:
        with self._lock:
            availability = dict(self._availability)
            states = dict(self._states)
        devices = []
        for node_id, device in self._devices.items():
            state = states.get(node_id)
            devices.append(
                DeviceInfo(
                    device_id=node_id,
                    name=(state.name if state and state.name else device.name) or node_id,
                    available=availability.get(node_id, False),
                    address=state.ip if state else None,
                    firmware=state.firmware if state else None,
                )
            )
        return devices

    def get_state(self, device_id: str) -> ThermostatState:
        self._require_device(device_id)
        with self._lock:
            state = self._states.get(device_id)
            available = self._availability.get(device_id, False)
        if state is None:
            # never heard from: an offline device with unknown values
            return ThermostatState(device_id=device_id, available=False, backend=self.backend_name)
        if state.available != available:
            return state.with_updates(available=available)
        return state

    # -- commands -------------------------------------------------------
    def set_setpoint(self, device_id: str, value: float) -> ThermostatState:
        self._require_open()
        self._require_device(device_id)
        self._require_available(device_id)
        setpoint = normalize_setpoint(value)
        payload = f"{setpoint:.1f}"  # what HA publishes today, firmware does toFloat()
        self._publish(target_temp_cmd_topic(device_id, self._prefix), payload)
        return self._optimistic_update(device_id, target_temp=setpoint)

    def set_mode(self, device_id: str, mode: Mode | str) -> ThermostatState:
        self._require_open()
        self._require_device(device_id)
        self._require_available(device_id)
        target_mode = normalize_mode(mode)
        self._publish(mode_cmd_topic(device_id, self._prefix), target_mode.value)
        return self._optimistic_update(device_id, mode=target_mode, heating=False)

    # -- notifications --------------------------------------------------
    def _subscription_started(self, subscription: Subscription) -> None:
        # the broker would replay the retained messages now; the cache is that replay
        for device_id in self._devices:
            subscription._deliver(self.get_state(device_id))

    # -- paho callbacks -------------------------------------------------
    def _on_connect(self, client: Any, userdata: Any, flags: Any, reason_code: Any, properties: Any = None) -> None:
        rc = getattr(reason_code, "value", reason_code)
        if rc not in (0, None, "Success"):
            log.warning("mqtt connect refused: %r", reason_code)
            return
        self._subscribe_all()

    def _on_disconnect(self, client: Any = None, userdata: Any = None, *args: Any) -> None:
        log.warning("mqtt disconnected, marking all thermostats offline")
        # the session is clean: the broker forgot the subscriptions, so re-subscribe
        # in the next on_connect instead of trusting the flag
        self._subscribed = False
        with self._lock:
            affected = [node_id for node_id, up in self._availability.items() if up]
            for node_id in affected:
                self._availability[node_id] = False
            states = [self._states[node_id] for node_id in affected if node_id in self._states]
        for state in states:
            self._publish_state(state.with_updates(available=False))

    def _on_message(self, client: Any, userdata: Any, message: Any) -> None:
        topic = message.topic
        entry = self._topic_index.get(topic)
        if entry is None:
            log.debug("ignoring message on unmanaged topic %s", topic)
            return
        device_id, kind = entry
        payload = message.payload
        if isinstance(payload, str):
            payload = payload.encode("utf-8")

        if kind == "availability":
            available = payload.decode("utf-8", "replace").strip().lower() == "online"
            with self._lock:
                self._availability[device_id] = available
                state = self._states.get(device_id)
            if state is not None:
                self._publish_state(state.with_updates(available=available))
            return

        try:
            data = parse_state_payload(payload, device_id)
            state = state_from_payload(data, device_id, available=True, backend=self.backend_name)
        except ProtocolError:
            log.warning("malformed state payload for %s dropped: %r", device_id, payload[:200])
            return
        with self._lock:
            self._availability[device_id] = True
            self._states[device_id] = state
        self._publish_state(state)

    # -- internals ------------------------------------------------------
    def _subscribe_all(self) -> None:
        if self._subscribed:
            return
        self._subscribed = True
        for node_id in self._devices:
            self._client.subscribe(state_topic(node_id, self._prefix), self._qos)
            self._client.subscribe(availability_topic(node_id, self._prefix), self._qos)

    def _publish(self, topic: str, payload: str) -> None:
        try:
            info = self._client.publish(topic, payload, qos=self._qos, retain=False)
        except Exception as exc:  # paho raises OSError/ValueError depending on state
            raise DeviceUnreachableError(f"publish to {topic} failed: {exc}") from exc
        rc = getattr(info, "rc", 0)
        if rc not in (0, None):
            raise DeviceUnreachableError(f"broker refused publish to {topic}: rc={rc}")

    def _require_available(self, device_id: str) -> None:
        with self._lock:
            available = self._availability.get(device_id, False)
        if not available:
            raise DeviceUnreachableError(
                f"thermostat {device_id} is offline, command not published", device_id=device_id
            )

    def _optimistic_update(self, device_id: str, **changes: Any) -> ThermostatState:
        with self._lock:
            state = self._states.get(device_id) or ThermostatState(
                device_id=device_id, available=True, backend=self.backend_name
            )
            updated = state.with_updates(available=self._availability.get(device_id, True), **changes)
            self._states[device_id] = updated
        self._publish_state(updated)
        return updated


def default_client(client_id: str = "thermostat-host") -> PahoClientLike:
    """Create a paho-mqtt client; the import stays lazy so paho is optional for tests."""
    try:
        import paho.mqtt.client as mqtt  # type: ignore[import-not-found]
    except ImportError as exc:  # pragma: no cover - depends on the environment
        raise ThermostatError(
            "MQTT backend selected but paho-mqtt is not installed: "
            "pip install 'esp8266-thermostat-host[mqtt]'"
        ) from exc
    return mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=client_id)
