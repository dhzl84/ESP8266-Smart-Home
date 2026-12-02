#  Copyright (c) 2026 dhzl84
#  Distributed under the terms of the GNU General Public License v3.0, see LICENSE in the repository root.
"""The backend agnostic thermostat interface (design section 6.2/6.3).

`ThermostatBackend` is the protocol every adapter implements; `BackendBase` is
the shared machinery (cache, revisions, availability transitions, ordered
subscription delivery) so the adapters only contain transport code.

Semantics every backend satisfies - this is what makes them interchangeable:

1. `get_state` performs **no I/O**: it answers from the cache and reports
   `available=False` for a device that never answered. `refresh` is the call
   that goes and looks now.
2. A device that is offline never raises from `get_state`; a mutation on it
   raises `DeviceOffline` and is not queued.
3. `set_setpoint` clamps to 15.0..25.0 instead of raising (firmware parity) and
   reports `CommandResult.clamped_fields`.
4. `set_mode` with anything that is not heat/off raises `InvalidArgument`.
5. `accepted=True` only when the resulting state was observed.
6. `subscribe` fires `initial` once per device, then `update`/`online`/`offline`/
   `reboot`; callbacks are awaited in order, and a slow callback never blocks
   the transport (it is awaited in its own consumer task).
7. Values are already normalised: enums, floats, `None` - no wire strings.
"""

from __future__ import annotations

import abc
import asyncio
import inspect
import logging
import threading
from typing import Awaitable, Callable, Protocol, Sequence, runtime_checkable

from .errors import DeviceOffline, InvalidArgument, UnknownDevice
from .types import (
    TARGET_TEMP_MAX,
    TARGET_TEMP_MIN,
    CommandResult,
    DeviceInfo,
    Mode,
    StateChange,
    ThermostatState,
    changed_fields,
    clamp_setpoint,
    state_kind,
    utcnow,
)

StateCallback = Callable[[StateChange], Awaitable[None] | None]

log = logging.getLogger(__name__)

#: canonical capability names, a subset of the mutation methods below
CAP_SET_SETPOINT = "set_setpoint"
CAP_SET_MODE = "set_mode"
CAP_SET_HYSTERESIS = "set_hysteresis"
CAP_SET_CALIBRATION = "set_calibration"
CAP_SET_NAME = "set_name"
CAP_SET_OUTSIDE = "set_outside_temperature"
CAP_RESTART = "request_restart"
CAP_UPDATE = "request_firmware_update"
ALL_CAPABILITIES = frozenset(
    {
        CAP_SET_SETPOINT,
        CAP_SET_MODE,
        CAP_SET_HYSTERESIS,
        CAP_SET_CALIBRATION,
        CAP_SET_NAME,
        CAP_SET_OUTSIDE,
        CAP_RESTART,
        CAP_UPDATE,
    }
)


@runtime_checkable
class ThermostatBackend(Protocol):
    """What the application codes against. Nothing transport specific here."""

    async def start(self) -> None: ...
    async def stop(self) -> None: ...

    async def list_devices(self) -> Sequence[DeviceInfo]: ...
    async def get_state(self, device_id: str) -> ThermostatState: ...
    async def refresh(self, device_id: str) -> ThermostatState: ...

    async def set_setpoint(self, device_id: str, celsius: float) -> CommandResult: ...
    async def set_mode(self, device_id: str, mode: Mode) -> CommandResult: ...
    async def set_hysteresis(self, device_id: str, celsius: float) -> CommandResult: ...
    async def set_calibration(
        self, device_id: str, *, factor: int | None = None, offset: float | None = None
    ) -> CommandResult: ...
    async def set_name(self, device_id: str, name: str) -> CommandResult: ...
    async def set_outside_temperature(self, device_id: str, celsius: float | None) -> CommandResult: ...
    async def request_restart(self, device_id: str) -> CommandResult: ...
    async def request_firmware_update(self, device_id: str) -> CommandResult: ...

    def subscribe(self, callback: StateCallback) -> "Subscription": ...


class Subscription:
    """Handle of a subscription; a context manager with `close()`.

    Delivery is ordered per subscription: the transport hands changes to a queue
    from whatever thread it runs on, one consumer task awaits the callback, so a
    slow callback slows its own subscription only.
    """

    def __init__(self, backend: "BackendBase", callback: StateCallback, loop: asyncio.AbstractEventLoop) -> None:
        self._backend = backend
        self._callback = callback
        self._loop = loop
        self._queue: asyncio.Queue[StateChange] = asyncio.Queue()
        self._task: asyncio.Task[None] | None = None
        self._active = False
        self._closed = False

    # -- public ---------------------------------------------------------
    @property
    def active(self) -> bool:
        return self._active and not self._closed

    def start(self) -> "Subscription":
        if self._closed:
            raise RuntimeError("subscription is closed")
        if not self._active:
            self._active = True
            self._task = self._loop.create_task(self._consume())
            self._backend._subscription_started(self)
        return self

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._active = False
        task, self._task = self._task, None
        if task is not None:
            try:
                self._loop.call_soon_threadsafe(task.cancel)
            except RuntimeError:  # loop already closed
                pass
        self._backend._subscription_closed(self)

    def __enter__(self) -> "Subscription":
        return self.start()

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # -- internal -------------------------------------------------------
    def _deliver(self, change: StateChange) -> None:
        """Thread safe: callable from the paho thread or the poller thread."""
        if not self.active:
            return
        try:
            self._loop.call_soon_threadsafe(self._queue.put_nowait, change)
        except RuntimeError:  # loop closed: nobody is listening any more
            pass

    async def _consume(self) -> None:
        while True:
            change = await self._queue.get()
            try:
                result = self._callback(change)
                if inspect.isawaitable(result):
                    await result
            except asyncio.CancelledError:
                raise
            except Exception:  # a broken subscriber must not kill the consumer
                log.exception("subscriber raised, change dropped")


class BackendBase(abc.ABC):
    """Shared cache/revision/subscription machinery for the adapters."""

    #: value of ``THERMOSTAT_BACKEND`` that selects this adapter
    backend_name: str = "unknown"
    #: mutation methods this transport/firmware combination can carry
    capabilities: frozenset[str] = frozenset()

    def __init__(self, device_ids: Sequence[str]) -> None:
        self._device_ids: tuple[str, ...] = tuple(device_ids)
        self._cache: dict[str, ThermostatState] = {}
        self._subscriptions: list[Subscription] = []
        self._lock = threading.RLock()
        self._sub_lock = threading.Lock()
        self._started = False
        self._stopped = False

    # -- lifecycle ------------------------------------------------------
    @abc.abstractmethod
    async def start(self) -> None:
        """Bring the transport up; idempotent."""

    @abc.abstractmethod
    async def stop(self) -> None:
        """Release every resource; idempotent, never raises."""

    async def __aenter__(self) -> "BackendBase":
        await self.start()
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.stop()

    # -- queries --------------------------------------------------------
    @abc.abstractmethod
    async def list_devices(self) -> Sequence[DeviceInfo]:
        """Inventory entries; a device that never answered is still listed."""

    async def get_state(self, device_id: str) -> ThermostatState:
        """Last known snapshot, no I/O (design 6.3.1)."""
        self._require_device(device_id)
        with self._lock:
            state = self._cache.get(device_id)
        if state is None:
            return ThermostatState(
                device_id=device_id,
                source=self.backend_name,
                available=False,
                last_seen=utcnow(),
            )
        return state

    async def refresh(self, device_id: str) -> ThermostatState:
        """Default: the transport cannot pull, so a cache read is the answer."""
        return await self.get_state(device_id)

    # -- commands -------------------------------------------------------
    @abc.abstractmethod
    async def set_setpoint(self, device_id: str, celsius: float) -> CommandResult: ...

    @abc.abstractmethod
    async def set_mode(self, device_id: str, mode: Mode) -> CommandResult: ...

    async def set_hysteresis(self, device_id: str, celsius: float) -> CommandResult:
        raise self._unsupported("set_hysteresis")

    async def set_calibration(
        self, device_id: str, *, factor: int | None = None, offset: float | None = None
    ) -> CommandResult:
        raise self._unsupported("set_calibration")

    async def set_name(self, device_id: str, name: str) -> CommandResult:
        raise self._unsupported("set_name")

    async def set_outside_temperature(self, device_id: str, celsius: float | None) -> CommandResult:
        raise self._unsupported("set_outside_temperature")

    async def request_restart(self, device_id: str) -> CommandResult:
        raise self._unsupported("request_restart")

    async def request_firmware_update(self, device_id: str) -> CommandResult:
        raise self._unsupported("request_firmware_update")

    def _unsupported(self, method: str):
        from .errors import UnsupportedCommand

        return UnsupportedCommand(
            f"{self.backend_name} backend cannot {method}: this transport/firmware "
            f"combination has no equivalent (capabilities: {sorted(self.capabilities)})"
        )

    # -- change notifications -------------------------------------------
    def subscribe(self, callback: StateCallback) -> Subscription:
        loop = asyncio.get_running_loop()
        subscription = Subscription(self, callback, loop)
        with self._sub_lock:
            self._subscriptions.append(subscription)
        return subscription

    def _subscription_started(self, subscription: Subscription) -> None:
        """Replay the cache so a late subscriber sees the known devices."""
        with self._lock:
            states = list(self._cache.values())
        for state in states:
            subscription._deliver(StateChange(previous=None, current=state, changed=frozenset(), kind="initial"))

    def _subscription_closed(self, subscription: Subscription) -> None:
        with self._sub_lock:
            if subscription in self._subscriptions:
                self._subscriptions.remove(subscription)

    # -- helpers for the adapters ---------------------------------------
    def _known_device_ids(self) -> tuple[str, ...]:
        return self._device_ids

    def _require_device(self, device_id: str) -> str:
        if self._device_ids and device_id not in self._device_ids:
            raise UnknownDevice(f"unknown thermostat {device_id!r}", device_id=device_id)
        return device_id

    def _require_online(self, device_id: str) -> ThermostatState:
        state = self._cache.get(device_id)
        if state is None or not state.available:
            raise DeviceOffline(
                f"thermostat {device_id} is offline, command refused (never queued)",
                device_id=device_id,
            )
        return state

    def _validate_setpoint(self, celsius: object) -> tuple[float, tuple[str, ...]]:
        """Clamp + validate per design 6.3.3; returns (value, clamped_fields)."""
        if isinstance(celsius, bool) or not isinstance(celsius, (int, float)):
            raise InvalidArgument(f"setpoint must be a number in degC, got {celsius!r}")
        try:
            value, clamped = clamp_setpoint(float(celsius))
        except ValueError as exc:
            raise InvalidArgument(str(exc)) from exc
        return value, (("target_c",) if clamped else ())

    @staticmethod
    def _validate_mode(mode: object) -> Mode:
        try:
            return Mode.parse(mode)
        except ValueError as exc:
            raise InvalidArgument(str(exc)) from exc

    def _store(self, state: ThermostatState) -> ThermostatState:
        """Put a fresh snapshot into the cache and notify subscribers."""
        with self._lock:
            previous = self._cache.get(state.device_id)
            revision = (previous.revision if previous else 0) + 1
            stored = state.with_updates(revision=revision, last_seen=state.last_seen or utcnow())
            self._cache[state.device_id] = stored
        change = StateChange(
            previous=previous,
            current=stored,
            changed=changed_fields(previous, stored),
            kind=state_kind(previous, stored),
        )
        if change.kind == "initial" or change.changed or change.kind in ("online", "offline", "reboot"):
            with self._sub_lock:
                subscriptions = list(self._subscriptions)
            for subscription in subscriptions:
                subscription._deliver(change)
        return stored

    def _mark_offline(self, device_id: str) -> ThermostatState:
        """Availability transition to offline, keeping the last known values."""
        with self._lock:
            state = self._cache.get(device_id)
        if state is None:
            state = ThermostatState(device_id=device_id, source=self.backend_name, available=False)
        elif not state.available:
            return state
        else:
            state = state.with_updates(available=False)
        return self._store(state)

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<{type(self).__name__} backend={self.backend_name!r} devices={list(self._device_ids)!r}>"
