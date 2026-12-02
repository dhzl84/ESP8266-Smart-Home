"""Command line entry point: drive one real thermostat without a broker.

    python3 -m thermostat_native.cli thermostat-buero.local
    python3 -m thermostat_native.cli 10.0.0.28 --setpoint 21.5
    python3 -m thermostat_native.cli 10.0.0.28 --mode off
    python3 -m thermostat_native.cli 10.0.0.28 --monitor 60 --interval 10

Exit codes: 0 = success, 2 = a typed ``ThermostatError`` (printed as
``kind: message`` on stderr), 3 = bad arguments.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from typing import Sequence

from .client import ThermostatClient
from .device import EspHttpThermostat
from .errors import ThermostatError
from .polling import StatePoller

EXIT_OK = 0
EXIT_ERROR = 2
EXIT_USAGE = 3


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="thermostat_native",
        description="Read and command an ESP8266/ESP32 thermostat over HTTP (no MQTT).",
    )
    parser.add_argument("host", help="host name or URL, e.g. thermostat-buero.local or http://10.0.0.28")
    parser.add_argument("--port", type=int, default=80, help="HTTP port (default 80)")
    parser.add_argument("--timeout", type=float, default=3.0, help="request timeout in seconds (default 3)")
    parser.add_argument("--retries", type=int, default=2, help="retries for transient failures (default 2)")
    parser.add_argument("--token", default=None, help="bearer token, if a proxy in front of the device requires one")
    parser.add_argument("--setpoint", type=float, default=None, metavar="C", help="set the target temperature in degrees C")
    parser.add_argument("--mode", choices=("heat", "off"), default=None, help="set the thermostat mode")
    parser.add_argument("--min", dest="min_setpoint", type=float, default=15.0, help="lowest allowed setpoint (default 15.0)")
    parser.add_argument("--max", dest="max_setpoint", type=float, default=25.0, help="highest allowed setpoint (default 25.0)")
    parser.add_argument("--restart", action="store_true", help="persist the device config and reboot it")
    parser.add_argument("--monitor", type=float, default=None, metavar="SECONDS", help="poll for this long and print every update")
    parser.add_argument("--interval", type=float, default=10.0, help="poll interval for --monitor (default 10)")
    parser.add_argument("--json", action="store_true", help="print JSON only")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    device = EspHttpThermostat(
        args.host,
        port=args.port,
        timeout=args.timeout,
        retries=args.retries,
        token=args.token,
    )
    client = ThermostatClient(device, min_setpoint=args.min_setpoint, max_setpoint=args.max_setpoint)

    try:
        if args.restart:
            client.restart()
            print("restart requested" if args.json else "restart requested (device reboots in ~1 s)")
            return EXIT_OK

        if args.setpoint is not None:
            state = client.set_setpoint(args.setpoint)
            _print_state(state, args.json, prefix="setpoint applied")
        if args.mode is not None:
            state = client.set_mode(args.mode)
            _print_state(state, args.json, prefix="mode applied")

        if args.monitor is not None:
            poller = StatePoller(client, interval=args.interval, jitter=0.0, offline_after=2)
            poller.start()
            deadline = time.monotonic() + args.monitor
            seen = 0
            try:
                while time.monotonic() < deadline:
                    snapshot = poller.wait_for_update(timeout=max(1.0, args.interval * 2), after=seen)
                    if snapshot is None:
                        continue
                    seen += 1
                    if args.json:
                        print(json.dumps(snapshot.as_dict(), sort_keys=True))
                    else:
                        print(_format_snapshot(snapshot))
            finally:
                poller.stop()
            return EXIT_OK

        if args.setpoint is None and args.mode is None:
            _print_state(client.get_state(), args.json)
        return EXIT_OK
    except ThermostatError as exc:
        if args.json:
            print(json.dumps({"error": exc.as_dict()}, sort_keys=True), file=sys.stderr)
        else:
            print("error: %s: %s" % (exc.kind, exc), file=sys.stderr)
        return EXIT_ERROR


def _print_state(state, as_json: bool, prefix: str = "") -> None:
    if as_json:
        print(json.dumps(state.as_dict(), sort_keys=True))
        return
    if prefix:
        print(prefix + ":")
    print(_format_state(state))


def _format_state(state) -> str:
    current = "n/a" if state.current_c is None else "%.1f C" % state.current_c
    humidity = "" if state.humidity is None else ", %.0f %%rH" % state.humidity
    relay = "on" if state.relay else "off"
    return "target %.1f C, current %s%s, mode %s, relay %s, sensor %s, online %s" % (
        state.target_c,
        current,
        humidity,
        state.mode.value,
        relay,
        "error" if state.sensor_error else "ok",
        "yes" if state.online else "no",
    )


def _format_snapshot(snapshot) -> str:
    if snapshot.state is None:
        error = snapshot.last_error.kind if snapshot.last_error is not None else "no data"
        return "offline (after %d failure(s), last error: %s)" % (snapshot.failures, error)
    return "%s%s" % (_format_state(snapshot.state), "" if snapshot.online else " [offline]")


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
