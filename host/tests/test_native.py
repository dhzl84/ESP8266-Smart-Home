#  Copyright (c) 2026 dhzl84
#  Distributed under the terms of the GNU General Public License v3.0, see LICENSE in the repository root.
"""Native adapter against the real mock device: the failure modes a device has.

Happy path and the interface contract live in test_contract.py. This file covers
what a misbehaving ESP8266 does - timeouts, resets, garbage, 401/503 - and the
firmware gaps the adapter must report instead of hiding.
"""

from __future__ import annotations

import pytest

from thermostat import (
    AuthRejected,
    CommandTimeout,
    DeviceUnreachable,
    Mode,
    ProtocolError,
    UnsupportedCommand,
)
from thermostat.native_backend import NativeDevice, NativeThermostatBackend

from conftest import MockThermostat

DEVICE_ID = "5ccf7f1a2b3c"


def backend_for(mock: MockThermostat, **kwargs) -> NativeThermostatBackend:
    device = NativeDevice(DEVICE_ID, "127.0.0.1", mock.port)
    poll_interval = kwargs.pop("poll_interval", 0.0)
    return NativeThermostatBackend(
        [device], poll_interval=poll_interval, timeout=0.3, retries=0, **kwargs
    )


@pytest.fixture()
def mock():
    device = MockThermostat(delay=0.05)
    device.start()
    try:
        yield device
    finally:
        device.stop()


async def test_state_is_read_over_http(mock):
    backend = backend_for(mock)
    await backend.start()
    try:
        state = await backend.get_state(DEVICE_ID)
        assert state.available is True
        assert state.target_c == 20.0
        assert state.current_c == 20.5
        assert state.humidity_pct == 45.2
        assert state.mode is Mode.HEAT
        assert state.source == "native"
    finally:
        await backend.stop()


async def test_setpoint_and_mode_round_trip(mock):
    backend = backend_for(mock)
    await backend.start()
    try:
        assert (await backend.set_setpoint(DEVICE_ID, 21.5)).state.target_c == 21.5
        assert mock.target_tenths == 215
        assert (await backend.set_mode(DEVICE_ID, Mode.OFF)).state.mode is Mode.OFF
        assert mock.heat == 0
    finally:
        await backend.stop()


async def test_out_of_range_setpoint_is_clamped_before_the_client_sees_it(mock):
    backend = backend_for(mock)
    await backend.start()
    try:
        result = await backend.set_setpoint(DEVICE_ID, 30.0)
        assert result.clamped_fields == ("target_c",)
        assert mock.target_tenths == 250
    finally:
        await backend.stop()


async def test_a_device_that_does_not_answer_raises_command_timeout(mock):
    backend = backend_for(mock)
    await backend.start()
    try:
        mock.queue_faults("timeout")
        with pytest.raises((CommandTimeout, DeviceUnreachable)):
            await backend.set_setpoint(DEVICE_ID, 21.0)
    finally:
        await backend.stop()


async def test_garbage_instead_of_json_is_a_protocol_error(mock):
    backend = backend_for(mock)
    await backend.start()
    try:
        mock.queue_faults("malformed")
        with pytest.raises(ProtocolError):
            await backend.refresh(DEVICE_ID)
        assert (await backend.get_state(DEVICE_ID)).available is False
    finally:
        await backend.stop()


async def test_a_rejected_token_is_an_auth_error(mock):
    mock.token = "s3cret"
    backend = NativeThermostatBackend(
        [NativeDevice(DEVICE_ID, "127.0.0.1", mock.port, token="wrong")],
        poll_interval=0.0,
        timeout=0.3,
        retries=0,
    )
    await backend.start()
    try:
        with pytest.raises(AuthRejected):
            await backend.refresh(DEVICE_ID)
    finally:
        await backend.stop()


async def test_a_dead_port_marks_the_device_offline_without_raising():
    backend = NativeThermostatBackend(
        [NativeDevice(DEVICE_ID, "127.0.0.1", 9)], poll_interval=0.0, timeout=0.2, retries=0
    )
    await backend.start()  # the initial read fails, start() must survive
    try:
        state = await backend.get_state(DEVICE_ID)
        assert state.available is False
        with pytest.raises(DeviceUnreachable):
            await backend.refresh(DEVICE_ID)
    finally:
        await backend.stop()


async def test_restart_is_a_deferred_command(mock):
    backend = backend_for(mock)
    await backend.start()
    try:
        result = await backend.request_restart(DEVICE_ID)
        assert result.deferred is True
        assert mock.restarts == 1
    finally:
        await backend.stop()


async def test_the_firmware_gaps_are_reported_not_faked(mock):
    backend = backend_for(mock)
    await backend.start()
    try:
        for name, call in {
            "set_hysteresis": lambda: backend.set_hysteresis(DEVICE_ID, 0.7),
            "set_calibration": lambda: backend.set_calibration(DEVICE_ID, factor=105),
            "set_name": lambda: backend.set_name(DEVICE_ID, "Kueche"),
            "set_outside_temperature": lambda: backend.set_outside_temperature(DEVICE_ID, 4.0),
            "request_firmware_update": lambda: backend.request_firmware_update(DEVICE_ID),
        }.items():
            if name in backend.capabilities:  # pragma: no cover - future firmware
                continue
            with pytest.raises(UnsupportedCommand):
                await call()
    finally:
        await backend.stop()


async def test_poller_detects_a_change_without_a_command(mock):
    backend = backend_for(mock, poll_interval=0.05)
    await backend.start()
    seen = []
    try:
        with backend.subscribe(seen.append):
            mock.target_tenths = 230  # someone turned the knob on the device
            from conftest import wait_until

            assert await wait_until(lambda: any(c.current.target_c == 23.0 for c in seen))
    finally:
        await backend.stop()
