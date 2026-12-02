#  Copyright (c) 2026 dhzl84
#  Distributed under the terms of the GNU General Public License v3.0, see LICENSE in the repository root.
"""The interface test suite: one set of tests, run against both adapters.

`harness` is parametrised over `mqtt` and `native` (tests/conftest.py), so every
test below proves the same promise twice - the MQTT adapter against an in-process
broker, the native adapter against native/tests/mock_device.py over a real
socket. If an adapter cannot satisfy a test, the config switch is a lie.

Only the interface is used: no topic, no URL, no paho.
"""

from __future__ import annotations

import pytest

from thermostat import (
    DeviceOffline,
    DeviceUnreachable,
    InvalidArgument,
    Mode,
    RelayState,
    SensorStatus,
    ThermostatBackend,
    UnsupportedCommand,
    UnknownDevice,
)

from conftest import Harness, wait_until


# --------------------------------------------------------------------------
# the interface itself
# --------------------------------------------------------------------------
def test_both_adapters_implement_the_protocol(harness: Harness):
    assert isinstance(harness.backend, ThermostatBackend)
    assert harness.backend.backend_name in ("mqtt", "native")


def test_every_adapter_can_set_setpoint_and_mode(harness: Harness):
    assert {"set_setpoint", "set_mode"} <= set(harness.backend.capabilities)


def test_no_adapter_leaks_a_transport_specific_public_method(harness: Harness):
    allowed = {
        "backend_name",
        "capabilities",
        "start",
        "stop",
        "list_devices",
        "get_state",
        "refresh",
        "set_setpoint",
        "set_mode",
        "set_hysteresis",
        "set_calibration",
        "set_name",
        "set_outside_temperature",
        "request_restart",
        "request_firmware_update",
        "subscribe",
    }
    public = {name for name in dir(harness.backend) if not name.startswith("_")}
    assert public <= allowed, public - allowed


# --------------------------------------------------------------------------
# inventory
# --------------------------------------------------------------------------
async def test_list_devices_returns_the_configured_thermostat(harness: Harness):
    devices = await harness.backend.list_devices()
    assert len(devices) == 1
    info = devices[0]
    assert info.device_id == harness.device_id
    assert info.backend == harness.backend.backend_name
    assert "set_setpoint" in info.capabilities


async def test_list_devices_marks_an_offline_thermostat(harness: Harness):
    await harness.set_online(False)
    if harness.kind == "native":
        with pytest.raises(DeviceUnreachable):
            await harness.backend.refresh(harness.device_id)
    assert (await harness.backend.get_state(harness.device_id)).available is False
    assert (await harness.backend.list_devices())[0].device_id == harness.device_id


# --------------------------------------------------------------------------
# state
# --------------------------------------------------------------------------
async def test_get_state_maps_the_device_values(harness: Harness):
    state = await harness.read()
    assert state.device_id == harness.device_id
    assert state.available is True
    assert state.mode is Mode.HEAT
    assert state.target_c == 20.0
    assert state.current_c == harness.expected["current_c"]
    assert state.humidity_pct == harness.expected["humidity_pct"]
    assert state.sensor is SensorStatus.OK
    assert state.relay in (RelayState.HEATING, RelayState.OFF)
    assert state.source == harness.backend.backend_name


async def test_unreadable_sensor_values_are_none_not_zero(harness: Harness):
    harness.break_sensor()
    state = await harness.read()
    assert state.current_c is None
    assert state.humidity_pct is None
    assert state.sensor is SensorStatus.ERROR


async def test_get_state_of_an_unknown_device_raises(harness: Harness):
    with pytest.raises(UnknownDevice):
        await harness.backend.get_state("does-not-exist")


async def test_get_state_does_not_go_to_the_device(harness: Harness):
    """get_state answers from the cache; refresh is the call that does I/O."""
    first = await harness.read()
    await harness.change_at_device(target=23.0)
    cached = await harness.backend.get_state(harness.device_id)
    if harness.backend.backend_name == "mqtt":
        # the broker pushed the change, so the cache is already current
        assert cached.target_c == 23.0
    else:
        # no push channel: the cache still shows the last read
        assert cached.target_c == first.target_c
    assert (await harness.read()).target_c == 23.0


# --------------------------------------------------------------------------
# setpoint
# --------------------------------------------------------------------------
async def test_set_setpoint_reaches_the_device(harness: Harness):
    result = await harness.backend.set_setpoint(harness.device_id, 22.5)
    assert result.accepted is True
    assert result.state is not None
    assert result.state.target_c == 22.5
    assert result.clamped_fields == ()
    assert await harness.device_target() == 22.5
    assert (await harness.read()).target_c == 22.5


async def test_set_setpoint_rounds_to_the_firmware_resolution(harness: Harness):
    await harness.backend.set_setpoint(harness.device_id, 21.46)
    assert await harness.device_target() == 21.5


@pytest.mark.parametrize(
    ("requested", "expected"),
    [(30.0, 25.0), (100.0, 25.0), (5.0, 15.0), (-3.0, 15.0)],
)
async def test_set_setpoint_is_clamped_and_reported(harness: Harness, requested: float, expected: float):
    result = await harness.backend.set_setpoint(harness.device_id, requested)
    assert await harness.device_target() == expected
    assert result.clamped_fields == ("target_c",)
    assert result.state is not None and result.state.target_c == expected


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), "warm", None, True])
async def test_set_setpoint_rejects_non_numbers(harness: Harness, bad: object):
    with pytest.raises(InvalidArgument):
        await harness.backend.set_setpoint(harness.device_id, bad)  # type: ignore[arg-type]


async def test_set_setpoint_of_an_unknown_device_raises(harness: Harness):
    with pytest.raises(UnknownDevice):
        await harness.backend.set_setpoint("does-not-exist", 21.0)


# --------------------------------------------------------------------------
# mode
# --------------------------------------------------------------------------
async def test_set_mode_switches_the_thermostat_off_and_on(harness: Harness):
    off = await harness.backend.set_mode(harness.device_id, Mode.OFF)
    assert off.accepted is True
    assert off.state is not None and off.state.mode is Mode.OFF
    assert await harness.device_mode() is Mode.OFF

    on = await harness.backend.set_mode(harness.device_id, "heat")
    assert on.state is not None and on.state.mode is Mode.HEAT
    assert await harness.device_mode() is Mode.HEAT


async def test_set_mode_rejects_an_unknown_mode(harness: Harness):
    with pytest.raises(InvalidArgument):
        await harness.backend.set_mode(harness.device_id, "cool")


# --------------------------------------------------------------------------
# availability
# --------------------------------------------------------------------------
async def test_offline_device_is_a_state_not_an_exception(harness: Harness):
    await harness.set_online(False)
    if harness.kind == "native":
        with pytest.raises(DeviceUnreachable):
            await harness.backend.refresh(harness.device_id)
    assert (await harness.backend.get_state(harness.device_id)).available is False


async def test_command_to_an_offline_device_is_refused(harness: Harness):
    await harness.set_online(False)
    if harness.kind == "native":
        with pytest.raises(DeviceUnreachable):
            await harness.backend.refresh(harness.device_id)
    assert (await harness.backend.get_state(harness.device_id)).available is False
    with pytest.raises(DeviceOffline):
        await harness.backend.set_setpoint(harness.device_id, 22.0)
    with pytest.raises(DeviceOffline):
        await harness.backend.set_mode(harness.device_id, Mode.HEAT)


async def test_recovery_after_offline(harness: Harness):
    await harness.set_online(False)
    if harness.kind == "native":
        with pytest.raises(DeviceUnreachable):
            await harness.backend.refresh(harness.device_id)
    assert (await harness.backend.get_state(harness.device_id)).available is False

    await harness.set_online(True)
    if harness.kind == "native":
        state = await harness.backend.refresh(harness.device_id)
        assert state.available is True
    assert (await harness.backend.get_state(harness.device_id)).available is True
    result = await harness.backend.set_setpoint(harness.device_id, 22.0)
    assert result.state is not None and result.state.target_c == 22.0


# --------------------------------------------------------------------------
# subscriptions
# --------------------------------------------------------------------------
async def test_subscribe_delivers_initial_state_and_updates(harness: Harness):
    seen = []
    with harness.backend.subscribe(seen.append):
        assert await wait_until(lambda: len(seen) > 0), "no initial snapshot"
        assert seen[0].kind == "initial"
        await harness.change_at_device(target=23.5)
        assert await wait_until(lambda: any(c.current.target_c == 23.5 for c in seen))
        assert any("target_c" in c.changed for c in seen if c.changed)


async def test_closed_subscription_stops_delivering(harness: Harness):
    seen = []
    subscription = harness.backend.subscribe(seen.append).start()
    assert await wait_until(lambda: len(seen) > 0)
    subscription.close()
    delivered = len(seen)
    await harness.change_at_device(target=19.0)
    await harness.read()
    assert len(seen) == delivered


# --------------------------------------------------------------------------
# capabilities
# --------------------------------------------------------------------------
async def test_unsupported_commands_say_so(harness: Harness):
    if "set_hysteresis" in harness.backend.capabilities:
        result = await harness.backend.set_hysteresis(harness.device_id, 0.7)
        assert result.accepted is True
        assert (await harness.read()).hysteresis_c == 0.7
    else:
        with pytest.raises(UnsupportedCommand):
            await harness.backend.set_hysteresis(harness.device_id, 0.7)


async def test_capabilities_match_the_behaviour(harness: Harness):
    """Every declared capability must actually work, every gap must raise."""
    checks = {
        "request_restart": lambda: harness.backend.request_restart(harness.device_id),
        "set_outside_temperature": lambda: harness.backend.set_outside_temperature(harness.device_id, 4.0),
    }
    for name, call in checks.items():
        if name in harness.backend.capabilities:
            await call()
        else:
            with pytest.raises(UnsupportedCommand):
                await call()
