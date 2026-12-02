"""End-to-end tests of the native (no broker) thermostat path.

The device under test is :class:`fake_device.FakeThermostat` serving the
firmware's own HTTP contract (``GET /api/state`` plus the form commands on
``POST /``), the backend is the one ``THERMOSTAT_BACKEND=native`` selects.
"""

from __future__ import annotations

import pytest

from tests.e2e.support import DEVICE_ID, _unavailable, run_operator_scenario, wait_until
from thermostat.errors import DeviceOffline, UnknownDevice
from thermostat.types import Mode, SensorStatus

pytestmark = pytest.mark.e2e


async def test_native_operator_scenario(native_backend, device) -> None:
    """Read, set setpoint, set mode, power cut, power back - on HTTP only."""
    assert native_backend.backend_name == "native"
    await run_operator_scenario(native_backend, device)


async def test_native_needs_no_broker(native_backend, device, broken_broker_port: int) -> None:
    """The native path must work with no MQTT broker reachable at all."""
    state = await native_backend.refresh(DEVICE_ID)
    assert state.available is True, "native mode must not depend on a broker"
    assert state.target_c == 21.0
    assert broken_broker_port > 0  # the unused port exists, nothing listens on it


async def test_native_reports_sensor_failure(native_backend, device) -> None:
    """A failed sensor is ``None`` plus ``sensor=error``, never 0 degC."""
    device.core.sensor_ok = False
    state = await native_backend.refresh(DEVICE_ID)
    assert state.sensor is SensorStatus.ERROR
    assert state.current_c is None
    assert state.humidity_pct is None
    assert state.target_c == 21.0  # the setpoint still works

    device.core.sensor_ok = True
    state = await native_backend.refresh(DEVICE_ID)
    assert state.sensor is SensorStatus.OK
    assert state.current_c == 20.4


async def test_native_relay_follows_hysteresis(native_backend, device) -> None:
    """``heating`` is the relay state, not the mode: both are reported."""
    device.core.set_target(22.0)
    device.set_measured_temperature(21.0)  # 21.0 <= 22.0 - 0.5 -> relay closed
    state = await native_backend.refresh(DEVICE_ID)
    assert state.heating is True
    assert state.mode is Mode.HEAT

    device.set_measured_temperature(22.5)
    assert await wait_until(lambda: _heating(native_backend))


async def _heating(backend) -> bool:
    return (await backend.get_state(DEVICE_ID)).heating


async def test_native_subscription_pushes_polls(native_backend, device) -> None:
    """A subscriber sees state changes without asking - the poller pushes them."""
    seen = []
    with native_backend.subscribe(seen.append):
        assert await wait_until(lambda: bool(seen)), "the first snapshot must arrive immediately"
        device.core.set_target(18.5)
        assert await wait_until(lambda: any(change.current.target_c == 18.5 for change in seen)), (
            "no pushed snapshot carried the new setpoint"
        )


async def test_native_offline_command_is_refused(native_backend, device) -> None:
    """An offline device raises a typed error instead of silently doing nothing."""
    device.kill()
    assert await wait_until(lambda: _unavailable(native_backend, DEVICE_ID), timeout=8)
    with pytest.raises(DeviceOffline):
        await native_backend.set_mode(DEVICE_ID, "off")
    with pytest.raises(DeviceOffline):
        await native_backend.set_setpoint(DEVICE_ID, 20.0)


async def test_native_unknown_device(native_backend) -> None:
    with pytest.raises(UnknownDevice):
        await native_backend.get_state("000000000000")


async def test_native_unsupported_command_says_why(native_backend) -> None:
    """The firmware has no endpoint for these yet; the adapter must say so."""
    from thermostat.errors import UnsupportedCommand

    with pytest.raises(UnsupportedCommand):
        await native_backend.set_hysteresis(DEVICE_ID, 0.4)
    with pytest.raises(UnsupportedCommand):
        await native_backend.set_name(DEVICE_ID, "Kitchen")
