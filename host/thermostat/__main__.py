#  Copyright (c) 2026 dhzl84
#  Distributed under the terms of the GNU General Public License v3.0, see LICENSE in the repository root.
"""Command line access through whichever backend is configured.

The reference call site: it imports the interface, the factory and nothing
transport specific. ``THERMOSTAT_BACKEND`` decides whether the commands travel
over the broker or straight to the device.

    python -m thermostat status
    python -m thermostat set-temp 5ccf7f1a2b3c 21.5
    python -m thermostat set-mode 5ccf7f1a2b3c off
    python -m thermostat watch
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from typing import Sequence

from . import Mode, ThermostatError, ThermostatState, build_backend, settings_from_env


def _num(value: float | None, unit: str = "") -> str:
    return "-" if value is None else f"{value:.1f}{unit}"


def format_state(state: ThermostatState, device_name: str = "") -> str:
    status = "online" if state.available else "OFFLINE"
    name = state.name or device_name or state.device_id
    sensor = "" if state.sensor.value == "ok" else " (sensor error)"
    relay = "heating" if state.relay.value == "heating" else "idle"
    return (
        f"{state.device_id}  {name}  {status:7}  mode={state.mode.value:4}  {relay:7}  "
        f"target={_num(state.target_c, 'C')}  current={_num(state.current_c, 'C')}  "
        f"humidity={_num(state.humidity_pct, '%')}{sensor}  [{state.source}]"
    )


async def _run(args: argparse.Namespace) -> int:
    settings = settings_from_env()
    print(f"backend: {settings.backend}", file=sys.stderr)
    backend = build_backend(settings)
    await backend.start()
    try:
        if args.command == "status":
            for device in await backend.list_devices():
                state = await backend.get_state(device.device_id)
                print(format_state(state, device.name))
            return 0

        if args.command == "set-temp":
            result = await backend.set_setpoint(args.device, args.value)
            print(format_state(result.state) if result.state else "accepted")
            if result.clamped_fields:
                print(f"clamped: {', '.join(result.clamped_fields)}", file=sys.stderr)
            return 0

        if args.command == "set-mode":
            result = await backend.set_mode(args.device, Mode.parse(args.mode))
            print(format_state(result.state) if result.state else "accepted")
            return 0

        if args.command == "watch":
            loop = asyncio.get_running_loop()
            done: asyncio.Future[None] = loop.create_future()

            def on_change(change) -> None:
                line = format_state(change.current)
                print(f"{change.kind:8} {line}", flush=True)
                if not done.done() and change.kind == "initial":
                    pass

            with backend.subscribe(on_change):
                print("watching, ctrl-c to stop", file=sys.stderr)
                try:
                    await done
                except asyncio.CancelledError:  # pragma: no cover - ctrl-c path
                    pass
            return 0

        raise SystemExit(f"unknown command {args.command!r}")
    finally:
        await backend.stop()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="thermostat", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    status = sub.add_parser("status", help="print every thermostat")
    status.set_defaults(command="status")

    set_temp = sub.add_parser("set-temp", help="set the target temperature in degC (clamped to 15..25)")
    set_temp.add_argument("device", help="device id, see 'status'")
    set_temp.add_argument("value", type=float)
    set_temp.set_defaults(command="set-temp")

    set_mode = sub.add_parser("set-mode", help="switch heat/off")
    set_mode.add_argument("device", help="device id, see 'status'")
    set_mode.add_argument("mode", choices=["heat", "off"])
    set_mode.set_defaults(command="set-mode")

    watch = sub.add_parser("watch", help="follow state changes until ctrl-c")
    watch.set_defaults(command="watch")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return asyncio.run(_run(args))
    except ThermostatError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except ValueError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return 3
    except KeyboardInterrupt:  # pragma: no cover - interactive
        return 130


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
