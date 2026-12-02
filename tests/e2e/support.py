"""Shared helpers for the thermostat end-to-end tests.

Kept out of ``conftest.py`` on purpose: pytest imports every ``conftest`` module
under the same top level name, so a second test tree in this repository
(``host/tests``) that does ``from conftest import ...`` would pick the wrong one
when both trees are collected in a single run. The fixtures stay in
``conftest.py``; the scenario and the waiting helpers live here.
"""

from __future__ import annotations

import os
import time
from typing import Any, Callable

import pytest

from thermostat.types import Mode


# --------------------------------------------------------------------------- helpers
def wait_until(predicate: Callable[[], Any], timeout: float = 5.0, interval: float = 0.05) -> bool:
    """Poll ``predicate`` until it returns truthy or the timeout expires."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if predicate():
                return True
        except Exception:  # a predicate may poll a device that is coming back
            pass
        time.sleep(interval)
    return False


def eventually(getter: Callable[[], Any], expected: Any, timeout: float = 5.0) -> Any:
    """Wait for ``getter()`` to equal ``expected`` and return the last value."""
    last: Any = None

    def check() -> bool:
        nonlocal last
        last = getter()
        return last == expected

    wait_until(check, timeout=timeout)
    return last


DEVICE_ID = "5ccf7f1a2b3c"


def run_operator_scenario(backend, device: FakeThermostat, *, identifier: str = DEVICE_ID) -> None:
    """The scenario from the acceptance criteria, transport independent.

    1. read the state
    2. change the setpoint (absolute, and clamped at the firmware limit)
    3. change the mode
    4. cut the power and see the device go offline
    5. power it back and see it recover

    Everything is asserted on both sides: what the backend reports *and* what the
    simulated firmware actually applied, so a backend that only pretends to work
    fails.
    """
    # -- 1. read state ----------------------------------------------------
    state = backend.get_state(identifier)
    assert state.available is True, "a powered device must be reported available"
    assert state.target_temp == 21.0, state
    assert state.mode is Mode.HEAT, state
    assert state.current_temp == 20.4, state
    assert state.sensor_ok is True, state
    assert state.backend == backend.backend_name, "the snapshot must name its backend"

    # -- 2. change the setpoint, absolute --------------------------------
    state = backend.set_setpoint(identifier, 22.5)
    assert device.wait_until(lambda: device.core.target == 22.5), "the device never got 22.5"
    assert state.target_temp == 22.5, state
    assert eventually(lambda: backend.get_state(identifier).target_temp, 22.5) == 22.5

    # the firmware clamps to 25.0; both backends must agree on that instead of
    # letting a 40 degC command through
    state = backend.set_setpoint(identifier, 40.0)
    assert device.wait_until(lambda: device.core.target == 25.0), "the device never clamped to 25.0"
    assert eventually(lambda: backend.get_state(identifier).target_temp, 25.0) == 25.0

    # -- 3. change the mode ---------------------------------------------
    state = backend.set_mode(identifier, Mode.OFF)
    assert device.wait_until(lambda: device.core.mode == "off"), "the device never left heat mode"
    assert eventually(lambda: backend.get_state(identifier).mode, Mode.OFF) is Mode.OFF
    assert eventually(lambda: backend.get_state(identifier).heating, False) is False

    state = backend.set_mode(identifier, "heat")
    assert device.wait_until(lambda: device.core.mode == "heat"), "the device never returned to heat"
    assert eventually(lambda: backend.get_state(identifier).mode, Mode.HEAT) is Mode.HEAT

    # -- 4. power cut ----------------------------------------------------
    device.kill()
    assert wait_until(lambda: not backend.get_state(identifier).available), (
        "a dead device must be reported offline"
    )
    offline = backend.get_state(identifier)
    assert offline.available is False
    # a known-offline device must refuse commands instead of publishing into the void
    from thermostat.errors import DeviceUnreachableError

    with pytest.raises(DeviceUnreachableError):
        backend.set_setpoint(identifier, 20.0)
    with pytest.raises(DeviceUnreachableError):
        backend.set_mode(identifier, Mode.OFF)

    # -- 5. power back ---------------------------------------------------
    device.restore()
    assert wait_until(lambda: backend.get_state(identifier).available), "the device never came back"
    recovered = backend.get_state(identifier)
    assert recovered.available is True
    assert recovered.target_temp == 25.0, recovered  # the setpoint survived the power cut
    assert recovered.mode is Mode.HEAT, recovered

    # and it is writable again
    backend.set_setpoint(identifier, 19.5)
    assert device.wait_until(lambda: device.core.target == 19.5)
    assert eventually(lambda: backend.get_state(identifier).target_temp, 19.5) == 19.5


def env_snapshot() -> dict[str, str]:
    return {key: value for key, value in os.environ.items() if key.startswith("THERMOSTAT_")}


# --------------------------------------------------------------------------- configuration
def native_env(port: int) -> dict[str, str]:
    """Environment for a native backend that talks to the simulated device on ``port``."""
    return {
        "THERMOSTAT_BACKEND": "native",
        "THERMOSTAT_DEVICES": (
            '[{"id": "5ccf7f1a2b3c", "name": "Living Room", "host": "127.0.0.1", "port": %d}]' % port
        ),
        "THERMOSTAT_HTTP_TIMEOUT": "2",
        "THERMOSTAT_POLL_INTERVAL": "0.25",
        "THERMOSTAT_MAX_STATE_AGE": "0",
    }


def mqtt_env(port: int) -> dict[str, str]:
    """Environment for an MQTT backend against the test broker on ``port``."""
    return {
        "THERMOSTAT_BACKEND": "mqtt",
        "THERMOSTAT_DEVICES": '["5ccf7f1a2b3c"]',
        "THERMOSTAT_MQTT_HOST": "127.0.0.1",
        "THERMOSTAT_MQTT_PORT": str(port),
        "THERMOSTAT_MQTT_PREFIX": "homeassistant",
        "THERMOSTAT_MQTT_QOS": "1",
        "THERMOSTAT_MQTT_KEEPALIVE": "10",
        "THERMOSTAT_MQTT_CLIENT_ID": "thermostat-e2e",
    }
