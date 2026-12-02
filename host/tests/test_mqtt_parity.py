#  Copyright (c) 2026 dhzl84
#  Distributed under the terms of the MIT license, see LICENSE in the repository root.
"""Wire level regression tests for the MQTT adapter.

These tests freeze the firmware contract (src/c_mqtt.cpp, src/main.cpp): the
topics, the retained/QoS flags, the command payloads and the exact state JSON
that ``mqttHelper::buildStateJSON()`` emits. If one of them fails, an existing
Home Assistant installation would break - which is exactly what must not happen
when ``THERMOSTAT_BACKEND=mqtt`` keeps running.
"""

from __future__ import annotations

import pytest

from thermostat import Mode
from thermostat.errors import ProtocolError
from thermostat.mqtt_backend import (
    MqttDevice,
    MqttThermostatBackend,
    availability_topic,
    mode_cmd_topic,
    parse_state_payload,
    state_from_payload,
    state_topic,
    target_temp_cmd_topic,
)

from conftest import wait_until
from fakes import DEVICE_ID, FakeBroker, FakeThermostat


# The firmware's snprintf() template, copied from src/c_mqtt.cpp:buildStateJSON().
FIRMWARE_STATE_JSON = (
    "{\n"
    '  "name":"%s",\n'
    '  "dev":"%s",\n'
    '  "mode":"%s",\n'
    '  "state":"%s",\n'
    '  "target_temp":"%s",\n'
    '  "current_temp":"%s",\n'
    '  "humidity":"%s",\n'
    '  "hysteresis":"%s",\n'
    '  "sens_status":"%s",\n'
    '  "sens_scale":"%d",\n'
    '  "sens_offs":"%s",\n'
    '  "fw":"%s",\n'
    '  "ip":"%s"\n'
    "}"
)


def firmware_payload(
    name: str = "Wohnzimmer",
    dev: str = DEVICE_ID,
    mode: str = "heat",
    state: str = "heating",
    target: str = "21.5",
    current: str = "20.9",
    humidity: str = "44.1",
    hysteresis: str = "0.5",
    sens_status: str = "ok",
    calib_factor: int = 100,
    calib_offset: str = "0.0",
    fw: str = "2026.11.10",
    ip: str = "10.0.0.51",
) -> str:
    return FIRMWARE_STATE_JSON % (
        name,
        dev,
        mode,
        state,
        target,
        current,
        humidity,
        hysteresis,
        sens_status,
        calib_factor,
        calib_offset,
        fw,
        ip,
    )


def test_topic_layout_matches_the_firmware():
    assert state_topic(DEVICE_ID) == f"homeassistant/climate/{DEVICE_ID}/thermostat/state"
    assert availability_topic(DEVICE_ID) == f"homeassistant/climate/{DEVICE_ID}/thermostat/availability"
    assert target_temp_cmd_topic(DEVICE_ID) == f"homeassistant/climate/{DEVICE_ID}/thermostat/targetTempCmd"
    assert mode_cmd_topic(DEVICE_ID) == f"homeassistant/climate/{DEVICE_ID}/thermostat/thermostatModeCmd"


def test_topic_prefix_is_configurable():
    assert state_topic("abc", prefix="ha") == "ha/climate/abc/thermostat/state"


def test_the_firmware_state_json_parses_into_the_interface_snapshot():
    data = parse_state_payload(firmware_payload(), DEVICE_ID)
    state = state_from_payload(data, DEVICE_ID, available=True)
    assert state.device_id == DEVICE_ID
    assert state.name == "Wohnzimmer"
    assert state.mode is Mode.HEAT
    assert state.heating is True
    assert state.target_temp == 21.5
    assert state.current_temp == 20.9
    assert state.humidity == 44.1
    assert state.hysteresis == 0.5
    assert state.sensor_ok is True
    assert state.ip == "10.0.0.51"
    assert state.firmware == "2026.11.10"


def test_the_firmware_none_sentinel_becomes_none():
    payload = firmware_payload(current="None", humidity="None", sens_status="error")
    state = state_from_payload(parse_state_payload(payload, DEVICE_ID), DEVICE_ID, available=True)
    assert state.current_temp is None
    assert state.humidity is None
    assert state.sensor_ok is False


def test_malformed_payload_is_a_typed_error():
    with pytest.raises(ProtocolError):
        parse_state_payload("{not json", DEVICE_ID)
    with pytest.raises(ProtocolError):
        parse_state_payload("[]", DEVICE_ID)


@pytest.fixture()
def mqtt_setup():
    device = FakeThermostat()
    broker = FakeBroker([device])
    backend = MqttThermostatBackend(broker, [MqttDevice(device.device_id, device.name)], connect_args=("broker", 1883))
    backend.open()
    broker.set_availability(device.device_id, True)
    broker.publish_state(device.device_id)
    yield backend, broker, device
    backend.close()


def test_open_subscribes_state_and_availability(mqtt_setup):
    _backend, broker, device = mqtt_setup
    subscribed = {topic for topic, _qos in broker.subscriptions}
    assert topic_matches(subscribed, state_topic(device.device_id))
    assert topic_matches(subscribed, availability_topic(device.device_id))


def topic_matches(subscribed: set[str], expected: str) -> bool:
    return expected in subscribed


def test_setpoint_command_is_the_decimal_string_home_assistant_sends(mqtt_setup):
    backend, broker, device = mqtt_setup
    backend.set_setpoint(device.device_id, 21.5)
    payloads = broker.published_payloads(target_temp_cmd_topic(device.device_id))
    assert payloads == ["21.5"]
    _topic, _payload, qos, retain = next(
        entry for entry in broker.published if entry[0] == target_temp_cmd_topic(device.device_id)
    )
    assert (qos, retain) == (1, False)


def test_mode_command_is_heat_or_off(mqtt_setup):
    backend, broker, device = mqtt_setup
    backend.set_mode(device.device_id, Mode.OFF)
    backend.set_mode(device.device_id, Mode.HEAT)
    assert broker.published_payloads(mode_cmd_topic(device.device_id)) == ["off", "heat"]


def test_state_payload_is_published_retained_with_qos_1_by_the_device(mqtt_setup):
    _backend, broker, device = mqtt_setup
    broker.publish_state(device.device_id)
    topic, _payload, qos, retain = broker.published[-1]
    assert topic == state_topic(device.device_id)
    assert (qos, retain) == (1, True)


def test_last_will_offline_marks_the_device_unavailable(mqtt_setup):
    backend, broker, device = mqtt_setup
    assert backend.get_state(device.device_id).available is True
    broker.set_availability(device.device_id, False)
    assert backend.get_state(device.device_id).available is False


def test_link_loss_marks_every_device_offline(mqtt_setup):
    backend, broker, device = mqtt_setup
    assert backend.get_state(device.device_id).available is True
    broker.drop_connection()
    assert backend.get_state(device.device_id).available is False


def test_a_malformed_state_message_keeps_the_last_good_state(mqtt_setup):
    backend, broker, device = mqtt_setup
    good = backend.get_state(device.device_id)
    broker.deliver(state_topic(device.device_id), b"{\n  broken")
    assert backend.get_state(device.device_id).target_temp == good.target_temp


def test_messages_on_foreign_topics_are_ignored(mqtt_setup):
    backend, broker, device = mqtt_setup
    before = backend.get_state(device.device_id)
    broker.deliver("homeassistant/climate/other/thermostat/state", firmware_payload(dev="other"))
    assert backend.get_state(device.device_id).target_temp == before.target_temp
    assert [d.device_id for d in backend.list_devices()] == [device.device_id]


def test_no_connection_is_reported_as_device_unreachable():
    device = FakeThermostat()
    broker = FakeBroker([device])
    backend = MqttThermostatBackend(broker, [MqttDevice(device.device_id)])
    backend.open()  # never connected: the broker refuses publishes
    try:
        assert wait_until(lambda: not broker.connected, timeout=0.1)
        assert backend.get_state(device.device_id).available is False
    finally:
        backend.close()
