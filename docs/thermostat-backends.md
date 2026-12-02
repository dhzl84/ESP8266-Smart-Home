# Thermostat backends: one interface, MQTT or native HTTP

The thermostats are ESP8266 devices that today are reached through an MQTT
broker (Home Assistant discovery, retained state, command topics). A native
integration talks to the device's own HTTP server instead, without a broker.
Both live behind **one interface** in `host/thermostat/`, so the application
code does not know which one is in use: `THERMOSTAT_BACKEND` picks it.

```
                 ┌──────────────────────────────────────┐
   call sites    │  thermostat.ThermostatBackend       │  interface
  (CLI, HA        │  get_state / set_setpoint /          │
   bridge, ...)   │  set_mode / list_devices / subscribe │
                 └───────────────┬──────────────────────┘
                                 │ create_backend()  ← THERMOSTAT_BACKEND
                ┌────────────────┴─────────────────┐
        ┌───────▼────────┐               ┌────────▼─────────┐
        │ MQTT adapter   │               │ native adapter   │
        │ paho-mqtt      │               │ HTTP /api/state  │
        │ retained topics│               │ POST / (form)    │
        └───────┬────────┘               └────────┬─────────┘
        ┌───────▼────────┐               ┌────────▼─────────┐
        │ broker         │               │ ESP8266 WebServer│
        └────────────────┘               └──────────────────┘
```

## The interface

`thermostat/backend.py`, implemented by both adapters:

| Method | Promise |
| --- | --- |
| `open()` / `close()` | bring the transport up/down, idempotent |
| `list_devices()` | configured thermostats with their reachability |
| `get_state(device_id)` | last known snapshot, `available=False` when offline |
| `set_setpoint(device_id, degC)` | rounded to 0.1, clamped to 15.0..25.0 |
| `set_mode(device_id, "heat"\|"off")` | switch the heating |
| `subscribe(callback)` | `ThermostatState` on every change, returns a `Subscription` |

`ThermostatState` carries `available`, `mode`, `heating`, `current_temp`,
`target_temp`, `humidity`, `sensor_ok` plus optional `name`/`ip`/`firmware`.
An unreadable value is `None`, never 0 and never the firmware's
`THERMOSTAT_SENSOR_INIT_VALUE`.

Every failure is a `ThermostatError` subclass: `UnknownDeviceError`,
`DeviceUnreachableError` (with `ThermostatTimeoutError`),
`CommandRejectedError`, `ProtocolError`.

Deliberate decisions, valid for both adapters:

* **A command for a device that is known to be offline is refused** with
  `DeviceUnreachableError` instead of being published into the void. On the
  MQTT path that is a host-side guard only: the device keeps working exactly as
  before, the adapter simply does not send a message nobody will receive.
* **`get_state()` never raises for an offline device** - an offline thermostat
  is a state, not an error. A device that answers with garbage raises
  `ProtocolError`; a subscriber callback is never handed an exception at all.
* **Values are quantized to 0.1 degC**, the device resolution. The firmware
  stores `int16` scaled by 10 and prints one decimal, so a native reply with
  more decimals is rounded to keep both backends reporting equal numbers.

## Configuration switch

Only `thermostat/config.py` reads the environment:

```
THERMOSTAT_BACKEND=mqtt|native        default mqtt (today's behaviour)
THERMOSTAT_DEVICES='[{"id":"5ccf7f1a2b3c","name":"Living room",
                      "host":"10.0.0.51","port":80,"token":"..."}]'
THERMOSTAT_MQTT_HOST / _PORT / _USERNAME / _PASSWORD / _PREFIX / _QOS / _KEEPALIVE
THERMOSTAT_HTTP_TIMEOUT=5             native request timeout, seconds
THERMOSTAT_POLL_INTERVAL=10           native poll interval, seconds (0 = off)
THERMOSTAT_MAX_STATE_AGE=0            seconds a cached snapshot is reused
```

`create_backend()` returns the adapter the variable names; `get_backend()` is
the process wide instance; `reset_backend()` closes and forgets it. There is no
other difference between the two modes - no import change, no call site change.

## What each adapter speaks

**MQTT** (`mqtt_backend.py`) - unchanged firmware contract, all retained, QoS 1:

| Topic (per device, node id = ESP chip id) | Direction | Payload |
| --- | --- | --- |
| `homeassistant/climate/<id>/thermostat/state` | device → host | firmware JSON, values as strings |
| `homeassistant/climate/<id>/thermostat/availability` | device → host | `online` / `offline` (last will) |
| `homeassistant/climate/<id>/thermostat/targetTempCmd` | host → device | decimal string, e.g. `21.5` |
| `homeassistant/climate/<id>/thermostat/thermostatModeCmd` | host → device | `heat` / `off` |

**Native** (`native_backend.py`) - the endpoints the device already serves for
its own web page:

| Request | Purpose |
| --- | --- |
| `GET /api/state` | `{"target":21.5,"current":21.0,"humidity":48.2,"heat":1,"relay":0,"sensor":0,...}` |
| `POST /` form `TargetStep=<n>` | step the setpoint by `n` * 0.1 degC (firmware limit ±50) |
| `POST /` form `ThermostatMode=1\|0` | heat / off |

Known limitation: the firmware has **no absolute setpoint endpoint**. The
native adapter reads the current setpoint, sends the delta as `TargetStep`
(split into ±50 chunks), then re-reads to verify. That costs two extra requests
per setpoint change; the MQTT path publishes the absolute value in one message.
If the design later adds a `cmd:target_temperature=...` handler on the device,
only `NativeThermostatBackend.set_setpoint()` changes.

Using the native transport client from the parallel implementation task: the
adapter depends on the `NativeTransport` protocol (`read_state()` /
`send_command()`), so a different client is injected as
`NativeThermostatBackend(devices, transport=...)` or
`create_backend(..., native_transport=...)`. No adapter change is needed.

## Tests

```
cd host
python -m pytest            # 84 tests, no broker, no device, no network
```

* `tests/test_contract.py` - the interface suite, parametrised over `mqtt` and
  `native`; every test runs twice. It also asserts that both adapters expose
  exactly the interface (no transport specific public methods) and that both
  observe the same device model identically.
* `tests/test_mqtt_parity.py` - freezes the wire format: topics, retained/QoS
  flags, command payloads and the exact `buildStateJSON()` template.
* `tests/test_native_http.py` - failure modes over a real local HTTP server:
  timeout, connection drop, garbage payload, rejected token, step splitting.
* `tests/test_factory.py` - the config switch itself: unset ⇒ MQTT, `native` ⇒
  native adapter, invalid values rejected, device list parsing.

## Migration and rollback (short version)

1. Set `THERMOSTAT_BACKEND=mqtt` (or leave it unset) - nothing changes, this is
   the default.
2. To try native: put `host`/`port` into `THERMOSTAT_DEVICES`, set
   `THERMOSTAT_BACKEND=native`, restart the host process.
3. Rollback: set `THERMOSTAT_BACKEND=mqtt` again and restart. No device
   provisioning, no broker state and no code change is involved - the MQTT path
   was never touched.

The full end-to-end verification and the operator-facing migration document are
tracked in the follow-up task (`docs/thermostat-native-migration.md`).
