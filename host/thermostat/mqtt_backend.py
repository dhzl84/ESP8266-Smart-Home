#  Copyright (c) 2026 dhzl84
#  Distributed under the terms of the GNU General Public License v3.0, see LICENSE in the repository root.
"""MQTT adapter - the reference behaviour, unchanged on the wire.

The firmware (src/c_mqtt.cpp, src/main.cpp) publishes and subscribes these
topics, all retained and QoS 1:

``homeassistant/climate/<chip id>/thermostat/state``
    state JSON, every value a string; ``"None"`` means "not measured"
``homeassistant/climate/<chip id>/thermostat/availability``
    ``online`` / ``offline`` - last will, so an ungraceful disconnect is visible
``homeassistant/climate/<chip id>/thermostat/targetTempCmd``
    setpoint as a decimal string, e.g. ``21.5`` (firmware: ``floatToInt(toFloat())``)
``homeassistant/climate/<chip id>/thermostat/thermostatModeCmd``
    ``heat`` / ``off``
``.../changeHysteresis``      hysteresis in tenths of a degree, integer
``.../changeSensorCalib``     ``<offset tenths>;<factor percent>``
``.../changeName``            new name (the device restarts when discovery is on)
``.../systemRestartRequest``  ``PRESS``
``.../updateFirmware``        ``PRESS``
``homeassistant/outsideTemperature``   outside temperature, decimal string (global topic)

The adapter is async, but the wire is the same: commands are the bytes Home
Assistant sends today, and with ``THERMOSTAT_BACKEND=mqtt`` an existing broker,
an existing automation and existing ``history_stats`` keep working untouched.
Only the *confirmation* is new host-side behaviour: a command counts as
accepted when the following state message reflects it (design 6.3.6), with a
timeout that raises :class:`CommandTimeout` instead of lying.

The client can be any object with the paho-mqtt surface
(``connect``/``loop_start``/``publish``/``subscribe``/``is_connected`` plus the
``on_connect``/``on_message``/``on_disconnect`` attributes), which is how the
tests drive it with an in-process broker.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass
from typing import Any, Mapping, Protocol, Sequence

from .backend import (
    ALL_CAPABILITIES,
    BackendBase,
    Subscription,
)
from .errors import (
    CommandTimeout,
    DeviceOffline,
    DeviceUnreachable,
    InvalidArgument,
    ProtocolError,
    ThermostatError,
)
from .types import (
    Calibration,
    CommandResult,
    DeviceInfo,
    Mode,
    RelayState,
    SensorStatus,
    ThermostatState,
    parse_optional_float,
    quantize_temperature,
    utcnow,
)

log = logging.getLogger(__name__)

DEFAULT_PREFIX = "homeassistant"
DEFAULT_QOS = 1
DEFAULT_CONFIRM_TIMEOUT = 5.0

SUFFIX_STATE = "/state"
SUFFIX_AVAILABILITY = "/availability"
SUFFIX_TARGET_TEMP_CMD = "/targetTempCmd"
SUFFIX_MODE_CMD = "/thermostatModeCmd"
SUFFIX_CHANGE_HYSTERESIS = "/changeHysteresis"
SUFFIX_CHANGE_CALIB = "/changeSensorCalib"
SUFFIX_CHANGE_NAME = "/changeName"
SUFFIX_SYSTEM_RESTART = "/systemRestartRequest"
SUFFIX_UPDATE_FIRMWARE = "/updateFirmware"
TOPIC_OUTSIDE_TEMPERATURE = "outsideTemperature"


@dataclass(frozen=True)
class MqttDevice:
    """A thermostat as the broker sees it.

    ``node_id`` is the ESP chip id in hex: the firmware's MQTT node id, the
    ``dev`` field of its payload and the unique id Home Assistant knows.
    """

    node_id: str
    name: str | None = None


def device_base_topic(node_id: str, prefix: str = DEFAULT_PREFIX) -> str:
    """``homeassistant/climate/<node id>/thermostat`` - as buildBaseTopic() does."""
    return f"{prefix.rstrip('/')}/climate/{node_id}/thermostat"


def state_topic(node_id: str, prefix: str = DEFAULT_PREFIX) -> str:
    return device_base_topic(node_id, prefix) + SUFFIX_STATE


def availability_topic(node_id: str, prefix: str = DEFAULT_PREFIX) -> str:
    return device_base_topic(node_id, prefix) + SUFFIX_AVAILABILITY


def command_topic(node_id: str, suffix: str, prefix: str = DEFAULT_PREFIX) -> str:
    return device_base_topic(node_id, prefix) + suffix


def target_temp_cmd_topic(node_id: str, prefix: str = DEFAULT_PREFIX) -> str:
    return command_topic(node_id, SUFFIX_TARGET_TEMP_CMD, prefix)


def mode_cmd_topic(node_id: str, prefix: str = DEFAULT_PREFIX) -> str:
    return command_topic(node_id, SUFFIX_MODE_CMD, prefix)


def outside_temperature_topic(prefix: str = DEFAULT_PREFIX) -> str:
    # the firmware subscribes "homeassistant/" + "outsideTemperature", i.e. the
    # topic carries the prefix once, not twice
    return f"{prefix.rstrip('/')}/{TOPIC_OUTSIDE_TEMPERATURE}"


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
    """Decode the firmware state JSON; anything else is a typed ProtocolError."""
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


def state_from_payload(data: Mapping[str, Any], device_id: str, available: bool) -> ThermostatState:
    """Map the firmware payload onto the interface snapshot."""
    try:
        mode = Mode.parse(data.get("mode"))
    except ValueError:
        mode = Mode.OFF
    sensor_status = SensorStatus.parse(data.get("sens_status"))
    factor = parse_optional_float(data.get("sens_scale"))
    offset = parse_optional_float(data.get("sens_offs"))
    return ThermostatState(
        device_id=str(data.get("dev") or device_id),
        name=str(data.get("name") or ""),
        mode=mode,
        relay=RelayState.parse(data.get("state")),
        target_c=quantize_temperature(parse_optional_float(data.get("target_temp"))) or 0.0,
        current_c=quantize_temperature(parse_optional_float(data.get("current_temp"))),
        humidity_pct=quantize_temperature(parse_optional_float(data.get("humidity"))),
        hysteresis_c=quantize_temperature(parse_optional_float(data.get("hysteresis"))) or 0.5,
        sensor=sensor_status,
        calibration=Calibration(
            factor=int(factor) if factor is not None else 100,
            offset=offset if offset is not None else 0.0,
        ),
        outside_c=None,  # not part of the device payload
        firmware=str(data.get("fw") or ""),
        ip=str(data.get("ip") or ""),
        rssi=None,  # the firmware reports it on the page, not in the state topic
        uptime_s=0,  # no field in the payload yet (design 5.4 /api/v1)
        storage="ok",  # the firmware writes asynchronously, it cannot tell us
        source="mqtt",
        available=available,
        last_seen=utcnow(),
    )


class MqttThermostatBackend(BackendBase):
    """Thermostat backend over the existing MQTT broker connection."""

    backend_name = "mqtt"
    capabilities = ALL_CAPABILITIES

    def __init__(
        self,
        client: PahoClientLike,
        devices: Sequence[MqttDevice | str],
        *,
        prefix: str = DEFAULT_PREFIX,
        qos: int = DEFAULT_QOS,
        connect_args: tuple[str, int] | None = None,
        keepalive: int = 60,
        confirm_timeout: float = DEFAULT_CONFIRM_TIMEOUT,
    ) -> None:
        parsed = [MqttDevice(d) if isinstance(d, str) else d for d in devices]
        super().__init__([d.node_id for d in parsed])
        self._client = client
        self._prefix = prefix.rstrip("/")
        self._qos = qos
        self._connect_args = connect_args
        self._keepalive = keepalive
        self._confirm_timeout = confirm_timeout
        self._devices = {d.node_id: d for d in parsed}
        self._availability: dict[str, bool] = {d.node_id: False for d in parsed}
        self._subscribed = False
        self._topic_index = {
            topic: (node_id, kind)
            for node_id in self._devices
            for topic, kind in (
                (state_topic(node_id, self._prefix), "state"),
                (availability_topic(node_id, self._prefix), "availability"),
            )
        }

    # -- lifecycle ------------------------------------------------------
    async def start(self) -> None:
        if self._started:
            return
        self._client.on_connect = self._on_connect
        self._client.on_message = self._on_message
        self._client.on_disconnect = self._on_disconnect
        if self._connect_args is not None and not self._client.is_connected():
            host, port = self._connect_args
            self._client.connect(host, port, self._keepalive)
        self._client.loop_start()
        if self._client.is_connected():
            self._subscribe_all()
        self._started = True

    async def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        try:
            if self._client.is_connected():
                self._client.disconnect()
            self._client.loop_stop()
        except Exception:  # shutting down must never raise
            log.debug("mqtt client shutdown raised", exc_info=True)
        with self._sub_lock:
            subscriptions = list(self._subscriptions)
            self._subscriptions.clear()
        for subscription in subscriptions:
            subscription.close()

    # -- queries --------------------------------------------------------
    async def list_devices(self) -> Sequence[DeviceInfo]:
        with self._lock:
            states = dict(self._cache)
            availability = dict(self._availability)
        entries = []
        for node_id, device in self._devices.items():
            state = states.get(node_id)
            entries.append(
                DeviceInfo(
                    device_id=node_id,
                    name=(state.name if state and state.name else device.name) or node_id,
                    host=(state.ip if state else "") or "",
                    firmware=(state.firmware if state else "") or "",
                    backend=self.backend_name,
                    capabilities=self.capabilities,
                )
            )
        return entries

    # -- commands -------------------------------------------------------
    async def set_setpoint(self, device_id: str, celsius: float) -> CommandResult:
        self._require_device(device_id)
        await self._require_online_async(device_id)
        value, clamped_fields = self._validate_setpoint(celsius)
        started = time.monotonic()
        self._publish(target_temp_cmd_topic(device_id, self._prefix), f"{value:.1f}", device_id)
        state = await self._confirm(
            device_id,
            lambda s: abs(s.target_c - value) <= 0.05,
            requested={"target_c": value},
            timeout=self._confirm_timeout,
        )
        return CommandResult(
            accepted=True,
            state=state,
            requested={"target_c": value},
            latency_ms=int((time.monotonic() - started) * 1000),
            clamped_fields=clamped_fields,
        )

    async def set_mode(self, device_id: str, mode: Mode) -> CommandResult:
        self._require_device(device_id)
        wanted = self._validate_mode(mode)
        await self._require_online_async(device_id)
        started = time.monotonic()
        self._publish(mode_cmd_topic(device_id, self._prefix), wanted.value, device_id)
        state = await self._confirm(device_id, lambda s: s.mode is wanted, {"mode": wanted.value})
        return CommandResult(
            accepted=True,
            state=state,
            requested={"mode": wanted.value},
            latency_ms=int((time.monotonic() - started) * 1000),
        )

    async def set_hysteresis(self, device_id: str, celsius: float) -> CommandResult:
        self._require_device(device_id)
        if isinstance(celsius, bool) or not isinstance(celsius, (int, float)):
            raise InvalidArgument(f"hysteresis must be a number in degC, got {celsius!r}")
        tenths = int(round(float(celsius) * 10))
        if tenths < 0 or tenths > 100:
            raise InvalidArgument("hysteresis must be between 0.0 and 10.0 degC")
        await self._require_online_async(device_id)
        self._publish(command_topic(device_id, SUFFIX_CHANGE_HYSTERESIS, self._prefix), str(tenths), device_id)
        state = await self._confirm(device_id, lambda s: abs(s.hysteresis_c - tenths / 10) <= 0.05, {"hysteresis_c": tenths / 10})
        return CommandResult(accepted=True, state=state, requested={"hysteresis_c": tenths / 10})

    async def set_calibration(
        self, device_id: str, *, factor: int | None = None, offset: float | None = None
    ) -> CommandResult:
        self._require_device(device_id)
        state_before = await self.get_state(device_id)
        new_factor = int(factor) if factor is not None else state_before.calibration.factor
        new_offset = float(offset) if offset is not None else state_before.calibration.offset
        if not 50 <= new_factor <= 200:
            raise InvalidArgument("calibration factor must be between 50 and 200 percent")
        if not -5.0 <= new_offset <= 5.0:
            raise InvalidArgument("calibration offset must be between -5.0 and 5.0 degC")
        # firmware: splitSensorDataString() wants "<offset tenths>;<factor percent>"
        payload = f"{int(round(new_offset * 10))};{new_factor}"
        await self._require_online_async(device_id)
        self._publish(command_topic(device_id, SUFFIX_CHANGE_CALIB, self._prefix), payload, device_id)
        state = await self._confirm(
            device_id,
            lambda s: s.calibration.factor == new_factor and abs(s.calibration.offset - new_offset) <= 0.05,
            {"calibration": {"factor": new_factor, "offset": new_offset}},
        )
        return CommandResult(
            accepted=True,
            state=state,
            requested={"calibration": {"factor": new_factor, "offset": new_offset}},
        )

    async def set_name(self, device_id: str, name: str) -> CommandResult:
        self._require_device(device_id)
        if not isinstance(name, str) or not name.strip():
            raise InvalidArgument("name must be a non-empty string")
        await self._require_online_async(device_id)
        # the device persists the name and restarts when discovery is enabled, so
        # there is no state to confirm here: report it as deferred
        self._publish(command_topic(device_id, SUFFIX_CHANGE_NAME, self._prefix), name.strip(), device_id)
        return CommandResult(
            accepted=True, state=None, requested={"name": name.strip()}, deferred=True
        )

    async def set_outside_temperature(self, device_id: str, celsius: float | None) -> CommandResult:
        self._require_device(device_id)
        if celsius is None:
            raise InvalidArgument("the firmware ignores an empty outside temperature; skip the call instead")
        if isinstance(celsius, bool) or not isinstance(celsius, (int, float)):
            raise InvalidArgument(f"outside temperature must be a number, got {celsius!r}")
        # one global topic, the firmware applies it to its own hysteresis
        self._publish(outside_temperature_topic(self._prefix), f"{float(celsius):.1f}", device_id)
        return CommandResult(accepted=True, state=None, requested={"outside_c": float(celsius)})

    async def request_restart(self, device_id: str) -> CommandResult:
        self._require_device(device_id)
        await self._require_online_async(device_id)
        self._publish(command_topic(device_id, SUFFIX_SYSTEM_RESTART, self._prefix), "PRESS", device_id)
        return CommandResult(accepted=True, state=None, requested={"restart": True}, deferred=True)

    async def request_firmware_update(self, device_id: str) -> CommandResult:
        self._require_device(device_id)
        await self._require_online_async(device_id)
        self._publish(command_topic(device_id, SUFFIX_UPDATE_FIRMWARE, self._prefix), "PRESS", device_id)
        return CommandResult(accepted=True, state=None, requested={"update": True}, deferred=True)

    # -- notifications --------------------------------------------------
    def _subscription_started(self, subscription: Subscription) -> None:
        super()._subscription_started(subscription)

    # -- paho callbacks -------------------------------------------------
    def _on_connect(self, client: Any, userdata: Any, flags: Any, reason_code: Any, properties: Any = None) -> None:
        rc = getattr(reason_code, "value", reason_code)
        if rc not in (0, None, "Success"):
            log.warning("mqtt connect refused: %r", reason_code)
            return
        self._subscribed = False
        self._subscribe_all()

    def _on_disconnect(self, client: Any = None, userdata: Any = None, *args: Any) -> None:
        log.warning("mqtt disconnected, marking all thermostats offline")
        self._subscribed = False  # clean session: subscriptions are gone
        with self._lock:
            affected = [node_id for node_id, up in self._availability.items() if up]
            for node_id in affected:
                self._availability[node_id] = False
        for node_id in affected:
            self._mark_offline(node_id)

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
                cached = self._cache.get(device_id)
            if cached is not None:
                self._store(cached.with_updates(available=available, last_seen=utcnow()))
            elif available:
                self._store(
                    ThermostatState(
                        device_id=device_id, source=self.backend_name, available=True, last_seen=utcnow()
                    )
                )
            return

        try:
            data = parse_state_payload(payload, device_id)
            state = state_from_payload(data, device_id, available=True)
        except ProtocolError:
            log.warning("malformed state payload for %s dropped: %r", device_id, payload[:200])
            return
        with self._lock:
            self._availability[device_id] = True
        self._store(state)

    # -- internals ------------------------------------------------------
    def _subscribe_all(self) -> None:
        if self._subscribed:
            return
        self._subscribed = True
        for node_id in self._devices:
            self._client.subscribe(state_topic(node_id, self._prefix), self._qos)
            self._client.subscribe(availability_topic(node_id, self._prefix), self._qos)

    def _publish(self, topic: str, payload: str, device_id: str) -> None:
        try:
            info = self._client.publish(topic, payload, qos=self._qos, retain=False)
        except Exception as exc:  # paho raises OSError/ValueError depending on state
            raise DeviceUnreachable(f"publish to {topic} failed: {exc}", device_id=device_id) from exc
        rc = getattr(info, "rc", 0)
        if rc not in (0, None):
            raise DeviceUnreachable(f"broker refused publish to {topic}: rc={rc}", device_id=device_id)

    async def _require_online_async(self, device_id: str) -> ThermostatState:
        self._require_device(device_id)
        with self._lock:
            available = self._availability.get(device_id, False)
            state = self._cache.get(device_id)
        if not available or state is None:
            raise DeviceOffline(
                f"thermostat {device_id} is offline, command refused (never queued)", device_id=device_id
            )
        return state

    async def _confirm(
        self,
        device_id: str,
        predicate,
        requested: Mapping[str, object],
        timeout: float | None = None,
    ):
        """Wait until the device's state reflects the command (design 6.3.6)."""
        deadline = time.monotonic() + (self._confirm_timeout if timeout is None else timeout)
        while True:
            with self._lock:
                state = self._cache.get(device_id)
            if state is not None and predicate(state):
                return state
            if time.monotonic() >= deadline:
                raise CommandTimeout(
                    f"{device_id} accepted {dict(requested)} but no state message confirmed it "
                    f"within {self._confirm_timeout if timeout is None else timeout:.1f}s",
                    device_id=device_id,
                )
            await asyncio.sleep(0.01)


def default_client(client_id: str = "thermostat-host") -> PahoClientLike:
    """Create a paho-mqtt client; the import stays lazy so paho is optional."""
    try:
        import paho.mqtt.client as mqtt  # type: ignore[import-not-found]
    except ImportError as exc:  # pragma: no cover - depends on the environment
        raise ThermostatError(
            "MQTT backend selected but paho-mqtt is not installed: "
            "pip install 'esp8266-thermostat-host[mqtt]'"
        ) from exc
    return mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=client_id)
