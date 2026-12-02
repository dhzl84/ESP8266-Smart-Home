#  Copyright (c) 2026 dhzl84
#  Distributed under the terms of the MIT license, see LICENSE in the repository root.
"""The configuration switch: one environment variable decides the transport.

This file is the acceptance test of the card: flipping ``THERMOSTAT_BACKEND``
changes the backend, nothing else in the call path changes.
"""

from __future__ import annotations

import pytest

from thermostat import (
    BACKEND_MQTT,
    BACKEND_NATIVE,
    BackendSettings,
    MqttSettings,
    NativeSettings,
    create_backend,
    parse_devices,
    reset_backend,
    settings_from_env,
)
from thermostat.mqtt_backend import MqttThermostatBackend
from thermostat.native_backend import NativeThermostatBackend

from fakes import DEVICE_ID, FakeBroker, FakeThermostat


def env(**overrides: str) -> dict[str, str]:
    base = {"THERMOSTAT_DEVICES": f'["{DEVICE_ID}"]'}
    base.update(overrides)
    return base


def test_missing_variable_keeps_the_mqtt_path():
    settings = settings_from_env({})
    assert settings.backend == BACKEND_MQTT
    assert settings.mqtt.port == 1883
    assert settings.mqtt.prefix == "homeassistant"
    assert settings.devices == ()


def test_backend_selection_from_the_environment():
    for value in ("mqtt", "MQTT", " mqtt "):
        assert settings_from_env({"THERMOSTAT_BACKEND": value}).backend == BACKEND_MQTT
    assert settings_from_env({"THERMOSTAT_BACKEND": "native"}).backend == BACKEND_NATIVE


def test_unknown_backend_is_rejected_with_a_clear_message():
    with pytest.raises(ValueError, match="THERMOSTAT_BACKEND"):
        settings_from_env({"THERMOSTAT_BACKEND": "websocket"})
    with pytest.raises(ValueError):
        BackendSettings(backend="coap")


def test_the_factory_builds_the_adapter_the_config_names():
    broker = FakeBroker([FakeThermostat()])

    mqtt_backend = create_backend(
        settings_from_env(env(THERMOSTAT_BACKEND="mqtt")), mqtt_client=broker
    )
    assert isinstance(mqtt_backend, MqttThermostatBackend)
    assert mqtt_backend.backend_name == "mqtt"

    native_settings = BackendSettings(
        backend=BACKEND_NATIVE,
        devices=parse_devices([{"id": DEVICE_ID, "host": "127.0.0.1"}]),
        native=NativeSettings(poll_interval=0.0),
    )
    native_backend = create_backend(native_settings)
    assert isinstance(native_backend, NativeThermostatBackend)
    assert native_backend.backend_name == "native"


def test_switching_the_config_switches_the_backend_without_other_changes():
    """Same settings object shape, only ``backend`` differs - and the winner changes."""
    devices = parse_devices([{"id": DEVICE_ID, "host": "127.0.0.1", "port": 8081}])
    common = dict(mqtt=MqttSettings(), native=NativeSettings(poll_interval=0.0))

    broker = FakeBroker([FakeThermostat()])
    mqtt_backend = create_backend(BackendSettings(backend=BACKEND_MQTT, devices=devices, **common), mqtt_client=broker)
    native_backend = create_backend(BackendSettings(backend=BACKEND_NATIVE, devices=devices, **common))

    assert type(mqtt_backend) is not type(native_backend)
    for backend in (mqtt_backend, native_backend):
        # the call site below does not know which transport it is talking to
        assert [device.device_id for device in backend.list_devices()] == [DEVICE_ID]


def test_devices_accept_objects_and_plain_ids():
    devices = parse_devices(
        '[{"id": "a1", "name": "Kitchen", "host": "10.0.0.5", "port": 81, "token": "t"}, "b2"]'
    )
    assert [d.device_id for d in devices] == ["a1", "b2"]
    assert devices[0].host == "10.0.0.5"
    assert devices[0].port == 81
    assert devices[0].token == "t"
    assert devices[1].host is None


def test_device_list_errors_are_reported():
    with pytest.raises(ValueError, match="JSON"):
        parse_devices("not json")
    with pytest.raises(ValueError, match="array"):
        parse_devices("{}")
    with pytest.raises(ValueError, match="without id"):
        parse_devices('[{"name": "no id"}]')
    with pytest.raises(ValueError, match="duplicate"):
        parse_devices('["a", "a"]')


def test_native_backend_requires_a_host_per_device():
    settings = BackendSettings(backend=BACKEND_NATIVE, devices=parse_devices('["no-host"]'))
    with pytest.raises(ValueError, match="host"):
        create_backend(settings)


def test_numeric_settings_are_parsed_and_validated():
    settings = settings_from_env(
        {
            "THERMOSTAT_MQTT_PORT": "8883",
            "THERMOSTAT_MQTT_QOS": "0",
            "THERMOSTAT_HTTP_TIMEOUT": "2.5",
            "THERMOSTAT_POLL_INTERVAL": "0",
        }
    )
    assert settings.mqtt.port == 8883
    assert settings.mqtt.qos == 0
    assert settings.native.timeout == 2.5
    assert settings.native.poll_interval == 0.0
    with pytest.raises(ValueError, match="integer"):
        settings_from_env({"THERMOSTAT_MQTT_PORT": "not-a-port"})
    with pytest.raises(ValueError, match="number"):
        settings_from_env({"THERMOSTAT_HTTP_TIMEOUT": "soon"})


def test_credentials_are_read_from_the_environment():
    settings = settings_from_env(
        {"THERMOSTAT_MQTT_USERNAME": "ha", "THERMOSTAT_MQTT_PASSWORD": "secret", "THERMOSTAT_MQTT_HOST": "broker"}
    )
    assert settings.mqtt.username == "ha"
    assert settings.mqtt.password == "secret"
    assert settings.mqtt.host == "broker"


def test_get_backend_is_process_wide_and_resettable(monkeypatch):
    import thermostat

    reset_backend()
    monkeypatch.setenv("THERMOSTAT_BACKEND", "native")
    monkeypatch.setenv("THERMOSTAT_DEVICES", f'[{{"id": "{DEVICE_ID}", "host": "127.0.0.1", "port": 9}}]')
    try:
        first = thermostat.get_backend()
        second = thermostat.get_backend()
        assert first is second
        assert isinstance(first, NativeThermostatBackend)
    finally:
        reset_backend()
    assert thermostat.factory._instance is None
