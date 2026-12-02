#  Copyright (c) 2026 dhzl84
#  Distributed under the terms of the MIT license, see LICENSE in the repository root.
"""Command line access to the thermostats through whichever backend is configured.

This module is the reference call site: it imports the interface and the
factory, and nothing else. ``THERMOSTAT_BACKEND`` decides whether the commands
travel over the broker or straight to the device.

    python -m thermostat status
    python -m thermostat set-temp 5ccf7f1a2b3c 21.5
    python -m thermostat set-mode 5ccf7f1a2b3c off
    python -m thermostat watch
"""

from __future__ import annotations

import argparse
import sys
import time
from typing import Sequence

from . import Mode, ThermostatError, ThermostatState, create_backend, settings_from_env


def _format_state(state: ThermostatState) -> str:
    def num(value: float | None, unit: str = "") -> str:
        return "-" if value is None else f"{value:.1f}{unit}"

    status = "online" if state.available else "OFFLINE"
    mode = state.mode.value
    heating = "heating" if state.heating else "idle"
    sensor = "" if state.sensor_ok else " (sensor error)"
    return (
        f"{state.device_id}  {status:7}  mode={mode:4}  {heating:7}  "
        f"target={num(state.target_temp, 'C')}  current={num(state.current_temp, 'C')}  "
        f"humidity={num(state.humidity, '%')}{sensor}"
    )


def _cmd_status(args: argparse.Namespace) -> int:
    backend = create_backend(open_backend=True)
    try:
        for device in backend.list_devices():
            print(_format_state(backend.get_state(device.device_id)))
    finally:
        backend.close()
    return 0


def _cmd_set_temp(args: argparse.Namespace) -> int:
    backend = create_backend(open_backend=True)
    try:
        state = backend.set_setpoint(args.device, args.value)
        print(_format_state(state))
    finally:
        backend.close()
    return 0


def _cmd_set_mode(args: argparse.Namespace) -> int:
    backend = create_backend(open_backend=True)
    try:
        state = backend.set_mode(args.device, Mode.parse(args.mode))
        print(_format_state(state))
    finally:
        backend.close()
    return 0


def _cmd_watch(args: argparse.Namespace) -> int:
    backend = create_backend(open_backend=True)
    try:
        subscription = backend.subscribe(lambda state: print(_format_state(state), flush=True))
        subscription.start()
        print(f"watching via {backend.backend_name} backend, ctrl-c to stop", file=sys.stderr)
        try:
            while True:
                time.sleep(1.0)
        except KeyboardInterrupt:
            pass
        finally:
            subscription.close()
    finally:
        backend.close()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="thermostat", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    status = sub.add_parser("status", help="print every thermostat")
    status.set_defaults(func=_cmd_status)

    set_temp = sub.add_parser("set-temp", help="set the target temperature in degC")
    set_temp.add_argument("device", help="device id, see 'status'")
    set_temp.add_argument("value", type=float, help="target temperature, 15.0 .. 25.0")
    set_temp.set_defaults(func=_cmd_set_temp)

    set_mode = sub.add_parser("set-mode", help="switch heat/off")
    set_mode.add_argument("device", help="device id, see 'status'")
    set_mode.add_argument("mode", choices=["heat", "off"])
    set_mode.set_defaults(func=_cmd_set_mode)

    watch = sub.add_parser("watch", help="follow state changes until ctrl-c")
    watch.set_defaults(func=_cmd_watch)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        settings = settings_from_env()
        print(f"backend: {settings.backend}", file=sys.stderr)
        return args.func(args)
    except ThermostatError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except ValueError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return 3


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
