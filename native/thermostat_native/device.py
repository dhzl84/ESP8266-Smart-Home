"""The wire-level device object: one ESP8266/ESP32 thermostat over HTTP.

This layer knows the firmware's HTTP contract and nothing about policy.  It
encodes and decodes, maps status codes onto the protocol, and returns typed
state; deciding *when* to talk to the device (polling, retries, verification)
is the client's job (``client.py``) and the poller's (``polling.py``).

Contract, as implemented by the firmware on ``main`` (b87a472):

======================  =======  ====================================================
request                 answer   meaning
======================  =======  ====================================================
``GET /api/state``      200      JSON snapshot, see ``state.parse_api_state``
``POST /``              303      apply form args, redirect to ``/``
``GET /restart``        200      persist config, then reboot (~1 s)
``GET /api/console``    200      console window as HTML
======================  =======  ====================================================

The only two commands that change the thermostat are form arguments of
``POST /`` (``src/main.cpp:1718-1735``)::

    TargetStep=+5      relative change in 0.1 C, accepted range -50..50, 0 ignored
    ThermostatMode=1   heat (1) or off (0); any other value is ignored

There is no absolute-setpoint endpoint, no fan, no swing and no cooling: the
firmware's thermostat is a heat/off hysteresis controller.  ``TargetStep`` is
therefore a read-modify-write and the client verifies the result instead of
trusting the 303.
"""

from __future__ import annotations

import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from .errors import ProtocolError, UnsupportedCommand
from .state import Mode, ThermostatState, parse_api_state
from .transport import HttpTransport

__all__ = [
    "EspHttpThermostat",
    "STATE_PATH",
    "COMMAND_PATH",
    "RESTART_PATH",
    "CONSOLE_PATH",
    "MAX_STEP_TENTHS",
]

STATE_PATH = "/api/state"
COMMAND_PATH = "/"
RESTART_PATH = "/restart"
CONSOLE_PATH = "/api/console"

#: firmware accepts a single TargetStep of -50..50 tenths (src/main.cpp:1719)
MAX_STEP_TENTHS = 50


class EspHttpThermostat:
    """One device, addressed by host name or URL ("thermostat-buero.local")."""

    def __init__(
        self,
        host: str,
        port: int = 80,
        *,
        scheme: str = "http",
        timeout: float = 3.0,
        retries: int = 2,
        token: Optional[str] = None,
        headers: Optional[Dict[str, str]] = None,
        transport: Optional[HttpTransport] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not host:
            raise ValueError("host is required")
        if host.startswith("http://") or host.startswith("https://"):
            base_url = host
            scheme = host.split("://", 1)[0]
            host = host.split("://", 1)[1]
        else:
            base_url = "%s://%s" % (scheme, host)
        # "host:8080" without an explicit port argument
        if port not in (None, 80) and ":" not in host.rsplit("]", 1)[-1]:
            base_url = "%s:%d" % (base_url, int(port))
        self.host = host
        self.scheme = scheme
        self.port = port
        self.base_url = base_url.rstrip("/")
        self._clock = clock
        self._transport = transport or HttpTransport(
            self.base_url,
            timeout=timeout,
            retries=retries,
            token=token,
            headers=headers,
        )

    def __repr__(self) -> str:  # pragma: no cover - trivial
        return "EspHttpThermostat(%r)" % (self.base_url,)

    # ------------------------------------------------------------------ state
    def read_state(self) -> ThermostatState:
        """One ``GET /api/state``, validated.  Raises only ThermostatError types."""
        response = self._transport.request("GET", STATE_PATH)
        if response.status != 200:
            raise ProtocolError(
                "GET %s answered HTTP %d instead of 200 (a proxy or captive portal in front of the device?)"
                % (STATE_PATH, response.status),
                status=response.status,
                body=response.text[:160],
            )
        return parse_api_state(response.json(), fetched_at=self._clock())

    # --------------------------------------------------------------- commands
    def step_target(self, tenths: int) -> None:
        """Apply one relative setpoint change, in 0.1 C, range -50..50.

        Chunking a larger change is the caller's job; the firmware ignores a
        step outside its range *silently*, so a bad argument here is a
        programming error and raises ``ValueError``.
        """
        if not isinstance(tenths, int) or isinstance(tenths, bool):
            raise ValueError("step_target() takes an integer number of tenths, got %r" % (tenths,))
        if tenths == 0:
            raise ValueError("step_target(0) is a no-op the firmware ignores")
        if abs(tenths) > MAX_STEP_TENTHS:
            raise ValueError("TargetStep is limited to +/-%d tenths, got %d" % (MAX_STEP_TENTHS, tenths))
        self._post([("TargetStep", str(int(tenths)))])

    def set_mode(self, mode: Mode) -> None:
        """Set heat/off via ``ThermostatMode=0|1``."""
        mode = Mode.parse(mode)
        self._post([("ThermostatMode", mode.wire)])

    def set_fan(self, speed: Any = None) -> None:
        """Explicitly unsupported: this firmware has no fan output at all."""
        raise UnsupportedCommand(
            "the thermostat firmware has no fan: its only actuator is the heat relay "
            "and its only modes are heat/off (ThermostatMode=0|1)",
            command="set_fan",
            value=speed,
        )

    def restart(self) -> None:
        """``GET /restart``: persist the config and reboot the device."""
        self._transport.request("GET", RESTART_PATH)

    def console_html(self) -> str:
        """The device console as HTML (diagnostics when a command looks ignored)."""
        return self._transport.request("GET", CONSOLE_PATH).text

    # --------------------------------------------------------------- internal
    def _post(self, fields: List[Tuple[str, str]]) -> None:
        response = self._transport.request("POST", COMMAND_PATH, form=fields)
        # 303 is the firmware's "applied, now look at the page" answer; 200/204
        # show up behind proxies that rewrite redirects.
        if response.status not in (200, 201, 202, 204, 303):
            raise ProtocolError(
                "POST %s answered HTTP %d" % (COMMAND_PATH, response.status),
                status=response.status,
                body=response.text[:160],
            )
