# Native (non-MQTT) thermostat integration — design and protocol spec

Status: proposed, for review
Scope: replace the MQTT broker between the application and the ESP8266/ESP32 thermostats with a direct
integration, while keeping the MQTT path working behind the same abstraction.
Reference revision: `b87a472` (branch `feature/thermostat-native`, based on `main`).
Author input: the firmware source of this repository, plus `docs/thermostat-mqtt-audit.md` (commit `98a2b52`),
which landed after the first draft. The behaviour inventory in §2 was derived from the source and carries
`file:line` references; the reconciliation against the audit is in §2.2.

---

## 1. Problem and goals

Today every thermostat talks to an MQTT broker (`mqtt_host`/`mqtt_port` in the device config) and the
application talks to the same broker. The broker is a single point of failure, an extra
service to keep patched and backed up, and it hides device state behind retained-message semantics that the
application cannot verify.

Goals of this work:

1. The application can drive the thermostats with **no broker running** at all.
2. Every behaviour the thermostats expose over MQTT today remains available (§2): full state reporting,
   online/offline, setpoint and mode commands, hysteresis/calibration/rename, restart, firmware update,
   outside-temperature feed, and Home Assistant entity discovery.
3. MQTT and native coexist behind one application-level interface, selected by configuration, with a
   rollback path that needs no reflash.
4. The contract is specific enough that a client implementer and an abstraction implementer can work
   independently: every request, response, status code and clamping rule is pinned in §5, and §9 has
   conformance test vectors.

Non-goals (deliberately out of scope):

- No change to the device's local control (dial/buttons, relay control, OLED) or to its offline autonomy.
- No fan/swing/aux-heat support. This firmware has exactly two modes (`heat`, `off`) and one relay; the
  native API models exactly that. Adding fan/swing would be a firmware feature, not a transport feature.
- No TLS on the device in phase 1 (§4.5 explains why, and what to do instead).
- No change to `GET /api/state` and `GET /api/console`: the device's own web dashboard keeps its contract.
  The new endpoints live under `/api/v1/` next to them.

---

## 2. Behaviour inventory that must be preserved

`ID` is used throughout the rest of this document (compatibility matrix in §10).

### 2.1 Inventory

| ID | Behaviour (as built) | Where it lives today |
|----|----------------------|----------------------|
| B01 | **Full state document**, published to `<prefix>/climate/<node>/thermostat/state` as JSON with exactly these fields: `name`, `dev`, `mode` (`heat`\|`off`), `state` (`heating`\|`off`), `target_temp`, `current_temp`, `humidity`, `hysteresis`, `sens_status` (`ok`\|`error`), `sens_scale` (calibration factor, int), `sens_offs`, `fw`, `ip`. All numbers are JSON **strings**. | `src/c_mqtt.cpp:89-112`, `src/main.cpp:1348-1410` |
| B02 | **State publish cadence**: every `mqtt_publish_cycle` **minutes** (config key `mqttPubCycle`, default **5**), *and immediately* whenever `Thermostat::new_data_` is set (setpoint, mode, hysteresis, calibration, sensor values). | `src/main.cpp:1113-1116`, `src/spiffs.cpp:104` |
| B03 | **Retained state**: the state message is published with `retain=true`, QoS 1, so a late subscriber reads the last value without waiting for the next cycle. | `src/main.cpp:1402-1407` |
| B04 | **Availability**: on connect the device publishes `online` (retained, QoS 1) to `.../thermostat/availability`; the broker publishes `offline` (retained) as last will on ungraceful disconnect. The LWT only fires after the keepalive expires (180 s keepalive → up to ~270 s), so "offline" is **not** instant today. | `src/main.cpp:543`, `src/main.cpp:552` |
| B05 | **Setpoint command**: topic `.../targetTempCmd`, payload = decimal degrees Celsius as text (`"21.5"`), resolution 0.1 °C, clamped to **15.0 … 25.0 °C**; non-numeric payloads are ignored; a payload equal to the current target is a no-op. | `src/main.cpp:1780-1789`, `src/c_thermostat.cpp:192-205`, `src/c_thermostat.h:6-12` |
| B06 | **Mode command**: topic `.../thermostatModeCmd`, payload `heat` or `off`; anything else is ignored. | `src/main.cpp:1790-1797` |
| B07 | **Hysteresis command**: topic `.../changeHysteresis`, payload = integer tenths of °C, clamped to **2 … 20** (0.2 … 2.0 °C). Derives asymmetric high/low thresholds from the clamped value. | `src/main.cpp:1823-1836`, `src/c_thermostat.cpp:128-160` |
| B08 | **Sensor calibration command**: topic `.../changeSensorCalib`, payload `"<offset>;<factor>"` (integers, `;`-separated), applied live **and** persisted. The MQTT path only rejects `factor == 0`; the UI path clamps factor 50…200 and offset −50…50 (tenths). | `src/main.cpp:1811-1822`, `src/helpers.cpp:121-150`, `src/main.cpp:1509-1547` |
| B09 | **Rename command**: topic `.../changeName`, payload = new name; persisted; when discovery is enabled the device **restarts** so HA re-creates the entities under the new name. | `src/main.cpp:1798-1810`, `src/main.cpp:1455-1470` |
| B10 | **Restart command**: topic `.../systemRestartRequest`, payload `PRESS` → planned restart. Immediately before rebooting the device publishes `false` (not retained) to the same topic (this clears a retained `PRESS`), then waits 3 s and restarts. | `src/main.cpp:1759-1770`, `src/main.cpp:829-845` |
| B11 | **Firmware update command**: topic `.../updateFirmware`, payload `PRESS` → device pulls `update_server_address` over plain HTTP (`HTTPUpdate`) and reboots. Discovery is *not* re-removed on this path. | `src/main.cpp:1771-1779`, `src/main.cpp:1159-1201` |
| B12 | **Outside temperature feed** (device ← app): topic `homeassistant/outsideTemperature` (global, no node id), payload decimal °C. Non-numeric payloads (`unknown`, `unavailable`) must be **dropped** — treating them as 0.0 would fake an outside temperature. Value is display-only (top-left of the OLED), never persisted. | `src/main.cpp:1837-1851`, `src/main.cpp:1069-1074` |
| B13 | **Discovery**: six retained HA discovery documents on `homeassistant/<component>/<node>/thermostat<...>/config`: `climate` (`mode_cmd_t`, `mode_stat_t`, `temp_cmd_t`, `temp_stat_t`, `curr_temp_t`, `act_t`, `avty_t`, `json_attr_t`, `min_temp=15`, `max_temp=25`, `temp_step=0.5`, `modes=[heat,off]`, `uniq_id=<node>_climate`, device block with `ids=[<node>]`, `mdl="ESP8266 Thermostat"`, `name="Thermostat <name>"`, `sw=<firmware>`, `mf=dhzl84`, `cu=http://<name>/`), `binary_sensor` `State` (`dev_cla=heat`, `pl_on=heating`, `pl_off=off`), `sensor` `Temperatur`, `sensor` `Luftfeuchtigkeit`, `button` `Neustart`, `button` `Firmwareupdate` (both buttons QoS 1). | `src/c_mqtt.cpp:115-337`, `src/main.cpp:1306-1330` |
| B14 | **Discovery removal**: publishing an empty retained payload to each discovery topic makes HA delete the entity. Triggered from the web UI (`cmd=discover,0`). | `src/main.cpp:1332-1340`, `src/main.cpp:1450-1456` |
| B15 | **Discovery re-publish** on connect and on demand (`cmd=discover,1`), e.g. after a name change. | `src/main.cpp:548-550`, `src/main.cpp:1109-1112` |
| B16 | **Persistence**: every settable value is written to `/configJSON` in LittleFS (debounced, `FS_WRITE_DEBOUNCE`), with restart when the change needs it. Credentials (WiFi, MQTT) are stored in cleartext in the same document. | `src/spiffs.cpp:33-115`, `src/main.cpp:1203-1240` |
| B17 | **Reconnect behaviour**: MQTT client (buffer 2048 B, keepalive 180 s, connect timeout 30 s) reconnects with exponential backoff 5 s → 10 min; state publishing continues independently of the broker session. | `src/main.cpp:541-542`, `src/main.cpp:1091-1100`, `src/main.cpp:117` |
| B18 | **Identity**: node/device id = chip id in hex (`ESP.getChipId()` → 6 chars on ESP8266, 16 on ESP32); human name = `myConfig.name`, also the mDNS host (`<name>.local`, port 80) and the ArduinoOTA hostname (port 8266, **no password**). | `src/helpers.cpp:229-239`, `src/main.cpp:299`, `src/main.cpp:492-532` |
| B19 | **Sensor error semantics**: while the sensor fails or before the first filtered sample, `current_temp`/`humidity` are `"None"` (string) and `sens_status` is `error`; the relay keeps following the last valid state machine. | `src/main.cpp:1359-1379`, `src/c_thermostat.cpp` |
| B20 | **Payload budget**: discovery document ≤ 1152 B (`cMQTT_PAYLOAD_SIZE`), state ≤ 384 B; builders write into caller-provided buffers (no heap allocation on the publish path) and refuse to publish a truncated document. | `src/c_mqtt.h:4-9`, `src/c_mqtt.cpp:72-87` |
| B21 | **No command queueing**: a command published while the device is offline is lost (QoS 1 to a broker with no persistent session). Nothing today replays it later. | derived from `src/main.cpp:1091-1100` |
| B22 | **Config by HTTP**: the device's own page accepts a single `cmd=<key>:<value>` argument per POST (delimiter is `:`, `splitHtmlCommand()`), plus dedicated `TargetStep`/`ThermostatMode`/`InputMethod`/`Sensor`/`LogLevel` arguments. Keys: name, calibration, mqtt host/port/user/password, discovery toggle, timezone, brightness, … (hysteresis is MQTT-only today). It is **unauthenticated** on port 80, station mode only, no AP/captive-portal fallback. | `src/main.cpp:1427-1750`, `src/helpers.cpp:210-227`, comment at `src/main.cpp:745` |
| B23 | **Daily planned restart** at 04:00 (`planned_restart`): the device disconnects and reboots once a day. Any consumer must treat the daily availability blip as normal. | `src/main.cpp:797-810` |
| B24 | **Name is the MQTT client id** (and hostname): two devices with the same name evict each other on the broker; topics are keyed by chip id, so identity survives a rename. | `src/main.cpp:545`, `src/helpers.cpp:229-239` |

### 2.2 Reconciliation with `docs/thermostat-mqtt-audit.md`

The audit landed after this design was first written (commit `98a2b52` on `main`, `docs/thermostat-mqtt-audit.md`).
§2.1 was derived from the same source tree and has now been reconciled against it. The audit is a superset in
detail, not in scope; the differences found and closed were:

1. **LWT is not instant** — the audit measures the keepalive (180 s) and the broker's 1.5× rule, i.e. up to
   ~270 s. B04, §5.10 and deviation D1 were corrected: the native path is *faster* to detect a dead device
   (≤ 45 s), not slower.
2. **Restart publishes `false` immediately before the reboot**, not on connect, and then waits 3 s. B10,
   §5.6 (`restart_in_ms`) corrected.
3. **Persistence is debounced by 30 minutes** (`FS_WRITE_DEBOUNCE`), not "on change". §5.12 and the error
   model were rewritten: a mutation cannot be told synchronously that the flash write failed; the state
   document carries `storage` instead.
4. **The web UI command delimiter is `:`**, not `,`. B22 and the provisioning steps corrected.
5. **No AP/captive portal**: WiFi credentials come from `src/config.h` at build time. §5.8 corrected.
6. **The MQTT calibration path only rejects `factor == 0`** (no upper clamp); the UI clamps 50…200. Native
   follows the UI range — recorded as deviation D7.
7. **`fw` carries an `r`/`d` prefix** (release/debug) — examples fixed.
8. **A daily planned restart at 04:00 exists** — added as B23 and to the failure analysis.
9. **The device name is the MQTT client id**, so duplicate names collide today (B24); the native path keys on
   the chip id, which is also why rename is safe (§7.4).
10. **`min_temp`/`max_temp`/`temp_step` are literals** in the discovery payload, not derived from the clamp
    constants. The native descriptor must use the same literals, and the entity-id diff test (T12) asserts it.

Behaviour rows without an equivalent were not found: B01–B24 all map in §10. B21 is intentionally changed
and is called out in §5.11.

---

## 3. Transport decision

### 3.1 Options considered

| Criterion | A. HTTP/1.1 REST (device = HTTP server) | B. WebSocket | C. Persistent raw TCP or CoAP |
|---|---|---|---|
| Firmware delta | **≈ 0 new libraries**: `ESP8266WebServer`/`WebServer` is already running on :80 (`src/main.cpp:301-305`, `handleClient()` at `:677`); new handlers are ~500 lines of C++ using the existing fixed-buffer JSON builders | +10–15 kB flash (arduinoWebSockets / links2004), per-frame buffers, fragmentation handling | custom framing, sequence numbers, keepalive, reconnect, partial-read handling — ~800–1200 lines, all of it ours to debug |
| RAM on ESP8266 | transient: one request line + ≤256 B body; handlers write into `char[384]`/`char[512]` stack buffers (pattern already in `buildStateJSON`) | 2–4 kB per connection held permanently + malloc churn; the device already keeps a 2048 B MQTT buffer (`src/main.cpp:117`) | 1–2 kB ring buffer + parser state, permanently |
| Flash budget | release OTA image is **327,473 B**; the `eagle.flash.1m64` layout leaves room, and no library is added | adds a lib to a build that is already CI-gated by cpplint and size-sensitive (`compress_firmware.py`) | small library, but a second protocol implementation in the app |
| TLS | BearSSL `BEARSSL_SSL_BASIC` is compiled in (`platformio.ini`) but currently unused, and it gives a *client* only in practice: an HTTPS **server** needs a cert + ~1.5–2 kB handshake heap per connection and blocks the single loop; a client-only design does not help because in option A the device is the server | TLS would need `wss://` on the device: same server-side problem | same problem |
| NAT / firewall | pull works whenever the app can reach the device: both live on the same L2 (`10.0.0.0/24`, `192.168.178.0/24`); the device already advertises `cu=http://<name>/` in discovery, i.e. it already assumes HTTP reachability | no advantage: the device is still the listener; a WS upgrade does not traverse NAT | CoAP/UDP is *blocked* by stateful firewalls unless the device initiates |
| Setpoint latency | one RTT on LAN: 20–80 ms measured expectation, p95 target ≤ 500 ms (§5.10) | push helps state, not commands | same RTT as HTTP, minus HTTP parsing |
| Command/ack semantics | request → response, absolute-value commands are idempotent, status codes give typed errors, read-back is free (response carries the full state) | needs message ids + dedupe; ack = another frame | needs sequence numbers + retransmit logic |
| Testability | `curl`/`httpx` + a 150-line mock server; CI runs the client against it | need a WS test harness | need a new protocol simulator |
| Failure diagnosis | HTTP status + JSON error + device console | opaque frames | opaque bytes |

### 3.2 Decision

**Option A: HTTP/1.1 REST over the existing port 80, pull-based, plus an outbound push channel (§5.9) that is
required for event-latency parity before the broker is switched off.**

Reasons, in order of weight:

1. **The device already is an HTTP server with a JSON state endpoint and a config endpoint.** The cheapest
   firmware change that can possibly work is a versioned `/api/v1/*` surface in the same server. Nothing new
   to link, nothing new to leak, and the existing cpplint/size gates keep working.
2. **Idempotent, absolute-value commands make retries safe.** All existing commands set an absolute value;
   the firmware clamps and ignores no-op writes. Retrying a `POST /setpoint` after a timeout cannot step the
   setpoint twice — unlike the web UI's `TargetStep`, which is why *no* relative command is put on the v1
   surface.
3. **Latency is not the problem the broker solved.** A setpoint change over LAN HTTP is one RTT; the MQTT
   path is also one RTT plus broker fan-out. The real difference is *state event latency*: MQTT pushes,
   polling samples. That is solved by the optional push channel, not by replacing HTTP with a harder
   protocol.
4. **Security is a network/VLAN question, not a transport question.** ESP8266 TLS is possible but expensive
   and operationally painful (cert rotation on a device with a web UI). The devices are on a home LAN behind
   NAT; the native path adds a per-device token (§5.3) and expects the devices to live on an IoT VLAN, with
   remote access through the existing VPN, not through port forwarding.
5. **CoAP/UDP was rejected** because of stateful firewalls and because it would add a second protocol
   implementation on both sides for no gain in this topology.

### 3.3 Consequences

- Polling means the app samples state; a relay transition can be up to one poll interval late. This is closed
  by the push channel (§5.9), which is a gate for M3 (broker off), not by the choice of transport.
- Every request is a new TCP connection (`Connection: close`); the ESP8266 server does not keep alive.
  Measured cost on LAN is tens of milliseconds. No connection pooling, no keep-alive headers.
- The device's HTTP server is single-threaded inside the main loop: the app must never send concurrent
  requests to the same device, and must never hold a connection open.

---

## 4. Architecture

### 4.1 Components

```
application (backend-agnostic)
        │  ThermostatBackend protocol (§6.2)
        ├────────────── MqttThermostatBackend (unchanged semantics, adapter over the broker)
        └────────────── NativeThermostatBackend
                              ├── DeviceRegistry      (inventory, tokens, host resolution)
                              ├── HttpDeviceClient    (one per device: timeouts, retries, auth)
                              ├── PollScheduler       (10 s ±10 % jitter, backoff, single-flight)
                              ├── StateCache          (last state, revision, last_seen, available)
                              └── EventBus            (state changes → subscribers, coalesced)
```

### 4.2 Firmware additions (additive only)

New file `src/c_native_api.{h,cpp}`:

- `void nativeApiSetup();` registers routes on the existing `webServer` (called from `setup()` next to
  `webServer.on("/api/state", …)` at `src/main.cpp:304`).
- Handlers for §5, all following the house rules of this codebase: fixed-size `char` buffers + `snprintf`,
  no `String` on the request path, no heap allocation, refuse to emit truncated JSON (pattern:
  `mqttHelper::checkPayload`), log lines only behind `LOG_LEVEL_BUILD >= 2` with `logSetLevel()` bracketing.
- `bool nativeApiCheckToken()`: constant-time compare of `X-Thermostat-Token` against `myConfig.api_token`,
  with a 5-failures-per-60-s lockout.

Touched files (no behavioural change to existing paths):

| File | Change |
|---|---|
| `src/main.h` | `Configuration`: add `char api_token[33];` and `bool mqtt_enabled;` |
| `src/spiffs.cpp` | load/save `apiToken`, `mqttEnabled`; raise `cCONFIG_JSON_SIZE` 1536 → 1600 (23 → 25 members) |
| `src/main.cpp` | call `nativeApiSetup()` in `setup()`; gate `MQTT_CONNECT()`/`MQTT_MAIN()` behind `myConfig.mqtt_enabled`; add `cmd=api_token` / `cmd=mqtt_enabled` to the existing config parser |
| `src/website.cpp` | two fields on the settings page (token masked, MQTT on/off), reusing the existing `cmd=key,value` form |
| `src/c_thermostat.{h,cpp}` | add `uint32_t getStateRevision()` — incremented wherever `new_data_` is set (B02), used for cheap change detection |
| `src/c_mqtt.*` | **untouched** |

Budget: ≤ 4 kB flash, ≤ 1 kB stack peak, ≤ 512 B static. Verified by the CI size check and by comparing
`pio run -e 8266_thermostat_release_ota` output before/after.

### 4.3 Why a revision counter

Polling returns the whole state anyway (≈ 320 B), so the client can diff. The revision makes "did anything
change since revision N" a one-integer comparison, which the poller uses to decide whether to emit an event,
and which the push channel (phase 2) uses to drop out-of-order deliveries. It also gives the client a cheap
way to detect a device that rebooted (revision goes backwards → restart event).

### 4.4 Concurrency model

- Device side: one request at a time (the web server is served from the main loop); a request must complete
  in well under a second or it starves sensor reads, the relay state machine and the display.
- App side: strictly one in-flight request per device (async lock); different devices may be polled
  concurrently, capped at 8 by a semaphore.

### 4.5 What we explicitly do not do

- No HTTPS on the device. The token authenticates the caller; the LAN is trusted; the token is transmitted in
  cleartext and can be sniffed by anyone on the segment — accepted, documented, and the reason the devices
  belong on an IoT VLAN. The same physical attacker can read `configJSON` anyway.
- No authentication on `/` (the human settings page) in this design. That is pre-existing exposure (B22) and
  is tracked as a separate hardening task (T11) rather than smuggled into the transport change.

---

## 5. Wire contract v1

### 5.1 General

| Property | Value |
|---|---|
| Base URL | `http://<host>/api/v1` where `<host>` is the IP or `<name>.local` (mDNS, B18) |
| HTTP version | HTTP/1.1, `Connection: close` expected; no chunked request bodies |
| Request body | `application/json; charset=utf-8`, max **256 B**, `Content-Length` mandatory, no `Transfer-Encoding` |
| Response body | `application/json; charset=utf-8`, max **768 B** |
| Character set | ASCII only; names are limited to 63 bytes, no `"` `\` or control characters |
| Numbers | JSON numbers (not strings). 0.1 °C resolution, one decimal place. `null` = not available |
| Versioning | Path prefix `/api/v1`. `/api/v1/info` reports `"api": 1`. Breaking changes bump the prefix |
| Clock | Device time is NTP-synced; responses carry no absolute timestamps — the client timestamps |

Unchanged, for reference: `GET /` (settings page), `GET /restart`, `GET /api/state`, `GET /api/console`
(web dashboard contract — do not touch).

### 5.2 Endpoints

| Method | Path | Auth | Purpose | Maps to |
|---|---|---|---|---|
| GET | `/api/v1/info` | no | identity, firmware, API version, whether a token is provisioned | discovery (B18) |
| GET | `/api/v1/state` | yes | full state document | B01, B03, B19 |
| POST | `/api/v1/setpoint` | yes | absolute target temperature | B05 |
| POST | `/api/v1/mode` | yes | `heat` / `off` | B06 |
| POST | `/api/v1/hysteresis` | yes | hysteresis in °C | B07 |
| POST | `/api/v1/calibration` | yes | factor + offset | B08 |
| POST | `/api/v1/name` | yes | rename (202 + restart when discovery is on) | B09 |
| POST | `/api/v1/outside-temperature` | yes | outside temperature for the display | B12 |
| POST | `/api/v1/restart` | yes | planned restart (202) | B10 |
| POST | `/api/v1/update` | yes | trigger firmware pull (202) | B11 |
| GET | `/api/v1/events?since=<rev>&wait=<ms>` | yes | not in v1 — superseded by the push channel (§5.9); listed so nobody invents a long-poll | B02 latency |
| POST | `/api/v1/announce` | yes | phase 2 convenience: device announces itself to the app (§5.8, §5.9) | B18 |

Rules that make the client simple:

1. **Every successful mutation returns the full state document** (§5.4) — the client never needs a follow-up
   GET to know what actually happened after clamping.
2. **Absolute values only.** No increments, no toggles. Retries are safe.
3. **Deferred operations return 202** with `{"accepted":true,"restart_in_ms":<n>}` and *no* state document.
4. **Unknown paths return 404** with a JSON error body, never an HTML page.

### 5.3 Authentication

- A per-device 128-bit token, hex-encoded, 32 characters, stored in `configJSON` as `apiToken`.
- Header: `X-Thermostat-Token: <token>`. `Authorization: Bearer <token>` is accepted as an alias (for tools
  that insist on standard headers).
- Missing/empty token on the device → the device is **unprovisioned**: every `/api/v1/*` call except
  `/api/v1/info` returns **401** `E_UNPROVISIONED`. Provisioning happens in the device's own settings page
  (`cmd=api_token:<32 hex>`) or over serial — never over the network by an unauthenticated caller.
- Wrong token → **401** `E_UNAUTHORIZED`. Comparison is constant-time.
- 5 failed attempts within 60 s → **429** `E_RATE_LIMITED` with `Retry-After: 60`, and a level-1 log line.
- Rotation: set a new token in the web UI, then update the app config; the old token is rejected from the
  moment of the change. The app treats 401 as a hard, non-retryable configuration error and raises
  `AuthRejected` (§6.4).
- Tokens are never logged by either side; `GET /api/v1/info` returns only `"auth_required": true`, never the
  token or its prefix.

### 5.4 State document (the one schema used by GET and by every mutation response)

```json
{
  "api": 1,
  "device_id": "4a1f2c",
  "name": "wohnzimmer",
  "mode": "heat",
  "state": "heating",
  "target_c": 20.5,
  "current_c": 19.4,
  "humidity_pct": 46.5,
  "hysteresis_c": 0.4,
  "sensor": "ok",
  "calibration": { "factor": 100, "offset": -2.0 },
  "outside_c": 7.0,
  "firmware": "r2026.11.11",
  "ip": "192.168.178.32",
  "rssi": -61,
  "uptime_s": 8123,
  "revision": 4711,
  "storage": "ok",
  "mqtt": { "enabled": true, "connected": true }
}
```

Field rules:

| Field | Type | Source / rule |
|---|---|---|
| `api` | int | protocol major version, `1` |
| `device_id` | string | chip id hex, `ESP.getChipId()` (B18); 6 chars on ESP8266 |
| `name` | string | configured name, 1…63 bytes |
| `mode` | enum `heat`\|`off` | `cstrHeatOff()` (B06) |
| `state` | enum `heating`\|`off` | relay/actual state, `cstrHeatingOff()` |
| `target_c` | number | 15.0…25.0, one decimal |
| `current_c` | number \| null | `null` exactly when MQTT would publish `"None"` (sensor error or before first filtered sample, B19) |
| `humidity_pct` | number \| null | same rule |
| `hysteresis_c` | number | 0.2…2.0, one decimal |
| `sensor` | enum `ok`\|`error` | `cstrSensStatus()` |
| `calibration.factor` | int | 50…200 |
| `calibration.offset` | number | °C, −5.0…5.0, one decimal (the UI stores tenths; the wire value is °C) |
| `outside_c` | number \| null | last value accepted from the app (B12); `null` if never received |
| `firmware` | string | `FW` with its `r`/`d` prefix, e.g. `r2026.11.11` (matches the MQTT `fw` field) |
| `ip` | string | dotted quad |
| `rssi` | int \| null | `null` while the link is down |
| `uptime_s` | int | seconds since boot |
| `revision` | int | monotonic per boot, increments on every state change (B02), wraps at 2^32 |
| `storage` | enum `ok`\|`pending`\|`write_failed` | outcome of the last `/configJSON` write attempt (§5.12) |
| `mqtt` | object | `enabled` = MQTT path compiled-in *and* configured; `connected` = live session. Lets the app watch the dual-run phase without another endpoint |

**Mapping from the MQTT payload (B01).** The native document is the same information with the string/number
and naming sins removed. Keep this table next to the MQTT adapter so both produce byte-identical states in
the dual-run phase:

| MQTT field | Native field | Transformation |
|---|---|---|
| `name` | `name` | identity |
| `dev` | `device_id` | identity (both the chip id) |
| `mode` | `mode` | identity (`heat`/`off`) |
| `state` | `state` | identity (`heating`/`off`) |
| `target_temp` (`"20.0"`) | `target_c` (`20.0`) | string → number |
| `current_temp` (`"None"`) | `current_c` (`null`) | `"None"` → `null`, else string → number |
| `humidity` (`"None"`) | `humidity_pct` | as above |
| `hysteresis` (`"0.4"`) | `hysteresis_c` | string → number |
| `sens_status` (`ok`/`error`) | `sensor` | identity |
| `sens_scale` (`"100"`) | `calibration.factor` | string → int |
| `sens_offs` (`"-2.0"`) | `calibration.offset` | string → number, identity in °C |
| `fw` | `firmware` | identity |
| `ip` | `ip` | identity |
| — | `outside_c`, `rssi`, `uptime_s`, `revision`, `storage`, `mqtt`, `api` | new, additive |

### 5.5 `GET /api/v1/info` (no auth)

```http
GET /api/v1/info HTTP/1.1
Host: wohnzimmer.local
Connection: close
```

```json
{
  "api": 1,
  "device_id": "4a1f2c",
  "firmware": "2026.11.10",
  "auth_required": true,
  "capabilities": ["state", "setpoint", "mode", "hysteresis", "calibration", "name", "outside_temperature", "restart", "update"],
  "endpoints": 11
}
```

Purpose: discovery without a broker (§5.8) and a cheap liveness probe that costs neither a sensor read nor a
token attempt. It must never expose `name`, `ip` or WiFi details — those are in the authenticated state
document.

Status: `200` always when the server is up.

### 5.6 Mutations

All bodies are JSON objects. Unparseable body → `400 E_BAD_REQUEST`; missing field → `400 E_FIELD_MISSING`;
wrong type → `400 E_FIELD_TYPE`; out of range → **clamped**, `200`, and `"clamped": true` is *not* added to
the state document (the state document is the truth; the client compares requested vs returned value).

**Setpoint** — `POST /api/v1/setpoint`, body `{"celsius": 21.5}`

```http
POST /api/v1/setpoint HTTP/1.1
Content-Type: application/json
Content-Length: 17
X-Thermostat-Token: 3f9c…

{"celsius": 21.5}
```

```http
HTTP/1.1 200 OK
Content-Type: application/json
Cache-Control: no-store

{ …full state document, target_c = 21.5 … }
```

- Range 15.0…25.0, clamped by `Thermostat::setTargetTemperature` (B05). `{"celsius": 30}` → `200` with
  `target_c: 25.0`. The client decides whether clamping is an error (`CommandOutOfRange` warning event) — this
  matches today's MQTT behaviour, where an out-of-range value is silently clamped.
- No-op (same value) → `200`, state unchanged, `revision` unchanged (B05).
- `{"celsius": "21.5"}` (string) → `400 E_FIELD_TYPE` (deliberately stricter than the MQTT path, which
  accepted `toFloat()` of anything; nothing in the app sends strings).

**Mode** — `POST /api/v1/mode`, body `{"mode": "heat"|"off"}`. Unknown value → `400 E_ENUM` (MQTT silently
ignored it; a 400 is strictly better for a caller and cannot be mistaken for success).

**Hysteresis** — `POST /api/v1/hysteresis`, body `{"celsius": 0.4}`. Range 0.2…2.0, clamped; the device
derives the asymmetric thresholds (B07). Body in °C (not tenths) — the tenths convention is an MQTT artefact
and is confined to the adapter.

**Calibration** — `POST /api/v1/calibration`, body `{"factor": 102, "offset": -3.0}`. Both fields optional
individually (omitted = keep current). `factor` 50…200 clamped, `offset` −5.0…5.0 °C clamped (±50 tenths in
the UI path), both converted with `floatToInt()` and persisted (§5.12). This replaces `"<offset>;<factor>"` (B08) with named fields, same ranges as the UI path.

**Name** — `POST /api/v1/name`, body `{"name": "wohnzimmer"}`. Validation: 1…63 bytes, no control characters,
no `"` `\`. On success: persisted, mDNS/OTA host updated after the restart, and if discovery is enabled the
device restarts — so this endpoint answers **202**:

```json
{ "accepted": true, "restart_in_ms": 3000, "discovery_enabled": true }
```

If discovery is disabled, it answers `200` + state document with the new name. Renaming a device that is
referenced by the app's inventory is an app-level operation: the app must rename its own record in the same
transaction (the `device_id` does not change, which is exactly why it is the key).

**Outside temperature** — `POST /api/v1/outside-temperature`, body `{"celsius": 7.0}` or `{"celsius": null}`.
`null` clears the value (display goes blank) and is the correct way to express "the source has no value" —
this replaces the `unknown`/`unavailable` string filtering of B12. Range −50…50 clamped. Display-only,
not persisted (parity).

**Restart** — `POST /api/v1/restart`, body `{}`. Saves config, then restarts. `202`
`{"accepted":true,"restart_in_ms":3000}`. Replaces `PRESS` on `systemRestartRequest` (B10); 3 s is the
firmware's existing `delay()` before `ESP.restart()`. The
"restart executed" signal of B10 becomes observable without a broker: `uptime_s` drops and `revision` resets.

**Update** — `POST /api/v1/update`, body `{}`. Sets the same `update_firmware` flag the MQTT path sets, and
answers `202 {"accepted":true,"update_started":true}`. The download runs in the main loop, closes nothing
(native has no socket to close), and reboots the device on success (B11). Consequence: the client must treat
a connection reset after ~2 s as success, not failure — see §5.10 "update exception".

### 5.7 Error model

Every error response has the same envelope:

```json
{
  "error": {
    "code": "E_RANGE",
    "message": "celsius out of range",
    "field": "celsius",
    "min": 15.0,
    "max": 25.0
  }
}
```

| HTTP | `code` | When |
|---|---|---|
| 400 | `E_BAD_REQUEST` | body is not a JSON object, trailing bytes, wrong `Content-Length` |
| 400 | `E_FIELD_MISSING` | required field absent |
| 400 | `E_FIELD_TYPE` | field has the wrong JSON type |
| 400 | `E_ENUM` | value not in the allowed set (message lists the set) |
| 400 | `E_LENGTH` | name too long / contains a forbidden character |
| 401 | `E_UNAUTHORIZED` | token wrong |
| 401 | `E_UNPROVISIONED` | device has no token yet |
| 404 | `E_NOT_FOUND` | unknown path (JSON body, not the HTML 404 page) |
| 405 | `E_METHOD` | path exists, method does not |
| 413 | `E_TOO_LARGE` | body > 256 B |
| 415 | `E_MEDIA_TYPE` | `Content-Type` not `application/json` |
| 429 | `E_RATE_LIMITED` | auth lockout; `Retry-After` header set |
| 500 | `E_INTERNAL` | JSON build overflow or unexpected state; the response is still valid JSON |

Persistence failures are **not** an error of the mutation (the write is debounced by 30 minutes, §5.12); they
appear as `storage: "write_failed"` in the state document.

Client-side codes (never on the wire, §6.4): `E_UNREACHABLE`, `E_TIMEOUT`, `E_MALFORMED`, `E_AUTH`,
`E_HTTP_STATUS`, `E_STALE`, `E_OFFLINE`, `E_NOT_FOUND_DEVICE`.

Error responses never include the token, the WiFi credentials or a stack trace.

### 5.8 Discovery and provisioning without a broker

Three layers, in this order of authority:

1. **Inventory file (authoritative).** `thermostats.yaml` in the app's config directory:

   ```yaml
   devices:
     - id: 4a1f2c              # chip id, mandatory, unique
       name: wohnzimmer
       host: wohnzimmer.local # or 192.168.178.32; must be reachable from the app
       token_env: TH_WOHNZIMMER_TOKEN
     - id: 8b31aa
       name: buero
       host: 192.168.178.31
       token_env: TH_BUERO_TOKEN
   ```

   The inventory is what the app trusts: a device that answers but is not listed is *not* driven (it is
   reported as `unknown_device`). Removing an entry de-registers the device: polling and publishing stop and
   its entities are withdrawn on the next `list_devices`, while the device itself keeps heating autonomously
   (that is the whole point of the firmware).

2. **mDNS discovery (convenience).** The firmware already answers on `<name>.local` (B18). On start the app
   browses `_http._tcp` (Avahi/Bonjour), and for every candidate calls `GET /api/v1/info`; a `200` with
   `api: 1` marks it as a thermostat, and `device_id` is matched against the inventory. Unknown devices are
   logged and surfaced as a *pending* entry that a human can adopt by adding id/host/token — the app never
   auto-adopts, because a rogue device on the LAN must not become a heating actuator.

3. **Announce (phase 2, for cross-subnet).** The device can `POST /api/v1/announce` to a configured
   `notify_url` on boot and then every 3600 s: `{"device_id","name","firmware","ip","revision"}`. The app
   records `source_ip` and offers it as a suggested host. This is the NAT-traversal story: the device talks
   out, the app never has to be reachable from the device's segment.

**Provisioning a new device** (no broker, no cloud). The device is station-only, there is no captive portal:
WiFi credentials come from `src/config.h` at flash time (generated by `config.sh`, untracked) — this is
unchanged and is the prerequisite for the device ever appearing on the LAN. Then:

1. The human generates a token in the app: `thermostatctl device add --name wohnzimmer` prints a 32-hex token
   and the inventory entry skeleton.
2. The human opens `http://wohnzimmer.local/` and submits `cmd=api_token:<token>` (plus `cmd=name:<name>` if it
   differs from the chip id default). Persisted immediately.
3. The app validates: `GET /api/v1/info` (`auth_required: true`) plus an authenticated `GET /api/v1/state`, then
   marks the device `ready` and starts polling; `mqtt_enabled` may stay `true` during the migration.

There is no pairing protocol, no broadcast secret, no default token. A device whose token is unknown is
recoverable only by a human with access to its page or serial console — that is the intended property.

### 5.9 Push channel (event latency)

Problem: a relay transition is invisible for up to `T_poll`. MQTT pushed it immediately, and the HA
`history_stats` sensors count heating cycles (B13 templates), so the sampling loss is user-visible.

Contract (both directions defined now; shippable independently of the pull path, but a gate before M3 removes
the broker):

- Config on the device: `notify_url` (max 128 B, empty = off) and the same `api_token`.
- Device → app: `POST <notify_url>` with `X-Thermostat-Token`, body = full state document (≤ 768 B),
  `Connection: close`, timeout 2 s. Fired on every `new_data_` event and once on boot. At most one pending
  notification is kept (a coalescing flag), so a burst of changes costs one request, not a queue.
- App: the announce endpoint and the notify receiver are the same handler; the response is `204` — the
  device ignores the body. A failed notification is *dropped*, never retried in a loop: the poller is the
  reconciliation path and is always running.
- Ordering: the app accepts a document only if `revision` is newer than the cached one; lower/equal →
  `204`, ignored. This makes a stale retry harmless and boot (revision reset) detectable via `uptime_s`.
- With push enabled, `T_poll` can rise to 60 s (traffic drops ~6×) while event latency stays ~50 ms. Without
  push, `T_poll = 10 s`.

### 5.10 Timeouts, retries, polling and availability

| Parameter | Default | Rationale |
|---|---|---|
| Connect timeout | 1.0 s | LAN; the device answers SYN in < 10 ms when alive |
| Read timeout (total request) | 2.0 s | ESP8266 handler budget; anything slower is a sick device |
| Total budget per attempt | 3.0 s | connect + read + 1 s slack |
| Attempts, idempotent read (`GET`) | 3 | 2 backoffs: 200 ms, 800 ms (+jitter) |
| Attempts, mutation (`POST`) | 2 | retry only on connect/timeout/reset — never on a received 4xx/5xx. Safe because every mutation is absolute (§5.2) |
| Retry on `429` | no | `Retry-After` is honoured by pausing the device for that duration |
| Retry on `401` | no | hard configuration error → `AuthRejected` |
| Poll interval `T_poll` | 10 s ±10 % jitter | 6 samples/min, well inside the 30 s sensor cycle (`sensUpdInterval`, default 30 s) |
| Poll interval with push | 60 s ±10 % | push carries the events; poll reconciles |
| Backoff on failure | 10 → 20 → 40 → 60 s (cap) | a dead device must not burn the loop |
| Offline threshold | 3 consecutive failures **or** `now - last_seen > 45 s` | MTTR bound; the broker's LWT needs keepalive expiry (~270 s), so this is faster — see §5.11 D1 |
| Planned restart window | daily 04:00 (B23) | expect one `reboot` event per device per day; do not raise it as an alarm |
| Recovery probe | `GET /api/v1/info` | unauthenticated, cheap; on success, immediate full poll |
| `update` exception | a connection reset within 5 s of a `202` from `/update` is **success** | the device reboots as soon as the download starts |
| Per-device concurrency | 1 in-flight request | single-threaded device |
| Global concurrency | 8 devices | fits a 4-vCPU host with headroom |

Availability model (replaces retained LWT):

- `available = (now - last_seen) <= max(45 s, 3 × T_poll)` and the last poll succeeded.
- The app keeps serving `get_state()` while unavailable, with `available: false` and the last known values —
  this is the retained-message behaviour of B03, made explicit and timestamped.
- State transitions (`available` false→true, true→false) are published to subscribers like any other change,
  so the HA-style "offline for 10 minutes" automation (B13 template) keeps working on a 45 s detection
  instead of an instant LWT.

### 5.11 Deliberate deviations from the MQTT behaviour

| # | MQTT today | Native | Why it is acceptable |
|---|---|---|---|
| D1 | LWT publishes `offline` — but only once the 180 s keepalive expires (~270 s worst case) | offline detected after ≤ 45 s | Strictly faster than today, so the "offline for 10 minutes" automation cannot regress. The OLED/IP behaviour is unchanged |
| D2 | Commands to an offline device are silently lost (B21) | `setpoint`/`mode` return `DeviceOffline` to the caller; no queue | Silence is the bug. Callers can now retry deliberately or surface "device offline". Parity is preserved for the *device* (it still receives nothing) |
| D3 | Unknown mode string is ignored | `400 E_ENUM` | An ignored command looked like success to HA. A typed error is strictly more correct |
| D4 | Numbers are JSON strings, `"None"` for absence | numbers and `null` | Adapter mapping table (§5.4) makes both adapters produce identical app-level states |
| D5 | State can lag a broker restart / retained message is the only truth | state is polled from the device, with `last_seen` | Removes the "retained message is stale but looks fresh" failure mode |
| D6 | Discovery is the broker's job; entities appear on reconnect | the app owns the entity set; the device only reports identity | Necessary: no broker, no discovery document. §7.4 keeps entity ids stable |
| D7 | Calibration factor: MQTT path only rejects `0`, UI clamps 50…200 | native clamps 50…200 (UI range) | A factor of 400 is a configuration accident, never an intent. Deviation is surfaced as `clamped_fields=("calibration.factor",)` |
| D8 | State has no persistence, revision or link telemetry | `storage`, `revision`, `rssi`, `uptime_s` added | Additive only; the MQTT adapter leaves them at `None`/default, both adapters still compare equal on the shared fields (§6.3, vector 19) |

### 5.12 Persistence and side effects (firmware)

- `setpoint`, `mode`, `hysteresis`, `calibration`: applied in RAM immediately; mirrored into `myConfig` and
  written to `/configJSON` by `FS_MAIN()` **30 minutes after the last change** (`FS_WRITE_DEBOUNCE`,
  `src/main.cpp:220`, `:1226-1261`) — exactly the MQTT path's behaviour (B16).
- `name`, `api_token`, `mqtt_enabled`: written immediately (with restart for `name` when discovery is on) and
  a failed write is retried next loop, as today.
- Because the write is asynchronous, a mutation **cannot** report "persisted" at request time. Instead the
  state document carries `storage: "ok" | "pending" | "write_failed"` reflecting the last write attempt, and
  `E_UNAVAILABLE` is not used for it. The client must not claim durability; it may raise a warning event when
  `storage` turns `write_failed` (LittleFS full) and keep commanding, since RAM state still works.
- Flash-wear rationale: `saveConfiguration()` rewrites the whole document, so persisting on every poll result
  (temperature drift) would burn cycles for nothing. Only user-driven values are persisted, as today.
- `outside_c`, `revision`, `uptime_s`, `rssi`, `storage`: RAM only.
- Side effects: `name` may restart (B09), `update` reboots on success (B11), `restart` obviously (3 s).

---

## 6. Internal interface (the abstraction)

Language: Python 3.11+ (the only app-side code in this repository is Python — `home_assistant/*.py`, and the
intended consumer is a Home Assistant custom component / small service). The names and semantics below are
what the C++ and the Python side must agree on; nothing here is Python-specific except syntax.

### 6.1 Types

```python
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Awaitable, Callable, Mapping, Protocol, Sequence, runtime_checkable


class Mode(str, Enum):
    HEAT = "heat"
    OFF = "off"


class RelayState(str, Enum):
    HEATING = "heating"
    OFF = "off"


class SensorStatus(str, Enum):
    OK = "ok"
    ERROR = "error"


@dataclass(frozen=True, slots=True)
class Calibration:
    factor: int          # 50..200
    offset: float        # °C, -5.0..5.0, one decimal


@dataclass(frozen=True, slots=True)
class ThermostatState:
    device_id: str
    name: str
    mode: Mode
    relay: RelayState
    target_c: float
    current_c: float | None            # None == sensor has no valid sample
    humidity_pct: float | None
    hysteresis_c: float
    sensor: SensorStatus
    calibration: Calibration
    outside_c: float | None
    firmware: str
    ip: str
    rssi: int | None
    uptime_s: int
    revision: int
    storage: str                       # "ok" | "pending" | "write_failed"
    source: str                        # "mqtt" | "native" — never used for branching
    available: bool
    last_seen: datetime                # timezone-aware, UTC
    updated_at: datetime               # when this snapshot was produced


@dataclass(frozen=True, slots=True)
class DeviceInfo:
    device_id: str
    name: str
    host: str
    firmware: str
    backend: str
    capabilities: frozenset[str]


@dataclass(frozen=True, slots=True)
class CommandResult:
    accepted: bool                     # the device acknowledged the command
    state: ThermostatState | None      # resulting state when the backend returns it
    requested: Mapping[str, object]    # what was asked for
    latency_ms: int
    clamped_fields: tuple[str, ...] = ()   # requested != applied
    deferred: bool = False             # 202: restart/update/rename-with-restart


@dataclass(frozen=True, slots=True)
class StateChange:
    previous: ThermostatState | None
    current: ThermostatState
    changed: frozenset[str]            # field names that differ, [] fields for availability-only
    kind: str                          # "initial" | "update" | "online" | "offline" | "reboot"
```

### 6.2 Protocol

```python
class ThermostatBackend(Protocol):
    async def start(self) -> None: ...
    async def stop(self) -> None: ...

    async def list_devices(self) -> Sequence[DeviceInfo]: ...
    async def get_state(self, device_id: str) -> ThermostatState: ...
    async def refresh(self, device_id: str) -> ThermostatState: ...

    async def set_setpoint(self, device_id: str, celsius: float) -> CommandResult: ...
    async def set_mode(self, device_id: str, mode: Mode) -> CommandResult: ...
    async def set_hysteresis(self, device_id: str, celsius: float) -> CommandResult: ...
    async def set_calibration(
        self, device_id: str, *, factor: int | None = None, offset: float | None = None
    ) -> CommandResult: ...
    async def set_name(self, device_id: str, name: str) -> CommandResult: ...
    async def set_outside_temperature(
        self, device_id: str, celsius: float | None
    ) -> CommandResult: ...
    async def request_restart(self, device_id: str) -> CommandResult: ...
    async def request_firmware_update(self, device_id: str) -> CommandResult: ...

    def subscribe(
        self, callback: Callable[[StateChange], Awaitable[None] | None]
    ) -> "Subscription": ...
```

`Subscription` is a context manager with `close()`; callbacks are invoked sequentially per device, in
revision order, and never block the poller (a slow callback is awaited, not dropped).

### 6.3 Semantics every backend must satisfy (the contract that makes them interchangeable)

1. `get_state` returns the last known snapshot and never performs I/O; `refresh` is the call that goes and
   looks now. An id that is not in the inventory raises `UnknownDevice`; a device that is offline never raises
   from `get_state`, it returns `available=False`.
2. `refresh` is the only "go and look now" call; both backends may implement it as a no-op-with-cache-read
   where the protocol has no pull.
3. Mutations validate locally *before* sending: `set_setpoint` outside 15.0…25.0 is **not** an error, it is
   clamped (parity, B05) and the applied value is reported in `CommandResult.state` plus
   `clamped_fields=("target_c",)`.
4. `set_mode` with a non-`Mode` value raises `InvalidArgument` (MQTT adapter included — it must not silently
   ignore, D3).
5. Mutations on an unavailable device raise `DeviceOffline`; they are never queued (D2).
6. A mutation is reported `accepted=True` only if the resulting state is observed: native reads it from the
   response body, MQTT waits for the next retained/state message that reflects it, with a 5 s timeout →
   `CommandTimeout`.
7. `subscribe` fires `kind="initial"` once per device after the first successful read, then `"update"` for
   real changes, `"online"`/`"offline"` for availability transitions and `"reboot"` when `uptime_s`
   decreases or `revision` goes backwards.
8. Field values are already normalised (numbers, enums, `None`); no backend leaks wire representations.
9. `list_devices` returns inventory entries; a device that has never answered is still listed, with
   `firmware=""`.

### 6.4 Exceptions

```python
class ThermostatError(Exception): ...          # base; carries device_id
class DeviceUnreachable(ThermostatError): ...  # connect refused/reset after retries
class DeviceOffline(ThermostatError): ...      # known-unavailable, command refused
class CommandTimeout(ThermostatError): ...     # accepted by transport, not confirmed
class AuthRejected(ThermostatError): ...       # 401 — configuration error, never retried
class RateLimited(ThermostatError): ...        # 429 with retry_after
class ProtocolError(ThermostatError): ...      # malformed JSON, wrong api version, truncated body
class InvalidArgument(ThermostatError): ...    # caller bug: wrong type/enum
class UnknownDevice(ThermostatError): ...      # device_id not in inventory
class DeviceError(ThermostatError): ...        # 4xx/5xx with code+message from §5.7
```

Callers catch `ThermostatError`; nothing in either backend may let a socket/`aiohttp`/`httpx` exception
escape (§7 task acceptance).

### 6.5 Adapter mapping

| Interface call | Native | MQTT (unchanged behaviour) |
|---|---|---|
| `get_state` | cache filled by poller | cache filled by `homeassistant/climate/<id>/thermostat/state` (retained) |
| `set_setpoint` | `POST /api/v1/setpoint` | publish `.../targetTempCmd` payload `f"{c:.1f}"`, QoS 1, not retained; confirm by next state message |
| `set_mode` | `POST /api/v1/mode` | publish `.../thermostatModeCmd` `heat`/`off`, QoS 1 |
| `set_hysteresis` | `POST /api/v1/hysteresis` | publish `.../changeHysteresis` **int tenths** |
| `set_calibration` | `POST /api/v1/calibration` | publish `.../changeSensorCalib` `f"{round(offset*10)};{factor}"` (tenths, offset first) |
| `set_name` | `POST /api/v1/name` | publish `.../changeName`, then wait for `offline`→`online` (restart) |
| `set_outside_temperature` | `POST /api/v1/outside-temperature` | publish `homeassistant/outsideTemperature` `f"{c:.1f}"` (once per device is unnecessary — the topic is global) |
| `request_restart` | `POST /api/v1/restart` | publish `.../systemRestartRequest` `PRESS` |
| `request_firmware_update` | `POST /api/v1/update` | publish `.../updateFirmware` `PRESS` |
| `available` | §5.10 | LWT topic `.../availability` = `online`/`offline`, retained |
| discovery | inventory + mDNS (§5.8) | `homeassistant/*/config` documents (B13) |

The MQTT adapter is the *reference implementation of the semantics*: when the two disagree, the interface
contract (§6.3) decides, not the older behaviour — except where this document says "parity" explicitly.

---

## 7. Configuration, migration, rollback

### 7.1 The switch

```yaml
# config.yaml (app), overridable by environment
thermostat:
  backend: native            # native | mqtt | both ; default: mqtt
  poll_interval_s: 10
  offline_after_s: 45
  push:
    listen: 0.0.0.0:8088
    enabled: false
  inventory: thermostats.yaml
  devices:                   # optional per-device override, for a staged rollout
    - id: 4a1f2c
      backend: mqtt
```

Environment (highest precedence, matching the task's naming):

```
THERMOSTAT_BACKEND=native|mqtt|both
THERMOSTAT_CONFIG=/etc/thermostat/config.yaml
```

Rules:

- Precedence: env > env file > `config.yaml` > per-device override > default `mqtt`.
- Unknown value → the process **fails to start** with a clear message; it must not fall back silently.
- `mqtt` with no broker configured behaves exactly as today (device publishes, app subscribes).
- `both` starts both backends; the native one is read-only in `shadow` mode (below), so a misconfigured
  token can never fight the broker for the relay.
- Factory: `build_backend(config) -> ThermostatBackend`, registered in a dict
  `{"mqtt": MqttThermostatBackend, "native": NativeThermostatBackend}` — the only place the name is resolved.

### 7.2 Firmware-side switch

`mqtt_enabled` (new config key, default `true` for existing devices) gates `MQTT_CONNECT()`/`MQTT_MAIN()`.
The `/api/v1/*` endpoints are always on, so **native works on every device that has the new firmware without
changing anything**, and MQTT keeps working at the same time. Disabling MQTT on a device is therefore a
*decision*, not a prerequisite.

### 7.3 Migration phases

| Phase | App | Firmware | Exit criterion |
|---|---|---|---|
| M0 — firmware first | `mqtt` (unchanged) | `/api/v1/*` added, `mqtt_enabled=true` | a new image runs on one device for 24 h with identical MQTT behaviour and `GET /api/v1/state` matching the MQTT payload field-by-field |
| M1 — shadow | `both` (native read-only) | unchanged | 24 h of side-by-side samples: no state divergence > 0.1 °C, no missed availability transition beyond 60 s, zero auth errors |
| M2 — cutover per device | `devices[].backend: native` | `mqtt_enabled=true` (harmless) | each device soaks 48 h: every command path exercised, HA automations and `history_stats` still work |
| M3 — broker out | `thermostat.backend: native`, no broker running | `mqtt_enabled=false` (one config write, no reflash) | 7 days with the broker stopped; then delete broker config/topic docs |

M1's shadow mode is the important one: the native backend polls, caches and *compares* against the MQTT
adapter's cached state, emitting a metric/log line `state_divergence{device,field}` and refusing to write.
That is how this design is validated against reality instead of against my reading of the code.

Two hard gates: **M3 requires T13 (push)** because the audit (§8.5) requires event-driven updates, and it
requires the entity-id diff test (§7.4) to pass, because that is what the user's automations depend on.

### 7.4 Rollback

- **App level (seconds):** set `THERMOSTAT_BACKEND=mqtt` and restart. The devices still publish (their
  `mqtt_enabled` was never turned off in M2). No reflash, no data loss beyond the poll window.
- **Device level:** `cmd=mqtt_enabled,1` in the device page — but it is only needed if M3 disabled it.
- **Firmware level:** the native endpoints are additive; the previous firmware image remains flashable via
  the existing OTA (`ArduinoOTA`, port 8266) or the HTTP update path.
- **Entity-id compatibility (the real rollback risk):** HA entity ids are derived from the discovery
  `name`/device name. The native path must keep, byte for byte: `climate.<name>`,
  `binary_sensor.state_<name>`, `sensor.<name>_temperatur`, `sensor.<name>_luftfeuchtigkeit`,
  `button.<name>_neustart`, `button.<name>_firmwareupdate`, the `unique_id`s `<chipid>_climate`,
  `<chipid>_state`, `<chipid>_sensTemp`, `<chipid>_sensHum`, `<chipid>_swRestart`, `<chipid>_swUpdate`, the
  device identifiers `[<chipid>]`, `manufacturer=dhzl84`, `model=ESP8266 Thermostat`,
  `configuration_url=http://<name>/`. Any deviation breaks `history_stats` (B13 templates) and the user's
  automations. This is a testable acceptance criterion, not a hope. Every entity's availability is driven by
  the same `available` flag of the device state (audit §8.9), never by a per-entity guess.

### 7.5 Removing the broker from the device

Once M3 is done, `mqtt_host`/`mqtt_port`/user/password can be cleared on the device page; the keys stay in
`configJSON` for rollback until the next hardware generation. `MQTTClient` stays compiled in (≈ 12 kB flash)
until the abstraction has been stable for a full heating season — removing it is a separate task with a
separate risk.

---

## 8. Failure analysis (what breaks, what the user sees)

| Failure | Detection | Behaviour | Recovery |
|---|---|---|---|
| Device powered off | 3 failed polls / 45 s | `available=false`, last state retained, `DeviceOffline` on commands, `offline` event | auto: backoff poll, `info` probe |
| WiFi down on device | same as above | same | auto |
| App cannot resolve mDNS | `info` probe fails permanently while IP works | logs `unresolvable_host`, keeps the inventory entry | human sets `host: <ip>` |
| Token rotated on device only | 401 on next poll | `AuthRejected`, device marked `auth_failed` (not offline), no retry storm | human updates env |
| Flash write fails | `storage` flips to `write_failed` on the next state read | RAM value keeps working; a warning event is raised; nothing is silently lost until a reboot | human frees space (config page) |
| Device reboot (planned or not) | `uptime_s` decreased / `revision` reset | `reboot` event; poll resumes; no duplicate commands. The daily 04:00 planned restart (B23) produces exactly this once a day | auto |
| Update triggered | 202 + reset | client treats reset as success, then watches for the new `firmware` string within 120 s | human re-triggers if it did not come back |
| App restart | — | cache is cold; first poll fills it; subscribers get `initial` | auto |
| Two app instances | both poll and command | last writer wins (absolute commands), duplicate events | run one instance; document it |
| Clock skew | `last_seen` monotonic from the app's clock | availability uses the app clock only | — |

---

## 9. Conformance test vectors

Both implementers test against these. `$T` = a valid token, `$H` = `wohnzimmer.local`.

1. `GET /api/v1/info` → `200`, `api:1`, `auth_required:true`, no `name`/`ip` in the body.
2. `GET /api/v1/state` without `X-Thermostat-Token` → `401`, `E_UNAUTHORIZED`, no state document.
3. `GET /api/v1/state` with `$T` → `200`, all fields of §5.4 present, `revision` monotonic across two calls.
4. `POST /api/v1/setpoint {"celsius":21.5}` → `200`, `target_c == 21.5` in the *response body*.
5. `POST /api/v1/setpoint {"celsius":30}` → `200`, `target_c == 25.0` (clamped, B05).
6. `POST /api/v1/setpoint {"celsius":"21.5"}` → `400`, `E_FIELD_TYPE`.
7. `POST /api/v1/mode {"mode":"cool"}` → `400`, `E_ENUM`, and the mode is unchanged afterwards.
8. `POST /api/v1/hysteresis {"celsius":0.05}` → `200`, `hysteresis_c == 0.2` (clamped, B07).
9. `POST /api/v1/calibration {"offset":-3.0}` → `200`, `calibration.offset == -3.0`, `factor` unchanged.
10. `POST /api/v1/name {"name":"a"*64}` → `400`, `E_LENGTH`; `{"name":"bad\"quote"}` → `400`, `E_LENGTH`.
11. `POST /api/v1/outside-temperature {"celsius":null}` → `200`, `outside_c == null` (B12 for `unavailable`).
12. `POST /api/v1/restart {}` → `202`, `accepted:true`, then the device answers `info` again with a lower
    `uptime_s` within 30 s.
13. `GET /api/v1/nope` → `404` **with a JSON error body** (`E_NOT_FOUND`).
14. `POST /api/v1/setpoint` with a 300 B body → `413`, `E_TOO_LARGE`.
15. 5 wrong tokens in 60 s → 6th call `429` with `Retry-After`, even with the correct token.
16. Device with empty `apiToken` → `401 E_UNPROVISIONED` on `/api/v1/state`, `200` on `/api/v1/info`.
17. `GET /api/state` (legacy dashboard endpoint) → unchanged output, no auth — proves the web UI was not
    collateral damage.
18. 100 sequential `POST /api/v1/setpoint` over LAN → p95 ≤ 500 ms, 0 failures, device heap delta < 1 kB and
    no reboot (watch `uptime_s`).
19. Backend-level: the same test suite runs against the MQTT adapter (broker mock) and the native adapter
    (device simulator); both produce equal `ThermostatState` objects for the same device phase.
20. Rollback test: `THERMOSTAT_BACKEND` flips `native → mqtt` at runtime (restart), all call sites keep
    working, no code change, HA entity ids unchanged.
21. `POST /api/v1/restart {}` and `POST /api/v1/name {"name":"neu"}` (discovery on) both answer `202` with
    `restart_in_ms == 3000`; the device is back within 30 s.
22. `GET /api/v1/state` always carries `storage`, and `storage == "ok"` on a healthy device; after filling
    LittleFS, the next poll reports `write_failed` while RAM state keeps working (D8/§5.12).
23. Descriptor parity: `min_temp`/`max_temp`/`temp_step`/`modes` and the entity `name`s emitted by the native
    path equal the literals and names in the MQTT discovery payloads (`c_mqtt.cpp:115-337`), asserted by the
    entity-id diff test.
24. Daily planned restart: with `planned_restart` on, the 04:00 reboot produces a `reboot` event and no
    `offline` alarm, and the poller recovers without human action (B23).

---

## 10. Compatibility matrix (audit behaviour → native surface)

| ID | Native equivalent | Interface call | Test |
|----|-------------------|----------------|------|
| B01 | `GET /api/v1/state` (§5.4) | `get_state` | 3, 19 |
| B02 | poll `T_poll` + push (§5.9) | `subscribe` | 18, push soak |
| B03 | `StateCache` keeps last state + `last_seen` | `get_state` while offline | 3, 19 |
| B04 | availability derived (§5.10), `online`/`offline` events | `subscribe` | offline test |
| B05 | `POST /setpoint`, clamped 15.0–25.0 | `set_setpoint` | 4, 5, 6 |
| B06 | `POST /mode` | `set_mode` | 7 |
| B07 | `POST /hysteresis`, clamped 0.2–2.0 | `set_hysteresis` | 8 |
| B08 | `POST /calibration` (factor/offset) | `set_calibration` | 9 |
| B09 | `POST /name` (202 when discovery on) | `set_name` | 10, rename soak |
| B10 | `POST /restart` + `uptime_s` observation | `request_restart` | 12 |
| B11 | `POST /update` + firmware-string watch | `request_firmware_update` | update test |
| B12 | `POST /outside-temperature` (`null` = none) | `set_outside_temperature` | 11 |
| B13/B14/B15 | app-owned entity set with identical ids (§7.4) | `list_devices` | 20, entity-id diff test |
| B16 | device persists; app persists inventory only | — | 12, rename |
| B17 | poller backoff/recovery (§5.10) | `refresh` | offline test |
| B18 | `GET /api/v1/info` + mDNS + inventory | `list_devices` | 1, discovery test |
| B19 | `current_c: null`, `sensor: error` | `get_state` | sensor-error test |
| B20 | fixed 768 B response budget, no truncation | — | 18 |
| B21 | `DeviceOffline` instead of silence | any mutation | offline test (D2) |
| B22 | untouched (`/`, `cmd=` parser keeps working) | — | 17 |
| B23 | `reboot` event on the daily 04:00 restart, no alarm | `subscribe` | 24 |
| B24 | identity keyed on `device_id`; name is a mutable display field | `list_devices`, `set_name` | 20 |

---

## 11. Implementation task breakdown

Ordered, independently assignable. "F" = firmware, "C" = client, "A" = abstraction, "M" = migration/ops.

| # | Task | Depends | Owner | Acceptance |
|---|---|---|---|---|
| T1 | **F: `/api/v1/info` + `/api/v1/state`** in `src/c_native_api.cpp`, state builder shared with `mqttHelper::buildStateJSON`'s field set, revision counter in `Thermostat` | — | F | vectors 1, 3, 17 pass on hardware; `GET /api/state` byte-identical to before |
| T2 | **F: auth** (`api_token`, constant-time compare, lockout, 401/429) + web-UI token field + `spiffs` keys, `cCONFIG_JSON_SIZE` bump | T1 | F | vectors 2, 15, 16; config survives 10 reboots |
| T3 | **F: mutations** `/setpoint`, `/mode`, `/hysteresis`, `/calibration` with clamping, RAM-apply, 30 min debounce and the `storage` field | T2 | F | vectors 4–9, 14, 22; MQTT path unaffected in the same image |
| T4 | **F: deferred mutations** `/name`, `/restart`, `/update`, `/outside-temperature` | T3 | F | vectors 10–12; update path still works without a broker session |
| T5 | **C: HTTP transport** (timeouts, retries, single-flight, JSON parse into `ThermostatState`, typed errors) | T1 | C | vectors 1–14 against the simulator; no socket exception escapes |
| T6 | **C: poller + cache + events** (jitter, backoff, offline threshold, revision diffs, `reboot` detection) | T5 | C | offline/reboot/push tests; 24 h soak without growing memory |
| T7 | **C: device simulator** (`tools/thermostat_sim.py`, implements §5 including the error cases) | — | C | sim passes the same vectors the device must pass; used by CI |
| T8 | **A: interface package** (dataclasses, `Protocol`, exceptions, `Subscription`, `CommandResult` semantics) | — | A | unit tests on semantics: clamping, validation, event kinds |
| T9 | **A: MQTT adapter** over the existing broker topics, behaviour frozen at B01–B21 | T8 | A | interface suite passes with a broker mock; publish payloads byte-identical to today |
| T10 | **A: native adapter** (registry, inventory, mDNS, push receiver, mapping §5.4) | T5, T8 | A | interface suite passes against the simulator; shadow-compare mode emits divergence metric |
| T11 | **M: config switch + factory + fail-fast validation** | T9, T10 | M | vector 20; unknown value refuses to start |
| T12 | **M: migration** (shadow run, per-device cutover, entity-id diff test, rollback drill) | T11 | M | 7 days broker-free on one device, HA automations + `history_stats` intact, rollback in < 1 min |
| T13 | **F: phase 1 push** (`notify_url`, coalesced notify, receiver handler) — required for event-latency parity (audit §8.5) and therefore a **gate for T12/M3**, not optional | T4, T10 | F | event latency ≤ 500 ms p95; poll interval can rise to 60 s with no missed transitions |
| T14 | **Hardening (separate)** — auth on `/` and on ArduinoOTA (`setPassword`), token storage story | T2 | F | out of scope here, tracked so it is not forgotten |

Two engineers can run in parallel from day one: **C starts on T7 (simulator) + T5 against §5**, **A starts on
T8 + T9 (MQTT adapter, no dependency on native)**, and **F starts on T1**. T5/T10 meet at the simulator; the
interface suite (§6.3) is the contract they meet on.

Estimated effort: F ≈ 4–6 days (T1–T4, T13), C ≈ 4 days (T5–T7), A ≈ 4 days (T8–T10), M ≈ 2 days + soak
time (T11, T12).

---

## 12. Risks and open questions

| Risk | Impact | Mitigation |
|---|---|---|
| Polling misses a short relay pulse | `history_stats` undercounts heating cycles | push (T13) is a gate before the broker is switched off (M3); until then 10 s polling bounds the loss to one interval |
| mDNS is unreliable in this LAN (the repo has a history of WiFi/reconnect issues, see the last commits) | devices unresolvable after reboot | inventory supports static IPs; `info` probe; the app logs `unresolvable_host` instead of silently retrying |
| Token in cleartext `configJSON` + cleartext HTTP | LAN attacker can command heating | IoT VLAN, no port forwarding, remote access via VPN; hardening task T14 |
| 401 after token rotation | heating control stops silently | `auth_failed` is a distinct, loud state; readiness endpoint surfaces it |
| HA entity ids change during cutover | user automations break | §7.4 exact id list + automated diff test in T12 |
| Single-threaded HTTP server starved by a slow handler | sensor/relay loop stalls | handler budget ≤ 200 ms, enforced by vector 18 and code review; update is deferred like today |
| Firmware image growth | OTA/flash pressure | flash budget ≤ 4 kB, checked in CI; no new library |
| Two app instances | duplicate polling/commands | documented single-instance operation; push receiver rejects duplicate `revision`s |

Open questions for the reviewer (not blockers, defaults chosen above):

1. Should `POST /api/v1/mode` accept `auto` now that the device has no schedule? (Default: no — two modes,
   parity with the firmware.)
2. Is a 10 s poll acceptable for the `history_stats` counters until T13 ships, or should T13 be pulled into
   phase 1? (Default: 10 s, measure for a week.)
3. Should the app expose the native backend's `refresh()` to HA as a button, or keep polling authoritative?
4. Token distribution: env vars (default) vs. the app's own secret store — depends on where the app runs.

---

## 13. Appendix — firmware implementation notes

These exist so the firmware change stays inside this codebase's rules (cpplint gate, `LOG_LEVEL_BUILD`
gating, fixed buffers, no heap on hot paths):

```cpp
/* c_native_api.cpp — skeleton of one handler, in house style */
static void sendJsonError(int status, const char* code, const char* field) {
  char buf[160];
  const int n = snprintf(buf, sizeof(buf),
                         "{\"error\":{\"code\":\"%s\",\"field\":\"%s\"}}", code, field);
  if ((n < 0) || (static_cast<size_t>(n) >= sizeof(buf))) {
    webServer.send(500, "application/json", "{\"error\":{\"code\":\"E_INTERNAL\"}}");
    return;
  }
  webServer.send(status, "application/json", buf);
}

void handleNativeSetpoint(void) {
  if (!nativeApiCheckToken()) { sendJsonError(401, "E_UNAUTHORIZED", ""); return; }
  if (webServer.header("Content-Type").indexOf("application/json") != 0) {
    sendJsonError(415, "E_MEDIA_TYPE", ""); return;
  }
  if (webServer.arg("plain").length() > 256) { sendJsonError(413, "E_TOO_LARGE", ""); return; }
  StaticJsonDocument<128> doc;                       /* no heap, same lib as spiffs.cpp */
  if (deserializeJson(doc, webServer.arg("plain"))) { sendJsonError(400, "E_BAD_REQUEST", ""); return; }
  if (!doc.containsKey("celsius")) { sendJsonError(400, "E_FIELD_MISSING", "celsius"); return; }
  if (!doc["celsius"].is<float>()) { sendJsonError(400, "E_FIELD_TYPE", "celsius"); return; }
  myThermostat.setTargetTemperature(floatToInt(doc["celsius"].as<float>()));  /* clamps, B05 */
  requestSaveToSpiffs = true;                        /* same debounce as the UI path */
  sendNativeState();                                 /* 200 + full state document */
}
```

- `webServer.arg("plain")` is the raw body on `ESP8266WebServer`; on the ESP32 `WebServer` verify that in the
  first handler test and fall back to a bounded `webServer.client().readString()` if the arg is empty.
  `server.collectHeaders` is not needed for this.
- Rounding: `floatToInt(x) = (int16_t)(x * 10)` truncates; the client sends one decimal place, so 20.05 would
  become 20.0. Documented in §5.4 ("0.1 °C resolution"); the client must round to one decimal before sending.
- All handlers must call `webServer.send()` exactly once and return; `handleClient()` is polled from
  `loop()` (`src/main.cpp:677`), so a handler that blocks starves the relay logic.
- Register routes in `nativeApiSetup()` (called after `webServer.begin()`); keep the existing `/api/state`
  registration untouched so the dashboard keeps working (B22 / vector 17).
