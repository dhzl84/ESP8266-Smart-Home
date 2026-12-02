"""Background freshness: keep a thermostat's state current without MQTT.

MQTT gave the old path a push channel: the firmware published every
``mqtt_publish_cycle`` minutes (default 5, ``src/spiffs.cpp:104``).  The native
path has no push, so this module polls ``GET /api/state`` on a fixed interval
with jitter, backs off while the device is unreachable and turns the failures
into an explicit ``online`` flag instead of an exception in a thread.

Two properties matter for the callers:

* **Nothing escapes the thread.**  ``poll_once()`` catches every
  ``ThermostatError``, records it in the snapshot, and only flips ``online`` to
  False after ``offline_after`` consecutive failures - a single dropped packet
  on a WiFi thermostat is normal and must not raise an alarm.
* **Intervals are jittered.**  ``interval`` is multiplied by
  ``1 +/- jitter``; with ten thermostats polling every 30 s, unjittered polls
  would hit the device fleet in lockstep and produce identical load spikes.

Failure backoff is exponential (``interval * 2**failures``) capped at
``max_backoff``, so a thermostat that is off overnight costs one request per
five minutes, not one per 30 s.
"""

from __future__ import annotations

import random
import threading
import time
from dataclasses import dataclass
from typing import Callable, List, Optional

from .client import ThermostatClient
from .errors import ThermostatError
from .state import ThermostatState

__all__ = ["StatePoller", "PollSnapshot", "DEFAULT_INTERVAL"]

#: 30 s: ten times fresher than the firmware's default 5 min MQTT cycle, and
#: negligible for a LAN device that serves one request at a time.
DEFAULT_INTERVAL = 30.0
DEFAULT_JITTER = 0.15
DEFAULT_MAX_BACKOFF = 300.0
DEFAULT_OFFLINE_AFTER = 3


@dataclass(frozen=True)
class PollSnapshot:
    """What the poller knows right now.  Immutable, safe to hand to callbacks."""

    state: Optional[ThermostatState] = None
    online: bool = False
    failures: int = 0
    last_error: Optional[ThermostatError] = None
    last_success_at: Optional[float] = None
    running: bool = False

    def as_dict(self) -> dict:
        return {
            "state": self.state.as_dict() if self.state is not None else None,
            "online": self.online,
            "failures": self.failures,
            "last_error": self.last_error.as_dict() if self.last_error is not None else None,
            "last_success_at": self.last_success_at,
            "running": self.running,
        }


class StatePoller:
    """Polls one client and keeps ``state``/``online`` fresh in the background."""

    def __init__(
        self,
        client: ThermostatClient,
        *,
        interval: float = DEFAULT_INTERVAL,
        jitter: float = DEFAULT_JITTER,
        max_backoff: float = DEFAULT_MAX_BACKOFF,
        offline_after: int = DEFAULT_OFFLINE_AFTER,
        on_update: Optional[Callable[[PollSnapshot], None]] = None,
        clock: Callable[[], float] = time.monotonic,
        rng: Optional[random.Random] = None,
        name: str = "thermostat-poller",
    ) -> None:
        if interval <= 0:
            raise ValueError("interval must be positive")
        self.client = client
        self.interval = float(interval)
        self.jitter = max(0.0, min(1.0, float(jitter)))
        self.max_backoff = max(self.interval, float(max_backoff))
        self.offline_after = max(1, int(offline_after))
        self._clock = clock
        self._rng = rng or random.Random()

        self._lock = threading.RLock()
        self._updated = threading.Condition(self._lock)
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._listeners: List[Callable[[PollSnapshot], None]] = []
        if on_update is not None:
            self._listeners.append(on_update)

        self._state: Optional[ThermostatState] = None
        self._failures = 0
        self._last_error: Optional[ThermostatError] = None
        self._last_success_at: Optional[float] = None
        self._updates = 0
        self._name = name

    # ------------------------------------------------------------------ status
    @property
    def latest(self) -> Optional[ThermostatState]:
        """Most recent successful snapshot (``None`` before the first success)."""
        with self._lock:
            return self._state

    @property
    def online(self) -> bool:
        with self._lock:
            return self._state is not None and self._failures < self.offline_after

    @property
    def running(self) -> bool:
        thread = self._thread
        return thread is not None and thread.is_alive()

    def snapshot(self) -> PollSnapshot:
        with self._lock:
            return self._snapshot_locked()

    def _snapshot_locked(self) -> PollSnapshot:
        online = self._state is not None and self._failures < self.offline_after
        state = self._state
        if state is not None and not online:
            state = state.with_online(False)
        elif state is not None:
            state = state.with_online(True)
        return PollSnapshot(
            state=state,
            online=online,
            failures=self._failures,
            last_error=self._last_error,
            last_success_at=self._last_success_at,
            running=self.running,
        )

    # ---------------------------------------------------------------- listeners
    def subscribe(self, callback: Callable[[PollSnapshot], None]) -> Callable[[], None]:
        """Register a callback; returns a function that unsubscribes it."""
        with self._lock:
            self._listeners.append(callback)

        def unsubscribe() -> None:
            with self._lock:
                try:
                    self._listeners.remove(callback)
                except ValueError:
                    pass

        return unsubscribe

    # ---------------------------------------------------------------- lifecycle
    def start(self) -> "StatePoller":
        """Start the polling thread (idempotent)."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return self
            self._stop.clear()
            self._thread = threading.Thread(target=self._run, name=self._name, daemon=True)
            self._thread.start()
        return self

    def stop(self, timeout: float = 5.0) -> None:
        """Stop polling and wait for the thread to end (safe to call twice)."""
        self._stop.set()
        with self._lock:
            self._updated.notify_all()
        thread = self._thread
        if thread is not None:
            thread.join(timeout)
            if thread.is_alive():  # pragma: no cover - only on a blocked socket
                raise RuntimeError("poller thread did not stop within %.1fs" % (timeout,))
            self._thread = None

    def __enter__(self) -> "StatePoller":
        return self.start()

    def __exit__(self, *exc_info) -> None:
        self.stop()

    # ------------------------------------------------------------------- polling
    def poll_once(self) -> Optional[ThermostatState]:
        """Poll synchronously; never raises, returns ``None`` on failure."""
        try:
            state = self.client.get_state()
        except ThermostatError as exc:
            with self._lock:
                self._failures += 1
                self._last_error = exc
                self._updates += 1
                snapshot = self._snapshot_locked()
                self._updated.notify_all()
            self._notify(snapshot)
            return None
        with self._lock:
            self._state = state
            self._failures = 0
            self._last_error = None
            self._last_success_at = state.fetched_at
            self._updates += 1
            snapshot = self._snapshot_locked()
            self._updated.notify_all()
        self._notify(snapshot)
        return state

    def wait_for_update(self, timeout: float = 5.0, *, after: Optional[int] = None) -> Optional[PollSnapshot]:
        """Block until the next poll finished; returns ``None`` on timeout.

        ``after`` lets a caller wait for an update *newer* than one it already
        saw: ``seen = poller.snapshot()`` -> ``wait_for_update(after=n)``.
        """
        with self._lock:
            target = self._updates + 1 if after is None else int(after) + 1
            if not self._updated.wait_for(lambda: self._updates >= target, timeout):
                return None
            return self._snapshot_locked()

    def wait_for_online(self, online: bool = True, timeout: float = 10.0) -> bool:
        """Block until ``online`` matches the wanted value (used by tests/e2e)."""

        def reached() -> bool:
            is_online = self._state is not None and self._failures < self.offline_after
            return is_online == online

        with self._lock:
            return self._updated.wait_for(reached, timeout)

    # ---------------------------------------------------------------- internals
    def _notify(self, snapshot: PollSnapshot) -> None:
        # callbacks run outside the lock; one broken listener must not stop the
        # poller or starve the other listeners
        with self._lock:
            listeners = list(self._listeners)
        for callback in listeners:
            try:
                callback(snapshot)
            except Exception:  # noqa: BLE001 - a listener bug is not a poll failure
                continue

    def _delay(self) -> float:
        with self._lock:
            failures = self._failures
        if failures == 0:
            base = self.interval
        else:
            base = min(self.max_backoff, self.interval * (2.0 ** min(failures, 16)))
        if self.jitter:
            base *= 1.0 + self._rng.uniform(-self.jitter, self.jitter)
        return max(0.0, base)

    def _run(self) -> None:
        while not self._stop.is_set():
            self.poll_once()
            if self._stop.wait(self._delay()):
                break
