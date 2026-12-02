"""Shared helpers for the thermostat end-to-end tests.

Kept out of ``conftest.py`` on purpose: pytest imports every ``conftest`` module
under the same top level name, so a second test tree in this repository
(``host/tests``) that does ``from conftest import ...`` would pick the wrong one
when both trees are collected in a single run. The fixtures stay in
``conftest.py``; the scenario and the waiting helpers live here.

The helpers are async because the interface is: ``get_state``/``set_setpoint``/
``set_mode`` are coroutines on both adapters (design section 6.2).
"""

from __future__ import annotations

import asyncio
import inspect
import os
from typing import Any, Awaitable, Callable

from thermostat.types import Mode, SensorStatus

DEVICE_ID = "5ccf7f1a2b3c"


# --------------------------------------------------------------------------- helpers
async def wait_until(predicate: Callable[[], Any], timeout: float = 5.0, interval: float = 0.05) -> bool:
    """Poll ``predicate`` until it returns truthy or the timeout expires.

    The predicate may be a coroutine function; one that raises (polling a device
    that is still coming back) counts as "not yet".
    """

    async def evaluate() -> bool:
        try:
            value = predicate()
            if inspect.isawaitable(value):
                value = await value
            return bool(value)
        except Exception:  # noqa: BLE001 - a probe must never fail the wait
            return False

    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if await evaluate():
            return True
        await asyncio.sleep(interval)
    return await evaluate()


async def eventually(getter: Callable[[], Awaitable[Any]], expected: Any, timeout: float = 5.0) -> Any:
    """Wait for ``await getter()`` to equal ``expected`` and return the last value."""
    last: Any = None

    async def check() -> bool:
        nonlocal last
        last = await getter()
        return last == expected

    await wait_until(check, timeout=timeout)
    return last


async def available(backend: Any, device_id: str = DEVICE_ID) -> bool:
    return (await backend.get_state(device_id)).available


async def target_of(backend: Any, device_id: str = DEVICE_ID) -> float:
    return (await backend.get_state(device_id)).target_c


async def mode_of(backend: Any, device_id: str = DEVICE_ID) -> Mode:
    return (await backend.get_state(device_id)).mode


async def _available(backend: Any, device_id: str = DEVICE_ID) -> bool:
    return (await backend.get_state(device_id)).available


async def _unavailable(backend: Any, device_id: str = DEVICE_ID) -> bool:
    return not (await backend.get_state(device_id)).available


async def _heating(backend: Any, device_id: str = DEVICE_ID) -> bool:
    return (await backend.get_state(device_id)).heating


# --------------------------------------------------------------------------- scenario
async def run_operator_scenario(backend: Any, device: Any, *, identifier: str = DEVICE_ID) -> None:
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
    state = await backend.refresh(identifier)
    assert state.available is True, "a powered device must be reported available"
    assert state.target_c == 21.0, state
    assert state.mode is Mode.HEAT, state
    assert state.current_c == 20.4, state
    assert state.sensor is SensorStatus.OK, state
    assert state.source == backend.backend_name, "the snapshot must name its backend"

    # -- 2. change the setpoint, absolute --------------------------------
    result = await backend.set_setpoint(identifier, 22.5)
    assert result.accepted is True, result
    assert result.state is not None and result.state.target_c == 22.5, result
    assert device.wait_until(lambda: device.core.target == 22.5), "the device never got 22.5"
    assert await eventually(lambda: target_of(backend, identifier), 22.5) == 22.5

    # the firmware clamps to 25.0; both backends must agree on that instead of
    # letting a 40 degC command through
    result = await backend.set_setpoint(identifier, 40.0)
    assert "target_c" in result.clamped_fields, result
    assert device.wait_until(lambda: device.core.target == 25.0), "the device never clamped to 25.0"
    assert await eventually(lambda: target_of(backend, identifier), 25.0) == 25.0

    # -- 3. change the mode ---------------------------------------------
    result = await backend.set_mode(identifier, Mode.OFF)
    assert result.accepted is True, result
    assert device.wait_until(lambda: device.core.mode == "off"), "the device never left heat mode"
    assert await eventually(lambda: mode_of(backend, identifier), Mode.OFF) is Mode.OFF
    assert await eventually(lambda: _heating(backend, identifier), False) is False

    result = await backend.set_mode(identifier, "heat")
    assert result.accepted is True, result
    assert device.wait_until(lambda: device.core.mode == "heat"), "the device never returned to heat"
    assert await eventually(lambda: mode_of(backend, identifier), Mode.HEAT) is Mode.HEAT

    # -- 4. power cut ----------------------------------------------------
    device.kill()
    assert await wait_until(lambda: _unavailable(backend, identifier), timeout=8), (
        "a dead device must be reported offline"
    )
    # a known-offline device must refuse commands instead of publishing into the void
    from thermostat.errors import DeviceOffline

    for attempt in (backend.set_setpoint(identifier, 20.0), backend.set_mode(identifier, Mode.OFF)):
        try:
            await attempt
        except DeviceOffline:
            pass
        else:  # pragma: no cover - a backend that talks to a dead device
            raise AssertionError("a command to an offline device must raise DeviceOffline")

    # -- 5. power back ---------------------------------------------------
    device.restore()
    assert await wait_until(lambda: _available(backend, identifier), timeout=8), "the device never came back"
    recovered = await backend.get_state(identifier)
    assert recovered.available is True
    assert recovered.target_c == 25.0, recovered  # the setpoint survived the power cut
    assert recovered.mode is Mode.HEAT, recovered

    # and it is writable again
    await backend.set_setpoint(identifier, 19.5)
    assert device.wait_until(lambda: device.core.target == 19.5)
    assert await eventually(lambda: target_of(backend, identifier), 19.5) == 19.5


def env_snapshot() -> dict[str, str]:
    return {key: value for key, value in os.environ.items() if key.startswith("THERMOSTAT_")}


# --------------------------------------------------------------------------- configuration
def native_env(port: int) -> dict[str, str]:
    """Environment for a native backend that talks to the simulated device on ``port``."""
    return {
        "THERMOSTAT_BACKEND": "native",
        "THERMOSTAT_DEVICES": (
            '[{"id": "%s", "name": "Living Room", "host": "127.0.0.1", "port": %d}]' % (DEVICE_ID, port)
        ),
        "THERMOSTAT_HTTP_TIMEOUT": "2",
        "THERMOSTAT_POLL_INTERVAL": "0.25",
        # two failed polls (0.5 s / 0.25 s) make the device count as offline, so
        # the power-cut step does not wait the production default of 30 s
        "THERMOSTAT_OFFLINE_AFTER": "0.5",
    }


def mqtt_env(port: int, client_id: str = "thermostat-e2e") -> dict[str, str]:
    """Environment for an MQTT backend against the test broker on ``port``."""
    return {
        "THERMOSTAT_BACKEND": "mqtt",
        "THERMOSTAT_DEVICES": '["%s"]' % DEVICE_ID,
        "THERMOSTAT_MQTT_HOST": "127.0.0.1",
        "THERMOSTAT_MQTT_PORT": str(port),
        "THERMOSTAT_MQTT_PREFIX": "homeassistant",
        "THERMOSTAT_MQTT_QOS": "1",
        "THERMOSTAT_MQTT_KEEPALIVE": "10",
        "THERMOSTAT_MQTT_CLIENT_ID": client_id,
    }
