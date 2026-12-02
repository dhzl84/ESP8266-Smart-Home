"""The configuration switch: one environment variable, no code change.

These tests are the acceptance check for "both backends pass the same scenario":
they build the backend the way an operator does - from ``THERMOSTAT_*``
environment variables - and prove that flipping ``THERMOSTAT_BACKEND`` selects
the other transport for the *same* device list.
"""

from __future__ import annotations

import pytest

from tests.e2e.fake_device import FakeThermostat, ThermostatCore
from tests.e2e.support import DEVICE_ID, run_operator_scenario, wait_until

from thermostat.backend import ThermostatBackend
from thermostat.config import (
    BACKEND_MQTT,
    BACKEND_NATIVE,
    DEFAULT_BACKEND,
    SUPPORTED_BACKENDS,
    settings_from_env,
)
from thermostat.factory import create_backend
from thermostat.types import Mode

pytestmark = pytest.mark.e2e


def test_default_backend_is_mqtt(monkeypatch) -> None:
    """An unset/blank variable keeps today's behaviour: MQTT."""
    monkeypatch.delenv("THERMOSTAT_BACKEND", raising=False)
    assert settings_from_env({}).backend == BACKEND_MQTT
    assert settings_from_env({"THERMOSTAT_BACKEND": "  "}).backend == BACKEND_MQTT
    assert DEFAULT_BACKEND == BACKEND_MQTT


def test_unknown_backend_is_rejected() -> None:
    with pytest.raises(ValueError):
        settings_from_env({"THERMOSTAT_BACKEND": "carrier-pigeon"})
    assert set(SUPPORTED_BACKENDS) == {BACKEND_MQTT, BACKEND_NATIVE}


@pytest.mark.parametrize("backend_name", [BACKEND_MQTT, BACKEND_NATIVE])
def test_same_scenario_on_both_backends(backend_name, broker, request) -> None:
    """Identical device list, identical scenario, one variable flips the transport."""

    def build() -> tuple[ThermostatBackend, FakeThermostat]:
        sim = FakeThermostat(ThermostatCore(device_id=DEVICE_ID, name="Living Room"))
        request.addfinalizer(sim.stop)
        if backend_name == BACKEND_NATIVE:
            sim.start_native()
            env = {
                "THERMOSTAT_BACKEND": BACKEND_NATIVE,
                "THERMOSTAT_DEVICES": (
                    '[{"id": "%s", "name": "Living Room", "host": "127.0.0.1", "port": %d}]'
                    % (DEVICE_ID, sim.port or 0)
                ),
                "THERMOSTAT_HTTP_TIMEOUT": "2",
                "THERMOSTAT_POLL_INTERVAL": "0.25",
                "THERMOSTAT_MAX_STATE_AGE": "0",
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
        backend = create_backend(settings_from_env(env))
        request.addfinalizer(backend.close)
        backend.open()
        return backend, sim

    backend, sim = build()
    assert backend.backend_name == backend_name
    assert isinstance(backend, ThermostatBackend)
    assert wait_until(lambda: backend.get_state(DEVICE_ID).available)

    run_operator_scenario(backend, sim)
    # the transport really was the selected one
    assert backend.get_state(DEVICE_ID).backend == backend_name
    assert backend.get_state(DEVICE_ID).mode is Mode.HEAT


def test_switch_keeps_the_device_list_working(broker, request) -> None:
    """The same ``THERMOSTAT_DEVICES`` JSON is valid for both backends."""
    sim = FakeThermostat(ThermostatCore(device_id=DEVICE_ID))
    request.addfinalizer(sim.stop)
    sim.start_native()
    sim.start_mqtt("127.0.0.1", broker.port)

    devices = '[{"id": "%s", "name": "Living Room", "host": "127.0.0.1", "port": %d}]' % (
        DEVICE_ID,
        sim.port or 0,
    )
    native = create_backend(settings_from_env({
        "THERMOSTAT_BACKEND": BACKEND_NATIVE,
        "THERMOSTAT_DEVICES": devices,
        "THERMOSTAT_MAX_STATE_AGE": "0",
    }))
    request.addfinalizer(native.close)
    native.open()

    mqtt_backend = create_backend(settings_from_env({
        "THERMOSTAT_BACKEND": BACKEND_MQTT,
        "THERMOSTAT_DEVICES": devices,
        "THERMOSTAT_MQTT_HOST": "127.0.0.1",
        "THERMOSTAT_MQTT_PORT": str(broker.port),
        "THERMOSTAT_MQTT_CLIENT_ID": "thermostat-switch-shared",
        "THERMOSTAT_MQTT_KEEPALIVE": "10",
    }))
    request.addfinalizer(mqtt_backend.close)
    mqtt_backend.open()

    assert wait_until(lambda: native.get_state(DEVICE_ID).available)
    assert wait_until(lambda: mqtt_backend.get_state(DEVICE_ID).available)
    assert native.get_state(DEVICE_ID).target_temp == mqtt_backend.get_state(DEVICE_ID).target_temp
    assert native.get_state(DEVICE_ID).current_temp == mqtt_backend.get_state(DEVICE_ID).current_temp
