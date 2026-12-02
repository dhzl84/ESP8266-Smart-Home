"""The configuration switch: one environment variable, no code change.

These tests are the acceptance check for "both backends pass the same scenario":
they build the backend the way an operator does - from ``THERMOSTAT_*``
environment variables - and prove that flipping ``THERMOSTAT_BACKEND`` selects
the other transport for the *same* device list.
"""

from __future__ import annotations

import pytest

from tests.e2e.fake_device import FakeThermostat, ThermostatCore
from tests.e2e.support import DEVICE_ID, _available, run_operator_scenario, wait_until

from thermostat.backend import ThermostatBackend
from thermostat.config import (
    BACKEND_BOTH,
    BACKEND_MQTT,
    BACKEND_NATIVE,
    DEFAULT_BACKEND,
    SUPPORTED_BACKENDS,
    settings_from_env,
)
from thermostat.factory import build_backend
from thermostat.types import Mode

pytestmark = pytest.mark.e2e


def test_default_backend_is_mqtt() -> None:
    """An unset/blank variable keeps today's behaviour: MQTT."""
    assert settings_from_env({}).backend == BACKEND_MQTT
    assert settings_from_env({"THERMOSTAT_BACKEND": "  "}).backend == BACKEND_MQTT
    assert DEFAULT_BACKEND == BACKEND_MQTT


def test_unknown_backend_is_rejected() -> None:
    with pytest.raises(ValueError):
        settings_from_env({"THERMOSTAT_BACKEND": "carrier-pigeon"})
    assert set(SUPPORTED_BACKENDS) == {BACKEND_MQTT, BACKEND_NATIVE, BACKEND_BOTH}


def _native_inventory(sim: FakeThermostat) -> str:
    return '[{"id": "%s", "name": "Living Room", "host": "127.0.0.1", "port": %d}]' % (
        DEVICE_ID,
        sim.port or 0,
    )


@pytest.mark.parametrize("backend_name", [BACKEND_MQTT, BACKEND_NATIVE])
async def test_same_scenario_on_both_backends(backend_name, broker, request) -> None:
    """Identical device list, identical scenario, one variable flips the transport."""
    sim = FakeThermostat(ThermostatCore(device_id=DEVICE_ID, name="Living Room"))
    request.addfinalizer(sim.stop)
    if backend_name == BACKEND_NATIVE:
        sim.start_native()
        env = {
            "THERMOSTAT_BACKEND": BACKEND_NATIVE,
            "THERMOSTAT_DEVICES": _native_inventory(sim),
            "THERMOSTAT_HTTP_TIMEOUT": "2",
            "THERMOSTAT_POLL_INTERVAL": "0.25",
            "THERMOSTAT_OFFLINE_AFTER": "0.5",
        }
    else:
        sim.start_mqtt("127.0.0.1", broker.port)
        env = {
            "THERMOSTAT_BACKEND": BACKEND_MQTT,
            "THERMOSTAT_DEVICES": '["%s"]' % DEVICE_ID,
            "THERMOSTAT_MQTT_HOST": "127.0.0.1",
            "THERMOSTAT_MQTT_PORT": str(broker.port),
            "THERMOSTAT_MQTT_CLIENT_ID": "thermostat-switch-%s" % backend_name,
            "THERMOSTAT_MQTT_KEEPALIVE": "10",
        }

    backend = build_backend(settings_from_env(env))
    await backend.start()
    try:
        assert backend.backend_name == backend_name
        assert isinstance(backend, ThermostatBackend)
        assert await wait_until(lambda: _available(backend)), "the device never became available"

        await run_operator_scenario(backend, sim)
        # the transport really was the selected one
        state = await backend.get_state(DEVICE_ID)
        assert state.source == backend_name
        assert state.mode is Mode.HEAT
    finally:
        await backend.stop()


async def test_switch_keeps_the_device_list_working(broker, request) -> None:
    """The same ``THERMOSTAT_DEVICES`` JSON is valid for both backends."""
    sim = FakeThermostat(ThermostatCore(device_id=DEVICE_ID))
    request.addfinalizer(sim.stop)
    sim.start_native()
    sim.start_mqtt("127.0.0.1", broker.port)

    devices = _native_inventory(sim)
    native = build_backend(
        settings_from_env(
            {
                "THERMOSTAT_BACKEND": BACKEND_NATIVE,
                "THERMOSTAT_DEVICES": devices,
                "THERMOSTAT_POLL_INTERVAL": "0.25",
            }
        )
    )
    mqtt_backend = build_backend(
        settings_from_env(
            {
                "THERMOSTAT_BACKEND": BACKEND_MQTT,
                "THERMOSTAT_DEVICES": devices,
                "THERMOSTAT_MQTT_HOST": "127.0.0.1",
                "THERMOSTAT_MQTT_PORT": str(broker.port),
                "THERMOSTAT_MQTT_CLIENT_ID": "thermostat-switch-shared",
                "THERMOSTAT_MQTT_KEEPALIVE": "10",
            }
        )
    )
    await native.start()
    await mqtt_backend.start()
    try:
        assert await wait_until(lambda: _available(native)), "native never saw the device"
        assert await wait_until(lambda: _available(mqtt_backend)), "mqtt never saw the device"
        native_state = await native.get_state(DEVICE_ID)
        mqtt_state = await mqtt_backend.get_state(DEVICE_ID)
        assert native_state.target_c == mqtt_state.target_c
        assert native_state.current_c == mqtt_state.current_c
        assert native_state.mode is mqtt_state.mode
    finally:
        await native.stop()
        await mqtt_backend.stop()


async def test_both_mode_writes_over_mqtt_and_shadows_native(broker, request) -> None:
    """``THERMOSTAT_BACKEND=both``: MQTT writes, native only watches (design 7.3)."""
    sim = FakeThermostat(ThermostatCore(device_id=DEVICE_ID, name="Living Room"))
    request.addfinalizer(sim.stop)
    sim.start_native()
    sim.start_mqtt("127.0.0.1", broker.port)

    backend = build_backend(
        settings_from_env(
            {
                "THERMOSTAT_BACKEND": BACKEND_BOTH,
                "THERMOSTAT_DEVICES": _native_inventory(sim),
                "THERMOSTAT_MQTT_HOST": "127.0.0.1",
                "THERMOSTAT_MQTT_PORT": str(broker.port),
                "THERMOSTAT_MQTT_CLIENT_ID": "thermostat-both",
                "THERMOSTAT_MQTT_KEEPALIVE": "10",
                "THERMOSTAT_POLL_INTERVAL": "0.25",
            }
        )
    )
    await backend.start()
    try:
        assert backend.backend_name == BACKEND_BOTH
        assert await wait_until(lambda: _available(backend)), "the device never became available"
        state = await backend.get_state(DEVICE_ID)
        assert state.source == BACKEND_MQTT, "both mode must write over MQTT"

        result = await backend.set_setpoint(DEVICE_ID, 22.5)
        assert result.accepted is True
        assert sim.wait_until(lambda: sim.core.target == 22.5), "MQTT did not carry the command"
    finally:
        await backend.stop()
