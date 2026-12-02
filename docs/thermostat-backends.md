# Thermostat backends: one interface, MQTT or native HTTP

The thermostats are ESP8266 devices. Today they are reached through an MQTT
broker (Home Assistant discovery, retained state, command topics). A native
integration talks to the device's own HTTP server instead, with no broker.
Both live behind **one interface** in `host/thermostat/` - section 6 of
[`thermostat-native-design.md`](thermostat-native-design.md) - and
`THERMOSTAT_BACKEND` decides which one runs.

```
                    ┌───────────────────────────────────────────┐
  call sites        │  thermostat.ThermostatBackend (protocol)  │
  (CLI, HA bridge,  │  start/stop, list_devices, get_state,     │
   service)         │  refresh, set_*, subscribe                │
                    └──────────────────┬────────────────────────┘
                                       │ build_backend() ← THERMOSTAT_BACKEND
                    ┌──────────────────┴───────────────────┐
           ┌────────▼─────────┐                 ┌──────────▼──────────┐
           │ MqttThermostat   │                 │ NativeThermostat    │
           │ Backend          │                 │ Backend             │
           │ paho-mqtt        │                 │ native/thermostat_  │
           │ retained topics  │                 │ native (HTTP client)│
           └────────┬─────────┘                 └──────────┬──────────┘
           ┌────────▼─────────┐                 ┌──────────▼──────────┐
           │ broker           │                 │ ESP8266 WebServer   │
           └──────────────────┘                 └─────────────────────┘
```

## The interface

`thermostat/backend.py`, implemented by both adapters (async, per design 6.2):

| Call | Promise |
| --- | --- |
| `await start()` / `await stop()` | bring the transport up/down, idempotent |
| `await list_devices()` | inventory with `backend`, `host`, `capabilities` |
| `await get_state(id)` | last known snapshot, **no I/O**; `available=False` when offline |
| `await refresh(id)` | go and look now (MQTT: cache read, it cannot pull) |
| `await set_setpoint(id, degC)` | clamps 15.0..25.0, reports `clamped_fields` |
| `await set_mode(id, heat\|off)` | `InvalidArgument` for anything else |
| `await set_hysteresis(id, degC)` | tenths on the wire; `UnsupportedCommand` where the firmware has no endpoint |
| `await set_calibration(id, factor=, offset=)` | `UnsupportedCommand` on native (see below) |
| `await set_name(id, name)` | `deferred=True` (the device may restart) |
| `await set_outside_temperature(id, degC)` | global MQTT topic; `UnsupportedCommand` on native |
| `await request_restart(id)` / `await request_firmware_update(id)` | `deferred=True` |
| `subscribe(callback)` | `StateChange` (`initial`/`update`/`online`/`offline`/`reboot`), ordered, awaited |

`ThermostatState` carries `name`, `mode`, `relay`, `target_c`, `current_c`,
`humidity_pct`, `hysteresis_c`, `sensor`, `calibration`, `outside_c`, `firmware`,
`ip`, `rssi`, `uptime_s`, `revision`, `storage`, `source`, `available`,
`last_seen`, `updated_at`. An unreadable value is `None` - never 0, never the
firmware's `THERMOSTAT_SENSOR_INIT_VALUE`.

`CommandResult` returns `accepted`, the observed `state`, `requested`,
`latency_ms`, `clamped_fields` and `deferred`. `accepted=True` only when the
resulting state was actually observed (design 6.3.6).

Errors (`thermostat/errors.py`, design 6.4): `DeviceUnreachable`,
`DeviceOffline`, `CommandTimeout`, `AuthRejected`, `RateLimited`,
`ProtocolError`, `InvalidArgument`, `UnknownDevice`, `DeviceError` and
`UnsupportedCommand`, all under `ThermostatError`. No socket, JSON or HTTP error
escapes as anything else.

Rules that hold for both adapters:

* **`get_state` never does I/O** and never raises for an offline device; a
  command to a device that is known to be offline raises `DeviceOffline` and is
  not queued.
* **Out-of-range setpoints are clamped, not rejected** - firmware parity. The
  clamp is reported in `CommandResult.clamped_fields`.
* **`accepted=True` means observed**: MQTT waits for the state message that
  reflects the command (`CommandTimeout` after `confirm_timeout`), native reads
  the state back through their client's verified command path.
* **Values are the device resolution** (0.1 degC), so both backends report the
  same numbers for the same device.

### Capabilities differ, and they say so

The interface allows every operation; a transport/firmware combination that
cannot carry one raises `UnsupportedCommand` rather than pretending:

| Capability | MQTT | native |
| --- | --- | --- |
| `set_setpoint`, `set_mode`, `request_restart` | yes | yes |
| `set_hysteresis`, `set_calibration`, `set_name`, `set_outside_temperature`, `request_firmware_update` | yes (topics exist today) | **no** - the firmware has no HTTP endpoint yet (design 5.6 `/api/v1/*`, a firmware addition) |

`DeviceInfo.capabilities` and `backend.capabilities` expose the same list, so a
call site can check before offering a button.

## Configuration switch

Design 7.1. `thermostat/config.py` is the only place that reads configuration:
environment > `THERMOSTAT_CONFIG` file > default `mqtt`. An unknown value fails
at start-up instead of falling back silently.

```
THERMOSTAT_BACKEND=mqtt|native|both      default mqtt (today's behaviour)
THERMOSTAT_CONFIG=/etc/thermostat/config.yaml
THERMOSTAT_DEVICES='[{"id":"5ccf7f1a2b3c","name":"Living room",
                      "host":"10.0.0.51","port":80,"backend":"native"}]'
THERMOSTAT_MQTT_HOST / _PORT / _USERNAME / _PASSWORD / _PREFIX / _QOS / _KEEPALIVE
THERMOSTAT_HTTP_TIMEOUT=3                native request timeout, s
THERMOSTAT_POLL_INTERVAL=10              native poll interval, s (0 = no poller)
THERMOSTAT_OFFLINE_AFTER=30              s without a successful poll => offline
```

```yaml
# THERMOSTAT_CONFIG, YAML (needs the 'yaml' extra) or JSON
thermostat:
  backend: native            # native | mqtt | both
  poll_interval_s: 10
  offline_after_s: 30
  mqtt:
    host: 10.0.0.10
    port: 1883
  devices:
    - id: 4a1f2c
      host: 10.0.0.52
      backend: mqtt          # per-device override for a staged rollout
```

`both` runs the MQTT backend as the writer and the native backend in **shadow**
mode: it polls, caches, logs `state_divergence` and never writes, so a
misconfigured token cannot fight the broker for the relay. A per-device
`backend:` override routes that device alone - that is the cutover in design
7.3 (M2).

Factory: `build_backend(settings)` resolves the name in a registry
(`mqtt` → `MqttThermostatBackend`, `native` → `NativeThermostatBackend`, more
transports are new entries). `get_backend()` is the process wide instance;
`reset_backend()` forgets it.

## What each adapter speaks

**MQTT** (`mqtt_backend.py`) - unchanged firmware contract, retained, QoS 1:

| Topic (node id = ESP chip id) | Direction | Payload |
| --- | --- | --- |
| `homeassistant/climate/<id>/thermostat/state` | device → host | firmware JSON, values as strings |
| `homeassistant/climate/<id>/thermostat/availability` | device → host | `online` / `offline` (last will) |
| `.../targetTempCmd` | host → device | `21.5` |
| `.../thermostatModeCmd` | host → device | `heat` / `off` |
| `.../changeHysteresis` | host → device | integer tenths |
| `.../changeSensorCalib` | host → device | `<offset tenths>;<factor %>` |
| `.../changeName` | host → device | name (device may restart) |
| `.../systemRestartRequest`, `.../updateFirmware` | host → device | `PRESS` |
| `homeassistant/outsideTemperature` | host → device | decimal string |

**Native** (`native_backend.py`) - the endpoints the device already serves:

| Request | Purpose |
| --- | --- |
| `GET /api/state` | `{"target":21.5,"current":21.0,"humidity":48.2,"heat":1,"relay":0,"sensor":0,...}` |
| `POST /` form `TargetStep=<n>` | step the setpoint by `n` tenths (firmware limit ±50) |
| `POST /` form `ThermostatMode=1\|0` | heat / off |
| `GET /restart` | reboot |

The native adapter delegates to `native/thermostat_native` (the client from the
parallel task): `EspHttpThermostat` for the wire, `ThermostatClient` for
verified absolute setpoints, `StatePoller` for freshness with backoff. Mapping
`thermostat_native` exceptions onto the interface's typed errors is the only
glue. A different client plugs in through `NativeThermostatBackend(...,
client_factory=...)` or `build_backend(..., native_client_factory=...)`.

Known limitation: the firmware has **no absolute setpoint endpoint**. The native
client converges on an absolute value with verified `TargetStep` chunks (extra
round trips); MQTT publishes the absolute value in one message. When the design's
`/api/v1/setpoint` lands, only `set_setpoint` in the native adapter changes.

## Tests

```
cd host && python -m pytest           # 107 tests
cd native && python -m pytest         # 88 tests (the client's own suite)
```

* `tests/test_contract.py` - the interface suite, parametrised over `mqtt` and
  `native`: every test runs twice. Also asserts that neither adapter exposes a
  transport specific public method.
* `tests/test_mqtt_parity.py` - freezes the wire format: topics, retained/QoS
  flags, command payloads, the exact `buildStateJSON()` template, `PRESS`
  commands, confirmation timeout.
* `tests/test_native.py` - the client against `native/tests/mock_device.py` on a
  real socket: timeout, reset, garbage, 401, dead port, device gaps.
* `tests/test_factory.py` - the switch itself: `mqtt`/`native`/`both`, per-device
  override, config file precedence, invalid values, device parsing.
* `tests/test_cli.py` - the reference call site end to end through
  `THERMOSTAT_BACKEND=native`.

No broker, no device and no network are needed: the MQTT adapter is driven by an
in-process broker (`tests/fakes.py`), the native adapter by the mock device.

## Migration and rollback (short version)

1. Leave `THERMOSTAT_BACKEND` unset (or `mqtt`): nothing changes, this is the
   default and the only path Home Assistant uses today.
2. Shadow: `THERMOSTAT_BACKEND=both`, add `host`/`port` to the inventory - native
   polls and logs divergence, MQTT keeps writing.
3. Cut over one device: `backend: native` on that inventory entry (M2), then
   `THERMOSTAT_BACKEND=native` (M3).
4. Rollback: `THERMOSTAT_BACKEND=mqtt` and restart. The devices still publish;
   no reflash, no provisioning, no code change.

The operator-facing checklist, the end-to-end run against a real device and the
entity-id compatibility test are in the follow-up task
(`docs/thermostat-native-migration.md`).
