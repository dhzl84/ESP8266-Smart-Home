# Native thermostat integration: migration and rollback

This guide is for operators. It says how to switch a thermostat host from MQTT to the device's own
HTTP API (**native** mode), what to check afterwards, what you lose by switching, and how to get back
to MQTT in under a minute.

The implementation lives in `host/thermostat/` (backend abstraction, both adapters, factory, and the
`python -m thermostat` CLI used throughout this guide). The protocol background is in
`docs/thermostat-native-design.md`, the developer-facing overview in `docs/thermostat-backends.md`.
Where the design document describes firmware that does not exist yet, this guide says so explicitly —
**this guide describes what the code in this repository actually does today.**

All commands below assume the package is importable: either `pip install -e host` once, or prefix
`PYTHONPATH=host` as shown. For the automated suite install the test extras once:
`pip install pytest pytest-asyncio paho-mqtt` (or `pip install -e 'host[mqtt,test]'`).

---

## 1. What "native" means here

| | MQTT (default, legacy) | native |
|---|---|---|
| Path host → device | host ↔ broker ↔ device | host → device, HTTP |
| Read state | retained `.../thermostat/state` (QoS 1) | `GET /api/state` |
| Set setpoint | publish `.../targetTempCmd` `"21.5"` | `POST /` form `TargetStep=+5` (relative, 0.1 °C) |
| Set mode | publish `.../thermostatModeCmd` `"heat"`/`"off"` | `POST /` form `ThermostatMode=0|1` |
| Online/offline | retained `.../availability` + broker last will | host's own verdict from failed reads |
| Firmware change needed | — | **none** |

Native mode uses the routes the firmware already serves for its own web page. No reflash, no new
config keys on the device, and MQTT keeps working in parallel while you migrate (that is what makes
the rollback trivial).

**Minimum firmware: 2026.11.09** — that is the first tag containing `GET /api/state` and the
`TargetStep`/`ThermostatMode` form handlers. Check a device with:

```sh
curl -s http://<device-ip>/api/state
# {"target":"21.0","current":"20.4","humidity":"46.0","heat":1,"relay":1,"sensor":0,...}
```

If that returns HTML or 404, the device needs a firmware update before it can be used natively.

---

## 2. Configuration reference

Everything is environment driven and read once, in `host/thermostat/config.py`. Nothing else in the
program reads a `THERMOSTAT_*` variable.

| Variable | Default | Meaning |
|---|---|---|
| `THERMOSTAT_BACKEND` | `mqtt` | `mqtt` or `native`. An unset or blank value **keeps today's behaviour**. Any other value makes the process fail at startup - it never falls back silently. |
| `THERMOSTAT_DEVICES` | `[]` | JSON array. Objects: `{"id","name","host","port","token"}`; plain strings are MQTT-only entries. |
| `THERMOSTAT_MQTT_HOST` | `localhost` | broker address (mqtt only) |
| `THERMOSTAT_MQTT_PORT` | `1883` | broker port |
| `THERMOSTAT_MQTT_USERNAME` / `_PASSWORD` | unset | broker credentials |
| `THERMOSTAT_MQTT_PREFIX` | `homeassistant` | base topic prefix |
| `THERMOSTAT_MQTT_QOS` | `1` | publish/subscribe QoS |
| `THERMOSTAT_MQTT_KEEPALIVE` | `60` | seconds |
| `THERMOSTAT_MQTT_CLIENT_ID` | `thermostat-host` | must be unique per running instance |
| `THERMOSTAT_HTTP_TIMEOUT` | `5` | seconds per HTTP request (native only) |
| `THERMOSTAT_POLL_INTERVAL` | `10` | seconds between polls; `0` disables the poller (native only) |
| `THERMOSTAT_MAX_STATE_AGE` | `0` | seconds a cached snapshot may be reused; `0` = every `get_state()` performs a real read (native only) |

`id` is the chip id the firmware uses as MQTT node id and in the `dev` field of its state payload
(lower-case hex, e.g. `5ccf7f1a2b3c`). A device object without `host` is rejected by the native
backend with a clear message - that is deliberate, a native device without an address is a typo.

Example for one native device:

```sh
export THERMOSTAT_BACKEND=native
export THERMOSTAT_DEVICES='[{"id":"5ccf7f1a2b3c","name":"Living room","host":"10.0.0.51","port":80}]'
export THERMOSTAT_HTTP_TIMEOUT=3
export THERMOSTAT_POLL_INTERVAL=10
```

---

## 3. Provisioning the devices

The native path has no broker to do discovery for it, so a device has to be addressable:

1. **Fixed address.** Give the thermostat a DHCP reservation, or use its mDNS name
   (`http://<name>.local/`, the firmware calls `MDNS.begin(myConfig.name)`). A DHCP reservation is
   more robust — mDNS resolution fails on many container/VM network setups.
2. **Reachability from the host.** The host must be able to open TCP 80 to the device. Test it with
   `curl -m 3 -s -o /dev/null -w '%{http_code}\n' http://10.0.0.51/api/state` → `200`.
3. **Known chip id.** The firmware shows the device name on `/`; the chip id is the MQTT node id it
   publishes under (`homeassistant/climate/<chip id>/thermostat/...`) and the `dev` field of the
   state payload. Use the same id in `THERMOSTAT_DEVICES` as in MQTT mode, so logs, dashboards and
   your other tooling keep working with one identity.
4. **Trust the network.** The device's web server has **no authentication** (see §6). Keep
   thermostats on the IoT VLAN they already live on; do not expose port 80 of a thermostat to the
   internet.

Nothing else needs to change on the device. MQTT stays enabled, which is what makes rollback a
one-line change.

---

## 4. Cutover, step by step

Do one device first, keep the rest on MQTT.

1. **Record the current values** (target, current temperature, mode) in the MQTT path:

   ```sh
   mosquitto_sub -h <broker> -t 'homeassistant/climate/<chip id>/thermostat/state' -C 1
   ```

2. **Add the device to the inventory** and start the host with `THERMOSTAT_BACKEND=native` (example
   in §2). The MQTT broker may stay up; nothing in native mode talks to it.
3. **Check the read path:**

   ```sh
   PYTHONPATH=host THERMOSTAT_BACKEND=native \
   THERMOSTAT_DEVICES='[{"id":"5ccf7f1a2b3c","name":"Living room","host":"10.0.0.51"}]' \
   python -m thermostat status
   ```

   Expected: the device id, `online`, and target/current mode equal to the values from step 1:

   ```
   5ccf7f1a2b3c  online   mode=heat  heating  target=21.0C  current=20.4C  humidity=46.0%
   ```

   `name`, `ip`, `firmware` and `hysteresis` stay empty in native mode — the firmware's `/api/state`
   does not carry them (see §6).
4. **Check the write path** (this changes heating — do it on a device you can watch):

   ```sh
   PYTHONPATH=host THERMOSTAT_BACKEND=native \
   THERMOSTAT_DEVICES='[{"id":"5ccf7f1a2b3c","name":"Living room","host":"10.0.0.51"}]' \
   python -m thermostat set-temp 5ccf7f1a2b3c 21.5
   # 5ccf7f1a2b3c  online   mode=heat  heating  target=21.5C  current=20.4C  humidity=46.0%

   PYTHONPATH=host THERMOSTAT_BACKEND=native \
   THERMOSTAT_DEVICES='[{"id":"5ccf7f1a2b3c","name":"Living room","host":"10.0.0.51"}]' \
   python -m thermostat set-mode 5ccf7f1a2b3c heat
   ```

   The printed line is the state the device reported *after* the command: the native backend reads
   the state back and raises `CommandRejectedError` if the device did not apply it, instead of
   pretending the command worked. Confirm on the device's own display/page.
5. **Check offline detection:** pull the device's power (or block its IP) while watching:

   ```sh
   PYTHONPATH=host THERMOSTAT_BACKEND=native THERMOSTAT_POLL_INTERVAL=5 \
   THERMOSTAT_DEVICES='[{"id":"5ccf7f1a2b3c","name":"Living room","host":"10.0.0.51"}]' \
   python -m thermostat watch
   ```

   Expected within one poll interval plus `THERMOSTAT_HTTP_TIMEOUT`: one line with `OFFLINE`
   (`5ccf7f1a2b3c  OFFLINE  mode=... target=...`); a `set-temp`/`set-mode` attempt meanwhile exits
   with `error: thermostat ... unreachable` (exit code 2) instead of sending anything. Power it back
   on: `online` again with the setpoint it had before (it is persisted on the device).
6. **Let it soak.** A day is enough to see the failure modes that matter (WiFi reconnects, the
   nightly planned restart, DHCP lease changes).
7. **Repeat per device.** Only when every device is native can the broker be switched off.

Verification of the whole chain, on your machine and in CI:

```sh
python -m pytest tests/e2e -v          # simulated device + real broker, both backends
```

---

## 5. What the automated tests cover

`tests/e2e/` contains the end-to-end suite (22 tests; it starts a simulated ESP8266 and a minimal
MQTT 3.1.1 broker on loopback, so no service is needed):

| Test | Proves |
|---|---|
| `test_e2e_native.py::test_native_operator_scenario` | read → setpoint → mode → power cut → power back, native only |
| `test_e2e_native.py::test_native_needs_no_broker` | native works with no broker reachable |
| `test_e2e_native.py::test_native_reports_sensor_failure` | a failed sensor is `None`, never 0 °C |
| `test_e2e_native.py::test_native_subscription_pushes_polls` | subscriber receives pushed snapshots |
| `test_e2e_native.py::test_native_subscriber_sees_the_offline_transition` | a subscriber learns about an outage (regression: the poll failure was swallowed) |
| `test_e2e_mqtt.py::test_mqtt_operator_scenario` | **the same scenario** over MQTT - no regression |
| `test_e2e_mqtt.py::test_mqtt_availability_round_trip` | retained last will `offline` / `online` |
| `test_e2e_mqtt.py::test_mqtt_command_wire_format` | commands are byte-for-byte what the firmware parses |
| `test_e2e_mqtt.py::test_mqtt_subscriber_sees_the_offline_transition` | the last will reaches subscribers |
| `test_e2e_mqtt.py::test_mqtt_retained_state_survives_a_host_restart` | retained state repopulates a restarted host |
| `test_backend_switch.py::test_same_scenario_on_both_backends` | one environment variable flips the transport, same inventory |
| `test_backend_switch.py::test_default_backend_is_mqtt` | unset variable keeps MQTT |
| `test_backend_switch.py::test_unknown_backend_is_rejected` | a typo fails loudly |
| `test_backend_switch.py::test_switch_keeps_the_device_list_working` | one `THERMOSTAT_DEVICES` JSON serves both transports |
| `test_backend_switch.py::test_both_mode_writes_over_mqtt_and_shadows_native` | `THERMOSTAT_BACKEND=both` writes MQTT, native only watches |
| `test_e2e_native.py::test_native_offline_command_is_refused` | a dead device yields `DeviceOffline`, not silence |
| `test_e2e_native.py::test_native_unsupported_command_says_why` | hysteresis/name raise `UnsupportedCommand` on native |
| `test_offline_transitions.py::test_native_subscriber_sees_the_recovery` | the way back reaches subscribers too |

The simulator is at the wire level on purpose: it serves the firmware's real JSON and accepts the
firmware's real form posts, so a client that builds the wrong request fails the suite.

---

## 6. Known limitations of native mode versus MQTT

1. **No push channel.** The device has no event stream; the host polls. Change latency is up to
   `THERMOSTAT_POLL_INTERVAL` (default 10 s), and only devices with an active subscription are
   polled. MQTT publishes on every change immediately.
2. **Offline detection is local.** MQTT learns about a dead device from the broker's last will —
   instantly and independent of the host. Native mode notices after a failed read (poll interval +
   `THERMOSTAT_HTTP_TIMEOUT`), and only while a poll or a `get_state()` happens.
3. **Fewer fields per snapshot.** `/api/state` carries `target`, `current`, `humidity`, `heat`,
   `relay`, `sensor`, `angle`, `log`, `rssi`, `ch`, `drops`. It has no `name`, no `ip`, no `firmware`
   string and no `hysteresis` — those are `None` in native mode. Read them from the device page or
   keep the MQTT path for diagnostics if you need them in the data stream.
4. **Setpoint changes are relative.** The firmware's only machine-writable setpoint argument is
   `TargetStep` (±50 tenths of a degree, i.e. ±5 °C per request). The adapter reads the current
   target and steps to the requested value, verifying the result. Two hosts writing the same device
   at the same time can therefore race; run **one** host instance per device.
5. **No authentication on the device.** `/api/state` and `POST /` are open to anyone who can reach the
   device, exactly like its web page. The native adapter can send a shared secret as
   `X-Auth-Token` (device key `token`), but current firmware **ignores** the header - it is there for
   the token the design document proposes, not an active protection. Network isolation is the
   control that exists today.
6. **No discovery.** There is no scan: `THERMOSTAT_DEVICES` is the inventory. Add devices by hand.
7. **No retained state across host restarts.** MQTT's retained messages let a restarted host show the
   last known state before the first publish. A restarted native host has an empty cache; the first
   `get_state()` blocks on the device (or returns `available=false` if it is down).
8. **Same thermostat, fewer knobs.** `heat`/`off` only, 15.0-25.0 °C, 0.1 steps, no fan, no swing, no
   cooling — the firmware has one relay. `UnsupportedCommand` is raised for anything else.
9. **Not a Home Assistant integration.** This repository ships a Python library, not an HA component.
   If your dashboards and automations consume the entities Home Assistant discovered over MQTT, they
   keep needing MQTT (or a small bridge that feeds HA from this library). Switching the backend
   removes the broker from *this* host's path; it does not move HA's entity graph.
10. **`both` / shadow mode does not exist.** `THERMOSTAT_BACKEND` accepts `mqtt` and `native` only. The
    side-by-side comparison described in the design document (§7.3, phase M1) is not implemented;
    compare the two paths manually with `python -m thermostat status` (and `watch`) per backend if you
    want that evidence before a cutover.

### Where the design document is ahead of the code

`docs/thermostat-native-design.md` specifies a future firmware API (`/api/v1/state`, `/api/v1/info`,
absolute setpoint mutations, a revision counter, token auth, a push channel) and a `both` mode. None
of that is implemented in this branch: the shipped native path uses the firmware's existing
`/api/state` and form posts, needs no firmware change, and supports `mqtt`/`native` only. Everything
in §9 of the design document that starts with `GET /api/v1/` is therefore not testable yet.

---

## 7. Rollback to MQTT

The device was never changed, so rollback is a configuration change.

1. **Flip the switch** in the host's environment (or remove the variable entirely - `mqtt` is the
   default):

   ```sh
   export THERMOSTAT_BACKEND=mqtt           # or: unset THERMOSTAT_BACKEND
   export THERMOSTAT_MQTT_HOST=<broker>
   export THERMOSTAT_DEVICES='["5ccf7f1a2b3c"]'
   ```

2. **Restart the host.** Expected: no reconnect storm, and within one publish cycle
   (`mqtt_publish_cycle`, device config) the retained state is back.

3. **Verify:**

   ```sh
   mosquitto_sub -h <broker> -t 'homeassistant/climate/<chip id>/thermostat/availability' -C 1
   # online
   PYTHONPATH=host THERMOSTAT_BACKEND=mqtt THERMOSTAT_MQTT_HOST=<broker> \
   THERMOSTAT_DEVICES='["5ccf7f1a2b3c"]' python -m thermostat status
   # 5ccf7f1a2b3c  online  mode=heat  heating  target=21.5C  ...
   ```

   Availability may show the **retained** `offline` from before the cutover for a moment; the device
   republishes `online` on its next connect.

4. **If a command was left half-applied:** native and MQTT write the same firmware fields, so a
   setpoint set in native mode survives the rollback - nothing to reconcile.

5. **No firmware rollback is required.** Native mode added nothing to the device. Only if you went on
   to flash a firmware that later proved bad do you need the OTA path (`/` → update, or `GET
   /restart` for a plain reboot) - that is unchanged by this migration.

Rollback time: one restart of the host. Device-side work: none.

---

## 8. Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `DeviceUnreachableError: ... unreachable: [Errno 111] Connection refused` | device off, wrong IP, or port 80 closed | `curl http://<ip>/api/state` from the host |
| `ThermostatTimeoutError ... timed out after 5s` | device busy/flaky WiFi; ESP8266 serves one connection at a time | raise `THERMOSTAT_HTTP_TIMEOUT`, lower the poll rate, check RSSI on the device page |
| `ProtocolError: state is not JSON` | a captive portal or reverse proxy in front of the device | address the device directly |
| `GET /api/state answered HTTP 404` / HTML instead of JSON | firmware older than 2026.11.09 | update firmware |
| setpoint unchanged after `set_setpoint` | the device clamps to 15.0-25.0 and ignores `TargetStep=0`; a delta of 0 is a no-op on purpose | ask for a value in range |
| device flaps offline every few minutes | poll interval shorter than the device's WiFi reconnect time | `THERMOSTAT_POLL_INTERVAL` ≥ 10 s |
| `UnknownDeviceError` | id not in `THERMOSTAT_DEVICES` (native does not discover) | add it to the inventory |
| `thermostat backend is not open, command not sent` | `create_backend()` used without `open()` | wrap in `with` or call `open()` |
| MQTT mode: `thermostat ... is offline, command not published` | retained availability is `offline` (broker or LWT) | check the device's MQTT connection on its page |

---

## 9. Files touched by this migration

| File | Role |
|---|---|
| `host/thermostat/config.py` | reads the `THERMOSTAT_*` variables |
| `host/thermostat/factory.py` | maps `THERMOSTAT_BACKEND` to an adapter |
| `host/thermostat/native_backend.py` | HTTP transport + adapter (native) |
| `host/thermostat/mqtt_backend.py` | MQTT adapter (legacy, unchanged behaviour) |
| `host/thermostat/backend.py`, `types.py`, `errors.py` | the backend-agnostic interface |
| `tests/e2e/` | the end-to-end suite documented above (`fake_device.py`, `fake_broker.py`) |
| `host/thermostat/__main__.py` | the `python -m thermostat` CLI used in §4 and §7 |
| `.github/workflows/main.yml` | CI job that runs the suite on every push |
| `docs/thermostat-native-design.md` | design background (ahead of the code, see §6) |
