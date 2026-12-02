"""End-to-end tests of the native (no broker) thermostat path.

The device under test is :class:`fake_device.FakeThermostat` serving the
firmware's own HTTP contract (``GET /api/state`` plus the form commands on
``POST /``), the backend is the one ``THERMOSTAT_BACKEND=native`` selects.
"""

from __future__ import annotations

import pytest

from tests.e2e.support import DEVICE_ID, run_operator_scenario, wait_until
from thermostat.errors import DeviceUnreachableError

pytestmark = pytest.mark.e2e


def test_native_operator_scenario(native_backend, device) -> None:
    """Read, set setpoint, set mode, power cut, power back - on HTTP only."""
    assert native_backend.backend_name == "native"
    run_operator_scenario(native_backend, device)


def test_native_needs_no_broker(native_backend, device, broken_broker_port: int) -> None:
    """The native path must work with no MQTT broker reachable at all."""
    state = native_backend.get_state(DEVICE_ID)
    assert state.available is True, "native mode must not depend on a broker"
    assert state.target_temp == 21.0
    assert broken_broker_port > 0  # the unused port exists, nothing listens on it


def test_native_reports_sensor_failure(native_backend, device) -> None:
    """A failed sensor is ``None`` plus ``sensor_ok=False``, never 0 degC."""
    device.core.sensor_ok = False
    state = native_backend.get_state(DEVICE_ID)
    assert state.sensor_ok is False
    assert state.current_temp is None
    assert state.humidity is None
    assert state.target_temp == 21.0  # the setpoint still works

    device.core.sensor_ok = True
    state = native_backend.get_state(DEVICE_ID)
    assert state.sensor_ok is True
    assert state.current_temp == 20.4


def test_native_relay_follows_hysteresis(native_backend, device) -> None:
    """``heating`` is the relay state, not the mode: both are reported."""
    device.core.set_target(22.0)
    device.set_measured_temperature(21.0)  # 21.0 <= 22.0 - 0.5 -> relay closed
    state = native_backend.get_state(DEVICE_ID)
    assert state.heating is True
    assert state.mode.value == "heat"

    device.set_measured_temperature(22.5)
    assert wait_until(lambda: native_backend.get_state(DEVICE_ID).heating is False)


def test_native_subscription_pushes_polls(native_backend, device) -> None:
    """A subscriber sees state changes without asking - the poller pushes them."""
    seen = []
    with native_backend.subscribe(seen.append):
        assert wait_until(lambda: bool(seen)), "the first snapshot must arrive immediately"
        device.core.set_target(18.5)
        assert wait_until(lambda: any(s.target_temp == 18.5 for s in seen)), (
            "no pushed snapshot carried the new setpoint"
        )


def test_native_offline_command_is_refused(native_backend, device) -> None:
    """An offline device raises a typed error instead of silently doing nothing."""
    device.kill()
    assert wait_until(lambda: not native_backend.get_state(DEVICE_ID).available)
    with pytest.raises(DeviceUnreachableError):
        native_backend.set_mode(DEVICE_ID, "off")
    with pytest.raises(DeviceUnreachableError):
        native_backend.set_setpoint(DEVICE_ID, 20.0)


def test_native_unknown_device(native_backend) -> None:
    from thermostat.errors import UnknownDeviceError

    with pytest.raises(UnknownDeviceError):
        native_backend.get_state("000000000000")

