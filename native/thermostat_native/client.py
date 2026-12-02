"""High level thermostat client: policy on top of the device wire contract.

The device (``device.py``) can only *step* the setpoint and can only *ask* the
firmware to change mode; the firmware then clamps, ignores out-of-range steps
and answers 303 before the change is even visible in ``/api/state``.  This
class turns that into a small, safe command API:

    client = ThermostatClient(EspHttpThermostat("thermostat-buero.local"))
    client.get_state()                  # ThermostatState
    client.set_setpoint(21.5)           # absolute, verified by read-back
    client.set_mode("off")              # heat/off, verified by read-back
    client.set_fan("high")              # UnsupportedCommand (no fan exists)

Design rules that matter to callers:

* **No unverified writes.**  A 303 only means "the request parsed".  Every
  command is confirmed by re-reading ``/api/state``; a change that does not
  take effect raises ``DeviceRejected`` instead of silently leaving the
  thermostat where it was.
* **Absolute setpoints, relative wire format.**  ``set_setpoint`` reads the
  current target, posts the difference in tenths (chunked to the firmware's
  +/-50 limit) and converges in a bounded number of attempts, so a second
  writer (the device's own knob or the web page) cannot make it drift away.
* **Out-of-range values are refused before the device is touched**, because the
  firmware silently clamps (``src/c_thermostat.cpp:192``) and a caller who asked
  for 30 C must not be told 25 C is fine.
* **Typed errors only.**  Transport, protocol and state errors all derive from
  ``ThermostatError``; ``OSError``/``json`` exceptions never reach the caller.
"""

from __future__ import annotations

import math
import time
from typing import Any, Callable, Optional

from .device import MAX_STEP_TENTHS, EspHttpThermostat
from .errors import DeviceRejected, SetpointOutOfRange
from .state import DEFAULT_MAX_SETPOINT, DEFAULT_MIN_SETPOINT, Mode, ThermostatState

__all__ = ["ThermostatClient"]

#: one tenth of a degree: the resolution the firmware can represent
RESOLUTION = 0.1


class ThermostatClient:
    """Absolute, verified control of one thermostat."""

    def __init__(
        self,
        device: EspHttpThermostat,
        *,
        min_setpoint: float = DEFAULT_MIN_SETPOINT,
        max_setpoint: float = DEFAULT_MAX_SETPOINT,
        verify_attempts: int = 3,
        verify_delay: float = 0.2,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if float(min_setpoint) >= float(max_setpoint):
            raise ValueError("min_setpoint must be below max_setpoint")
        self.device = device
        self.min_setpoint = round(float(min_setpoint), 1)
        self.max_setpoint = round(float(max_setpoint), 1)
        self.verify_attempts = max(1, int(verify_attempts))
        self.verify_delay = max(0.0, float(verify_delay))
        self._sleep = sleep

    def __repr__(self) -> str:  # pragma: no cover - trivial
        return "ThermostatClient(%r, %s..%s C)" % (self.device, self.min_setpoint, self.max_setpoint)

    # ------------------------------------------------------------------ reads
    def get_state(self) -> ThermostatState:
        """Current snapshot.  Raises ``ThermostatError`` subclasses only."""
        return self.device.read_state()

    # --------------------------------------------------------------- commands
    def set_setpoint(self, celsius: Any) -> ThermostatState:
        """Set the target temperature in degrees C, verified.

        Returns the state that was read back.  Raises ``SetpointOutOfRange``
        (before any request) when the request is outside the configured range,
        ``DeviceRejected`` when the device will not converge on it.
        """
        target = self._coerce_setpoint(celsius)
        state = self.get_state()
        for attempt in range(self.verify_attempts):
            delta = int(round(target / RESOLUTION)) - int(round(state.target_c / RESOLUTION))
            if delta == 0:
                return state
            self._apply_delta(delta)
            state = self.get_state()
            if abs(state.target_c - target) <= RESOLUTION / 2:
                return state
            if attempt + 1 < self.verify_attempts:
                self._sleep(self.verify_delay)
        raise DeviceRejected(
            "setpoint did not converge on %.1f C (device reports %.1f C after %d attempts)"
            % (target, state.target_c, self.verify_attempts),
            requested=target,
            achieved=state.target_c,
            attempts=self.verify_attempts,
        )

    def set_mode(self, mode: Any) -> ThermostatState:
        """Set heat/off, verified.  Returns the state read back."""
        wanted = Mode.parse(mode)
        state = self.get_state()
        for attempt in range(self.verify_attempts):
            if state.mode == wanted:
                return state
            self.device.set_mode(wanted)
            state = self.get_state()
            if state.mode == wanted:
                return state
            if attempt + 1 < self.verify_attempts:
                self._sleep(self.verify_delay)
        raise DeviceRejected(
            "mode change to %s was accepted but not applied (device reports %s after %d attempts)"
            % (wanted.value, state.mode.value, self.verify_attempts),
            requested=wanted.value,
            achieved=state.mode.value,
            attempts=self.verify_attempts,
        )

    def set_heat(self, enabled: bool) -> ThermostatState:
        """Convenience wrapper: ``set_heat(True)`` == ``set_mode('heat')``."""
        return self.set_mode(Mode.HEAT if enabled else Mode.OFF)

    def set_fan(self, speed: Any = None) -> None:
        """Unsupported by the firmware; kept so backends share one interface."""
        self.device.set_fan(speed)

    def restart(self) -> None:
        """Persist the device configuration and reboot it."""
        self.device.restart()

    # --------------------------------------------------------------- internal
    def _apply_delta(self, delta_tenths: int) -> None:
        """Send one logical change as the firmware's +/-50 tenths steps."""
        remaining = int(delta_tenths)
        if remaining == 0:
            return
        # guard against a pathological loop if MAX_STEP_TENTHS were ever 0
        if MAX_STEP_TENTHS <= 0:  # pragma: no cover - configuration error
            raise ValueError("MAX_STEP_TENTHS must be positive")
        while remaining != 0:
            step = max(-MAX_STEP_TENTHS, min(MAX_STEP_TENTHS, remaining))
            self.device.step_target(step)
            remaining -= step

    def _coerce_setpoint(self, value: Any) -> float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise TypeError("setpoint must be a number in degrees C, got %r" % (value,))
        celsius = float(value)
        if not math.isfinite(celsius):
            raise TypeError("setpoint must be finite, got %r" % (value,))
        # the device resolves 0.1 C; validating the rounded value keeps the
        # check consistent with what will actually be written
        celsius = round(celsius, 1)
        if celsius < self.min_setpoint or celsius > self.max_setpoint:
            raise SetpointOutOfRange(
                "setpoint %.1f C is outside %.1f..%.1f C; the firmware would clamp it silently"
                % (celsius, self.min_setpoint, self.max_setpoint),
                requested=celsius,
                minimum=self.min_setpoint,
                maximum=self.max_setpoint,
            )
        return celsius
