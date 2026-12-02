"""A simulated ESP8266 thermostat: the firmware's HTTP contract on a real socket.

The mock is deliberately not a mock object: it is an ``http.server`` on
127.0.0.1 that answers exactly like ``src/website.cpp`` and ``src/main.cpp`` do,
including the 303-after-POST, the ``null`` fields of a failed sensor and the
silent clamp of an out-of-range ``TargetStep``.  That way the tests exercise
the same code path a real device would, and ``test_e2e.py`` can kill and
restart it to prove offline/reconnect handling.

Fault injection (one-shot queue, then a persistent ``fault``):

``timeout``      sleep past the client's timeout, then drop the connection
``reset``        close the socket without any response
``malformed``    200 with a body that is not JSON
``truncated``    200 with JSON that stops mid-object
``partial``      200 with a valid object that lacks ``target``
``null_target``  200 with ``{"target": null, ...}``
``auth``         401, as a proxy in front of the device would answer
``server_error`` 503
``empty``        200 with a zero length body
"""

from __future__ import annotations

import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, urlsplit

__all__ = ["MockThermostat"]


def _scaled(value_tenths: Optional[int]) -> Optional[float]:
    """Format tenths exactly like the firmware's formatScaled(buf, size, v, 1).

    The sign belongs to the whole part, the fraction is absolute: -35 tenths is
    "-3.5", not "-4.5" (src/helpers.cpp:17).
    """
    if value_tenths is None:
        return None
    whole = int(int(value_tenths) / 10)  # truncate towards zero, like C integer division
    fraction = abs(int(value_tenths) % 10)
    return float("%d.%d" % (whole, fraction))


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class _Handler(BaseHTTPRequestHandler):
    server_version = "MockThermostat/1.0"
    sys_version = ""
    protocol_version = "HTTP/1.0"
    device: "MockThermostat"  # set by the handler factory

    # keep the test output clean
    def log_message(self, format, *args: Any) -> None:  # noqa: A002 - stdlib signature
        return

    def finish(self) -> None:
        try:
            super().finish()
        except Exception:  # noqa: BLE001 - socket already aborted on purpose
            pass

    def do_GET(self) -> None:  # noqa: N802 - stdlib naming
        self._dispatch("GET")

    def do_POST(self) -> None:  # noqa: N802 - stdlib naming
        self._dispatch("POST")

    # --------------------------------------------------------------- internals
    def _dispatch(self, method: str) -> None:
        device = self.device
        parsed = urlsplit(self.path)
        raw_body = b""
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            raw_body = self.rfile.read(length)
        form: Dict[str, str] = {}
        if raw_body:
            for key, values in parse_qs(raw_body.decode("utf-8", "replace"), keep_blank_values=True).items():
                form[key] = values[-1]
        device.record(method, parsed.path, form, raw_body)

        fault = device.next_fault()
        if fault is not None and self._apply_fault(fault):
            return

        if device.token is not None:
            expected = "Bearer %s" % device.token
            if self.headers.get("Authorization") != expected:
                self._send(401, "text/plain", b"unauthorized: token missing or wrong")
                return

        if method == "GET" and parsed.path == "/api/state":
            self._send(200, "application/json", device.state_bytes())
            return
        if method == "GET" and parsed.path == "/restart":
            device.restarts += 1
            self._send(200, "text/html", b"<html>rebooting</html>")
            return
        if method == "GET" and parsed.path == "/api/console":
            self._send(200, "text/html", b"<pre>mock console</pre>")
            return
        if method == "POST" and parsed.path == "/":
            device.apply(form)
            # the firmware answers 303 -> "/" and the client must not follow it
            self.send_response(303)
            self.send_header("Location", "/")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self._send(404, "text/plain", b"not found")

    def _apply_fault(self, fault: str) -> bool:
        device = self.device
        if fault == "timeout":
            time.sleep(device.delay)
            self._abort()
            return True
        if fault == "reset":
            self._abort()
            return True
        if fault == "malformed":
            self._send(200, "text/plain", b"this is not json")
            return True
        if fault == "truncated":
            self._send(200, "application/json", b'{"target": 20.0, "cur')
            return True
        if fault == "partial":
            self._send(200, "application/json", json.dumps({"current": 20.5, "heat": 1, "sensor": 0}).encode())
            return True
        if fault == "null_target":
            self._send(200, "application/json", json.dumps({"target": None, "heat": 1, "sensor": 0}).encode())
            return True
        if fault == "auth":
            self._send(401, "text/plain", b"unauthorized")
            return True
        if fault == "server_error":
            self._send(503, "text/plain", b"busy")
            return True
        if fault == "empty":
            self._send(200, "application/json", b"")
            return True
        if fault == "slow_ok":
            time.sleep(device.delay / 10.0)
            return False  # fall through to the normal answer
        raise AssertionError("unknown fault %r" % (fault,))

    def _send(self, status: int, content_type: str, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _abort(self) -> None:
        try:
            self.close_connection = True
            self.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.connection.close()
        except OSError:
            pass


def _handler_for(device: "MockThermostat"):
    class _Bound(_Handler):
        pass

    _Bound.device = device
    return _Bound


class MockThermostat:
    """A thermostat that speaks the firmware's HTTP contract on 127.0.0.1."""

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 0,
        *,
        token: Optional[str] = None,
        min_tenths: int = 150,
        max_tenths: int = 250,
        delay: float = 0.6,
    ) -> None:
        self.host = host
        self.port = port
        self.token = token
        self.delay = delay
        self.min_tenths = min_tenths
        self.max_tenths = max_tenths

        # device state, mirroring the firmware's fields
        self.target_tenths = 200
        self.current_tenths: Optional[int] = 205
        self.humidity_tenths: Optional[int] = 452
        self.heat = 1
        self.relay = 0
        self.sensor = 0
        self.angle = 90
        self.log = 1
        self.rssi: Optional[int] = -55
        self.ch: Optional[int] = 6
        self.drops = 0
        self.restarts = 0

        # test controls
        self.ignore_commands = False
        self.fault: Optional[str] = None
        self.faults: List[str] = []
        self.requests: List[Dict[str, Any]] = []

        self._server: Optional[_Server] = None
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self._recompute_relay()

    # -------------------------------------------------------------- lifecycle
    def start(self) -> str:
        self._server = _Server((self.host, self.port), _handler_for(self))
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(
            target=self._server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )
        self._thread.start()
        return self.url

    def stop(self) -> None:
        server, thread = self._server, self._thread
        self._server, self._thread = None, None
        if server is not None:
            server.shutdown()
            server.server_close()
        if thread is not None:
            thread.join(5.0)

    def restart(self) -> str:
        """Stop and listen again on the same port (device reboot)."""
        self.stop()
        return self.start()

    def __enter__(self) -> "MockThermostat":
        self.start()
        return self

    def __exit__(self, *exc_info) -> None:
        self.stop()

    @property
    def url(self) -> str:
        return "http://%s:%d" % (self.host, self.port)

    # ------------------------------------------------------------ fault queue
    def queue_faults(self, *faults: str) -> None:
        with self._lock:
            self.faults.extend(faults)

    def next_fault(self) -> Optional[str]:
        with self._lock:
            if self.faults:
                return self.faults.pop(0)
            return self.fault

    def clear_faults(self) -> None:
        with self._lock:
            self.faults.clear()
            self.fault = None

    # ------------------------------------------------------------- recordings
    def record(self, method: str, path: str, form: Dict[str, str], raw: bytes) -> None:
        with self._lock:
            self.requests.append({"method": method, "path": path, "form": dict(form), "raw": raw})

    def posts(self) -> List[Dict[str, str]]:
        with self._lock:
            return [r["form"] for r in self.requests if r["method"] == "POST"]

    def request_count(self, method: Optional[str] = None) -> int:
        with self._lock:
            if method is None:
                return len(self.requests)
            return len([r for r in self.requests if r["method"] == method])

    def reset_requests(self) -> None:
        with self._lock:
            self.requests.clear()

    # ------------------------------------------------------------ device logic
    def apply(self, form: Dict[str, str]) -> None:
        if self.ignore_commands:
            return
        step = form.get("TargetStep")
        if step is not None:
            try:
                value = int(step)
            except ValueError:
                value = 0
            # the firmware ignores 0 and anything outside -50..50
            if value != 0 and -50 <= value <= 50:
                self.target_tenths = max(self.min_tenths, min(self.max_tenths, self.target_tenths + value))
        mode = form.get("ThermostatMode")
        if mode in ("0", "1"):
            self.heat = int(mode)
        self.log += 1
        self._recompute_relay()

    def _recompute_relay(self) -> None:
        if self.sensor or self.current_tenths is None:
            self.relay = 0
            return
        self.relay = 1 if (self.heat and self.current_tenths < self.target_tenths) else 0

    def state_payload(self) -> Dict[str, Any]:
        self._recompute_relay()
        with self._lock:
            return {
                "target": _scaled(self.target_tenths),
                "current": _scaled(self.current_tenths),
                "humidity": _scaled(self.humidity_tenths),
                "heat": int(self.heat),
                "relay": int(self.relay),
                "sensor": int(self.sensor),
                "angle": self.angle,
                "log": self.log,
                "rssi": self.rssi,
                "ch": self.ch,
                "drops": self.drops,
            }

    def state_bytes(self) -> bytes:
        return json.dumps(self.state_payload(), separators=(",", ":")).encode()
