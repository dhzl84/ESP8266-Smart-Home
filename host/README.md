# host/ - backend agnostic access to the thermostats

Home Assistant talks to the thermostats over MQTT today. This package puts that
path and the native HTTP path behind one interface (section 6 of
`../docs/thermostat-native-design.md`), so the application is written once and
the transport is a configuration value.

```
thermostat/
  backend.py        ThermostatBackend protocol + BackendBase (cache, revisions,
                    subscriptions, capability checks)
  types.py          ThermostatState, DeviceInfo, CommandResult, StateChange, Mode
  errors.py         typed errors (offline, timeout, auth, protocol, unsupported)
  mqtt_backend.py   adapter over the firmware's MQTT topics (paho-mqtt)
  native_backend.py adapter over native/thermostat_native (device HTTP API)
  composite.py      router for THERMOSTAT_BACKEND=both and per-device cutover
  config.py         the only place that reads THERMOSTAT_* / the config file
  factory.py        build_backend(): the switch / dependency injection
  __main__.py       CLI: status, set-temp, set-mode, watch
tests/              the same interface suite against both adapters
```

## Install and run

```sh
cd host
python -m venv .venv && . .venv/bin/activate
pip install -e '.[mqtt,test,yaml]'      # paho-mqtt and PyYAML are optional

# today's behaviour: MQTT broker at localhost:1883
THERMOSTAT_DEVICES='["5ccf7f1a2b3c"]' python -m thermostat status

# native: straight to the device, no broker
THERMOSTAT_BACKEND=native \
THERMOSTAT_DEVICES='[{"id":"5ccf7f1a2b3c","name":"Living room","host":"10.0.0.51"}]' \
python -m thermostat status
```

## As a library

```python
import asyncio
from thermostat import Mode, get_started_backend

async def main() -> None:
    backend = await get_started_backend()          # THERMOSTAT_BACKEND decides
    try:
        for device in await backend.list_devices():
            state = await backend.get_state(device.device_id)
            print(device.name, state.mode, state.target_c, state.available)
            if state.available and (state.current_c or 0) < 19.0:
                await backend.set_setpoint(device.device_id, 21.5)
                await backend.set_mode(device.device_id, Mode.HEAT)
    finally:
        await backend.stop()

asyncio.run(main())
```

`subscribe(callback)` pushes `StateChange` objects (`initial`, `update`,
`online`, `offline`, `reboot`); use the returned subscription as a context
manager. `subscribe` also accepts an async callback.

Check `backend.capabilities` (or `DeviceInfo.capabilities`) before offering an
operation: the current firmware has no native endpoint for hysteresis,
calibration, name, outside temperature or firmware update, so the native adapter
raises `UnsupportedCommand` for those while MQTT supports them.

## Tests

```sh
cd host
python -m pytest                      # interface contract, both adapters, CLI
cd ../native && python -m unittest discover -s tests -t .   # the native client itself
cd .. && python -m pytest tests/e2e   # both transports end to end, no broker needed
```

Neither a broker nor a device is needed: `tests/fakes.py` runs an in-process
broker, the native adapter is driven against `native/tests/mock_device.py` over
a real socket, and `tests/e2e/` starts a simulated ESP8266 plus a minimal MQTT
3.1.1 broker on loopback. `tests/test_contract.py` runs the same tests against
both adapters; the e2e suite needs `pytest-asyncio`.

See `../docs/thermostat-backends.md` for the interface contract, both wire
formats, the configuration reference, the `both`/shadow mode and the limitation
that the firmware only has a *relative* setpoint command (`TargetStep`).
