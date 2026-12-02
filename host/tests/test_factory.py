#  Copyright (c) 2026 dhzl84
#  Distributed under the terms of the GNU General Public License v3.0, see LICENSE in the repository root.
"""The configuration switch (design 7.1): one variable decides the transport.

This is the acceptance test of the card: `THERMOSTAT_BACKEND` changes the
backend, nothing else in the call path changes.
"""

from __future__ import annotations

import json

import pytest

from thermostat import (
    BACKEND_BOTH,
    BACKEND_MQTT,
    BACKEND_NATIVE,
    BackendSettings,
    CompositeBackend,
    DeviceConfig,
    MqttThermostatBackend,
    NativeThermostatBackend,
    build_backend,
    parse_devices,
    reset_backend,
    settings_from_env,
)

from fakes import DEVICE_ID, FakeBroker, FakeThermostat
from conftest import MockThermostat


def env(**overrides: str) -> dict[str, str]:
    base = {"THERMOSTAT_DEVICES": json.dumps([{"id": DEVICE_ID, "host": "127.0.0.1", "port": 9}])}
    base.update(overrides)
    return base


def test_missing_variables_keep_the_mqtt_path():
    settings = settings_from_env({})
    assert settings.backend == BACKEND_MQTT
    assert settings.mqtt.port == 1883
    assert settings.mqtt.prefix == "homeassistant"
    assert settings.devices == ()


def test_backend_selection_from_the_environment():
    for value in ("mqtt", "MQTT", " mqtt "):
        assert settings_from_env({"THERMOSTAT_BACKEND": value}).backend == BACKEND_MQTT
    assert settings_from_env({"THERMOSTAT_BACKEND": "native"}).backend == BACKEND_NATIVE
    assert settings_from_env({"THERMOSTAT_BACKEND": "both"}).backend == BACKEND_BOTH


def test_unknown_backend_fails_loudly():
    with pytest.raises(ValueError, match="THERMOSTAT_BACKEND"):
        settings_from_env({"THERMOSTAT_BACKEND": "websocket"})
    with pytest.raises(ValueError):
        BackendSettings(backend="coap")


def test_the_config_value_picks_the_adapter():
    mqtt_backend = build_backend(settings_from_env(env()), mqtt_client=FakeBroker([FakeThermostat()]))
    assert isinstance(mqtt_backend, MqttThermostatBackend)
    assert mqtt_backend.backend_name == "mqtt"

    native_backend = build_backend(settings_from_env(env(THERMOSTAT_BACKEND="native")))
    assert isinstance(native_backend, NativeThermostatBackend)
    assert native_backend.backend_name == "native"


def test_switching_the_value_switches_the_backend_and_nothing_else():
    devices = parse_devices([{"id": DEVICE_ID, "host": "127.0.0.1", "port": 9}])
    broker = FakeBroker([FakeThermostat()])
    mqtt_backend = build_backend(
        BackendSettings(backend=BACKEND_MQTT, devices=devices), mqtt_client=broker
    )
    native_backend = build_backend(BackendSettings(backend=BACKEND_NATIVE, devices=devices))
    assert type(mqtt_backend) is not type(native_backend)
    for backend in (mqtt_backend, native_backend):
        # identical inventory through the same interface - no other code differs
        assert backend._known_device_ids() == (DEVICE_ID,)  # noqa: SLF001 - the inventory
        assert {"set_setpoint", "set_mode"} <= set(backend.capabilities)


def test_both_runs_mqtt_as_writer_and_native_as_shadow():
    settings = settings_from_env(env(THERMOSTAT_BACKEND="both"))
    backend = build_backend(settings, mqtt_client=FakeBroker([FakeThermostat()]))
    assert isinstance(backend, CompositeBackend)
    assert backend.backend_name == "both"
    assert any(isinstance(b, NativeThermostatBackend) for b in backend._shadows)  # noqa: SLF001


def test_a_per_device_override_routes_that_device():
    settings = settings_from_env(
        {
            "THERMOSTAT_BACKEND": "native",
            "THERMOSTAT_DEVICES": json.dumps(
                [
                    {"id": "aaaa", "host": "127.0.0.1", "port": 9},
                    {"id": "bbbb", "host": "127.0.0.1", "port": 9, "backend": "mqtt"},
                ]
            ),
        }
    )
    backend = build_backend(settings, mqtt_client=FakeBroker([FakeThermostat(device_id="bbbb")]))
    assert isinstance(backend, CompositeBackend)
    assert isinstance(backend._routes["aaaa"], NativeThermostatBackend)  # noqa: SLF001
    assert isinstance(backend._routes["bbbb"], MqttThermostatBackend)  # noqa: SLF001


def test_the_registry_is_the_only_place_a_name_is_resolved():
    from thermostat.factory import BACKEND_REGISTRY

    assert set(BACKEND_REGISTRY) == {BACKEND_MQTT, BACKEND_NATIVE}


def test_a_new_transport_is_one_registry_entry(monkeypatch):
    import thermostat.factory as factory_module
    from thermostat.backend import BackendBase
    from thermostat.config import MqttSettings
    from thermostat.types import DeviceInfo

    class NullBackend(BackendBase):
        backend_name = "null"

        async def start(self) -> None:
            self._started = True

        async def stop(self) -> None:
            self._stopped = True

        async def list_devices(self):
            return [DeviceInfo(device_id="x", backend="null")]

        async def get_state(self, device_id):
            return await super().get_state(device_id)

        async def set_setpoint(self, device_id, celsius):
            raise NotImplementedError

        async def set_mode(self, device_id, mode):
            raise NotImplementedError

    calls = []

    def factory(settings, devices, **kwargs):
        calls.append((settings, devices))
        return NullBackend([d.device_id for d in devices])

    factory_module.register_backend("null", factory)
    import thermostat.config as config_module

    monkeypatch.setattr(config_module, "SUPPORTED_BACKENDS", (*config_module.SUPPORTED_BACKENDS, "null"))
    try:
        backend = build_backend(
            BackendSettings(
                backend="null",
                devices=parse_devices('["x"]'),
                mqtt=MqttSettings(),
            )
        )
        assert isinstance(backend, NullBackend)
        assert calls and calls[0][1][0].device_id == "x"
    finally:
        factory_module.BACKEND_REGISTRY.pop("null", None)


def test_devices_accept_objects_and_plain_ids():
    devices = parse_devices(
        '[{"id": "a1", "name": "Kitchen", "host": "10.0.0.5", "port": 81, "token": "t"}, "b2"]'
    )
    assert [d.device_id for d in devices] == ["a1", "b2"]
    assert devices[0].host == "10.0.0.5" and devices[0].port == 81 and devices[0].token == "t"


def test_device_list_errors_are_reported():
    with pytest.raises(ValueError, match="JSON"):
        parse_devices("not json")
    with pytest.raises(ValueError, match="array"):
        parse_devices("{}")
    with pytest.raises(ValueError, match="without id"):
        parse_devices('[{"name": "no id"}]')
    with pytest.raises(ValueError, match="duplicate"):
        parse_devices('["a", "a"]')
    with pytest.raises(ValueError, match="backend"):
        parse_devices('[{"id": "a", "backend": "carrier-pigeon"}]')


def test_native_needs_a_host_per_device():
    with pytest.raises(ValueError, match="host"):
        build_backend(BackendSettings(backend=BACKEND_NATIVE, devices=(DeviceConfig("no-host"),)))


def test_an_empty_inventory_is_refused():
    with pytest.raises(ValueError, match="no thermostats"):
        build_backend(BackendSettings(backend=BACKEND_MQTT))


def test_numeric_settings_are_parsed_and_validated():
    settings = settings_from_env(
        {
            "THERMOSTAT_MQTT_PORT": "8883",
            "THERMOSTAT_MQTT_QOS": "0",
            "THERMOSTAT_HTTP_TIMEOUT": "2.5",
            "THERMOSTAT_POLL_INTERVAL": "4",
            "THERMOSTAT_OFFLINE_AFTER": "40",
        }
    )
    assert settings.mqtt.port == 8883
    assert settings.mqtt.qos == 0
    assert settings.native.timeout == 2.5
    assert settings.native.poll_interval == 4.0
    assert settings.native.offline_after_polls == 10  # 40 s / 4 s
    with pytest.raises(ValueError, match="integer"):
        settings_from_env({"THERMOSTAT_MQTT_PORT": "not-a-port"})
    with pytest.raises(ValueError, match="number"):
        settings_from_env({"THERMOSTAT_HTTP_TIMEOUT": "soon"})


def test_a_config_file_is_read_and_the_environment_wins(tmp_path):
    config_file = tmp_path / "thermostat.json"
    config_file.write_text(
        json.dumps(
            {
                "thermostat": {
                    "backend": "native",
                    "poll_interval_s": 5,
                    "devices": [{"id": "file-device", "host": "10.0.0.60"}],
                }
            }
        ),
        encoding="utf-8",
    )
    from_file = settings_from_env({"THERMOSTAT_CONFIG": str(config_file)})
    assert from_file.backend == BACKEND_NATIVE
    assert from_file.devices[0].host == "10.0.0.60"
    assert from_file.native.poll_interval == 5.0

    overridden = settings_from_env(
        {"THERMOSTAT_CONFIG": str(config_file), "THERMOSTAT_BACKEND": "mqtt"}
    )
    assert overridden.backend == BACKEND_MQTT
    with pytest.raises(ValueError, match="does not exist"):
        settings_from_env({"THERMOSTAT_CONFIG": str(tmp_path / "missing.json")})


def test_credentials_come_from_the_environment():
    settings = settings_from_env(
        {"THERMOSTAT_MQTT_USERNAME": "ha", "THERMOSTAT_MQTT_PASSWORD": "secret", "THERMOSTAT_MQTT_HOST": "broker"}
    )
    assert (settings.mqtt.username, settings.mqtt.password, settings.mqtt.host) == ("ha", "secret", "broker")


async def test_get_backend_is_process_wide_and_resettable(monkeypatch):
    import thermostat

    reset_backend()
    mock = MockThermostat(delay=0.02)
    mock.start()
    monkeypatch.setenv("THERMOSTAT_BACKEND", "native")
    monkeypatch.setenv(
        "THERMOSTAT_DEVICES", json.dumps([{"id": DEVICE_ID, "host": "127.0.0.1", "port": mock.port}])
    )
    monkeypatch.setenv("THERMOSTAT_POLL_INTERVAL", "0")
    try:
        first = thermostat.get_backend()
        second = thermostat.get_backend()
        assert first is second
        assert isinstance(first, NativeThermostatBackend)
        await first.start()
        assert (await first.get_state(DEVICE_ID)).available is True
        await first.stop()
    finally:
        reset_backend()
        mock.stop()
    assert thermostat.factory._instance is None  # noqa: SLF001
