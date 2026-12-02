"""A simulated ESP8266 thermostat for the end-to-end tests.

It mimics the two firmware transports the integration has to support:

``native``
    the device's own web server: ``GET /api/state`` (the JSON the page polls,
    see ``handleApiState()`` in ``src/website.cpp``) plus the write routes
    ``POST /api/target`` and ``POST /api/mode``.

``mqtt``
    the legacy path: retained state on ``homeassistant/climate/<node>/thermostat/state``,
    retained availability with "online" and an ``offline`` last will, commands
    on ``.../targetTempCmd`` and ``.../thermostatModeCmd`` (see ``src/c_mqtt.cpp``).

The simulation is deliberately at the wire level: the tests are supposed to
catch a client that builds the wrong topic or parses the wrong field, which a
mock object would hide. ``kill()`` drops the transport the way a power cut
does - the HTTP socket refuses connections, the MQTT session disappears without
a DISCONNECT so the broker publishes the will - and ``restore()`` brings the
same device back on the same address.
"""

from __future__ import annotations

import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

#: firmware limits, src/c_thermostat.h
MIN_TARGET = 15.0
MAX_TARGET = 25.0

BASE_TOPIC_TEMPLATE = "homeassistant/climate/{node}/thermostat"


def _round1(value: float) -> float:
    return round(float(value), 1)


class ThermostatCore:
    """The device state both transports expose; one lock, no transport logic."""

    def __init__(self, device_id: str = "a1b2c3", name: str = "Living Room") -> None:
        self.device_id = device_id
        self.name = name
        self.lock = threading.RLock()
        self.target = 21.0
        self.mode = "heat"
        self.current = 20.4
        self.humidity = 46.0
        self.heating = True
        self.sensor_ok = True
        self.hysteresis = 0.5
        self.firmware = "2026.11.10"
        self.ip = "127.0.0.1"
        self.commands: list[tuple[str, object]] = []

    # -- commands --------------------------------------------------------
    def set_target(self, value: float) -> None:
        with self.lock:
            self.target = _round1(max(MIN_TARGET, min(MAX_TARGET, value)))
            self.commands.append(("target", self.target))
            self._recompute()

    def set_mode(self, mode: str) -> None:
        with self.lock:
            self.mode = "heat" if str(mode).strip().lower() in ("heat", "on", "1") else "off"
            self.commands.append(("mode", self.mode))
            self._recompute()

    def _recompute(self) -> None:
        if self.mode != "heat":
            self.heating = False
            return
        # the firmware switches the relay with the hysteresis, src/c_thermostat.cpp
        if self.current <= self.target - self.hysteresis:
            self.heating = True
        elif self.current >= self.target:
            self.heating = False

    # -- readings --------------------------------------------------------
    def state_json(self) -> str:
        """The exact shape of ``GET /api/state`` (src/website.cpp).

        The firmware writes plain JSON numbers - ``\"target\":21.0``,
        ``\"current\":null`` - not the quoted strings of the MQTT payload
        (that payload is string-typed on purpose). A simulator that sends
        strings here would let a lenient decoder pass and fail on a real device.
        """
        with self.lock:
            return json.dumps({
                "target": _round1(self.target),
                "current": _round1(self.current) if self.sensor_ok else None,
                "humidity": _round1(self.humidity) if self.sensor_ok else None,
                "heat": 1 if self.mode == "heat" else 0,
                "relay": 1 if self.heating else 0,
                "sensor": 0 if self.sensor_ok else 1,
                "angle": 90,
                "log": 42,
                "rssi": -61,
                "ch": 6,
                "drops": 0,
            })

    def mqtt_state_json(self) -> str:
        """The exact shape of the firmware's MQTT state payload (src/c_mqtt.cpp)."""
        with self.lock:
            return json.dumps({
                "name": self.name,
                "dev": self.device_id,
                "mode": "heat" if self.mode == "heat" else "off",
                "state": "heating" if self.heating else "off",
                "target_temp": f"{self.target:.1f}",
                "current_temp": f"{self.current:.1f}" if self.sensor_ok else "None",
                "humidity": f"{self.humidity:.1f}" if self.sensor_ok else "None",
                "hysteresis": f"{self.hysteresis:.1f}",
                "sens_status": "ok" if self.sensor_ok else "error",
                "sens_scale": "0",
                "sens_offs": "0.0",
                "fw": self.firmware,
                "ip": self.ip,
            }, indent=2)


class _ApiHandler(BaseHTTPRequestHandler):
    core: ThermostatCore

    protocol_version = "HTTP/1.1"

    def log_message(self, *args: object) -> None:  # keep the test output quiet
        pass

    # -- helpers ---------------------------------------------------------
    def _send_json(self, status: int, payload: str) -> None:
        data = payload.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        if not raw:
            return {}
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return {}
        return parsed if isinstance(parsed, dict) else {}

    def _value_from(self, body: dict, query: dict) -> object:
        for key in ("value", "target", "setpoint", "target_temp", "mode"):
            if key in body:
                return body[key]
            if key in query:
                return query[key][0]
        return None

    def _handle_firmware_form(self) -> None:
        """``POST /`` exactly as the firmware applies it (src/main.cpp:1718-1735).

        ``TargetStep`` is a *relative* change in 0.1 degC, ``ThermostatMode`` is
        0 or 1, and the answer is a 303 to ``/`` - the firmware writes nothing but
        state and tells the browser to GET the page again.
        """
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        fields = parse_qs(raw.decode("utf-8", "replace"), keep_blank_values=True)

        for name in ("TargetStep", "ThermostatMode"):
            if name not in fields:
                continue
            value = fields[name][0]
            if name == "TargetStep":
                try:
                    step = int(value)
                except ValueError:
                    continue
                if step == 0 or abs(step) > 50:
                    continue  # the firmware ignores an out of range step silently
                with self.core.lock:
                    self.core.set_target(self.core.target + step / 10.0)
            else:
                if value not in ("0", "1"):
                    continue  # "an empty or foreign value must not switch the heating"
                self.core.set_mode("heat" if value == "1" else "off")

        self.send_response(303)
        self.send_header("Location", "/")
        self.send_header("Content-Length", "0")
        self.end_headers()

    # -- routes ----------------------------------------------------------
    def do_GET(self) -> None:  # noqa: N802 - http.server API
        path = urlparse(self.path).path
        if path == "/api/state":
            self._send_json(200, self.core.state_json())
        elif path == "/api/info":
            self._send_json(200, json.dumps({
                "dev": self.core.device_id,
                "name": self.core.name,
                "fw": self.core.firmware,
            }))
        elif path in ("/", "/api/console"):
            body = b"<html><body>thermostat</body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif path == "/restart":
            # src/main.cpp:1752 - persist the config and reboot; the reboot itself
            # is the test's business, so the double only acknowledges the request
            self.core.commands.append(("restart", None))
            body = b"restarting"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self._send_json(404, json.dumps({"error": "not found"}))

    def do_POST(self) -> None:  # noqa: N802 - http.server API
        parsed = urlparse(self.path)
        path = parsed.path
        if path == "/":
            self._handle_firmware_form()
            return
        query = parse_qs(parsed.query)
        body = self._read_json()
        value = self._value_from(body, query)

        if path in ("/api/target", "/api/setpoint", "/api/targetTempCmd"):
            if value is None:
                self._send_json(400, json.dumps({"error": "target must be numeric"}))
                return
            try:
                self.core.set_target(float(value))
            except (TypeError, ValueError):
                self._send_json(400, json.dumps({"error": "target must be numeric"}))
                return
            self._send_json(200, self.core.state_json())
        elif path in ("/api/mode", "/api/thermostatModeCmd"):
            if value is None:
                self._send_json(400, json.dumps({"error": "mode must be heat or off"}))
                return
            self.core.set_mode(str(value))
            self._send_json(200, self.core.state_json())
        else:
            self._send_json(404, json.dumps({"error": "not found"}))


class _ApiServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


class FakeThermostat:
    """One simulated device, both transports, kill/restore for the offline test."""

    def __init__(self, core: ThermostatCore | None = None, *, publish_interval: float = 0.05) -> None:
        self.core = core or ThermostatCore()
        self.publish_interval = publish_interval
        self._http: _ApiServer | None = None
        self._http_thread: threading.Thread | None = None
        self._mqtt_client = None
        self._mqtt_stop = threading.Event()
        self._mqtt_thread: threading.Thread | None = None
        self.port: int | None = None
        self.broker_port: int | None = None

    # -- native ----------------------------------------------------------
    def start_native(self, port: int = 0) -> str:
        handler = type("_BoundHandler", (_ApiHandler,), {"core": self.core})
        self._http = _ApiServer(("127.0.0.1", port or self.port or 0), handler)
        self.port = self._http.server_address[1]
        self._http_thread = threading.Thread(target=self._http.serve_forever, name="fake-device-http", daemon=True)
        self._http_thread.start()
        return f"http://127.0.0.1:{self.port}"

    def _stop_native(self) -> None:
        if self._http is not None:
            self._http.shutdown()
            self._http.server_close()
            self._http = None
        if self._http_thread is not None:
            self._http_thread.join(timeout=5)
            self._http_thread = None

    # -- mqtt ------------------------------------------------------------
    def start_mqtt(self, broker_host: str, broker_port: int, *, host: str = "127.0.0.1") -> None:
        import paho.mqtt.client as mqtt

        base = BASE_TOPIC_TEMPLATE.format(node=self.core.device_id)
        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"thermostat-{self.core.device_id}")
        client.will_set(f"{base}/availability", "offline", qos=1, retain=True)
        client.on_message = self._on_mqtt_message
        client.connect(broker_host, broker_port, keepalive=10)
        client.loop_start()
        client.publish(f"{base}/availability", "online", qos=1, retain=True)
        client.subscribe([(f"{base}/targetTempCmd", 1), (f"{base}/thermostatModeCmd", 1)])
        self._mqtt_client = client
        self.broker_port = broker_port
        self._mqtt_stop.clear()
        self._mqtt_thread = threading.Thread(target=self._mqtt_publish_loop, name="fake-device-mqtt", daemon=True)
        self._mqtt_thread.start()
        # first state right away, like MQTT_CONNECT() does
        client.publish(f"{base}/state", self.core.mqtt_state_json(), qos=1, retain=True)
        _ = host

    def _mqtt_publish_loop(self) -> None:
        base = BASE_TOPIC_TEMPLATE.format(node=self.core.device_id)
        last = None
        while not self._mqtt_stop.wait(self.publish_interval):
            payload = self.core.mqtt_state_json()
            if payload != last:  # firmware publishes on new data, not on a fixed clock only
                self._mqtt_client.publish(f"{base}/state", payload, qos=1, retain=True)
                last = payload

    def stop_mqtt_publishing(self) -> None:
        """Keep the session up but stop republishing (the retained snapshot must carry it)."""
        self._mqtt_stop.set()
        if self._mqtt_thread is not None:
            self._mqtt_thread.join(timeout=5)
            self._mqtt_thread = None

    def _on_mqtt_message(self, client, userdata, message) -> None:  # noqa: ANN001 - paho callback
        payload = message.payload.decode("utf-8", "replace").strip()
        if message.topic.endswith("/targetTempCmd"):
            try:
                self.core.set_target(float(payload))
            except ValueError:
                return
        elif message.topic.endswith("/thermostatModeCmd"):
            if payload not in ("heat", "off"):
                return
            self.core.set_mode(payload)
        base = BASE_TOPIC_TEMPLATE.format(node=self.core.device_id)
        client.publish(f"{base}/state", self.core.mqtt_state_json(), qos=1, retain=True)

    def _stop_mqtt(self, *, abrupt: bool = True) -> None:
        self._mqtt_stop.set()
        if self._mqtt_thread is not None:
            self._mqtt_thread.join(timeout=5)
            self._mqtt_thread = None
        client = self._mqtt_client
        self._mqtt_client = None
        if client is None:
            return
        if abrupt:
            # a power cut: no DISCONNECT, so the broker must publish the last will
            try:
                sock = client.socket()
                if sock is not None:
                    sock.shutdown(socket.SHUT_RDWR)
                    sock.close()
            except OSError:
                pass
            client.loop_stop()
        else:
            client.disconnect()
            client.loop_stop()

    # -- lifecycle -------------------------------------------------------
    def kill(self) -> None:
        """Power cut: both transports disappear without a goodbye."""
        self._stop_native()
        self._stop_mqtt(abrupt=True)

    def restore(self) -> None:
        """Power back: the same device, same address, fresh session."""
        if self.port is not None:
            self.start_native(self.port)
        if self.broker_port is not None:
            self.start_mqtt("127.0.0.1", self.broker_port)

    def stop(self) -> None:
        self._stop_native()
        self._stop_mqtt(abrupt=False)

    def __enter__(self) -> "FakeThermostat":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.stop()

    # -- convenience -----------------------------------------------------
    @property
    def base_topic(self) -> str:
        return BASE_TOPIC_TEMPLATE.format(node=self.core.device_id)

    def set_measured_temperature(self, value: float) -> None:
        with self.core.lock:
            self.core.current = value
            self.core._recompute()

    def wait_until(self, predicate, timeout: float = 5.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.02)
        return False
