#  Copyright (c) 2026 dhzl84
#  Distributed under the terms of the GNU General Public License v3.0, see LICENSE in the repository root.
"""In-process MQTT broker and the firmware behaviour, for the contract suite.

`FakeThermostat` models the firmware (clamping, 0.1 degC resolution, "None" for
unreadable values, `heat`/`off`); `FakeBroker` implements the paho client surface
plus a broker that keeps retained messages and lets the device react to its
command topics exactly like src/main.cpp:messageReceived() does.

The native side of the contract suite drives the real client against
`native/tests/mock_device.py`, i.e. over a socket - see tests/conftest.py.
"""

from __future__ import annotations

import json
import threading
from typing import Any, Iterable

from thermostat.types import Mode, TARGET_TEMP_MAX, TARGET_TEMP_MIN

DEVICE_ID = "5ccf7f1a2b3c"


class FakeThermostat:
    """The device behaviour, transport independent."""

    def __init__(
        self,
        device_id: str = DEVICE_ID,
        name: str = "Test Thermostat",
        target: float = 20.0,
        current: float | None = 21.0,
        humidity: float | None = 45.0,
        mode: Mode = Mode.HEAT,
        relay: bool = False,
        sensor_ok: bool = True,
        hysteresis: float = 0.5,
        calibration: tuple[int, float] = (100, 0.0),
        ip: str = "10.0.0.51",
        firmware: str = "2026.11.10",
    ) -> None:
        self.device_id = device_id
        self.name = name
        self.target = target
        self.current = current
        self.humidity = humidity
        self.mode = mode
        self.relay = relay
        self.sensor_ok = sensor_ok
        self.hysteresis = hysteresis
        self.calibration = calibration
        self.ip = ip
        self.firmware = firmware
        self.commands: list[dict[str, str]] = []
        self.lock = threading.RLock()

    # -- firmware behaviour ---------------------------------------------
    def set_target(self, value: float) -> float:
        """C_THERMOSTAT::setTargetTemperature(): round to 0.1, clamp to 15..25."""
        with self.lock:
            rounded = round(float(value), 1)
            self.target = max(TARGET_TEMP_MIN, min(TARGET_TEMP_MAX, rounded))
            return self.target

    def set_mode(self, mode: Mode | str) -> Mode:
        with self.lock:
            self.mode = Mode.parse(mode)
            if self.mode is Mode.OFF:
                self.relay = False
            return self.mode

    def set_hysteresis(self, value: float) -> None:
        with self.lock:
            self.hysteresis = round(float(value), 1)

    def set_calibration(self, offset: float, factor: int) -> None:
        with self.lock:
            self.calibration = (int(factor), round(float(offset), 1))

    def set_name(self, name: str) -> None:
        with self.lock:
            self.name = name

    # -- wire representation --------------------------------------------
    @staticmethod
    def _fmt(value: float | None) -> str:
        return "None" if value is None else f"{value:.1f}"

    def mqtt_state_payload(self) -> str:
        """The payload mqttHelper::buildStateJSON() produces - all values strings."""
        with self.lock:
            temperature = self.current if self.sensor_ok else None
            humidity = self.humidity if self.sensor_ok else None
            factor, offset = self.calibration
            return json.dumps(
                {
                    "name": self.name,
                    "dev": self.device_id,
                    "mode": self.mode.value,
                    "state": "heating" if (self.mode is Mode.HEAT and self.relay) else "off",
                    "target_temp": self._fmt(self.target),
                    "current_temp": self._fmt(temperature),
                    "humidity": self._fmt(humidity),
                    "hysteresis": self._fmt(self.hysteresis),
                    "sens_status": "ok" if self.sensor_ok else "error",
                    "sens_scale": str(factor),
                    "sens_offs": self._fmt(offset),
                    "fw": self.firmware,
                    "ip": self.ip,
                },
                indent=2,
            )


class FakeMessage:
    """Minimal paho message: the adapter only uses topic and payload."""

    def __init__(self, topic: str, payload: bytes, retain: bool = True) -> None:
        self.topic = topic
        self.payload = payload
        self.retain = retain
        self.qos = 1


class FakePublishResult:
    def __init__(self, rc: int = 0) -> None:
        self.rc = rc


class FakeBroker:
    """In-process MQTT broker plus the paho client surface the adapter needs."""

    def __init__(self, devices: Iterable[FakeThermostat], prefix: str = "homeassistant") -> None:
        self.devices = {device.device_id: device for device in devices}
        self.prefix = prefix
        self.on_connect: Any = None
        self.on_message: Any = None
        self.on_disconnect: Any = None
        self.connected = False
        self.retained: dict[str, bytes] = {}
        self.published: list[tuple[str, bytes, int, bool]] = []
        self.subscriptions: list[tuple[str, int]] = []
        self.loop_running = False
        self.publish_rc = 0
        self.ignore_commands = False
        self._lock = threading.RLock()

    # -- topics ---------------------------------------------------------
    def _base(self, device_id: str) -> str:
        return f"{self.prefix}/climate/{device_id}/thermostat"

    def state_topic(self, device_id: str) -> str:
        return self._base(device_id) + "/state"

    def availability_topic(self, device_id: str) -> str:
        return self._base(device_id) + "/availability"

    def target_cmd_topic(self, device_id: str) -> str:
        return self._base(device_id) + "/targetTempCmd"

    def mode_cmd_topic(self, device_id: str) -> str:
        return self._base(device_id) + "/thermostatModeCmd"

    # -- paho client surface --------------------------------------------
    def connect(self, host: str, port: int, keepalive: int = 60) -> int:
        self.connected = True
        if callable(self.on_connect):
            self.on_connect(self, None, {}, 0, None)
        return 0

    def loop_start(self) -> None:
        self.loop_running = True

    def loop_stop(self) -> None:
        self.loop_running = False

    def is_connected(self) -> bool:
        return self.connected

    def disconnect(self) -> int:
        self.connected = False
        if callable(self.on_disconnect):
            self.on_disconnect(self, None, 0, None)
        return 0

    def subscribe(self, topic: str, qos: int = 0) -> tuple[int, int]:
        with self._lock:
            self.subscriptions.append((topic, qos))
        retained = self.retained.get(topic)
        if retained is not None:
            self.deliver(topic, retained)
        return (0, qos)

    def publish(self, topic: str, payload: Any, qos: int = 0, retain: bool = False) -> FakePublishResult:
        if not self.connected:
            return FakePublishResult(rc=4)  # MQTT_ERR_NO_CONN
        data = payload.encode("utf-8") if isinstance(payload, str) else bytes(payload)
        with self._lock:
            self.published.append((topic, data, qos, retain))
            if retain:
                self.retained[topic] = data
        self._apply_command(topic, data)
        self.deliver(topic, data)
        return FakePublishResult(rc=self.publish_rc)

    # -- test hooks -----------------------------------------------------
    def deliver(self, topic: str, payload: bytes) -> None:
        if callable(self.on_message):
            self.on_message(self, None, FakeMessage(topic, payload))

    def publish_state(self, device_id: str) -> None:
        self.publish(self.state_topic(device_id), self.devices[device_id].mqtt_state_payload(), qos=1, retain=True)

    def set_availability(self, device_id: str, online: bool) -> None:
        self.publish(
            self.availability_topic(device_id), "online" if online else "offline", qos=1, retain=True
        )

    def drop_connection(self) -> None:
        self.connected = False
        if callable(self.on_disconnect):
            self.on_disconnect(self, None, 1, None)

    def published_payloads(self, topic: str) -> list[str]:
        return [data.decode("utf-8") for t, data, _qos, _retain in self.published if t == topic]

    # -- device reaction (src/main.cpp:messageReceived) ------------------
    def _apply_command(self, topic: str, data: bytes) -> None:
        if self.ignore_commands:
            return  # the device received the command but never confirmed it
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            return
        for device_id, device in self.devices.items():
            if topic == self.target_cmd_topic(device_id):
                try:
                    value = float(text)
                except ValueError:
                    return  # the firmware drops non-numeric payloads
                device.commands.append({"topic": "target", "payload": text})
                device.set_target(value)
                self.publish_state(device_id)
                return
            if topic == self.mode_cmd_topic(device_id):
                if text not in ("heat", "off"):
                    return  # the firmware ignores foreign mode payloads
                device.commands.append({"topic": "mode", "payload": text})
                device.set_mode(text)
                self.publish_state(device_id)
                return
            if topic == self._base(device_id) + "/changeHysteresis":
                try:
                    tenths = int(text)
                except ValueError:
                    return
                device.commands.append({"topic": "hysteresis", "payload": text})
                device.set_hysteresis(tenths / 10)
                self.publish_state(device_id)
                return
            if topic == self._base(device_id) + "/changeSensorCalib":
                if ";" not in text:
                    return
                offset_text, factor_text = text.split(";", 1)
                try:
                    device.set_calibration(int(offset_text) / 10, int(factor_text))
                except ValueError:
                    return
                device.commands.append({"topic": "calib", "payload": text})
                self.publish_state(device_id)
                return
            if topic == self._base(device_id) + "/changeName":
                device.commands.append({"topic": "name", "payload": text})
                device.set_name(text)
                return
