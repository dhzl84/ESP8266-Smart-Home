# Native thermostat client (no MQTT)

`native/thermostat_native/` is a dependency-free Python client that talks to the
ESP8266/ESP32 thermostats over the HTTP server the firmware already runs. It
needs no broker, no gateway and no firmware change: everything below is already
served by the image on `main` (verified at commit `b87a472`).

This document is the reference for the client and for the wire contract it
implements. The app-level design (backend switch, abstraction over MQTT) is
described separately in `docs/thermostat-native-design.md`; this client is the
transport half of that picture and deliberately exposes no UI or global state.

---

## 1. Why HTTP and not WebSocket/TCP

| Constraint | Consequence |
| --- | --- |
| `ESP8266WebServer` is already in every image (`src/main.cpp:301`) and serves `/api/state` as JSON (`src/website.cpp:717`) | No new firmware code, no new listening socket, no new attack surface |
| The ESP8266 build links BearSSL with `BEARSSL_SSL_BASIC`; a TLS handshake costs ~16 KiB of heap on a device with ~40 KiB free | Plain HTTP on the LAN, TLS only behind a reverse proxy (the client supports a token header for that) |
| `webServer.handleClient()` is called from `loop()`; one client is served at a time | Short timeouts (3 s default), one request per poll, no keep-alive |
| No fan, no swing, no cooling in this firmware | Commands are `TargetStep` and `ThermostatMode` only; anything else is refused as `UnsupportedCommand` instead of silently doing nothing |

Polling replaces the MQTT push channel. The firmware's own publish cycle is 5
minutes (`src/spiffs.cpp:104`); the client polls every 30 s by default, which is
ten times fresher for a handful of requests per minute on a LAN.

## 2. Wire contract (as the firmware implements it)

### `GET /api/state`

```json
{"target":20.0,"current":20.5,"humidity":45.2,"heat":1,"relay":1,
 "sensor":0,"angle":90,"log":1234,"rssi":-60,"ch":6,"drops":2}
```

| Field | Type | Meaning |
| --- | --- | --- |
| `target` | float, 0.1 °C steps | setpoint, clamped to `MINIMUM_TARGET_TEMP`..`MAXIMUM_TARGET_TEMP` (15.0..25.0 unless the build overrides it) |
| `current` | float or `null` | filtered temperature; `null` until the sensor produced a usable value |
| `humidity` | float or `null` | filtered relative humidity; `null` on boards without a humidity sensor |
| `heat` | 0/1 | thermostat mode: 1 = heat, 0 = off |
| `relay` | 0/1 | heating output right now (hysteresis result) |
| `sensor` | 0/1 | 1 = sensor failure latched |
| `angle` | int | knob angle, 0..360 |
| `log` | int | console line counter (changes when new console text exists) |
| `rssi`, `ch` | int or `null` | WiFi signal / channel; `null` while the link is down |
| `drops` | int | WiFi disconnects since boot (ESP8266 builds only) |

`null` is a normal state, not an error: `ThermostatState.current_c` and
`.humidity` are `None`, `temperature_ready` is `False`, and the field is listed
in `.missing`.

### `POST /` (form encoded)

| Argument | Values | Effect |
| --- | --- | --- |
| `TargetStep` | `-50..50`, in 0.1 °C, `0` ignored | adds to the current setpoint, then clamps |
| `ThermostatMode` | `0` or `1` | heat / off; any other value is ignored |

The answer is **303 with `Location: /`**, not 200. The client must not follow
it: the target of that redirect renders the whole 798-line status page on a
device that serves one client at a time. `native/thermostat_native/transport.py`
installs a redirect handler that surfaces the 303 as success without a second
request.

There is no absolute-setpoint endpoint. `ThermostatClient.set_setpoint()` reads
the current target, posts the difference (chunked into `±50` steps) and verifies
the result, because the firmware's clamp is silent and a 303 only means "the
request parsed".

### `GET /restart`

Persists the configuration and reboots the device (~1 s). Used by
`ThermostatClient.restart()`; not needed for normal control.

### Authentication

The firmware's web server is unauthenticated (`src/main.cpp:745` calls the
status page "unauthenticated"), so the client sends no credentials by default.
`HttpTransport(token=...)` adds `Authorization: Bearer <token>` for a reverse
proxy in front of the device, and maps 401/403 to `AuthRejected` without
retrying.

## 3. Python API

```python
from thermostat_native import EspHttpThermostat, ThermostatClient, StatePoller

device = EspHttpThermostat("thermostat-buero.local", timeout=3.0, retries=2)
client = ThermostatClient(device)                    # range defaults to 15.0..25.0

state = client.get_state()                           # ThermostatState
print(state.target_c, state.current_c, state.mode)   # 20.0 20.5 Mode.HEAT

client.set_setpoint(21.5)                            # absolute, verified by read-back
client.set_mode("off")                               # heat/off, verified by read-back
client.set_fan("high")                               # raises UnsupportedCommand

poller = StatePoller(client, interval=30.0, jitter=0.15, offline_after=3)
poller.subscribe(lambda snap: print(snap.online, snap.state))
poller.start()
...
poller.stop()
```

`ThermostatClient`:

| Method | Behaviour |
| --- | --- |
| `get_state()` | one `GET /api/state`, validated, returns `ThermostatState` |
| `set_setpoint(celsius)` | absolute setpoint; refuses out-of-range before any request; converges with up to 3 read-modify-write attempts; returns the verified state |
| `set_mode("heat"/"off"/True/False/Mode)` | posts `ThermostatMode`, verifies by read-back |
| `set_heat(bool)` | alias for `set_mode` |
| `set_fan(...)` | always `UnsupportedCommand` (no fan in the firmware) |
| `restart()` | `GET /restart` |

`StatePoller` keeps `latest`, `online`, `failures`, `last_error` fresh; see
`PollSnapshot`. `poll_once()` is synchronous and never raises, so callers can
use it from a request handler without a thread. `subscribe(callback)` returns an
unsubscribe function; a callback that raises is skipped, not propagated.

## 4. Error model

All failures derive from `ThermostatError`; no `OSError`, `URLError` or `json`
exception escapes.

| Type | When | Retried by transport |
| --- | --- | --- |
| `DeviceUnreachable` | connection refused/reset, DNS, socket error | yes |
| `ThermostatTimeout` | connect or read exceeded the timeout | yes |
| `DeviceBusy` | 429/500/502/503/504 survived all retries | yes, then raised |
| `AuthRejected` | 401/403 | no |
| `ProtocolError` | unexpected status (404, 400), or a redirect where JSON was expected | no |
| `MalformedPayload` | body is not JSON, not an object, missing `target`/`heat`/`sensor`, wrong types, implausible values, oversized body | no |
| `DeviceRejected` | command accepted but the read-back does not match | no |
| `SetpointOutOfRange` | value outside the configured range (device would clamp silently) | no, raised before any request |
| `UnsupportedCommand` | command has no firmware equivalent (fan) | — |

`SetpointOutOfRange` and `TypeError` are the only errors raised before any
network traffic; everything else carries `kind` and `details` for logs
(`exc.as_dict()`).

## 5. Testing

```bash
cd native
python3 -m unittest discover -s tests -t . -v
```

The suite (88 tests) needs no broker and no device: `native/tests/mock_device.py`
is a real `http.server` on 127.0.0.1 that implements the contract above,
including the 303, the silent clamp and `null` sensor values, plus a one-shot
fault queue (`timeout`, `reset`, `malformed`, `truncated`, `partial`,
`null_target`, `auth`, `server_error`, `empty`).

- `test_state.py` — payload validation, `null` fields, partial payloads, modes
- `test_transport.py` — status classification, retry/backoff, body cap, 303 not followed, auth
- `test_client.py` — setpoint arithmetic/chunking/verification, mode, refusals
- `test_polling.py` — freshness, jitter bounds, exponential backoff, offline/recovery, callbacks
- `test_e2e.py` — full scenario: read, setpoint, mode, kill the device (offline),
  restart on the same port (recovery), concurrent readers, and an assertion that
  no MQTT library is imported

CI runs the same command on Python 3.10 and 3.13 (`.github/workflows/native-client.yml`).

Against a real thermostat on the LAN:

```bash
python3 -m thermostat_native.cli thermostat-buero.local
python3 -m thermostat_native.cli 10.0.0.28 --setpoint 21.5
python3 -m thermostat_native.cli 10.0.0.28 --mode off --json
python3 -m thermostat_native.cli 10.0.0.28 --monitor 60 --interval 10
```

Exit codes: `0` success, `2` typed `ThermostatError` (printed as
`kind: message`, never a traceback), `3` usage.

## 6. Known limitations

- **No push.** Freshness is bounded by `interval`; a setpoint changed on the
  device knob is visible after at most one interval (30 s default).
- **No TLS to the device.** See §1; terminate TLS in a proxy if the LAN is not
  trusted.
- **No device auth.** The firmware has none; `token` only helps behind a proxy.
- **0.1 °C resolution.** `set_setpoint(21.44)` sets 21.4 °C; the returned state
  is the device's rounded value.
- **Single writer assumption.** A second writer (knob, web page, MQTT) can win
  the race between read and write; the verification loop re-reads and retries,
  and raises `DeviceRejected` rather than reporting a value that was not
  applied.
- **Setpoint range is a policy, not a protocol fact.** The client refuses values
  outside `min_setpoint..max_setpoint` (default 15.0..25.0). A device flashed
  with different `MINIMUM_TARGET_TEMP`/`MAXIMUM_TARGET_TEMP` flags needs the
  matching range passed to `ThermostatClient`; otherwise a legitimate setpoint
  looks out of range.
- **MQTT untouched.** This package does not import, replace or modify the MQTT
  path; selecting a backend is the abstraction task's job.
