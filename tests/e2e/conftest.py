"""Fixtures for the thermostat end-to-end tests.

The tests drive the *public* entry point an operator uses - ``THERMOSTAT_*``
environment variables and ``thermostat.factory.create_backend()`` - against a
simulated device on the loopback interface and, for the MQTT path, against a
real (if minimal) broker.  Nothing in here reaches into the adapters, so a test
only passes when the whole chain works: config -> factory -> adapter ->
transport -> device.

Run with::

    python -m pytest tests/e2e -v
"""

from __future__ import annotations

import socket
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
HOST_DIR = REPO_ROOT / "host"
if str(HOST_DIR) not in sys.path:
    sys.path.insert(0, str(HOST_DIR))

from tests.e2e.fake_broker import MqttTestBroker  # noqa: E402
from tests.e2e.fake_device import FakeThermostat, ThermostatCore  # noqa: E402
from tests.e2e.support import mqtt_env, native_env  # noqa: E402

from thermostat.config import settings_from_env  # noqa: E402
from thermostat.factory import create_backend  # noqa: E402


# --------------------------------------------------------------------------- devices
@pytest.fixture
def device() -> FakeThermostat:
    """A powered-on simulated thermostat, HTTP and MQTT transport stopped."""
    sim = FakeThermostat(ThermostatCore(device_id="5ccf7f1a2b3c", name="Living Room"))
    try:
        yield sim
    finally:
        sim.stop()


@pytest.fixture
def broker() -> MqttTestBroker:
    server = MqttTestBroker().start()
    try:
        yield server
    finally:
        server.stop()


# --------------------------------------------------------------------------- backends
@pytest.fixture
def native_backend(device: FakeThermostat):
    """Backend built from ``THERMOSTAT_BACKEND=native`` against the fake device."""
    device.start_native()
    backend = create_backend(settings_from_env(native_env(device.port or 0)))
    backend.open()
    try:
        yield backend
    finally:
        backend.close()


@pytest.fixture
def broken_broker_port() -> int:
    """A loopback port nothing listens on: the native path must not need a broker."""
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    return port


@pytest.fixture
def mqtt_backend(device: FakeThermostat, broker: MqttTestBroker):
    """Backend built from ``THERMOSTAT_BACKEND=mqtt`` against the test broker."""
    device.start_mqtt("127.0.0.1", broker.port)
    backend = create_backend(settings_from_env(mqtt_env(broker.port)))
    backend.open()
    try:
        yield backend
    finally:
        backend.close()
