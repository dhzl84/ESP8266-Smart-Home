#  Copyright (c) 2026 dhzl84
#  Distributed under the terms of the MIT license, see LICENSE in the repository root.
"""Failure modes of the native adapter: the ones a real device produces.

Happy path and contract behaviour live in test_contract.py - this file covers
what a broken/misbehaving ESP8266 does: no answer, garbage, a rejected token, a
setpoint delta larger than the firmware's step limit.
"""

from __future__ import annotations

import pytest

from thermostat.errors import (
    CommandRejectedError,
    DeviceUnreachableError,
    ProtocolError,
    ThermostatTimeoutError,
)
from thermostat.native_backend import NativeDevice, NativeThermostatBackend

from fakes import DEVICE_ID, FakeHttpDeviceServer, FakeThermostat


def make_backend(server: FakeHttpDeviceServer, **kwargs) -> NativeThermostatBackend:
    device = NativeDevice(DEVICE_ID, "127.0.0.1", server.port, **{k: v for k, v in kwargs.items() if k == "token"})
    return NativeThermostatBackend([device], poll_interval=0.0, timeout=kwargs.get("timeout", 1.0))


@pytest.fixture()
def server():
    device = FakeThermostat()
    srv = FakeHttpDeviceServer(device).start()
    yield srv
    srv.stop()


def test_state_is_read_over_http(server):
    backend = make_backend(server)
    backend.open()
    try:
        state = backend.get_state(DEVICE_ID)
        assert state.available is True
        assert state.target_temp == 20.0
        assert state.current_temp == 21.0
        assert state.mode.value == "heat"
    finally:
        backend.close()


def test_unreachable_port_marks_offline_and_refuses_commands():
    device = NativeDevice(DEVICE_ID, "127.0.0.1", 9)  # discard port, nothing listens
    backend = NativeThermostatBackend([device], poll_interval=0.0, timeout=0.5)
    backend.open()
    try:
        state = backend.get_state(DEVICE_ID)
        assert state.available is False
        assert state.target_temp is None
        with pytest.raises(DeviceUnreachableError):
            backend.set_setpoint(DEVICE_ID, 21.0)
    finally:
        backend.close()


def test_a_device_that_does_not_answer_times_out(server):
    server.set_down(True)
    backend = make_backend(server, timeout=0.3)
    backend.open()
    try:
        with pytest.raises((ThermostatTimeoutError, DeviceUnreachableError)):
            backend.set_setpoint(DEVICE_ID, 21.0)
        assert backend.get_state(DEVICE_ID).available is False
    finally:
        backend.close()


def test_slow_device_times_out_instead_of_blocking(server):
    server._handler_cls.delay = 0.8  # noqa: SLF001 - test seam
    backend = make_backend(server, timeout=0.2)
    backend.open()
    try:
        with pytest.raises(ThermostatTimeoutError):
            backend.set_setpoint(DEVICE_ID, 21.0)
    finally:
        backend.close()


def test_garbage_instead_of_json_is_a_protocol_error(server):
    server._handler_cls.malformed = True  # noqa: SLF001 - test seam
    backend = make_backend(server)
    backend.open()
    try:
        with pytest.raises(ProtocolError):
            backend.get_state(DEVICE_ID)
    finally:
        backend.close()


def test_rejected_token_surfaces_as_a_command_error():
    device = FakeThermostat()
    server = FakeHttpDeviceServer(device, token="s3cret").start()
    try:
        backend = NativeThermostatBackend(
            [NativeDevice(DEVICE_ID, "127.0.0.1", server.port, token="wrong")], poll_interval=0.0, timeout=1.0
        )
        backend.open()
        try:
            # auth rejection is a typed error, not "offline": the device is up
            with pytest.raises(CommandRejectedError):
                backend.get_state(DEVICE_ID)
            with pytest.raises(CommandRejectedError):
                backend.set_setpoint(DEVICE_ID, 21.0)
        finally:
            backend.close()

        good = NativeThermostatBackend(
            [NativeDevice(DEVICE_ID, "127.0.0.1", server.port, token="s3cret")], poll_interval=0.0, timeout=1.0
        )
        good.open()
        try:
            assert good.get_state(DEVICE_ID).available is True
            assert good.set_setpoint(DEVICE_ID, 21.0).target_temp == 21.0
        finally:
            good.close()
    finally:
        server.stop()


def test_a_big_setpoint_change_is_split_into_firmware_sized_steps(server):
    server.device.set_target(15.0)
    backend = make_backend(server)
    backend.open()
    try:
        state = backend.set_setpoint(DEVICE_ID, 25.0)  # 100 steps, the firmware allows 50
        assert state.target_temp == 25.0
        steps = [int(cmd["TargetStep"]) for cmd in server.device.commands if "TargetStep" in cmd]
        assert steps == [50, 50]
    finally:
        backend.close()


def test_no_command_is_sent_for_the_current_setpoint(server):
    backend = make_backend(server)
    backend.open()
    try:
        backend.set_setpoint(DEVICE_ID, 20.0)
        assert [cmd for cmd in server.device.commands if "TargetStep" in cmd] == []
    finally:
        backend.close()


def test_malformed_api_state_does_not_crash_the_poller(server):
    server._handler_cls.malformed = True  # noqa: SLF001 - test seam
    backend = make_backend(server)
    backend.open()
    seen = []
    subscription = backend.subscribe(seen.append).start()  # poller keeps running on garbage
    try:
        assert subscription.active
        server._handler_cls.malformed = False  # noqa: SLF001
        assert backend.get_state(DEVICE_ID).available is True
    finally:
        subscription.close()
        backend.close()
