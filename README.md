# ESP8266 / ESP32 Smart Home Playground

[![License: GPL v3](https://img.shields.io/badge/License-GPLv3-blue.svg)](https://www.gnu.org/licenses/gpl-3.0)
![Build Status](https://github.com/dhzl84/ESP8266-Smart-Home/actions/workflows/main.yml/badge.svg)
[![Codacy Badge](https://app.codacy.com/project/badge/Grade/62f9be8a6ab441ec82306f1c18f8c0b3)](https://www.codacy.com/manual/dhzl84/ESP8266-Smart-Home/dashboard?utm_source=github.com&amp;utm_medium=referral&amp;utm_content=dhzl84/ESP8266-Smart-Home&amp;utm_campaign=Badge_Grade)

**This is my ESP8266 / ESP32 smart home playground for self made floor heating sens and control units.**

:warning: This project partly uses 230 V so be careful and hands off if you don't know what you are doing.

Basic building blocks and technologies:

* [ESP8266 or ESP32](https://www.espressif.com/)
* WiFi (with SNTP time and mDNS host name)
* MQTT incl. [Home Assistant](https://home-assistant.io/) MQTT Discovery
* Built-in web front end served by the device itself
* OTA firmware updates
* c++

SW built with [PlatformIO](https://platformio.org/) in Visual Studio Code, some great [Arduino](https://www.arduino.cc) libraries and the ESP8266 / ESP32 Arduino cores.

[Circuit and PCB](https://github.com/dhzl84/ESP8266_Thermostat_PCB.git) made with [Target 3001](https://ibfriedrich.com/de/index.html)

## Features

**local:**

* sensing room temperature (DHT22 or BME280)
* controlling room temperature (relay with configurable hysteresis)
* display current room temperature and target temperature on a 0,96" OLED
* local control via rotary encoder with push button or three push buttons
* keeps running - and keeps heating - without a network connection

**remote:**

* web front end on port 80 (`http://<device-name>.local/`): live temperature view, settings, device diagnostics, log console, restart
* control and monitor from remote devices (smartphones, computers, etc.) via the web page or MQTT
* Home Assistant integration through MQTT Discovery (climate entity, temperature / humidity sensors, restart and update buttons)
* OTA firmware update, either pulled from an update server or pushed with `espota`

## Repository layout

| path | content |
| --- | --- |
| `src/` | firmware sources (thermostat control, MQTT, web server, display, config storage) |
| `lib/BME280/` | vendored BME280 driver |
| `home_assistant/` | Home Assistant automation and history-stats templates for these devices |
| `build_number.py`, `move_version_file.py` | version header generation during the build (see [Versioning and logging](#versioning-and-logging)) |
| `compress_firmware.py` | gzip-compresses the OTA image after the build |
| `config.sh` | generates a dummy `config.h` for CI builds |

## Software

* `main` carries the (pre-)release firmware
* `feature/*` branches contain work in progress and are not guaranteed to build or run

### Build and flash

PlatformIO environments:

| environment | target | upload |
| --- | --- | --- |
| `8266_thermostat_release_ota` | ESP8266 release | `espota` over WiFi |
| `8266_thermostat_release_serial` | ESP8266 release | serial (`esptool`) |
| `8266_thermostat_debug_ota` | ESP8266 debug (`CFG_DEBUG`, verbose logging, exceptions) | `espota` over WiFi |
| `8266_thermostat_debug_serial` | ESP8266 debug | serial (`esptool`) |
| `32_thermostat` | ESP32 release | `espota` over WiFi |
| `32_thermostat_debug` | ESP32 debug, ESP-Prog debugging | `espota` over WiFi |

`platformio.ini` sets `default_envs = 8266_thermostat_release_ota, 32_thermostat`, so plain `pio run` builds both release images.

```sh
pio run                                              # build the default environments
pio run -e 8266_thermostat_debug_serial -t upload    # flash over serial
pio run -e 8266_thermostat_release_ota -t upload     # OTA to the address in platformio.ini
```

The ESP8266 images are built for a 1 MB flash layout (`eagle.flash.1m64.ld`) with a LittleFS filesystem area; `LOG_LEVEL_BUILD` decides how much log text is compiled in (see [Versioning and logging](#versioning-and-logging)).

### Dependencies

Platforms:

* ESP8266 Core for Arduino
* ESP32 Core for Arduino

Libraries (pinned in `platformio.ini`):

* `BME280` (vendored in `lib/BME280`)
* `beegee-tokyo/DHT sensor library for ESPx`
* `thingpulse/ESP8266 and ESP32 OLED driver for SSD1306 displays`
* `256dpi/MQTT`
* `bblanchon/ArduinoJson` (6.x)
* `thomasfredericks/Bounce2`

### Configuration

Since there is certain information in my software that I do not want everyone to know, I located those defaults in a single header file called *config.h* which is not part of the repository (it is git-ignored and lives in `src/config.h`), and therefore a fresh clone will not build.

My *config.h* for building the thermostat SW contains the following information:

```c++
#define WIFI_SSID              "xxx"
#define WIFI_PWD               "xxx"
#define PLANNED_SYSTEM_RESTART true          // silent restart at 04:00
#define LOCAL_MQTT_HOST        "123.456.789.012"
#define LOCAL_MQTT_PORT        1883
#define LOCAL_MQTT_USER        "xxx"
#define LOCAL_MQTT_PWD         "xxx"
#define DEVICE_BINARY          "http://<domain or ip>/<name>.bin"
#define TIMEZONE               "CET-1CEST,M3.5.0,M10.5.0/3"
```

For CI compatibility there is the *config.sh* script which generates a dummy `config.h` with exactly these placeholders; `.github/workflows/main.yml` uses it before building.

Those values are only the defaults a fresh device starts from: the runtime configuration is stored as JSON in LittleFS (`/configJSON`) and can be changed at runtime through the web front end. Per device settings include name, thermostat mode, target temperature, hysteresis, sensor type, input method, sensor and MQTT publish intervals, display brightness, display on/off and the nightly silent restart, timezone, MQTT broker credentials, update server address, discovery and auto-update switches.

### Web interface

Once connected to WiFi, the device serves a website on port 80 and announces itself via mDNS as `http://<name>.local/`:

| route | purpose |
| --- | --- |
| `/` | front end: live temperature / target view, settings form, diagnostics table |
| `/api/state` | JSON snapshot polled by the open page for live updates |
| `/api/console` | newest log lines (ring buffer in RAM) shown in the page's console window |
| `/restart` | restart the device |

### OTA updates

An update server is expected to expose

* `<update server>/version` - plain text version, e.g. `2026.11.11`
* `<update server>/firmware.bin` - the gzipped firmware image

Every five minutes the device fetches the version file, compares it to its own `VERSION` and - with `auto_update` enabled - pulls the image as soon as the two differ. The same updater can be triggered from the web page or via the Home Assistant update button. For development, `espota` pushes an image directly to the device; the release OTA builds gzip the binary (`compress_firmware.py`) for the compressed HTTP OTA upload used by the `ATOMIC_FS_UPDATE` layout.

### Versioning and logging

* The version is a CalVer triple `YEAR.MONTH.PATCH` kept in `build_number.py`. A build bumps it by editing those constants; the pre-build script writes `src/version.h` (plus the `version` file) with `VERSION`, build timestamp and a `r` / `d` prefix for release / debug images, so the installed firmware shows up in the web page, the MQTT payloads and the logs.
* `LOG_LEVEL_BUILD` (build flag) decides which log statements are compiled in: level 0/1 in every image, level 2 only where `LOG_LEVEL_BUILD >= 2` (all release environments set it to 2, debug builds use 3).
* At runtime the verbosity is additionally gated with `logSetLevel()`; levels 0, 1 and 2 map to error, warning and info. `src/print_log.h` is the reference - level 2 lines are emitted only while the runtime level is 2, which keeps the console window and serial log short unless a debug session asks for the dumps.

### CI

`.github/workflows/main.yml` runs on push, pull request, manual dispatch and weekly:

* generates the dummy `config.h` via `config.sh`
* builds `default_envs` (`8266_thermostat_release_ota` and `32_thermostat`)
* runs `clang-tidy` over `src/` as a hard gate (format check + static analysis)

### Versioning and logging

* The version is a CalVer triple `YEAR.MONTH.PATCH` kept in `build_number.py`. A build bumps it by editing those constants; the pre-build script writes `src/version.h` (plus the `version` file) with `VERSION`, build timestamp and a `r` / `d` prefix for release / debug images, so the installed firmware shows up in the web page, the MQTT payloads and the logs.
* `LOG_LEVEL_BUILD` (build flag) decides which log statements are compiled in: level 0/1 in every image, level 2 only where `LOG_LEVEL_BUILD >= 2` (all release environments set it to 2, debug builds use 3).
* At runtime the verbosity is additionally gated with `logSetLevel()`; levels 0, 1 and 2 map to error, warning and info. `src/print_log.h` is the reference - level 2 lines are emitted only while the runtime level is 2, which keeps the console window and serial log short unless a debug session asks for the dumps.

### General hints

The device is meant to be used from Home Assistant; `home_assistant/templates/` holds the automation and history-stats templates that go with these devices.

## Hardware

I started to think about new thermostats for my floor heating system while trying to find a good setting for each room with the analog thermostats only giving the range ice cold (0) to 6, whatever temperature that should be.
So I thought about buying them but they were either expensive as hell or just didn't have the functionalities I wanted, thus I decided to build them on my own.

### Assembly parts

* Microcontrollers: (alternatives)
  * ESP8266
  * ESP32
* Sensors: (alternatives)
  * DHT22 Temperature / Humidity
  * BME 280 Temperature / Humidity / Pressure
* 0,96" OLED display
* SRD-05VDC-SL-C 230V 10A relay
* IRM-03-5 230V AC to 5V DC print module
* 3,3 V DC voltage regulator
* Local Control via: (alternatives)
  * rotary encoder with push button
  * three push buttons
* wires, resistors, capacitors, diodes, transistor, optocoupler, circuit board, etc

### Schematic

The schematic shows the wiring for all variants. The sensors DHT22 and BME280 are meant to be alternatives. Same applies to the Rotary Encoder and the Push Buttons for local control.

![image](https://user-images.githubusercontent.com/5675570/77818501-36eaf680-70d3-11ea-9c11-1c7bbd2b8cc5.png)

### 3D Printed Parts

will be added soon

### Picture

![image](https://user-images.githubusercontent.com/5675570/50345529-b7659380-052f-11e9-8c72-13e437296978.jpg)

## License

GPLv3 - see [LICENSE](LICENSE).
