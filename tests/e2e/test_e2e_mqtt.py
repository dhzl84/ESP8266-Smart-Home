"""End-to-end tests of the legacy MQTT thermostat path.

Same simulated firmware, same interface, but the transport is a real MQTT
session: the device publishes retained state and a retained availability topic,
the backend subscribes and publishes commands to the firmware's command topics.
The broker is :mod:`fake_broker`, a minimal MQTT 3.1.1 server running on
loopback, so no system service is needed in CI.
"""

from __future__ import annotations

import asyncio

import pytest

from tests.e2e.support import DEVICE_ID, _unavailable, run_operator_scenario, wait_until
from thermostat.errors import DeviceOffline

pytestmark = pytest.mark.e2e

BASE = "homeassistant/climate/5ccf7f1a2b3c/thermostat"


async def test_mqtt_operator_scenario(mqtt_backend, device) -> None:
    """Read, set setpoint, set mode, power cut, power back - over the broker."""
    assert mqtt_backend.backend_name == "mqtt"
    assert await wait_until(lambda: _available(mqtt_backend))
    await run_operator_scenario(mqtt_backend, device)


async def _available(backend) -> bool:
    return (await backend.get_state(DEVICE_ID)).available


async def test_mqtt_availability_round_trip(mqtt_backend, device, broker) -> None:
    """Availability is a retained topic: online, offline on power loss, online again."""
    assert await wait_until(lambda: broker.retained.get(f"{BASE}/availability") == b"online")

    device.kill()
    assert await wait_until(lambda: broker.retained.get(f"{BASE}/availability") == b"offline"), (
        "the broker must publish the retained last will when the device disappears"
    )
    assert await wait_until(lambda: _unavailable(mqtt_backend, DEVICE_ID), timeout=8)
    with pytest.raises(DeviceOffline):
        await mqtt_backend.set_setpoint(DEVICE_ID, 20.0)

    device.restore()
    assert await wait_until(lambda: broker.retained.get(f"{BASE}/availability") == b"online")
    assert await wait_until(lambda: _available(mqtt_backend), timeout=8)


async def test_mqtt_command_wire_format(mqtt_backend, device, broker) -> None:
    """The commands must be the strings the firmware's callback parses."""
    assert await wait_until(lambda: _available(mqtt_backend))
    broker.clear_history()

    await mqtt_backend.set_setpoint(DEVICE_ID, 22.5)
    await mqtt_backend.set_mode(DEVICE_ID, "off")

    # paho publishes from its network thread, so wait for the broker to see it
    assert broker.wait_for(f"{BASE}/targetTempCmd") == b"22.5", broker.messages()
    assert broker.wait_for(f"{BASE}/thermostatModeCmd") == b"off", broker.messages()
    assert device.wait_until(lambda: device.core.target == 22.5)
    assert device.wait_until(lambda: device.core.mode == "off")


async def test_mqtt_state_fields_from_firmware_payload(mqtt_backend, device) -> None:
    """Every field the MQTT payload carries ends up in the snapshot."""
    assert await wait_until(lambda: _available(mqtt_backend))
    state = await mqtt_backend.get_state(DEVICE_ID)
    assert state.name == "Living Room"
    assert state.firmware == "2026.11.10"
    assert state.ip == "127.0.0.1"
    assert state.hysteresis_c == 0.5
    assert state.current_c == 20.4
    assert state.humidity_pct == 46.0


async def test_mqtt_retained_state_survives_a_host_restart(mqtt_backend, device, broker) -> None:
    """A host restart must see the last retained state, not an empty cache."""
    assert await wait_until(lambda: _available(mqtt_backend))
    await mqtt_backend.stop()

    # a "restarted process": the device keeps publishing, the broker keeps the
    # retained snapshot, so the new backend learns the state without polling
    device.stop_mqtt_publishing()
    await asyncio.sleep(0.2)

    from tests.e2e.support import mqtt_env
    from thermostat.config import settings_from_env
    from thermostat.factory import build_backend

    restarted = build_backend(settings_from_env(mqtt_env(broker.port, client_id="thermostat-restarted")))
    await restarted.start()
    try:
        assert await wait_until(lambda: _available(restarted)), "retained state never reached the new backend"
        state = await restarted.get_state(DEVICE_ID)
        assert state.target_c == 21.0
    finally:
        await restarted.stop()
