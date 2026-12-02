#  Copyright (c) 2026 dhzl84
#  Distributed under the terms of the MIT license, see LICENSE in the repository root.
"""Native adapter: talks to the thermostat's own HTTP server, no broker in between.

The firmware already serves the page that the touch display shows (src/website.cpp)
and the endpoints the page's live update uses:

``GET /api/state``
    ``{"target":21.5,"current":21.0,"humidity":48.2,"heat":1,"relay":0,
    "sensor":0,"angle":...,"log":N,"rssi":-61,"ch":6,"drops":0}``
    Numbers, not strings; ``null`` when a value is unknown.
``POST /`` (form encoded)
    ``TargetStep=<n>`` steps the setpoint by ``n`` * 0.1 degC (firmware range
    -50..50, clamped to 15.0..25.0), ``ThermostatMode=1|0`` switches heat/off.
    The firmware answers ``303`` and applies the change immediately.
``GET /restart``
    reboots the device (not used here).

One important asymmetry: the HTTP API has **no absolute setpoint command**, only
the relative ``TargetStep``. ``set_setpoint()`` therefore reads the current
setpoint, computes the delta in 0.1 degC steps, splits it into commands of at
most 50 steps and re-reads the device to confirm. The MQTT path publishes an
absolute value. Both end up at the same setpoint, which is what the interface
promises - the extra round trips are the price of the firmware API, and the
limitation is documented in docs/thermostat-backends.md.

The wire client is behind :class:`NativeTransport`, so a different client (a
future TCP/CoAP one, or the client produced by the native transport task) plugs
in here without touching this adapter. The adapter never raises a socket, JSON
or HTTP error to its caller: it maps them to the typed errors of
:mod:`thermostat.errors` and marks the device offline.
"""

from __future__ import annotations

import json
import logging
import threading
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Protocol, Sequence

from .backend import (
    Subscription,
    ThermostatBackend,
    normalize_mode,
    normalize_setpoint,
)
from .errors import (
    CommandRejectedError,
    DeviceUnreachableError,
    ProtocolError,
    ThermostatTimeoutError,
)
from .types import (
    DeviceInfo,
    Mode,
    ThermostatState,
    parse_optional_float,
    quantize_temperature,
)

log = logging.getLogger(__name__)

DEFAULT_HTTP_PORT = 80
DEFAULT_TIMEOUT = 5.0
DEFAULT_POLL_INTERVAL = 10.0
#: firmware clamps TargetStep to -50..50 (main.cpp, TargetStep handler)
MAX_TARGET_STEP = 50


@dataclass(frozen=True)
class NativeDevice:
    """A thermostat reachable over its own HTTP server."""

    device_id: str
    host: str
    port: int = DEFAULT_HTTP_PORT
    name: str | None = None
    #: optional shared secret; sent as ``X-Auth-Token`` when set. The current
    #: firmware ignores unknown headers, so this is forward compatible with the
    #: token the native design introduces.
    token: str | None = None
    scheme: str = "http"

    @property
    def base_url(self) -> str:
        return f"{self.scheme}://{self.host}:{self.port}"

    @property
    def address(self) -> str:
        return f"{self.host}:{self.port}"


class NativeTransport(Protocol):
    """Wire client the adapter needs; swap it for a non-HTTP implementation."""

    def read_state(self, device: NativeDevice) -> Mapping[str, Any]:
        """Return the decoded ``/api/state`` document. Raise on transport errors."""
        ...

    def send_command(self, device: NativeDevice, form: Mapping[str, str]) -> None:
        """POST one form command, e.g. ``{"TargetStep": "5"}``. Raise on errors."""
        ...


class HttpTransport:
    """Default transport: one short HTTP request per operation, no keep-alive.

    The ESP8266 WebServer serves one connection at a time, so a persistent
    connection buys nothing and risks a stuck socket; every call opens its own
    request with a hard timeout.
    """

    def __init__(self, timeout: float = DEFAULT_TIMEOUT) -> None:
        self._timeout = timeout

    def read_state(self, device: NativeDevice) -> Mapping[str, Any]:
        url = f"{device.base_url}/api/state"
        request = urllib.request.Request(url, method="GET", headers=self._headers(device))
        body = self._request(request, device)
        try:
            data = json.loads(body)
        except json.JSONDecodeError as exc:
            raise ProtocolError(f"state is not JSON: {exc!r} in {body[:120]!r}", device_id=device.device_id) from exc
        if not isinstance(data, dict):
            raise ProtocolError("state is not a JSON object", device_id=device.device_id)
        return data

    def send_command(self, device: NativeDevice, form: Mapping[str, str]) -> None:
        url = f"{device.base_url}/"
        body = urllib.parse.urlencode(dict(form)).encode("ascii")
        headers = self._headers(device)
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        request = urllib.request.Request(url, data=body, method="POST", headers=headers)
        self._request(request, device, follow_redirect=False)

    # -- internals ------------------------------------------------------
    @staticmethod
    def _headers(device: NativeDevice) -> dict[str, str]:
        headers = {"Accept": "application/json", "Connection": "close"}
        if device.token:
            headers["X-Auth-Token"] = device.token
        return headers

    def _request(self, request: urllib.request.Request, device: NativeDevice, follow_redirect: bool = True) -> bytes:
        opener = urllib.request.build_opener() if follow_redirect else urllib.request.build_opener(_NoRedirect)
        try:
            with opener.open(request, timeout=self._timeout) as response:
                return response.read()
        except urllib.error.HTTPError as exc:
            if exc.code in (200, 204, 303):
                return b""
            raise CommandRejectedError(
                f"{device.address} answered HTTP {exc.code}", device_id=device.device_id
            ) from exc
        except urllib.error.URLError as exc:
            reason = getattr(exc, "reason", exc)
            if isinstance(reason, TimeoutError):
                raise ThermostatTimeoutError(
                    f"{device.address} timed out after {self._timeout}s", device_id=device.device_id
                ) from exc
            raise DeviceUnreachableError(f"{device.address} unreachable: {reason}", device_id=device.device_id) from exc
        except TimeoutError as exc:
            raise ThermostatTimeoutError(
                f"{device.address} timed out after {self._timeout}s", device_id=device.device_id
            ) from exc
        except OSError as exc:  # connection reset, refused, broken pipe
            raise DeviceUnreachableError(f"{device.address} unreachable: {exc}", device_id=device.device_id) from exc


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        return None


def state_from_api(data: Mapping[str, Any], device_id: str, available: bool = True) -> ThermostatState:
    """Map the ``/api/state`` document onto the backend agnostic snapshot."""
    sensor_error = data.get("sensor")
    sensor_ok = not (sensor_error in (1, "1", True, "true", "True"))
    heat = data.get("heat")
    try:
        mode = Mode.HEAT if int(str(heat)) == 1 else Mode.OFF
    except (TypeError, ValueError):
        mode = Mode.OFF
    return ThermostatState(
        device_id=device_id,
        available=available,
        mode=mode,
        heating=bool(int(str(data.get("relay", 0) or 0)) and mode is Mode.HEAT),
        current_temp=quantize_temperature(parse_optional_float(data.get("current"))),
        target_temp=quantize_temperature(parse_optional_float(data.get("target"))),
        humidity=quantize_temperature(parse_optional_float(data.get("humidity"))),
        sensor_ok=sensor_ok,
        backend="native",
        raw=dict(data),
    )


class NativeThermostatBackend(ThermostatBackend):
    """Thermostat backend over the device's own HTTP server."""

    backend_name = "native"

    def __init__(
        self,
        devices: Iterable[NativeDevice],
        *,
        transport: NativeTransport | None = None,
        timeout: float = DEFAULT_TIMEOUT,
        poll_interval: float = DEFAULT_POLL_INTERVAL,
        max_state_age: float = 0.0,
    ) -> None:
        parsed = list(devices)
        super().__init__(d.device_id for d in parsed)
        self._devices = {d.device_id: d for d in parsed}
        self._transport = transport or HttpTransport(timeout=timeout)
        self._poll_interval = poll_interval
        #: read again in get_state() when the cached snapshot is older than this
        #: (0 = always read, which is what a single get_state() call wants)
        self._max_state_age = max_state_age
        self._states: dict[str, ThermostatState] = {}
        self._lock = threading.Lock()
        self._poller: threading.Thread | None = None
        self._stop = threading.Event()

    # -- lifecycle ------------------------------------------------------
    def open(self) -> None:
        super().open()

    def close(self) -> None:
        if self._closed:
            return
        self._stop.set()
        poller = self._poller
        if poller is not None and poller.is_alive() and poller is not threading.current_thread():
            poller.join(timeout=2.0)
        self._poller = None
        super().close()

    # -- queries --------------------------------------------------------
    def list_devices(self) -> Sequence[DeviceInfo]:
        out = []
        for device_id, device in self._devices.items():
            try:
                state = self.get_state(device_id)
            except ProtocolError:
                state = self._states.get(device_id)
            out.append(
                DeviceInfo(
                    device_id=device_id,
                    name=(state.name if state and state.name else device.name) or device_id,
                    available=bool(state and state.available),
                    address=device.address,
                )
            )
        return out

    def get_state(self, device_id: str) -> ThermostatState:
        self._require_device(device_id)
        with self._lock:
            cached = self._states.get(device_id)
        if cached is not None and not self._is_stale(cached):
            return cached
        try:
            return self._read(device_id)
        except DeviceUnreachableError as exc:
            log.debug("get_state(%s) unreachable: %s", device_id, exc)
            if cached is not None:
                return cached.with_updates(available=False)
            return ThermostatState(device_id=device_id, available=False, backend=self.backend_name)

    # -- commands -------------------------------------------------------
    def set_setpoint(self, device_id: str, value: float) -> ThermostatState:
        self._require_open()
        self._require_device(device_id)
        setpoint = normalize_setpoint(value)
        device = self._devices[device_id]
        current = self._read(device_id)  # raises when the device is offline
        current_target = current.target_temp if current.target_temp is not None else setpoint
        delta_steps = int(round((setpoint - current_target) * 10))

        remaining = delta_steps
        while remaining != 0:
            step = max(-MAX_TARGET_STEP, min(MAX_TARGET_STEP, remaining))
            try:
                self._transport.send_command(device, {"TargetStep": str(step)})
            except DeviceUnreachableError:
                raise
            except CommandRejectedError as exc:
                raise CommandRejectedError(
                    f"thermostat {device_id} rejected TargetStep={step}: {exc}", device_id=device_id
                ) from exc
            remaining -= step

        if delta_steps == 0:
            return current

        try:
            verified = self._read(device_id)
        except DeviceUnreachableError:
            # the command was accepted, the confirmation read was not: report what
            # we asked for instead of pretending the device is offline
            return current.with_updates(target_temp=setpoint)

        if verified.target_temp is not None and abs(verified.target_temp - setpoint) > 0.05:
            raise CommandRejectedError(
                f"thermostat {device_id} reported {verified.target_temp} after setting {setpoint}",
                device_id=device_id,
            )
        return verified

    def set_mode(self, device_id: str, mode: Mode | str) -> ThermostatState:
        self._require_open()
        self._require_device(device_id)
        target_mode = normalize_mode(mode)
        device = self._devices[device_id]
        self._transport.send_command(device, {"ThermostatMode": "1" if target_mode is Mode.HEAT else "0"})
        try:
            return self._read(device_id)
        except DeviceUnreachableError:
            with self._lock:
                cached = self._states.get(device_id)
            return (cached or ThermostatState(device_id=device_id, backend=self.backend_name)).with_updates(
                mode=target_mode, heating=False, available=False
            )

    # -- notifications --------------------------------------------------
    def _subscription_started(self, subscription: Subscription) -> None:
        # a subscriber that starts after the backend opened must not wait for the
        # next poll: read once now, then keep the poller running. A subscriber is
        # never handed an exception - a broken or unreachable device becomes an
        # available=False snapshot, the poller retries later.
        for device_id in list(self._devices):
            try:
                subscription._deliver(self._read(device_id))
            except (DeviceUnreachableError, ProtocolError) as exc:
                log.debug("initial read of %s failed: %s", device_id, exc)
                with self._lock:
                    cached = self._states.get(device_id)
                subscription._deliver(
                    (cached or ThermostatState(device_id=device_id, backend=self.backend_name)).with_updates(
                        available=False
                    )
                )
        self._ensure_poller()

    def _subscription_closed(self, subscription: Subscription) -> None:
        super()._subscription_closed(subscription)
        with self._sub_lock:
            remaining = [s for s in self._subscriptions if s.active]
        if not remaining:
            self._stop.set()

    def _ensure_poller(self) -> None:
        if self._poll_interval <= 0:
            return
        if self._poller is not None and self._poller.is_alive():
            return
        self._stop.clear()
        self._poller = threading.Thread(
            target=self._poll_loop, name=f"thermostat-poll-{self.backend_name}", daemon=True
        )
        self._poller.start()

    def _poll_loop(self) -> None:
        while not self._stop.is_set():
            for device_id in list(self._devices):
                try:
                    self._read(device_id)
                except DeviceUnreachableError as exc:
                    log.debug("poll of %s failed: %s", device_id, exc)
                except Exception:  # never let the poller die on an unexpected error
                    log.exception("poll of %s raised", device_id)
            self._stop.wait(self._poll_interval)

    # -- internals ------------------------------------------------------
    def _is_stale(self, state: ThermostatState) -> bool:
        import time

        return (time.time() - state.updated_at) >= self._max_state_age

    def _read(self, device_id: str) -> ThermostatState:
        device = self._devices[device_id]
        try:
            data = self._transport.read_state(device)
        except DeviceUnreachableError:
            offline = None
            with self._lock:
                cached = self._states.get(device_id)
                if cached is not None:
                    self._states[device_id] = cached.with_updates(available=False)
                    if cached.available:
                        # publish the transition, not every failed poll: a subscriber
                        # (``thermostat watch``) must learn that the device went away.
                        # Outside the lock - a subscriber may call get_state().
                        offline = self._states[device_id]
            if offline is not None:
                self._publish_state(offline)
            raise
        state = state_from_api(data, device_id, available=True)
        with self._lock:
            self._states[device_id] = state
        self._publish_state(state)
        return state
