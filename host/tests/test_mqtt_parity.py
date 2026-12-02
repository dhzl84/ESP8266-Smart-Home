#  Copyright (c) 2026 dhzl84
#  Distributed under the terms of the GNU General Public License v3.0, see LICENSE in the repository root.
"""Wire level regression tests for the MQTT adapter.

These freeze the firmware contract (src/c_mqtt.cpp, src/main.cpp): topics,
retained/QoS flags, command payloads and the exact state JSON that
``mqttHelper::buildStateJSON()`` emits. If one of them fails, an existing Home
Assistant installation would break - which must not happen while
``THERMOSTAT_BACKEND=mqtt`` keeps running.
"""

from __future__ import annotations

import pytest

from thermostat import CommandTimeout, DeviceOffline, Mode
from thermostat.errors import ProtocolError
from thermostat.mqtt_backend import (
    MqttDevice,
    MqttThermostatBackend,
    availability_topic,
    command_topic,
    mode_cmd_topic,
    outside_temperature_topic,
    parse_state_payload,
    state_from_payload,
    state_topic,
    target_temp_cmd_topic,
)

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
    assert command_topic(DEVICE_ID, "/changeName") == f"homeassistant/climate/{DEVICE_ID}/thermostat/changeName"
    assert outside_temperature_topic() == "homeassistant/outsideTemperature"


def test_the_firmware_state_json_parses_into_the_interface_snapshot():
    state = state_from_payload(parse_state_payload(firmware_payload(), DEVICE_ID), DEVICE_ID, available=True)
    assert state.device_id == DEVICE_ID
    assert state.name == "Wohnzimmer"
    assert state.mode is Mode.HEAT
    assert state.relay.value == "heating"
    assert state.target_c == 21.5
    assert state.current_c == 20.9
    assert state.humidity_pct == 44.1
    assert state.hysteresis_c == 0.5
    assert state.sensor.value == "ok"
    assert state.calibration.factor == 100
    assert state.calibration.offset == 0.0
    assert state.ip == "10.0.0.51"
    assert state.firmware == "2026.11.10"
    assert state.source == "mqtt"
    assert state.available is True


def test_the_firmware_none_sentinel_becomes_none():
    payload = firmware_payload(current="None", humidity="None", sens_status="error")
    state = state_from_payload(parse_state_payload(payload, DEVICE_ID), DEVICE_ID, available=True)
    assert state.current_c is None
    assert state.humidity_pct is None
    assert state.sensor.value == "error"


def test_malformed_payload_is_a_typed_error():
    with pytest.raises(ProtocolError):
        parse_state_payload("{not json", DEVICE_ID)
    with pytest.raises(ProtocolError):
        parse_state_payload("[]", DEVICE_ID)


@pytest.fixture()
async def mqtt():
    device = FakeThermostat()
    broker = FakeBroker([device])
    backend = MqttThermostatBackend(
        broker,
        [MqttDevice(device.device_id, device.name)],
        connect_args=("broker.test", 1883),
        confirm_timeout=0.3,
    )
    await backend.start()
    broker.set_availability(device.device_id, True)
    broker.publish_state(device.device_id)
    try:
        yield backend, broker, device
    finally:
        await backend.stop()


async def test_start_subscribes_state_and_availability(mqtt):
    _backend, broker, device = mqtt
    subscribed = {topic for topic, _qos in broker.subscriptions}
    assert state_topic(device.device_id) in subscribed
    assert availability_topic(device.device_id) in subscribed


async def test_setpoint_command_is_the_decimal_string_home_assistant_sends(mqtt):
    backend, broker, device = mqtt
    result = await backend.set_setpoint(device.device_id, 21.5)
    assert result.accepted is True
    assert broker.published_payloads(target_temp_cmd_topic(device.device_id)) == ["21.5"]
    _topic, _payload, qos, retain = next(
        entry for entry in broker.published if entry[0] == target_temp_cmd_topic(device.device_id)
    )
    assert (qos, retain) == (1, False)


async def test_mode_command_is_heat_or_off(mqtt):
    backend, broker, device = mqtt
    await backend.set_mode(device.device_id, Mode.OFF)
    await backend.set_mode(device.device_id, Mode.HEAT)
    assert broker.published_payloads(mode_cmd_topic(device.device_id)) == ["off", "heat"]


async def test_hysteresis_and_calibration_payloads_match_the_firmware(mqtt):
    backend, broker, device = mqtt
    await backend.set_hysteresis(device.device_id, 0.7)
    await backend.set_calibration(device.device_id, factor=105, offset=-0.3)
    assert broker.published_payloads(command_topic(device.device_id, "/changeHysteresis")) == ["7"]
    assert broker.published_payloads(command_topic(device.device_id, "/changeSensorCalib")) == ["-3;105"]


async def test_restart_and_update_are_deferred_presses(mqtt):
    backend, broker, device = mqtt
    restart = await backend.request_restart(device.device_id)
    update = await backend.request_firmware_update(device.device_id)
    assert restart.deferred is True and update.deferred is True
    assert broker.published_payloads(command_topic(device.device_id, "/systemRestartRequest")) == ["PRESS"]
    assert broker.published_payloads(command_topic(device.device_id, "/updateFirmware")) == ["PRESS"]


async def test_set_name_publishes_and_reports_deferred(mqtt):
    backend, broker, device = mqtt
    result = await backend.set_name(device.device_id, "Kueche")
    assert result.deferred is True
    assert broker.published_payloads(command_topic(device.device_id, "/changeName")) == ["Kueche"]


async def test_state_payload_is_retained_with_qos_1(mqtt):
    _backend, broker, device = mqtt
    broker.publish_state(device.device_id)
    topic, _payload, qos, retain = broker.published[-1]
    assert topic == state_topic(device.device_id)
    assert (qos, retain) == (1, True)


async def test_last_will_offline_blocks_commands(mqtt):
    backend, broker, device = mqtt
    assert (await backend.get_state(device.device_id)).available is True
    broker.set_availability(device.device_id, False)
    assert (await backend.get_state(device.device_id)).available is False
    with pytest.raises(DeviceOffline):
        await backend.set_setpoint(device.device_id, 21.0)


async def test_link_loss_marks_every_device_offline(mqtt):
    backend, broker, device = mqtt
    broker.drop_connection()
    assert (await backend.get_state(device.device_id)).available is False


async def test_a_malformed_state_message_keeps_the_last_good_state(mqtt):
    backend, broker, device = mqtt
    good = await backend.get_state(device.device_id)
    broker.deliver(state_topic(device.device_id), b"{\n  broken")
    assert (await backend.get_state(device.device_id)).target_c == good.target_c


async def test_messages_on_foreign_topics_are_ignored(mqtt):
    backend, broker, device = mqtt
    before = await backend.get_state(device.device_id)
    broker.deliver("homeassistant/climate/other/thermostat/state", firmware_payload(dev="other"))
    assert (await backend.get_state(device.device_id)).target_c == before.target_c
    assert [d.device_id for d in await backend.list_devices()] == [device.device_id]


async def test_a_command_nobody_confirms_raises_command_timeout(mqtt):
    backend, broker, device = mqtt
    broker.ignore_commands = True  # the device never publishes the new state
    with pytest.raises(CommandTimeout):
        await backend.set_setpoint(device.device_id, 22.0)


async def test_no_connection_is_reported_as_device_offline():
    device = FakeThermostat()
    broker = FakeBroker([device])
    backend = MqttThermostatBackend(broker, [MqttDevice(device.device_id)], confirm_timeout=0.2)
    # never started/connected: the broker refuses publishes
    try:
        assert (await backend.get_state(device.device_id)).available is False
        with pytest.raises(DeviceOffline):
            await backend.set_setpoint(device.device_id, 21.0)
    finally:
        await backend.stop()
