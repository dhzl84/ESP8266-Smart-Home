# Changelog

All notable changes to this project are documented here. The version numbers are the CalVer values the
firmware reports (`r<year>.<month>.<patch>`, see `build_number.py`).

## Unreleased

### Added

* **Native (non-MQTT) thermostat integration.** A host-side Python package in `host/thermostat/` talks to
  a thermostat over its own HTTP server (`GET /api/state`, form commands on `POST /`) instead of through
  the MQTT broker. Both transports sit behind one backend-agnostic interface
  (`get_state`/`set_setpoint`/`set_mode`/`subscribe`) selected by `THERMOSTAT_BACKEND=mqtt|native`;
  `mqtt` stays the default, so nothing changes for existing setups.
* `docs/thermostat-native-migration.md` - operator guide: enabling native mode, device provisioning,
  known limitations versus MQTT, and the exact rollback steps.
* `docs/thermostat-native-design.md`, `docs/thermostat-backends.md` - protocol design and the interface
  overview.
* End-to-end test suite in `tests/e2e/` (22 tests) covering both backends against a simulated thermostat
  and a minimal in-process MQTT 3.1.1 broker; `python -m thermostat status|set-temp|set-mode|watch` is the
  CLI for checking a real device.
* CI job `integration` running the end-to-end suite (`pytest tests/e2e`).

### Changed

* The MQTT path is now an adapter behind the same interface; its wire behaviour (topics, QoS 1, retained
  state, last-will availability) is unchanged and pinned by tests.

### Known limitations

* Native mode needs firmware `2026.11.09` or newer (it relies on `/api/state` and the `TargetStep` /
  `ThermostatMode` form handlers).
* Native mode polls instead of receiving pushes, and the device's HTTP API is unauthenticated - see
  `docs/thermostat-native-migration.md` §6.
