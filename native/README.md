# Native thermostat client

Dependency-free Python client that controls the ESP8266/ESP32 thermostats over
the HTTP server the firmware already runs — no MQTT broker involved.

```bash
cd native
python3 -m unittest discover -s tests -t .     # 88 tests, no device needed
python3 -m thermostat_native.cli thermostat-buero.local --setpoint 21.5
```

| Module | Responsibility |
| --- | --- |
| `transport.py` | plain HTTP, timeouts, retries with exponential backoff + jitter, no redirect following |
| `device.py` | the firmware wire contract: `GET /api/state`, `POST /` (`TargetStep`, `ThermostatMode`), `GET /restart` |
| `state.py` | payload validation and the `ThermostatState` value object |
| `client.py` | absolute setpoint/mode with read-back verification and typed refusals |
| `polling.py` | background freshness, jitter, backoff, online/offline, callbacks |
| `cli.py` | operator entry point (`python3 -m thermostat_native.cli`) |

Full contract, error table and limitations: [`../docs/thermostat-native-client.md`](../docs/thermostat-native-client.md).

The package imports only the standard library (Python 3.10+) and never imports
an MQTT library, so it can run next to the existing MQTT path without touching
it.
