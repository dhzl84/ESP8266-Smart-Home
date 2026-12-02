# host/ - backend agnostic access to the thermostats

Home Assistant talks to the thermostats over MQTT today. This package puts that
path and the native HTTP path behind one interface, so the application (a Home
Assistant bridge, a dashboard, a cron script) is written once and the transport
is a configuration value.

```
thermostat/
  backend.py        ThermostatBackend: the interface + Subscription
  types.py          ThermostatState, DeviceInfo, Mode, firmware limits
  errors.py         typed errors (offline, timeout, protocol, rejected)
  mqtt_backend.py   adapter over the MQTT topics of src/c_mqtt.cpp
  native_backend.py adapter over GET /api/state and POST / of the device
  config.py         the only place that reads THERMOSTAT_* variables
  factory.py        create_backend(): the config switch / dependency injection
  __main__.py       CLI: status, set-temp, set-mode, watch
tests/              the same interface suite against both adapters
```

## Install and run

```sh
cd host
python -m venv .venv && . .venv/bin/activate
pip install -e '.[mqtt,test]'          # paho-mqtt is only needed for the MQTT path

# today's behaviour: MQTT broker at localhost:1883
THERMOSTAT_DEVICES='["5ccf7f1a2b3c"]' python -m thermostat status

# native: straight to the device, no broker
THERMOSTAT_BACKEND=native \
THERMOSTAT_DEVICES='[{"id":"5ccf7f1a2b3c","name":"Living room","host":"10.0.0.51"}]' \
python -m thermostat status
```

## As a library

```python
from thermostat import create_backend, Mode

backend = create_backend(open_backend=True)      # THERMOSTAT_BACKEND decides
try:
    for device in backend.list_devices():
        state = backend.get_state(device.device_id)
        print(device.name, state.mode, state.target_temp, state.available)
        if state.available and (state.current_temp or 0) < 19.0:
            backend.set_setpoint(device.device_id, 21.5)
            backend.set_mode(device.device_id, Mode.HEAT)
finally:
    backend.close()
```

`subscribe(callback)` pushes `ThermostatState` objects on every change; use the
returned subscription as a context manager.

## Tests

```sh
cd host
python -m pytest
```

The suite needs neither a broker nor a device: `tests/fakes.py` implements the
firmware's behaviour twice - as an in-process broker and as a real local HTTP
server - and `tests/test_contract.py` runs the same tests against both adapters.

See `docs/thermostat-backends.md` for the interface contract, the wire formats
of both transports, the configuration reference and the known limitation that
the firmware only has a *relative* setpoint command (`TargetStep`).
