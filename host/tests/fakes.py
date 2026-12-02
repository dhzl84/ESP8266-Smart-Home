#  Copyright (c) 2026 dhzl84
#  Distributed under the terms of the MIT license, see LICENSE in the repository root.
"""Fake device, fake broker and fake firmware API used by the tests.

One :class:`FakeThermostat` models the firmware (clamping, 0.1 degC resolution,
"None" for unreadable values). Two access layers expose it the way the real
world does:

* :class:`FakeBroker` - the paho-mqtt client surface plus a broker that keeps
  retained messages and lets a device react to its command topics (that is what
  the firmware does: it subscribes to ``targetTempCmd``/``thermostatModeCmd``
  and publishes a fresh state payload).
* :class:`FakeHttpDeviceServer` - a real local HTTP server on 127.0.0.1 that
  serves ``GET /api/state`` and accepts the ``POST /`` form commands of
  src/main.cpp.

Both layers drive the same device model, so the contract suite can prove that
the two adapters produce the same states and reach the same setpoints.
"""

from __future__ import annotations

import json
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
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

    def step_target(self, steps: int) -> float:
        """main.cpp TargetStep handler: scaled by 10, sentinel == clamped target."""
        with self.lock:
            return self.set_target(round((self.target * 10 + steps) / 10, 1))

    def set_mode(self, mode: Mode | str) -> Mode:
        with self.lock:
            self.mode = Mode.parse(mode)
            if self.mode is Mode.OFF:
                self.relay = False
            return self.mode

    # -- wire representations -------------------------------------------
    @staticmethod
    def _fmt(value: float | None) -> str:
        return "None" if value is None else f"{value:.1f}"

    def mqtt_state_payload(self) -> str:
        """The payload mqttHelper::buildStateJSON() produces - all values strings."""
        with self.lock:
            temperature = self.current if self.sensor_ok else None
            humidity = self.humidity if self.sensor_ok else None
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
                    "sens_scale": "100",
                    "sens_offs": "0.0",
                    "fw": self.firmware,
                    "ip": self.ip,
                },
                indent=2,
            )

    def api_state(self) -> dict[str, Any]:
        """The document handleApiState() serves (numbers, null for unknown)."""
        with self.lock:
            temperature = self.current if self.sensor_ok else None
            humidity = self.humidity if self.sensor_ok else None
            return {
                "target": round(self.target, 1),
                "current": temperature,
                "humidity": humidity,
                "heat": 1 if self.mode is Mode.HEAT else 0,
                "relay": 1 if (self.relay and self.mode is Mode.HEAT) else 0,
                "sensor": 0 if self.sensor_ok else 1,
                "angle": 135,
                "log": 42,
                "rssi": -61,
                "ch": 6,
                "drops": 0,
            }

    # -- external events ------------------------------------------------
    def external_change(self, **changes: Any) -> None:
        """Change a value at the device itself (display, sensor), not via a command."""
        with self.lock:
            for key, value in changes.items():
                setattr(self, key, value)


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
    """In-process MQTT broker plus the paho client surface.

    Delivering is synchronous: a publish is handed to the subscriber callback
    before ``publish()`` returns, which keeps the tests free of sleeps.
    """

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

    # -- paho client surface -------------------------------------------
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
        device = self.devices[device_id]
        self.publish(self.state_topic(device_id), device.mqtt_state_payload(), qos=1, retain=True)

    def set_availability(self, device_id: str, online: bool) -> None:
        self.publish(self.availability_topic(device_id), "online" if online else "offline", qos=1, retain=True)

    def drop_connection(self) -> None:
        """Ungraceful link loss: the broker fires on_disconnect, no LWT update."""
        self.connected = False
        if callable(self.on_disconnect):
            self.on_disconnect(self, None, 1, None)

    def published_payloads(self, topic: str) -> list[str]:
        return [data.decode("utf-8") for t, data, _qos, _retain in self.published if t == topic]

    # -- device reaction ------------------------------------------------
    def _apply_command(self, topic: str, data: bytes) -> None:
        for device_id, device in self.devices.items():
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                return
            if topic == self.target_cmd_topic(device_id):
                try:
                    value = float(text)
                except ValueError:
                    return  # firmware drops non-numeric payloads
                device.commands.append({"topic": "target", "payload": text})
                device.set_target(value)
                self.publish_state(device_id)
                return
            if topic == self.mode_cmd_topic(device_id):
                if text not in ("heat", "off"):
                    return  # firmware ignores foreign mode payloads
                device.commands.append({"topic": "mode", "payload": text})
                device.set_mode(text)
                self.publish_state(device_id)
                return


class _Handler(BaseHTTPRequestHandler):
    device: FakeThermostat
    delay: float = 0.0
    malformed: bool = False
    require_token: str | None = None
    down: bool = False

    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002  # silence the test output
        pass

    # -- routing --------------------------------------------------------
    def do_GET(self) -> None:  # noqa: N802
        if self.delay:
            time.sleep(self.delay)
        if self.down:
            # a device that is rebooting: the socket is accepted, then dropped
            self.close_connection = True
            self.wfile.close()
            return
        if self.path.split("?")[0] != "/api/state":
            self._send(404, "text/plain", b"not found")
            return
        if self.require_token and self.headers.get("X-Auth-Token") != self.require_token:
            self._send(401, "text/plain", b"unauthorized")
            return
        if self.malformed:
            self._send(200, "application/json", b"{not json")
            return
        body = json.dumps(self.device.api_state()).encode("utf-8")
        self._send(200, "application/json", body)

    def do_POST(self) -> None:  # noqa: N802
        if self.delay:
            time.sleep(self.delay)
        if self.down:
            self.close_connection = True
            self.wfile.close()
            return
        if self.require_token and self.headers.get("X-Auth-Token") != self.require_token:
            self._send(401, "text/plain", b"unauthorized")
            return
        length = int(self.headers.get("Content-Length", "0") or 0)
        raw = self.rfile.read(length).decode("utf-8") if length else ""
        form = dict(urllib.parse.parse_qsl(raw))
        self.device.commands.append(form)
        if "TargetStep" in form:
            try:
                step = int(form["TargetStep"])
            except ValueError:
                step = 0
            if -50 <= step <= 50 and step != 0:
                self.device.step_target(step)
        if "ThermostatMode" in form and form["ThermostatMode"] in ("0", "1"):
            self.device.set_mode("heat" if form["ThermostatMode"] == "1" else "off")
        self.send_response(303)
        self.send_header("Location", "/")
        self.send_header("Content-Length", "0")
        self.end_headers()

    # -- helpers --------------------------------------------------------
    def _send(self, code: int, content_type: str, body: bytes) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)


class FakeHttpDeviceServer:
    """A thermostat's own web server, on a real socket."""

    def __init__(
        self,
        device: FakeThermostat,
        *,
        delay: float = 0.0,
        malformed: bool = False,
        token: str | None = None,
        down: bool = False,
    ) -> None:
        self.device = device
        self._handler_cls = type(
            "Handler",
            (_Handler,),
            {
                "device": device,
                "delay": delay,
                "malformed": malformed,
                "require_token": token,
                "down": down,
            },
        )
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler_cls)
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, name="fake-device", daemon=True)
        self.port = self._server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"

    def set_down(self, value: bool) -> None:
        """Simulate a reboot: the port stays bound, the device answers nothing."""
        self._handler_cls.down = value

    def start(self) -> "FakeHttpDeviceServer":
        self._thread.start()
        return self

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        if self._thread.is_alive():
            self._thread.join(timeout=2.0)

    def __enter__(self) -> "FakeHttpDeviceServer":
        return self.start()

    def __exit__(self, *exc_info: object) -> None:
        self.stop()
