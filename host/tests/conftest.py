#  Copyright (c) 2026 dhzl84
#  Distributed under the terms of the GNU General Public License v3.0, see LICENSE in the repository root.
"""Fixtures: the same thermostat, once behind a broker and once over HTTP."""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path
from typing import Any, Awaitable, Callable, Iterator

import pytest

HOST_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = HOST_ROOT.parent
sys.path.insert(0, str(HOST_ROOT))
sys.path.insert(0, str(REPO_ROOT / "native"))

from thermostat.mqtt_backend import MqttDevice, MqttThermostatBackend  # noqa: E402
from thermostat.native_backend import NativeDevice, NativeThermostatBackend  # noqa: E402
from thermostat.types import Mode  # noqa: E402

from fakes import FakeBroker, FakeThermostat  # noqa: E402

BACKENDS = ("mqtt", "native")


def _load_mock_device() -> Any:
    """Load native/tests/mock_device.py without making it a package of this suite."""
    path = REPO_ROOT / "native" / "tests" / "mock_device.py"
    spec = importlib.util.spec_from_file_location("native_mock_device", path)
    assert spec and spec.loader, path
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


mock_device = _load_mock_device()
MockThermostat = mock_device.MockThermostat


async def wait_until(predicate: Callable[[], bool], timeout: float = 2.0, interval: float = 0.01) -> bool:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(interval)
    return predicate()


class Harness:
    """A started backend plus the fake device behind it, backend neutral."""

    def __init__(self, kind: str, backend: Any, device: Any, **extras: Any) -> None:
        self.kind = kind
        self.backend = backend
        self.device = device
        self.broker: FakeBroker | None = extras.get("broker")
        self.mock: Any = extras.get("mock")

    @property
    def device_id(self) -> str:
        return self.device.device_id if self.kind == "mqtt" else "5ccf7f1a2b3c"

    @property
    def expected(self) -> dict[str, object]:
        """The values this fake device reports, so the suite can assert them."""
        if self.kind == "mqtt":
            return {"current_c": 21.0, "humidity_pct": 45.0, "target_c": 20.0}
        return {"current_c": 20.5, "humidity_pct": 45.2, "target_c": 20.0}

    def break_sensor(self) -> None:
        """Make the sensor fail at the device (values become unknown)."""
        if self.kind == "mqtt":
            self.device.sensor_ok = False
            self.broker.publish_state(self.device.device_id)  # type: ignore[union-attr]
            return
        self.mock.sensor = 1
        self.mock.current_tenths = None
        self.mock.humidity_tenths = None

    async def device_target(self) -> float:
        if self.kind == "mqtt":
            return self.device.target
        return self.mock.target_tenths / 10

    async def device_mode(self) -> Mode:
        if self.kind == "mqtt":
            return self.device.mode
        return Mode.HEAT if self.mock.heat else Mode.OFF

    # -- changes that happen at the device, not through the backend ------
    async def change_at_device(
        self,
        *,
        target: float | None = None,
        current: float | None = None,
        humidity: float | None = None,
        mode: Mode | None = None,
        relay: bool | None = None,
        sensor_ok: bool | None = None,
    ) -> None:
        if self.kind == "mqtt":
            device: FakeThermostat = self.device
            if target is not None:
                device.set_target(target)
            if current is not None:
                device.external_current = current  # type: ignore[attr-defined]
                device.current = current
            if humidity is not None:
                device.humidity = humidity
            if mode is not None:
                device.set_mode(mode)
            if relay is not None:
                device.relay = relay
            if sensor_ok is not None:
                device.sensor_ok = sensor_ok
            self.broker.publish_state(device.device_id)  # type: ignore[union-attr]
            return

        mock = self.mock
        if target is not None:
            mock.target_tenths = int(round(target * 10))
        if current is not None:
            mock.current_tenths = int(round(current * 10))
        if humidity is not None:
            mock.humidity_tenths = None if humidity is None else int(round(humidity * 10))
        if mode is not None:
            mock.heat = 1 if Mode.parse(mode) is Mode.HEAT else 0
        if relay is not None:
            mock.relay = 1 if relay else 0
        if sensor_ok is not None:
            mock.sensor = 0 if sensor_ok else 1

    async def set_online(self, online: bool) -> None:
        if self.kind == "mqtt":
            self.broker.set_availability(self.device_id, online)  # type: ignore[union-attr]
            if online:
                self.broker.publish_state(self.device_id)  # type: ignore[union-attr]
            return
        self.mock.fault = None if online else "reset"

    async def read(self) -> Any:
        """A fresh read through the interface ('go and look now')."""
        return await self.backend.refresh(self.device_id)


@pytest.fixture(params=BACKENDS)
async def harness(request: pytest.FixtureRequest) -> Any:
    kind = request.param

    if kind == "mqtt":
        device = FakeThermostat()
        broker = FakeBroker([device])
        backend = MqttThermostatBackend(
            broker,
            [MqttDevice(node_id=device.device_id, name=device.name)],
            connect_args=("broker.test", 1883),
            confirm_timeout=1.0,
        )
        await backend.start()
        # the firmware publishes availability and state right after connecting
        broker.set_availability(device.device_id, True)
        broker.publish_state(device.device_id)
        harness = Harness(kind, backend, device, broker=broker)
    else:
        mock = MockThermostat(delay=0.05)
        mock.start()
        backend = NativeThermostatBackend(
            [NativeDevice(device_id="5ccf7f1a2b3c", host="127.0.0.1", port=mock.port, name="Test Thermostat")],
            poll_interval=0.05,
            offline_after=2,
            timeout=0.5,
            retries=0,
        )
        await backend.start()
        harness = Harness(kind, backend, mock, mock=mock)

    try:
        yield harness
    finally:
        await harness.backend.stop()
        if harness.mock is not None:
            harness.mock.stop()
