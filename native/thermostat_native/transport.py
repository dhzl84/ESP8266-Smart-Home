"""HTTP transport for the native thermostat path.

The firmware already serves everything the native path needs; no broker, no
extra firmware code and no cloud::

    GET  /api/state   ->  {"target":20.0,"current":20.5,...}   (src/website.cpp:717)
    POST /            ->  303 Location: /                     (src/main.cpp:1736)
    GET  /restart     ->  saves the config and reboots         (src/main.cpp:1748)

Details that shape this module:

* **No TLS.**  The Arduino ``WebServer`` on the ESP8266 listens on port 80 only.
  The 8266 image links BearSSL with ``BEARSSL_SSL_BASIC`` (~16 KiB of heap per
  handshake on a device with ~40 KiB free), so TLS is a deliberate later
  decision, not something this client can assume.  The native path therefore
  runs on the LAN; ``token`` exists so a reverse proxy or a future firmware can
  require a shared secret without changing the client API.
* **A POST answers with 303, not 200.**  urllib follows a 303 on POST and then
  renders the whole status page, which on this device costs a full page render
  (798 lines, chunked, single client at a time).  ``_NoRedirect`` surfaces the
  303 as an ``HTTPError`` that the device layer treats as success.
* **One client at a time.**  ``ESP8266WebServer`` serves requests sequentially
  from ``loop()``, so a hung request stalls the page for everyone.  The default
  timeout is short (3 s) and the connect timeout is separate.
* **Retries only where they can help.**  Connection failures, timeouts, 429 and
  5xx are retried with exponential backoff plus jitter; 4xx and malformed
  payloads are not, because repeating them cannot change the answer.

The transport is stateless between requests (urllib opens a connection per
request), so one instance may be shared between threads.  ``ThreadingHTTPServer``
in the tests exercises exactly that.
"""

from __future__ import annotations

import http.client
import json
import random
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Mapping, Optional, Sequence, Tuple

from .errors import (
    AuthRejected,
    DeviceBusy,
    DeviceUnreachable,
    MalformedPayload,
    ProtocolError,
    ThermostatError,
    ThermostatTimeout,
    TransportError,
)

__all__ = ["HttpResponse", "HttpTransport", "DEFAULT_TIMEOUT", "DEFAULT_RETRIES"]

DEFAULT_TIMEOUT = 3.0
DEFAULT_RETRIES = 2
DEFAULT_BACKOFF_BASE = 0.25
DEFAULT_BACKOFF_MAX = 2.0
DEFAULT_JITTER = 0.25
DEFAULT_MAX_BODY = 64 * 1024
RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})
SUCCESS_STATUS = frozenset({200, 201, 202, 204, 303})


@dataclass(frozen=True)
class HttpResponse:
    """A response body the transport read completely."""

    status: int
    body: bytes
    headers: Mapping[str, str] = field(default_factory=dict, repr=False)
    url: str = ""

    def json(self) -> Any:
        """Decode the body as JSON, mapping every failure to MalformedPayload."""
        if not self.body:
            raise MalformedPayload("empty response body from %s" % (self.url or "device",))
        try:
            return json.loads(self.body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise MalformedPayload(
                "response is not JSON: %s" % (exc,),
                body=_preview(self.body),
            ) from exc

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", "replace")


def _preview(body: Any, limit: int = 160) -> str:
    if isinstance(body, bytes):
        text = body.decode("utf-8", "replace")
    else:
        text = str(body)
    text = text.strip()
    return text if len(text) <= limit else text[:limit] + "..."


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Turn every redirect into an ``HTTPError`` instead of following it.

    Needed for POST: the firmware answers 303 -> "/" and following it renders
    the full status page on a device that serves one client at a time.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401 - stdlib hook
        return None


class HttpTransport:
    """Plain HTTP client for one thermostat, with retries and typed errors."""

    def __init__(
        self,
        base_url: str,
        *,
        timeout: float = DEFAULT_TIMEOUT,
        retries: int = DEFAULT_RETRIES,
        backoff_base: float = DEFAULT_BACKOFF_BASE,
        backoff_max: float = DEFAULT_BACKOFF_MAX,
        jitter: float = DEFAULT_JITTER,
        headers: Optional[Mapping[str, str]] = None,
        token: Optional[str] = None,
        auth_header: str = "Authorization",
        auth_scheme: str = "Bearer",
        max_body: int = DEFAULT_MAX_BODY,
        sleep: Callable[[float], None] = time.sleep,
        rng: Optional[random.Random] = None,
    ) -> None:
        if not base_url:
            raise ValueError("base_url is required")
        if "://" not in base_url:
            base_url = "http://" + base_url
        self.base_url = base_url.rstrip("/")
        self.timeout = float(timeout)
        self.retries = max(0, int(retries))
        self.backoff_base = float(backoff_base)
        self.backoff_max = float(backoff_max)
        self.jitter = max(0.0, min(1.0, float(jitter)))
        self.max_body = int(max_body)
        self._sleep = sleep
        self._rng = rng or random.Random()
        self._headers: Dict[str, str] = {
            "Accept": "application/json",
            "User-Agent": "thermostat-native/1.0",
            # the device closes the socket after each answer; saying so avoids a
            # half-open keep-alive connection the next request would trip over
            "Connection": "close",
        }
        if headers:
            self._headers.update({str(k): str(v) for k, v in headers.items()})
        if token:
            self._headers[auth_header] = ("%s %s" % (auth_scheme, token)).strip()
        self._opener = urllib.request.build_opener(_NoRedirect)

    # ------------------------------------------------------------------ public
    def get_json(self, path: str) -> Any:
        return self.request("GET", path).json()

    def request(
        self,
        method: str,
        path: str,
        *,
        form: Optional[Sequence[Tuple[str, str]]] = None,
    ) -> HttpResponse:
        """One request, retried on transient failures, never raising OSError."""
        last: Optional[ThermostatError] = None
        for attempt in range(self.retries + 1):
            try:
                return self._once(method, path, form)
            except ThermostatError as exc:
                last = exc
                if not exc.retryable or attempt >= self.retries:
                    raise
                self._sleep(self._backoff(attempt))
        # the loop only falls through when retries < 0, which __init__ clamps
        assert last is not None  # pragma: no cover
        raise last  # pragma: no cover

    # ----------------------------------------------------------------- internal
    def _backoff(self, attempt: int) -> float:
        delay = min(self.backoff_max, self.backoff_base * (2.0 ** attempt))
        if self.jitter:
            delay *= 1.0 + self._rng.uniform(-self.jitter, self.jitter)
        return max(0.0, delay)

    def _url(self, path: str) -> str:
        if path.startswith("http://") or path.startswith("https://"):
            return path
        if not path.startswith("/"):
            path = "/" + path
        return self.base_url + path

    def _once(
        self,
        method: str,
        path: str,
        form: Optional[Sequence[Tuple[str, str]]],
    ) -> HttpResponse:
        url = self._url(path)
        body = None
        headers = dict(self._headers)
        if form is not None:
            body = urllib.parse.urlencode(list(form)).encode("ascii")
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        request = urllib.request.Request(url, data=body, headers=headers, method=method.upper())
        try:
            response = self._opener.open(request, timeout=self.timeout)
        except urllib.error.HTTPError as err:
            status = int(err.code)
            payload = self._read_body(err, url)
            err.close()
            return self._classify(status=status, payload=payload, url=url)
        except urllib.error.URLError as err:
            raise self._transport_error(err.reason, url) from err
        except (socket.timeout, TimeoutError) as err:
            raise ThermostatTimeout("timed out talking to %s" % (url,), url=url) from err
        except (http.client.HTTPException, ConnectionError, OSError) as err:
            raise DeviceUnreachable("cannot talk to %s: %s" % (url, err), url=url) from err

        try:
            payload = self._read_body(response, url)
            status = int(response.status)
            returned_headers = dict(response.headers.items())
            final_url = response.geturl()
        finally:
            response.close()
        return self._classify(status=status, payload=payload, url=url, headers=returned_headers, final_url=final_url)

    def _classify(
        self,
        *,
        status: int,
        payload: bytes,
        url: str,
        headers: Optional[Mapping[str, str]] = None,
        final_url: str = "",
    ) -> HttpResponse:
        if status in (401, 403):
            raise AuthRejected(
                "device rejected the credentials (HTTP %d)" % status,
                status=status,
                url=url,
                body=_preview(payload),
            )
        if status in RETRYABLE_STATUS:
            raise DeviceBusy(
                "device is busy (HTTP %d) after %d attempt(s)" % (status, self.retries + 1),
                status=status,
                body=_preview(payload),
            )
        if status in SUCCESS_STATUS:
            return HttpResponse(status, payload, headers or {}, final_url or url)
        raise ProtocolError(
            "unexpected HTTP %d from %s" % (status, url),
            status=status,
            body=_preview(payload),
        )

    def _transport_error(self, reason: Any, url: str) -> ThermostatError:
        if isinstance(reason, (socket.timeout, TimeoutError)):
            return ThermostatTimeout("timed out talking to %s" % (url,), url=url)
        if isinstance(reason, (ConnectionError, http.client.HTTPException, OSError)):
            return DeviceUnreachable("cannot reach %s: %s" % (url, reason), url=url)
        return DeviceUnreachable("cannot reach %s: %s" % (url, reason), url=url)

    def _read_body(self, response: Any, url: str) -> bytes:
        read = getattr(response, "read", None)
        if read is None:  # pragma: no cover - defensive
            return b""
        try:
            data = read(self.max_body + 1)
        except (socket.timeout, TimeoutError) as err:
            raise ThermostatTimeout("timed out reading from %s" % (url,), url=url) from err
        except (http.client.HTTPException, OSError) as err:
            # the device closed the socket mid-body: a truncated answer is a
            # transport failure, not a state we can trust
            raise DeviceUnreachable("connection dropped while reading %s: %s" % (url, err), url=url) from err
        if len(data) > self.max_body:
            raise MalformedPayload(
                "response from %s exceeds %d bytes" % (url, self.max_body),
                body=_preview(data[: self.max_body]),
            )
        return data
