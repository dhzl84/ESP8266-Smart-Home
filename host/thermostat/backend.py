#  Copyright (c) 2026 dhzl84
#  Distributed under the terms of the MIT license, see LICENSE in the repository root.
"""The backend agnostic thermostat interface.

Everything above this module - a Home Assistant bridge, a dashboard, a cron
script - talks to :class:`ThermostatBackend` only. It never imports paho, never
builds a topic, never knows a URL. Which transport is underneath is decided once,
in :mod:`thermostat.factory`, from ``THERMOSTAT_BACKEND``.

Contract (identical for every implementation, enforced by
tests/test_contract.py, which runs the same suite against each adapter):

``open()``
    Make the backend usable: connect the broker / start the poller. Idempotent.
``close()``
    Release every resource. Idempotent. Commands after ``close()`` raise
    :class:`~thermostat.errors.DeviceUnreachableError`.
``list_devices()``
    The configured thermostats with their current reachability.
``get_state(device_id)``
    The last known snapshot. A device that is offline (or was never seen)
    returns a snapshot with ``available=False`` instead of raising - an offline
    thermostat is a state, not an error.
``set_setpoint(device_id, value)``
    Set the target temperature in degC, rounded to 0.1 and clamped to
    15.0..25.0 (the firmware range). Returns the snapshot the backend knows
    right after the command.
``set_mode(device_id, mode)``
    Switch between heat and off. Same return value as ``set_setpoint``.
``subscribe(callback)``
    Push every state change to ``callback(ThermostatState)``. Returns a
    :class:`Subscription`; use it as a context manager or ``close()`` it.

A command for a device that is known to be offline raises
:class:`~thermostat.errors.DeviceUnreachableError` - both backends refuse to
publish into the void, so callers see the same failure no matter the transport.
"""

from __future__ import annotations

import abc
import logging
import threading
from typing import Callable, Iterable, Sequence

from .errors import DeviceUnreachableError, UnknownDeviceError
from .types import DeviceInfo, Mode, ThermostatState, clamp_setpoint

StateCallback = Callable[[ThermostatState], None]

log = logging.getLogger(__name__)


class Subscription:
    """Handle of a subscription; also a context manager.

    The backend only starts pushing once :meth:`start` ran, so a subscriber can
    register before ``backend.open()``. Reserved for adapters: the callback is
    invoked from the transport's thread (MQTT network loop / poller thread).
    """

    def __init__(self, backend: "ThermostatBackend", callback: StateCallback) -> None:
        self._backend = backend
        self._callback = callback
        self._lock = threading.Lock()
        self._active = False
        self._closed = False

    # -- public ---------------------------------------------------------
    @property
    def active(self) -> bool:
        with self._lock:
            return self._active and not self._closed

    def start(self) -> "Subscription":
        notify = False
        with self._lock:
            if self._closed:
                raise RuntimeError("subscription is closed")
            if not self._active:
                self._active = True
                notify = True
        if notify:
            # outside the lock: the hook may deliver synchronously through _deliver()
            self._backend._subscription_started(self)
        return self

    def pause(self) -> None:
        with self._lock:
            self._active = False

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._active = False
        self._backend._subscription_closed(self)

    def __enter__(self) -> "Subscription":
        return self.start()

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # -- internal -------------------------------------------------------
    def _deliver(self, state: ThermostatState) -> None:
        if not self.active:
            return
        try:
            self._callback(state)
        except Exception:  # a broken subscriber must not kill the transport thread
            log.exception("subscriber raised, state dropped")


class ThermostatBackend(abc.ABC):
    """Backend agnostic view of the thermostats.

    Subclasses implement the transport specific part and must not add public
    methods: call sites are supposed to compile against this class only.
    """

    #: value of ``THERMOSTAT_BACKEND`` that selects this adapter
    backend_name: str = "unknown"

    def __init__(self, device_ids: Iterable[str] | None = None) -> None:
        self._device_ids: tuple[str, ...] = tuple(device_ids or ())
        self._subscriptions: list[Subscription] = []
        self._sub_lock = threading.Lock()
        self._opened = False
        self._closed = False

    # -- lifecycle ------------------------------------------------------
    def open(self) -> None:
        if self._closed:
            raise RuntimeError(f"{type(self).__name__} is closed")
        self._opened = True

    def close(self) -> None:
        with self._sub_lock:
            subscriptions = list(self._subscriptions)
            self._subscriptions.clear()
        for subscription in subscriptions:
            subscription.close()
        self._closed = True
        self._opened = False

    @property
    def is_open(self) -> bool:
        return self._opened and not self._closed

    def __enter__(self) -> "ThermostatBackend":
        self.open()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # -- queries --------------------------------------------------------
    @abc.abstractmethod
    def list_devices(self) -> Sequence[DeviceInfo]:
        """Configured thermostats with their current reachability."""

    @abc.abstractmethod
    def get_state(self, device_id: str) -> ThermostatState:
        """Last known snapshot; ``available=False`` when the device is offline."""

    # -- commands -------------------------------------------------------
    @abc.abstractmethod
    def set_setpoint(self, device_id: str, value: float) -> ThermostatState:
        """Set the target temperature in degC (rounded to 0.1, clamped)."""

    @abc.abstractmethod
    def set_mode(self, device_id: str, mode: Mode | str) -> ThermostatState:
        """Switch the heating mode."""

    # -- change notifications -------------------------------------------
    def subscribe(self, callback: StateCallback) -> Subscription:
        subscription = Subscription(self, callback)
        with self._sub_lock:
            if self._closed:
                raise RuntimeError(f"{type(self).__name__} is closed")
            self._subscriptions.append(subscription)
        return subscription

    # -- hooks used by Subscription -------------------------------------
    def _subscription_started(self, subscription: Subscription) -> None:
        """Called when a subscriber starts; adapters push the current cache."""

    def _subscription_closed(self, subscription: Subscription) -> None:
        with self._sub_lock:
            if subscription in self._subscriptions:
                self._subscriptions.remove(subscription)

    # -- helpers for subclasses -----------------------------------------
    def _known_device_ids(self) -> tuple[str, ...]:
        return self._device_ids

    def _require_device(self, device_id: str) -> str:
        if self._device_ids and device_id not in self._device_ids:
            raise UnknownDeviceError(f"unknown thermostat: {device_id}", device_id=device_id)
        return device_id

    def _require_open(self) -> None:
        """A command needs a live backend; a query may still answer from the cache."""
        if self._closed or not self._opened:
            raise DeviceUnreachableError("thermostat backend is not open, command not sent")

    def _publish_state(self, state: ThermostatState) -> None:
        with self._sub_lock:
            subscriptions = [s for s in self._subscriptions if s.active]
        for subscription in subscriptions:
            subscription._deliver(state)

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<{type(self).__name__} backend={self.backend_name!r} devices={list(self._device_ids)!r}>"


def normalize_mode(mode: Mode | str) -> Mode:
    """Accept a Mode or its wire string, reject anything else with a clear error."""
    try:
        return Mode.parse(mode)
    except ValueError as exc:
        raise ValueError(f"mode must be 'heat' or 'off', got {mode!r}") from exc


def normalize_setpoint(value: float) -> float:
    """Interface level validation, identical for both adapters."""
    try:
        return clamp_setpoint(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"setpoint must be a number, got {value!r}") from exc
