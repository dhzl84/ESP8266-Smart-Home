#  Copyright (c) 2026 dhzl84
#  Distributed under the terms of the GNU General Public License v3.0, see LICENSE in the repository root.
"""Native adapter: the device's own HTTP server, no broker in between.

The wire work lives in the sibling package `native/thermostat_native` (built by
the native transport task): `EspHttpThermostat` speaks `GET /api/state` and
`POST /` with `TargetStep`/`ThermostatMode`, `ThermostatClient` turns the
relative wire format into verified absolute commands, and `StatePoller` keeps a
snapshot fresh with backoff and an explicit online/offline verdict.

This module only maps that client onto the backend agnostic interface:

* values: `thermostat_native.ThermostatState` -> `thermostat.ThermostatState`
* availability: `PollSnapshot.online` -> `available`
* errors: `thermostat_native` exceptions -> the interface's typed errors
* async: the client is blocking (stdlib urllib), so every call runs in a worker
  thread via `asyncio.to_thread`; the poller's thread publishes into the asyncio
  loop with `call_soon_threadsafe`

Capabilities: the current firmware exposes state, setpoint (relative), mode and
restart. Hysteresis, calibration, name, outside temperature and firmware update
have no HTTP endpoint yet - design section 5.6 defines `/api/v1/*` for them, and
the firmware addition is a separate task. Those calls raise
`UnsupportedCommand` instead of pretending; the MQTT adapter has the topics and
supports all of them today.
"""

from __future__ import annotations

import asyncio
import logging
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Sequence

from .backend import (
    CAP_RESTART,
    CAP_SET_MODE,
    CAP_SET_SETPOINT,
    BackendBase,
    Subscription,
)
from .errors import (
    AuthRejected,
    CommandTimeout,
    DeviceError,
    DeviceOffline,
    DeviceUnreachable,
    InvalidArgument,
    ProtocolError,
)
from .types import (
    CommandResult,
    DeviceInfo,
    Mode,
    RelayState,
    SensorStatus,
    ThermostatState,
    quantize_temperature,
    utcnow,
)

log = logging.getLogger(__name__)


def _import_native() -> Any:
    """Import the sibling native client, adding <repo>/native to sys.path if needed."""
    try:
        import thermostat_native  # type: ignore[import-not-found]
    except ImportError:
        native_root = Path(__file__).resolve().parents[2] / "native"
        if not (native_root / "thermostat_native").is_dir():
            raise
        sys.path.insert(0, str(native_root))
        import thermostat_native  # type: ignore[import-not-found,no-redef]

    return thermostat_native


DEFAULT_POLL_INTERVAL = 10.0
DEFAULT_OFFLINE_AFTER = 3
DEFAULT_HTTP_TIMEOUT = 3.0
DEFAULT_RETRIES = 2


@dataclass(frozen=True)
class NativeDevice:
    """One thermostat reachable over its own HTTP server."""

    device_id: str
    host: str
    port: int = 80
    name: str | None = None
    token: str | None = None
    scheme: str = "http"

    @property
    def address(self) -> str:
        if self.port in (80, 443) or ":" in self.host:
            return self.host
        return f"{self.host}:{self.port}"


def state_from_native(state: Any, device_id: str, *, available: bool, name: str = "") -> ThermostatState:
    """Map `thermostat_native.ThermostatState` onto the interface snapshot."""
    relay = RelayState.OFF
    if state.relay is not None:
        relay = RelayState.HEATING if state.relay else RelayState.OFF
    return ThermostatState(
        device_id=device_id,
        name=name,
        mode=Mode.parse(state.mode),
        relay=relay,
        target_c=quantize_temperature(state.target_c) or 0.0,
        current_c=quantize_temperature(state.current_c),
        humidity_pct=quantize_temperature(state.humidity),
        sensor=SensorStatus.ERROR if state.sensor_error else SensorStatus.OK,
        rssi=state.rssi,
        outside_c=None,  # /api/state does not carry it
        source="native",
        available=available,
        last_seen=utcnow(),
    )


class NativeThermostatBackend(BackendBase):
    """Thermostat backend over the devices' HTTP API, without a broker."""

    backend_name = "native"
    capabilities = frozenset({CAP_SET_SETPOINT, CAP_SET_MODE, CAP_RESTART})

    def __init__(
        self,
        devices: Sequence[NativeDevice],
        *,
        poll_interval: float = DEFAULT_POLL_INTERVAL,
        offline_after: int = DEFAULT_OFFLINE_AFTER,
        timeout: float = DEFAULT_HTTP_TIMEOUT,
        retries: int = DEFAULT_RETRIES,
        confirm_timeout: float = 5.0,
        client_factory: Callable[[NativeDevice], Any] | None = None,
        poller_factory: Callable[..., Any] | None = None,
    ) -> None:
        parsed = list(devices)
        super().__init__([d.device_id for d in parsed])
        self._devices = {d.device_id: d for d in parsed}
        self._poll_interval = poll_interval
        self._offline_after = offline_after
        self._timeout = timeout
        self._retries = retries
        self._confirm_timeout = confirm_timeout
        self._client_factory = client_factory or self._build_client
        self._poller_factory = poller_factory
        self._clients: dict[str, Any] = {}
        self._pollers: dict[str, Any] = {}
        self._loop: asyncio.AbstractEventLoop | None = None

    # -- lifecycle ------------------------------------------------------
    async def start(self) -> None:
        if self._started:
            return
        self._loop = asyncio.get_running_loop()
        native = _import_native()
        for device_id, device in self._devices.items():
            client = self._client_factory(device)
            self._clients[device_id] = client
            # first read: synchronously, so get_state() has an answer right away
            try:
                state = await asyncio.to_thread(client.get_state)
                self._store(
                    state_from_native(state, device_id, available=True, name=device.name or device_id)
                )
            except Exception as exc:  # noqa: BLE001 - a dead device must not stop start()
                log.warning("initial read of %s failed: %s", device_id, exc)
                self._mark_offline(device_id)
            if self._poll_interval > 0:
                poller_cls = self._poller_factory or native.StatePoller
                poller = poller_cls(
                    client,
                    interval=self._poll_interval,
                    offline_after=self._offline_after,
                    on_update=self._make_poller_callback(device_id, device),
                )
                self._pollers[device_id] = poller
                poller.start()
        self._started = True

    async def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        for device_id, poller in self._pollers.items():
            try:
                await asyncio.to_thread(poller.stop)
            except Exception:  # noqa: BLE001 - shutdown must never raise
                log.debug("stopping the poller of %s raised", device_id, exc_info=True)
        self._pollers.clear()
        with self._sub_lock:
            subscriptions = list(self._subscriptions)
            self._subscriptions.clear()
        for subscription in subscriptions:
            subscription.close()

    # -- queries --------------------------------------------------------
    async def list_devices(self) -> Sequence[DeviceInfo]:
        with self._lock:
            states = dict(self._cache)
        entries = []
        for device_id, device in self._devices.items():
            state = states.get(device_id)
            entries.append(
                DeviceInfo(
                    device_id=device_id,
                    name=(state.name if state and state.name else device.name) or device_id,
                    host=device.address,
                    firmware=(state.firmware if state else "") or "",
                    backend=self.backend_name,
                    capabilities=self.capabilities,
                )
            )
        return entries

    async def refresh(self, device_id: str) -> ThermostatState:
        """Go and look now (design 6.3.2) - the one call that may do I/O."""
        self._require_device(device_id)
        client = self._client(device_id)
        device = self._devices[device_id]
        try:
            state = await asyncio.to_thread(client.get_state)
        except Exception as exc:  # noqa: BLE001 - translated below
            self._mark_offline(device_id)
            raise self._translate(exc, device_id) from exc
        return self._store(state_from_native(state, device_id, available=True, name=device.name or device_id))

    # -- commands -------------------------------------------------------
    async def set_setpoint(self, device_id: str, celsius: float) -> CommandResult:
        self._require_device(device_id)
        value, clamped_fields = self._validate_setpoint(celsius)
        await self._require_online_async(device_id)
        client = self._client(device_id)
        started = time.monotonic()
        try:
            state = await asyncio.to_thread(client.set_setpoint, value)
        except Exception as exc:  # noqa: BLE001 - translated below
            raise self._translate(exc, device_id) from exc
        device = self._devices[device_id]
        stored = self._store(state_from_native(state, device_id, available=True, name=device.name or device_id))
        return CommandResult(
            accepted=True,
            state=stored,
            requested={"target_c": value},
            latency_ms=int((time.monotonic() - started) * 1000),
            clamped_fields=clamped_fields,
        )

    async def set_mode(self, device_id: str, mode: Mode) -> CommandResult:
        self._require_device(device_id)
        wanted = self._validate_mode(mode)
        await self._require_online_async(device_id)
        client = self._client(device_id)
        started = time.monotonic()
        try:
            state = await asyncio.to_thread(client.set_mode, wanted)
        except Exception as exc:  # noqa: BLE001 - translated below
            raise self._translate(exc, device_id) from exc
        device = self._devices[device_id]
        stored = self._store(state_from_native(state, device_id, available=True, name=device.name or device_id))
        return CommandResult(
            accepted=True,
            state=stored,
            requested={"mode": wanted.value},
            latency_ms=int((time.monotonic() - started) * 1000),
        )

    async def request_restart(self, device_id: str) -> CommandResult:
        self._require_device(device_id)
        await self._require_online_async(device_id)
        client = self._client(device_id)
        try:
            await asyncio.to_thread(client.restart)
        except Exception as exc:  # noqa: BLE001 - translated below
            raise self._translate(exc, device_id) from exc
        return CommandResult(accepted=True, state=None, requested={"restart": True}, deferred=True)

    # -- notifications --------------------------------------------------
    def _subscription_started(self, subscription: Subscription) -> None:
        super()._subscription_started(subscription)

    # -- internals ------------------------------------------------------
    def _build_client(self, device: NativeDevice) -> Any:
        native = _import_native()
        http_device = native.EspHttpThermostat(
            device.host,
            port=device.port,
            scheme=device.scheme,
            timeout=self._timeout,
            retries=self._retries,
            token=device.token,
        )
        return native.ThermostatClient(http_device)

    def _client(self, device_id: str) -> Any:
        client = self._clients.get(device_id)
        if client is None:
            client = self._client_factory(self._devices[device_id])
            self._clients[device_id] = client
        return client

    def _make_poller_callback(self, device_id: str, device: NativeDevice) -> Callable[[Any], None]:
        def on_update(snapshot: Any) -> None:
            loop = self._loop
            if loop is None or loop.is_closed():
                return
            try:
                loop.call_soon_threadsafe(self._apply_snapshot, device_id, device, snapshot)
            except RuntimeError:  # loop closed between the check and the call
                pass

        return on_update

    def _apply_snapshot(self, device_id: str, device: NativeDevice, snapshot: Any) -> None:
        if snapshot.state is not None:
            self._store(
                state_from_native(
                    snapshot.state, device_id, available=bool(snapshot.online), name=device.name or device_id
                )
            )
        else:
            self._mark_offline(device_id)

    async def _require_online_async(self, device_id: str) -> ThermostatState:
        state = await self.get_state(device_id)
        if not state.available:
            raise DeviceOffline(
                f"thermostat {device_id} is offline, command refused (never queued)", device_id=device_id
            )
        return state

    @staticmethod
    def _translate(exc: Exception, device_id: str) -> Exception:
        """Map thermostat_native exceptions onto the interface's typed errors."""
        name = type(exc).__name__
        mapping = {
            "DeviceUnreachable": DeviceUnreachable,
            "ThermostatTimeout": CommandTimeout,
            "AuthRejected": AuthRejected,
            "ProtocolError": ProtocolError,
            "MalformedPayload": ProtocolError,
            "DeviceBusy": ProtocolError,
            "DeviceRejected": DeviceError,
            "SetpointOutOfRange": InvalidArgument,
            "UnsupportedCommand": DeviceError,
        }
        target = mapping.get(name)
        if target is None:
            return DeviceError(f"{name}: {exc}", device_id=device_id)
        return target(str(exc), device_id=device_id)
