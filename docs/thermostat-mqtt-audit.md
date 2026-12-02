# Thermostat ↔ MQTT integration audit

Inventory of how the thermostats talk to the rest of the system today, written as the
baseline that a native (no-broker) integration has to match.

* Audited tree: branch `feature/native-thermostat-integration`, based on `main` @ `b87a472`.
* Firmware audited: `src/main.cpp`, `src/c_mqtt.{h,cpp}`, `src/c_thermostat.{h,cpp}`,
  `src/spiffs.cpp`, `src/website.cpp`, `src/helpers.cpp`, `src/board.h`, `platformio.ini`,
  `home_assistant/`.
* Target platforms: ESP8266 (`8266_thermostat_release_ota`, esp07 / 1 MB flash) and
  ESP32 (`32_thermostat`, az-delivery-devkit-v4).

The MQTT path is **entirely device-side**: there is no broker-side or server-side code in
this repository. The controller is Home Assistant with MQTT discovery; the firmware is both
publisher (state, availability, discovery) and subscriber (commands).

---

## 1. Roles and code map

| Concern | Where |
| --- | --- |
| Topic construction (all topics, one-off per connection) | `src/c_mqtt.cpp:46-70` (`buildBaseTopic()`, `buildTopics()`) |
| Payload serialisers (no heap) | `src/c_mqtt.cpp:89-112` (state), `:115-337` (discovery) |
| Broker connect, LWT, subscribe list | `src/main.cpp:535-564` (`MQTT_CONNECT()`) |
| Broker client options (keepalive, clean session, timeout) | `src/main.cpp:541` |
| Reconnect / backoff / publish scheduling | `src/main.cpp:1091-1119` (`MQTT_MAIN()`) |
| Command handling | `src/main.cpp:1757-1858` (`messageReceived()`) |
| Discovery publish / remove | `src/main.cpp:1295-1341` |
| State publish | `src/main.cpp:1348-1409` (`mqttPubState()`) |
| Control law, setpoint/mode state | `src/c_thermostat.cpp:79-108`, `:192-221` |
| Persistence (LittleFS JSON) | `src/spiffs.cpp:45-113` (load), `:116-…` (save), `src/main.cpp:1203-1262` (`FS_MAIN()`) |
| Config REST-ish surface (web UI form) | `src/main.cpp:1427-1733` (`handleWebServerClient()`) |
| Config read model / status page + `/api/state` | `src/website.cpp:547-641`, `:717-…` |

Library: `256dpi/MQTT @ ^2.5.2` (`MQTTClient`), synchronous, single `WiFiClient`
(`src/main.cpp:107`, `:117` — 2048 byte client buffer).

---

## 2. Addressing and identity

```
base topic  B = homeassistant/climate/<chipId>/thermostat
```

* `<chipId>` — `getEspChipId()` (`src/helpers.cpp:229-238`):
  * ESP8266: `ESP.getChipId()` in **hex** → 6 characters, e.g. `5ccf7f`.
  * ESP32: low 32 bits + high 32 bits of `ESP.getEfuseMac()` concatenated as hex → up to 16 characters.
  * It is the only stable identity in the topic tree; it is **not** configurable and not
    derived from the device name.
* Device name (`myConfig.name`, ≤ 63 chars) is used **only** as:
  MQTT client id (`connect(myConfig.name, …)`), WiFi hostname, mDNS name (`name.local`),
  ArduinoOTA hostname, `dev.name` in HA discovery, and `name` inside the state payload.
* Consequence: renaming a device changes the client id, hostname, mDNS and HA device name
  but **not** the topics. Renaming is a config change that triggers a restart
  (`src/main.cpp:1798-1810`).

---

## 3. Message inventory

All publishes and subscriptions use **QoS 1** (`MQTT_QOS`, `src/main.cpp:35-37`, overridable
by `-D MQTT_QOS=`). There is no QoS 0 or QoS 2 traffic.

| # | Topic | Dir | Retain | Payload | When |
| --- | --- | --- | --- | --- | --- |
| 1 | `B/state` | device → broker | **yes** | state JSON (§4.1) | every `mqtt_publish_cycle` minutes, or immediately on internal "new data" (§5) |
| 2 | `B/availability` | device → broker | **yes** | `online` | right after a successful connect, *after* discovery (§6) |
| 3 | `B/availability` (LWT) | broker → | **yes** | `offline` | broker-detected ungraceful disconnect (set once per connect, `src/main.cpp:543`) |
| 4 | `B/config` | device → broker | **yes** | HA climate discovery JSON (§6.1) | on every connect when `discovery_enabled==1`; on demand via `discover=1` |
| 5 | `homeassistant/binary_sensor/<chipId>/thermostatState/config` | device → broker | **yes** | discovery JSON (§6.2) | same |
| 6 | `homeassistant/sensor/<chipId>/thermostatTemp/config` | device → broker | **yes** | discovery JSON | same |
| 7 | `homeassistant/sensor/<chipId>/thermostatHum/config` | device → broker | **yes** | discovery JSON | same |
| 8 | `homeassistant/button/<chipId>/thermostatReset/config` | device → broker | **yes** | discovery JSON | same |
| 9 | `homeassistant/button/<chipId>/thermostatUpdate/config` | device → broker | **yes** | discovery JSON | same |
| 10 | `B/targetTempCmd` | broker → device | (sender) | decimal °C, e.g. `21.5` | subscribed at connect |
| 11 | `B/thermostatModeCmd` | broker → device | (sender) | exactly `heat` or `off` | subscribed |
| 12 | `B/changeHysteresis` | broker → device | (sender) | integer, 0.1 °C units, e.g. `4` = 0.4 °C | subscribed |
| 13 | `B/changeSensorCalib` | broker → device | (sender) | `<offset>;<factor>`, e.g. `0;100` | subscribed |
| 14 | `B/changeName` | broker → device | (sender) | new name, ≤ 63 chars | subscribed |
| 15 | `B/updateFirmware` | broker → device | (sender) | `PRESS` | subscribed |
| 16 | `B/systemRestartRequest` | broker → device | (sender) | `PRESS` | subscribed |
| 17 | `B/systemRestartRequest` | device → broker | **no** | `false` | once, immediately before a requested restart (`src/main.cpp:836`) — clears a retained `PRESS` |
| 18 | `homeassistant/outsideTemperature` | broker → device | **yes** (by HA) | decimal °C | subscribed; **global, not per device** |

Note on #18: the outside temperature is a single global topic shared by all thermostats
(`mqttTopicOutsideTemperature_ = "homeassistant/" + "outsideTemperature"`, no chip id —
`src/c_mqtt.cpp:37`, `:64`). HA keeps it retained; the firmware rejects `unknown`/
`unavailable` (`src/main.cpp:1841-1851`) because `toFloat()` would yield `0.0`.

### 3.1 Retained-message consequences that matter

* `B/state` is retained: a consumer that connects later gets the **last known state
  immediately**, before the device's next heartbeat. Losing this changes the boot behaviour
  of every consumer.
* `B/availability` is retained and is also the LWT topic: after a broker restart the device
  reappears as `online` only on its next connect; consumers must therefore tolerate a
  missing/stale availability message.
* Discovery topics are retained so HA rediscovers devices without the device being awake.
  Publishing an **empty retained** payload to a discovery topic deletes the entity — this is
  the implementation of `discover=0` (`src/main.cpp:1333-1341`).

---

## 4. Payload schemas

### 4.1 State payload — `B/state`

Built by `buildStateJSON()` (`src/c_mqtt.cpp:89-112`) into a 384-byte stack buffer
(`src/main.cpp:1349`). **Every value is a JSON string**, including numbers — consumers must
parse `"20.0"`, not `20.0`.

```json
{
  "name":"wohnzimmer",
  "dev":"5ccf7f",
  "mode":"heat",
  "state":"heating",
  "target_temp":"21.5",
  "current_temp":"20.3",
  "humidity":"47.0",
  "hysteresis":"0.4",
  "sens_status":"ok",
  "sens_scale":"100",
  "sens_offs":"0.0",
  "fw":"r2026.11.11",
  "ip":"192.168.178.32"
}
```

| Field | Unit / domain | Notes |
| --- | --- | --- |
| `name` | string | `myConfig.name` |
| `dev` | string | chip id, same token as in the topic |
| `mode` | enum `heat` \| `off` | user mode (`TH_HEAT`/`TH_OFF`), i.e. "is heating allowed" |
| `state` | enum `heating` \| `off` | **relay** state (`getActualState()`) |
| `target_temp` | °C, 1 decimal, `15.0`…`25.0` | setpoint, internal 0.1 °C integer |
| `current_temp` | °C, 1 decimal | filtered (trimmed mean) temperature; literal `None` on sensor error / before first valid sample |
| `humidity` | %RH, 1 decimal | filtered; `None` on sensor error / before first sample |
| `hysteresis` | °C, 1 decimal, `0.2`…`2.0` | total band |
| `sens_status` | enum `ok` \| `error` | debounced sensor failure state |
| `sens_scale` | integer percent | calibration factor; web UI clamps to `50`…`200`, the MQTT path only rejects `0` |
| `sens_offs` | °C, 1 decimal (`-5.0`…`5.0`) | calibration offset |
| `fw` | string | `r`/`d` prefix + CalVer, e.g. `r2026.11.11` |
| `ip` | dotted quad | `WiFi.localIP()` |

`None` is a **string**, not `null` — the sentinel is only used while the sensor never
produced a value or is in error.

### 4.2 Command payloads

| Topic | Accepted payload | Rejected | Normalisation |
| --- | --- | --- | --- |
| `B/targetTempCmd` | numeric string, `isNumericPayload()` (optional sign, digits, one `.`) | non-numeric → ignored, logged | `floatToInt()` = ×10 → int16, then clamped to `MINIMUM_TARGET_TEMP`/`MAXIMUM_TARGET_TEMP` (150/250 = 15.0/25.0 °C) **before** the `uint8_t` store (`src/c_thermostat.cpp:192-205`); equal value → no-op (so no publish) |
| `B/thermostatModeCmd` | exactly `heat` or `off` | anything else → ignored silently | maps to `TH_HEAT`/`TH_OFF` |
| `B/changeHysteresis` | numeric string, integer in 0.1 °C | non-numeric → ignored | clamped to 0.2…2.0 °C (`src/c_thermostat.cpp:128-158`), split into high/low halves from the clamped total |
| `B/changeSensorCalib` | `<offset>;<factor>` both numeric, `;` required | malformed → ignored | offset 0.1 °C int, factor percent; applied live, `new_calib_` → persist |
| `B/changeName` | any non-empty string | empty / unchanged → ignored | `strlcpy` into 64-byte field, persist **with restart** |
| `B/updateFirmware` | exactly `PRESS` | anything else | sets `update_firmware`, HTTP pull starts in the 1 s loop tick |
| `B/systemRestartRequest` | exactly `PRESS` | anything else | device echoes `false` (non-retained) to the same topic, then restarts after 3 s |
| `homeassistant/outsideTemperature` | numeric °C | `unknown`, `unavailable`, non-numeric | `floatToInt()`; stored RAM-only, shown on the display; **not persisted**, not echoed in state |

There is **no acknowledgement** of any command: no ack topic, no correlation id, no
sequence number, no timeout, no retry, no queue. The only observable effect is the next
`B/state` publish (immediate, because every accepted command sets `new_data_`, except
`outsideTemperature`, `updateFirmware` and `PRESS` restarts).

Commands sent while the device is offline are lost unless the publisher retained them.
Only `homeassistant/outsideTemperature` is `retain=true` in normal operation.

---

## 5. State handling

### 5.1 Control law (`src/c_thermostat.cpp:79-108`)

Evaluated every 100 ms in `loop()`:

* sensor error → relay forced off;
* `mode == off` → relay forced off;
* `filtered_temp <= target - hyst_low` → relay **on** (heating);
* `filtered_temp >= target + hyst_high` → relay **off**;
* in between → state unchanged (hysteresis, no chattering).

`hyst_low = hyst/2`, `hyst_high = hyst - hyst_low` (0.1 °C resolution). Temperature is a
trimmed mean of 11 samples (drop 2 lowest and 2 highest, `CFG_TEMP_SENSOR_FILTER_QUEUE_SIZE`),
sampled every `sensor_update_interval` seconds.

### 5.2 What triggers a publish

`new_data_` is set by (`src/c_thermostat.cpp`):

* relay state change (`setActualState`, `:162-172`) — this is the only source of `state`
  transitions;
* setpoint change, including local encoder/button and web UI (`:178-205`);
* mode change (`:207-221`);
* hysteresis change (`:128-158`);
* sensor error entering/leaving the debounced state (`:343-373`);
* calibration change (`:384-395`).

`new_data_` is **not** set by a new temperature sample. Therefore:

* **heartbeat / periodic publish**: every `mqtt_publish_cycle` minutes
  (config `mqttPubCycle`, default **5**, range 1…255, LSB 1 min, `src/main.cpp:1113-1117`);
* **event publish**: immediately on any of the above, which *also re-arms* the periodic timer
  (`SetNextTimeInterval(&mqttPubCycleTime, …)` runs in both cases);
* practical worst-case staleness of `current_temp` for a passive consumer = publish cycle
  (5 min) + sensor interval. There is no separate ping/heartbeat message.

Sensor read cadence: `SENSOR_MAIN()` is invoked on the 10 s loop tick and internally rate
limited by `sensor_update_interval` (config `sensUpdInterval`, default **30 s**).

### 5.3 Online / offline

| Transition | Mechanism |
| --- | --- |
| boot → online | `connect()` with `cleanSession=true` and LWT `offline` (retained, QoS 1), then retained `online` |
| crash / WiFi loss / power loss | broker publishes the retained LWT `offline` after the keepalive expires (180 s keepalive → ~1.5 × = 270 s worst case) |
| planned or commanded restart | device publishes `false` to the restart *command* topic (non-retained), disconnects, waits 3 s |
| firmware update | `myMqttClient.disconnect()` before the download, so consumers see the LWT `offline` |
| device-side reconnect | `MQTT_MAIN()` retries: 5 s, doubling, capped at **10 min**; each attempt increments `mqtt_connect_counter`, visible on the web UI |

`src/main.cpp:1091-1119`. Note the ordering on connect: discovery → `online` → subscribe
(`src/main.cpp:547-561`); the subscribe list is re-established on every reconnect.

### 5.4 Persistence

* File: LittleFS `/configJSON` (`src/spiffs.cpp:33`), one flat JSON object, capacity 1536 B.
* Runtime state is authoritative in `myThermostat`; `FS_MAIN()` (1 s tick) mirrors
  `target_temperature`, `thermostat_mode`, `temperature_hysteresis`, `calibration_*` back
  into `myConfig` and schedules a write **30 minutes** after the last change
  (`FS_WRITE_DEBOUNCE`, `src/main.cpp:220`, `:1226-1261`).
* Immediate save with restart is used for keys that cannot be re-applied live: `name`
  (when discovery is on), `update_server_address`, `timezone`, `display_brightness`,
  `input_method`, `sensor_type`.
* Not persisted: `state`/relay, current temperature/humidity, sensor error, outside
  temperature, MQTT connection state. After a reboot the relay starts **off** and the
  setpoint/mode come from LittleFS.

---

## 6. Discovery and provisioning

### 6.1 Climate entity (`B/config`)

Published retained, QoS 1, when `myConfig.discovery_enabled == true` and on demand
(`discover=1`, `src/main.cpp:1451-1456`). Compact keys; `~` = base topic.

```json
{
  "~":"homeassistant/climate/5ccf7f/thermostat",
  "name":"wohnzimmer",
  "mode_cmd_t":"~/thermostatModeCmd",
  "mode_stat_t":"~/state",
  "mode_stat_tpl":"{{value_json.mode}}",
  "avty_t":"~/availability",
  "pl_avail":"online",
  "pl_not_avail":"offline",
  "temp_cmd_t":"~/targetTempCmd",
  "temp_stat_t":"~/state",
  "temp_stat_tpl":"{{value_json.target_temp}}",
  "curr_temp_t":"~/state",
  "curr_temp_tpl":"{{value_json.current_temp}}",
  "min_temp":"15","max_temp":"25","temp_step":"0.5",
  "modes":["heat","off"],
  "act_t":"~/state",
  "act_tpl":"{{value_json.state}}",
  "json_attr_t":"~/state",
  "uniq_id":"5ccf7f_climate",
  "ic":"mdi:thermostat-box",
  "dev":{"ids":["5ccf7f"],"mdl":"ESP8266 Thermostat","name":"Thermostat wohnzimmer",
         "sw":"r2026.11.11","mf":"dhzl84","cu":"http://wohnzimmer/"}
}
```

Only two climate modes exist: `heat` and `off`. No fan, no swing, no `temp_step` other than
0.5 °C, no target-temp-low/high (single setpoint), no presets, no away mode.
`min_temp`/`max_temp`/`temp_step` are hard-coded constants in the payload, not read from the
clamp constants — they happen to match (`15`/`25`/`0.5`).

### 6.2 Auxiliary entities

| Entity | `uniq_id` | Source |
| --- | --- | --- |
| `binary_sensor` `heat`/`off`, `pl_on=heating`, `pl_off=off` | `<chipId>_state` | `~/state` → `{{value_json.state}}` |
| `sensor` "Temperatur", `dev_cla=temperature`, `°C` | `<chipId>_sensTemp` | `{{value_json.current_temp}}` |
| `sensor` "Luftfeuchtigkeit", `dev_cla=humidity`, `%` | `<chipId>_sensHum` | `{{value_json.humidity}}` |
| `button` "Neustart", `cmd_t=~/systemRestartRequest`, `qos=1` | `<chipId>_swRestart` | HA sends `PRESS` |
| `button` "Firmwareupdate", `cmd_t=~/updateFirmware`, `qos=1` | `<chipId>_swUpdate` | HA sends `PRESS` |

All carry `avty_t=~/availability` with `pl_avail=online`/`pl_not_avail=offline`, and
`json_attr_t=~/state` (so the full state object is exposed as entity attributes).

`discover=0` publishes an **empty retained** payload to all six discovery topics.

### 6.3 How a thermostat is registered today

There is no registration call and no server-side registry:

1. **Compile time** (`src/config.h`, generated by `config.sh`, not tracked): WiFi SSID/PWD,
   `LOCAL_MQTT_HOST/PORT/USER/PWD`, update server URL, timezone, planned-restart flag.
2. **First boot**: LittleFS is formatted if absent, `/configJSON` written from defaults;
   `name` defaults to the chip id, setpoint 20.0 °C, hysteresis 0.4 °C, mode `heat`,
   discovery **off**.
3. **Web UI (port 80, unauthenticated, LAN-only)**: `handleWebServerClient()` accepts a
   single `cmd=<key>:<value>` argument per POST plus dedicated `TargetStep`,
   `ThermostatMode`, `InputMethod`, `Sensor`, `LogLevel` arguments (`src/main.cpp:1433-1732`).
   Keys: `name`, `TargetStep` (±0.1 °C step, clamp/flag handled by `setTargetTemperature()`),
   `ThermostatMode` (`0`/`1`), `discovery_enabled`, `discover`,
   `mqtt_server_address`, `mqtt_server_port`, `mqtt_user`, `mqtt_pwd`, `mqtt_pub_cycle`,
   `update_server_address`, `auto_update`, `planned_restart`, `calibration_factor`,
   `calibration_offset`, `display_brightness`, `display_enabled`, `timezone`,
   `update_firmware`.
4. **HA side**: with `discovery_enabled=1` the entities appear automatically; with `0` the
   user defines them manually. `home_assistant/ha_thermostat.py` only generates YAML
   automations/history-stats from a device name — it does not register devices.

So "provisioning" = flash the firmware, join WiFi via the compile-time credentials, then
set name/broker via the web page. Nothing is announced to any directory service except the
retained discovery topics.

### 6.4 Network footprint

* Station mode only; no AP/captive portal fallback; DHCP; `WiFi.hostname(name)` and
  mDNS `name.local`; `WIFI_NONE_SLEEP`; SDK auto-reconnect enabled
  (`src/main.cpp:436-489`).
* HTTP server on port 80 (`/`, `/restart`, `/api/state`, `/api/console`).
* ArduinoOTA on port **8266, no password** (`src/main.cpp:491-533`).
* Outbound: MQTT 1883 plain TCP; HTTP `GET <update_server>/version` and firmware download
  every 5 minutes when `auto_update`; SNTP (`configTzTime`) every 30 s tick.

---

## 7. Firmware constraints visible from the code

| Constraint | Evidence | Impact on a native path |
| --- | --- | --- |
| 1 MB flash, 64 KB LittleFS (`eagle.flash.1m64.ld`) | `platformio.ini:36` | only a small TLS-less HTTP server + one config file fit; no room for e.g. a second certificate bundle |
| ~4 KB cont stack; buffers are static/global by design | comments at `src/main.cpp:1308-1310`, `src/spiffs.cpp:35-42` | native request handlers must stay small and must not nest a second handler chain |
| MQTT client buffer 2048 B; discovery buffer 1152 B; state buffer 384 B; config JSON 1536 B heap | `src/main.cpp:117`, `src/c_mqtt.h:9`, `src/main.cpp:1349`, `src/spiffs.cpp:42` | request/response bodies must stay well under ~1 KB |
| **No TLS client in use** — plain TCP 1883, single `WiFiClient`; `BEARSSL_SSL_BASIC` is compiled but unused; no certificate or fingerprint handling anywhere | grep for `WiFiClientSecure`/`ssl` returns nothing; `platformio.ini:49` | HTTPS/`wss` towards the device is not available today; a native transport should assume plain HTTP/TCP on the LAN unless the TLS story is added deliberately |
| MQTT keepalive 180 s, `cleanSession=true`, connect timeout 30 s | `src/main.cpp:541` | equivalent liveness detection needs ~3 min tolerance; clean session means no command queue survives |
| Reconnect backoff 5 s → ×2 → 10 min cap | `src/main.cpp:1091-1119` | after a controller outage devices may be unreachable for up to 10 min before retrying |
| Publish cycle granularity is 1 minute, default 5 | `src/main.cpp:1114`, `src/spiffs.cpp:104` | state freshness is inherently minute-scale |
| Single shared socket for MQTT; any second HTTP client must not reuse it | comment `src/main.cpp:1121-1126` (a `HTTPClient` on the MQTT `WiFiClient` killed the broker session and cost a reconnect + retained `offline` + full discovery republish) | a native path that polls the device must not reuse the MQTT session socket — a real bug fixed here once already |
| Blocking, cooperative loop; no RTOS tasks on ESP8266 | `loop()` (`src/main.cpp:569-686`) | long-running handlers delay the relay control loop (100 ms cadence) |
| HTTP firmware update: pull `/version` + `/firmware.bin`, `auto_update`, plus ArduinoOTA:8266 without password, plus MQTT `PRESS` | `src/main.cpp:1121-1201`, `:491-533` | OTA must remain reachable independently of the thermostat transport |
| Daily planned restart at 04:00 (`planned_restart`) | `src/main.cpp:797-810` | any native server must handle a fixed daily disconnect |
| Time: SNTP with POSIX TZ string; no RTC | `src/main.cpp:300`, `NTO` loop 30 s | timestamps in a native protocol would come from SNTP only |

---

## 8. Behaviours the native path MUST preserve

Each item is a message or state transition that has an observable equivalent today. Nothing
here is optional if the native backend is to be a drop-in replacement.

1. **Setpoint command with clamping.** `targetTempCmd` numeric °C → 0.1 °C integer, clamp
   15.0…25.0 °C, reject non-numeric silently, treat an equal value as a no-op, apply
   immediately in RAM.
2. **Mode command.** Exactly two modes, `heat` and `off`; anything else ignored; `off`
   forces the relay off within one 100 ms control tick.
3. **Hysteresis and calibration as first-class commands.** `changeHysteresis` in 0.1 °C with
   clamp 0.2…2.0 and high/low split from the clamped total; `changeSensorCalib` as
   `offset;factor` (offset 0.1 °C, factor percent, both numeric, `;`-separated).
4. **State read model.** All fields of §4.1, with **string-typed numbers**, `None` sentinel
   for unknown temperature/humidity, `mode` (`heat`/`off`) distinct from `state`
   (`heating`/`off`), chip id, firmware string and IP address.
5. **Event-driven update.** Any accepted command, relay transition, mode/hysteresis/
   calibration change, or sensor-error edge must make the new state available to consumers
   *promptly* (today: immediate publish), not only on the next poll.
6. **Periodic heartbeat.** A state report every `mqtt_publish_cycle` minutes (default 5,
   configurable 1…255) so a silent consumer still learns temperature drift, plus a sensor
   sample every `sensor_update_interval` seconds (default 30).
7. **Online/offline semantics.** Explicit `online` on connect, `offline` on crash/network
   loss/OTA, `offline` before a firmware download, and a bounded retry/backoff
   (5 s → 10 min) otherwise. A consumer must be able to distinguish "stale value" from
   "device gone" without reading the last state timestamp only.
8. **Discovery equivalent.** A machine-readable descriptor per device — identity (chip id),
   display name, model/manufacturer/firmware, the entity set (climate + heating binary
   sensor + temperature + humidity + restart button + update button), units, min/max/step,
   mode list, availability wiring — and a way to (de)register it so a controller can drop
   the device cleanly.
9. **Availability is part of the descriptor.** Every entity's availability must follow the
   same source as the device availability; a device that is offline must not present stale
   entities as live.
10. **Two auxiliary actions.** Restart and firmware-update triggers, fire-and-forget, with
    the restart trigger clearing its own "pressed" marker before the reboot.
11. **Outside temperature injection.** A controller-supplied outdoor temperature, shared
    across devices, numeric-only, RAM-only (not persisted, never echoed back in the state
    object, but used on the local display).
12. **Persistence contract.** Setpoint, mode, hysteresis and calibration survive reboot and
    are written at most 30 min after the last change; relay state and sensor values do not
    survive. Name/update-server/timezone/display/input-method/sensor-type changes require a
    restart.
13. **Rename without losing identity.** Renaming must keep the device's stable id (chip id)
    and therefore its address in the controller; only the display name changes.
14. **Retained last-known state on consumer boot.** A consumer that starts after the device
    has been quiet for a while must still see the last state (today: retained message) —
    either reproduce that (cache last state server-side) or make the read path always fetch
    fresh.
15. **Firmware/OTA path untouched.** The update channel (HTTP pull + ArduinoOTA + trigger)
    must keep working with the thermostat transport switched off or on.

---

## 9. Open points / gaps a native design will hit

* **No acknowledgement contract.** MQTT never told anyone whether a command landed; the only
  feedback is the next state publish. A native protocol can do better, but the controller
  must not start depending on an ack the MQTT backend cannot give, otherwise the abstraction
  in `t_6155c68e` leaks.
* **Command loss while offline** is today's normal behaviour. A native path that queues
  commands must decide explicitly whether that is acceptable (it will change semantics).
* **`min_temp`/`max_temp` in discovery are literals**, not the clamp constants — if the
  native descriptor derives them from `c_thermostat.h`, the two paths can drift.
* **Outside temperature is a single global topic**; a per-device native API needs a
  controller-wide value, not a per-device field.
* **Device name doubles as MQTT client id, hostname and mDNS name.** A native transport that
  keys on the name instead of the chip id will break rename.
* **The web UI is unauthenticated and unencrypted.** Any native server added on the device
  inherits that exposure unless authentication is added deliberately (the design task
  should state which).
