#  Copyright (c) 2026 dhzl84
#  Distributed under the terms of the MIT license, see LICENSE in the repository root.
"""The interface test suite: one set of tests, run against both adapters.

``harness`` is parametrised over ``mqtt`` and ``native`` (tests/conftest.py), so
every test below proves the same promise twice. If an adapter cannot satisfy a
test, the backends are not interchangeable and the config switch is a lie.

The tests only use the public interface - no topics, no URLs, no paho - except
where the test is explicitly about the transport (test_mqtt_parity.py,
test_native_http.py).
"""

from __future__ import annotations

import math

import pytest

from thermostat import (
    DeviceUnreachableError,
    Mode,
    ThermostatBackend,
    UnknownDeviceError,
)
from thermostat.mqtt_backend import MqttDevice, MqttThermostatBackend
from thermostat.native_backend import NativeDevice, NativeThermostatBackend

from conftest import Harness, wait_until
from fakes import FakeBroker, FakeHttpDeviceServer, FakeThermostat


# --------------------------------------------------------------------------
# the interface itself
# --------------------------------------------------------------------------
def test_both_adapters_expose_exactly_the_interface():
    """No adapter may lure a call site into transport specifics."""
    public = {name for name in dir(ThermostatBackend) if not name.startswith("_")}
    for adapter in (MqttThermostatBackend, NativeThermostatBackend):
        assert issubclass(adapter, ThermostatBackend)
        assert {name for name in dir(adapter) if not name.startswith("_")} == public


def test_backend_reports_its_transport(harness: Harness):
    assert harness.backend.backend_name in ("mqtt", "native")


# --------------------------------------------------------------------------
# discovery / listing
# --------------------------------------------------------------------------
def test_list_devices_returns_the_configured_thermostat(harness: Harness):
    devices = harness.backend.list_devices()
    assert len(devices) == 1
    info = devices[0]
    assert info.device_id == harness.device_id
    assert info.name == "Test Thermostat"
    assert info.available is True


def test_list_devices_marks_an_offline_thermostat(harness: Harness):
    harness.set_online(False)
    info = harness.backend.list_devices()[0]
    assert info.available is False


# --------------------------------------------------------------------------
# state
# --------------------------------------------------------------------------
def test_get_state_maps_every_value(harness: Harness):
    state = harness.backend.get_state(harness.device_id)
    assert state.device_id == harness.device_id
    assert state.available is True
    assert state.mode is Mode.HEAT
    assert state.heating is False
    assert state.target_temp == 20.0
    assert state.current_temp == 21.0
    assert state.humidity == 45.0
    assert state.sensor_ok is True


def test_unreadable_sensor_values_are_none_not_zero(harness: Harness):
    harness.change_at_device(sensor_ok=False)
    assert wait_until(lambda: harness.backend.get_state(harness.device_id).sensor_ok is False)
    state = harness.backend.get_state(harness.device_id)
    assert state.current_temp is None
    assert state.humidity is None
    assert state.sensor_ok is False


def test_get_state_of_an_unknown_device_raises(harness: Harness):
    with pytest.raises(UnknownDeviceError):
        harness.backend.get_state("does-not-exist")


# --------------------------------------------------------------------------
# setpoint
# --------------------------------------------------------------------------
def test_set_setpoint_reaches_the_device(harness: Harness):
    state = harness.backend.set_setpoint(harness.device_id, 22.5)
    assert state.target_temp == 22.5
    assert harness.device.target == 22.5
    assert wait_until(lambda: harness.backend.get_state(harness.device_id).target_temp == 22.5)


def test_set_setpoint_rounds_to_the_firmware_resolution(harness: Harness):
    harness.backend.set_setpoint(harness.device_id, 21.46)
    assert harness.device.target == 21.5


@pytest.mark.parametrize(
    ("requested", "expected"),
    [(30.0, 25.0), (100.0, 25.0), (5.0, 15.0), (-3.0, 15.0)],
)
def test_set_setpoint_is_clamped_like_the_firmware(harness: Harness, requested: float, expected: float):
    harness.backend.set_setpoint(harness.device_id, requested)
    assert harness.device.target == expected


def test_set_setpoint_rejects_non_numbers(harness: Harness):
    for bad in (float("nan"), "warm", None):
        with pytest.raises(ValueError):
            harness.backend.set_setpoint(harness.device_id, bad)  # type: ignore[arg-type]


def test_set_setpoint_of_an_unknown_device_raises(harness: Harness):
    with pytest.raises(UnknownDeviceError):
        harness.backend.set_setpoint("does-not-exist", 21.0)


# --------------------------------------------------------------------------
# mode
# --------------------------------------------------------------------------
def test_set_mode_switches_the_thermostat_off_and_on(harness: Harness):
    off = harness.backend.set_mode(harness.device_id, Mode.OFF)
    assert off.mode is Mode.OFF
    assert harness.device.mode is Mode.OFF
    assert wait_until(lambda: harness.backend.get_state(harness.device_id).mode is Mode.OFF)

    on = harness.backend.set_mode(harness.device_id, "heat")  # the wire string works too
    assert on.mode is Mode.HEAT
    assert wait_until(lambda: harness.backend.get_state(harness.device_id).mode is Mode.HEAT)


def test_set_mode_rejects_an_unknown_mode(harness: Harness):
    with pytest.raises(ValueError):
        harness.backend.set_mode(harness.device_id, "cool")


# --------------------------------------------------------------------------
# offline behaviour
# --------------------------------------------------------------------------
def test_offline_device_is_a_state_not_an_exception(harness: Harness):
    harness.set_online(False)
    assert wait_until(lambda: harness.backend.get_state(harness.device_id).available is False)


def test_command_to_an_offline_device_is_refused(harness: Harness):
    harness.set_online(False)
    assert wait_until(lambda: harness.backend.get_state(harness.device_id).available is False)
    with pytest.raises(DeviceUnreachableError):
        harness.backend.set_setpoint(harness.device_id, 22.0)
    with pytest.raises(DeviceUnreachableError):
        harness.backend.set_mode(harness.device_id, Mode.HEAT)


def test_recovery_after_offline(harness: Harness):
    harness.set_online(False)
    assert wait_until(lambda: harness.backend.get_state(harness.device_id).available is False)
    harness.set_online(True)
    assert wait_until(lambda: harness.backend.get_state(harness.device_id).available is True)
    assert harness.backend.set_setpoint(harness.device_id, 22.0).target_temp == 22.0


# --------------------------------------------------------------------------
# subscriptions
# --------------------------------------------------------------------------
def test_subscribe_delivers_the_snapshot_and_follows_changes(harness: Harness):
    seen = []
    with harness.backend.subscribe(seen.append):
        assert wait_until(lambda: len(seen) > 0), "no initial snapshot delivered"
        harness.change_at_device(target=23.5)
        assert wait_until(lambda: any(s.target_temp == 23.5 for s in seen)), "change not pushed"
    assert all(isinstance(state, type(seen[0])) for state in seen)


def test_closed_subscription_stops_delivering(harness: Harness):
    seen = []
    subscription = harness.backend.subscribe(seen.append).start()
    assert wait_until(lambda: len(seen) > 0)
    subscription.close()
    delivered = len(seen)
    harness.change_at_device(target=19.0)
    assert wait_until(lambda: harness.backend.get_state(harness.device_id).target_temp == 19.0)
    assert len(seen) == delivered


# --------------------------------------------------------------------------
# lifecycle
# --------------------------------------------------------------------------
def test_close_is_idempotent_and_commands_are_refused_afterwards(harness: Harness):
    before = harness.backend.get_state(harness.device_id)
    harness.backend.close()
    harness.backend.close()  # must not raise
    assert harness.backend.get_state(harness.device_id).device_id == before.device_id
    with pytest.raises(DeviceUnreachableError):
        harness.backend.set_setpoint(harness.device_id, 20.0)


def test_backend_works_as_a_context_manager():
    device = FakeThermostat()
    server = FakeHttpDeviceServer(device).start()
    try:
        with NativeThermostatBackend(
            [NativeDevice(device_id=device.device_id, host="127.0.0.1", port=server.port)],
            poll_interval=0.0,
        ) as backend:
            assert backend.is_open
            assert backend.get_state(device.device_id).target_temp == 20.0
        assert not backend.is_open
    finally:
        server.stop()


# --------------------------------------------------------------------------
# cross backend parity: same device, same commands, same observations
# --------------------------------------------------------------------------
def _mqtt_backend(device: FakeThermostat) -> tuple[MqttThermostatBackend, FakeBroker]:
    broker = FakeBroker([device])
    backend = MqttThermostatBackend(broker, [MqttDevice(device.device_id, device.name)], connect_args=("broker", 1883))
    backend.open()
    broker.set_availability(device.device_id, True)
    broker.publish_state(device.device_id)
    return backend, broker


def _native_backend(device: FakeThermostat) -> tuple[NativeThermostatBackend, FakeHttpDeviceServer]:
    server = FakeHttpDeviceServer(device).start()
    backend = NativeThermostatBackend(
        [NativeDevice(device.device_id, "127.0.0.1", server.port)], poll_interval=0.0
    )
    backend.open()
    return backend, server


def _observe(state) -> tuple:
    return (
        state.available,
        state.mode,
        state.heating,
        state.current_temp,
        state.target_temp,
        state.humidity,
        state.sensor_ok,
    )


def test_both_adapters_observe_the_same_device_identically():
    left_device, right_device = FakeThermostat(), FakeThermostat()
    left, broker = _mqtt_backend(left_device)
    right, server = _native_backend(right_device)
    try:
        assert _observe(left.get_state(left_device.device_id)) == _observe(
            right.get_state(right_device.device_id)
        )

        for backend, device in ((left, left_device), (right, right_device)):
            backend.set_setpoint(device.device_id, 21.4)
            backend.set_mode(device.device_id, Mode.OFF)
        left_device.external_change(relay=False, current=19.25)
        right_device.external_change(relay=False, current=19.25)
        broker.publish_state(left_device.device_id)

        assert wait_until(
            lambda: _observe(left.get_state(left_device.device_id))
            == _observe(right.get_state(right_device.device_id))
        ), (left.get_state(left_device.device_id), right.get_state(right_device.device_id))
        # 19.25 is finer than the device resolution; both must report 19.2
        assert math.isclose(left.get_state(left_device.device_id).current_temp or 0, 19.2)
    finally:
        left.close()
        right.close()
        server.stop()
