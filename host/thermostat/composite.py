#  Copyright (c) 2026 dhzl84
#  Distributed under the terms of the GNU General Public License v3.0, see LICENSE in the repository root.
"""Router for `THERMOSTAT_BACKEND=both` and for a staged per-device rollout.

Design section 7.1/7.3: `both` starts the MQTT backend (writes) and the native
backend in *shadow* mode - it polls, caches and logs state divergence, but never
writes, so a misconfigured token can never fight the broker for the relay.

The same router serves a mixed inventory (`devices[].backend`), which is how a
cutover per device works: each device is routed to the backend its config names,
and the call site still only sees `ThermostatBackend`.
"""

from __future__ import annotations

import logging
from typing import Sequence

from .backend import BackendBase, Subscription, StateCallback
from .errors import DeviceOffline, DeviceError, UnknownDevice
from .types import CommandResult, DeviceInfo, Mode, StateChange, ThermostatState

log = logging.getLogger(__name__)


class CompositeBackend(BackendBase):
    """Routes every call to the backend configured for that device."""

    backend_name = "both"

    def __init__(
        self,
        routes: dict[str, BackendBase],
        *,
        read_only: frozenset[str] = frozenset(),
        shadows: Sequence[BackendBase] = (),
        name: str = "both",
    ) -> None:
        device_ids = list(routes)
        super().__init__(device_ids)
        self.backend_name = name
        self._routes = dict(routes)
        self._read_only = read_only  # backend_name values that must not write
        self._shadows = list(shadows)
        self._subscriptions_map: dict[Subscription, list[Subscription]] = {}

    # -- helpers --------------------------------------------------------
    def _backend_for(self, device_id: str) -> BackendBase:
        backend = self._routes.get(device_id)
        if backend is None:
            raise UnknownDevice(f"unknown thermostat {device_id!r}", device_id=device_id)
        return backend

    def _guarded(self, device_id: str, action: str) -> BackendBase:
        backend = self._backend_for(device_id)
        if backend.backend_name in self._read_only:
            raise DeviceError(
                f"{backend.backend_name} backend is read-only in shadow mode; {action} was not sent",
                device_id=device_id,
            )
        return backend

    # -- lifecycle ------------------------------------------------------
    async def start(self) -> None:
        if self._started:
            return
        started: list[BackendBase] = []
        try:
            for backend in self._unique_backends():
                await backend.start()
                started.append(backend)
        except Exception:
            for backend in started:
                await backend.stop()
            raise
        self._started = True

    async def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        for backend in self._unique_backends():
            try:
                await backend.stop()
            except Exception:  # noqa: BLE001
                log.debug("stopping %s raised", backend, exc_info=True)

    def _unique_backends(self) -> list[BackendBase]:
        seen: dict[int, BackendBase] = {}
        for backend in list(self._routes.values()) + self._shadows:
            seen.setdefault(id(backend), backend)
        return list(seen.values())

    # -- queries --------------------------------------------------------
    async def list_devices(self) -> Sequence[DeviceInfo]:
        entries: list[DeviceInfo] = []
        for backend in self._unique_backends():
            entries.extend(await backend.list_devices())
        return entries

    async def get_state(self, device_id: str) -> ThermostatState:
        state = await self._backend_for(device_id).get_state(device_id)
        self._compare(device_id, state)
        return state

    async def refresh(self, device_id: str) -> ThermostatState:
        return await self._backend_for(device_id).refresh(device_id)

    # -- commands -------------------------------------------------------
    async def set_setpoint(self, device_id: str, celsius: float) -> CommandResult:
        return await self._guarded(device_id, "set_setpoint").set_setpoint(device_id, celsius)

    async def set_mode(self, device_id: str, mode: Mode) -> CommandResult:
        return await self._guarded(device_id, "set_mode").set_mode(device_id, mode)

    async def set_hysteresis(self, device_id: str, celsius: float) -> CommandResult:
        return await self._guarded(device_id, "set_hysteresis").set_hysteresis(device_id, celsius)

    async def set_calibration(self, device_id: str, *, factor=None, offset=None) -> CommandResult:
        return await self._guarded(device_id, "set_calibration").set_calibration(
            device_id, factor=factor, offset=offset
        )

    async def set_name(self, device_id: str, name: str) -> CommandResult:
        return await self._guarded(device_id, "set_name").set_name(device_id, name)

    async def set_outside_temperature(self, device_id: str, celsius: float | None) -> CommandResult:
        return await self._guarded(device_id, "set_outside_temperature").set_outside_temperature(
            device_id, celsius
        )

    async def request_restart(self, device_id: str) -> CommandResult:
        return await self._guarded(device_id, "request_restart").request_restart(device_id)

    async def request_firmware_update(self, device_id: str) -> CommandResult:
        return await self._guarded(device_id, "request_firmware_update").request_firmware_update(device_id)

    # -- notifications --------------------------------------------------
    def subscribe(self, callback: StateCallback) -> Subscription:
        subscription = super().subscribe(callback)
        for backend in self._unique_backends():
            inner = backend.subscribe(callback)

            def close_inner(inner=inner) -> None:
                inner.close()

            self._subscriptions_map.setdefault(subscription, []).append(inner)
        return subscription

    def _subscription_started(self, subscription: Subscription) -> None:
        for inner in self._subscriptions_map.get(subscription, ()):
            if not inner.active:
                inner.start()

    def _subscription_closed(self, subscription: Subscription) -> None:
        for inner in self._subscriptions_map.pop(subscription, ()):
            inner.close()
        super()._subscription_closed(subscription)

    # -- shadow comparison ----------------------------------------------
    def _compare(self, device_id: str, reference: ThermostatState) -> None:
        for backend in self._shadows:
            with backend._lock:  # noqa: SLF001 - same package, cache read
                other = backend._cache.get(device_id)  # noqa: SLF001
            if other is None or not other.available:
                continue
            for field in ("mode", "target_c", "current_c", "humidity_pct", "sensor"):
                left, right = getattr(reference, field), getattr(other, field)
                if left != right:
                    log.warning(
                        "state_divergence device=%s field=%s %s=%r native=%r",
                        device_id,
                        field,
                        reference.source,
                        left,
                        right,
                    )


def route_devices(
    routes: dict[str, BackendBase], read_only: frozenset[str] = frozenset(), shadows: Sequence[BackendBase] = ()
) -> CompositeBackend:
    return CompositeBackend(routes, read_only=read_only, shadows=shadows)
