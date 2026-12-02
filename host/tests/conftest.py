#  Copyright (c) 2026 dhzl84
#  Distributed under the terms of the MIT license, see LICENSE in the repository root.
"""Fixtures that build the same thermostat twice: once behind a broker, once over HTTP."""

from __future__ import annotations

import sys
import time
from pathlib import Path
from typing import Any, Callable, Iterator

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # host/ on sys.path

from thermostat.mqtt_backend import MqttDevice, MqttThermostatBackend  # noqa: E402
from thermostat.native_backend import NativeDevice, NativeThermostatBackend  # noqa: E402

from fakes import FakeBroker, FakeHttpDeviceServer, FakeThermostat  # noqa: E402

BACKENDS = ("mqtt", "native")


def wait_until(predicate: Callable[[], bool], timeout: float = 2.0, interval: float = 0.01) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


class Harness:
    """A backend plus the fake device behind it, with backend neutral operations."""

    def __init__(self, kind: str, backend: Any, device: FakeThermostat, **extras: Any) -> None:
        self.kind = kind
        self.backend = backend
        self.device = device
        self.broker: FakeBroker | None = extras.get("broker")
        self.server: FakeHttpDeviceServer | None = extras.get("server")

    @property
    def device_id(self) -> str:
        return self.device.device_id

    # -- things that happen at the device, not through the backend -------
    def change_at_device(self, **changes: Any) -> None:
        self.device.external_change(**changes)
        if self.broker is not None:
            self.broker.publish_state(self.device_id)

    def set_online(self, online: bool) -> None:
        if self.broker is not None:
            self.broker.set_availability(self.device_id, online)
            if online:
                self.broker.publish_state(self.device_id)
        elif self.server is not None:
            self.server.set_down(not online)

    def close(self) -> None:
        try:
            self.backend.close()
        finally:
            if self.server is not None:
                self.server.stop()


@pytest.fixture(params=BACKENDS)
def harness(request: pytest.FixtureRequest) -> Iterator[Harness]:
    kind = request.param
    device = FakeThermostat()

    if kind == "mqtt":
        broker = FakeBroker([device])
        backend = MqttThermostatBackend(
            broker,
            [MqttDevice(node_id=device.device_id, name=device.name)],
            connect_args=("broker.test", 1883),
        )
        backend.open()
        # the firmware publishes its availability and state right after connecting
        broker.set_availability(device.device_id, True)
        broker.publish_state(device.device_id)
        harness = Harness(kind, backend, device, broker=broker)
    else:
        server = FakeHttpDeviceServer(device).start()
        backend = NativeThermostatBackend(
            [NativeDevice(device_id=device.device_id, host="127.0.0.1", port=server.port, name=device.name)],
            poll_interval=0.05,
        )
        backend.open()
        harness = Harness(kind, backend, device, server=server)

    try:
        yield harness
    finally:
        harness.close()
