#  Copyright (c) 2026 dhzl84
#  Distributed under the terms of the MIT license, see LICENSE in the repository root.
"""The CLI is the reference call site: it must work through the config switch.

Nothing in thermostat/__main__.py knows a topic or a URL, so running it with
``THERMOSTAT_BACKEND=native`` and a device in ``THERMOSTAT_DEVICES`` has to
drive the device - which is what this test does against the fake device server.
"""

from __future__ import annotations

import json

from thermostat import Mode
from thermostat.__main__ import main as cli_main

from fakes import DEVICE_ID, FakeHttpDeviceServer, FakeThermostat


def configure(monkeypatch, **env: str) -> None:
    for key, value in env.items():
        monkeypatch.setenv(key, value)


def test_cli_drives_a_native_device_end_to_end(monkeypatch, capsys):
    device = FakeThermostat()
    server = FakeHttpDeviceServer(device).start()
    try:
        configure(
            monkeypatch,
            THERMOSTAT_BACKEND="native",
            THERMOSTAT_DEVICES=json.dumps(
                [{"id": DEVICE_ID, "name": device.name, "host": "127.0.0.1", "port": server.port}]
            ),
            THERMOSTAT_POLL_INTERVAL="0",
            THERMOSTAT_HTTP_TIMEOUT="2",
        )

        assert cli_main(["status"]) == 0
        out = capsys.readouterr().out
        assert DEVICE_ID in out
        assert "online" in out
        assert "target=20.0C" in out

        assert cli_main(["set-temp", DEVICE_ID, "22.5"]) == 0
        assert device.target == 22.5
        assert "target=22.5C" in capsys.readouterr().out

        assert cli_main(["set-mode", DEVICE_ID, "off"]) == 0
        assert device.mode is Mode.OFF
        assert "mode=off" in capsys.readouterr().out
    finally:
        server.stop()


def test_cli_reports_a_configuration_error(monkeypatch, capsys):
    configure(monkeypatch, THERMOSTAT_BACKEND="bogus")
    assert cli_main(["status"]) == 3
    assert "configuration error" in capsys.readouterr().err


def test_cli_reports_a_device_error(monkeypatch, capsys):
    configure(
        monkeypatch,
        THERMOSTAT_BACKEND="native",
        THERMOSTAT_DEVICES=json.dumps([{"id": DEVICE_ID, "host": "127.0.0.1", "port": 9}]),
        THERMOSTAT_HTTP_TIMEOUT="0.3",
        THERMOSTAT_POLL_INTERVAL="0",
    )
    assert cli_main(["set-temp", DEVICE_ID, "21.0"]) == 2
    assert "error:" in capsys.readouterr().err
