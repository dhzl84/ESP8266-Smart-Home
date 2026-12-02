"""Minimal in-process MQTT 3.1.1 broker for the thermostat end-to-end tests.

Why this exists: the MQTT backend must be proven against a broker, not against a
mock object. CI has no mosquitto (and adding a system daemon to the workflow is
more moving parts than the test is worth), so the tests start this broker on
127.0.0.1:0 and drive the real adapter over a real TCP socket.

Implemented subset - exactly what the thermostat path needs:

* CONNECT / CONNACK (protocol level 3 and 4, no session resumption)
* SUBSCRIBE / SUBACK with ``+`` and ``#`` wildcards
* UNSUBSCRIBE / UNSUBACK
* PUBLISH for QoS 0 and 1 (inbound QoS 1 is answered with PUBACK)
* retained messages, delivered on subscribe with the retain flag set
* PINGREQ / PINGRESP
* last will: published (and optionally retained) when a client's socket drops
  without a DISCONNECT, which is how the firmware signals "offline"

Not implemented: QoS 2, persistent sessions, TLS, authentication. The tests do
not need them, and silently pretending to support them would make the suite lie
about the wire contract.
"""

from __future__ import annotations

import socket
import socketserver
import struct
import threading
import time

CONNECT = 1
CONNACK = 2
PUBLISH = 3
PUBACK = 4
SUBSCRIBE = 8
SUBACK = 9
UNSUBSCRIBE = 10
UNSUBACK = 11
PINGREQ = 12
PINGRESP = 13
DISCONNECT = 14


def _encode_remaining_length(length: int) -> bytes:
    out = bytearray()
    while True:
        byte = length % 128
        length //= 128
        if length:
            byte |= 0x80
        out.append(byte)
        if not length:
            return bytes(out)


def _read_exact(sock: socket.socket, count: int) -> bytes | None:
    chunks = bytearray()
    while len(chunks) < count:
        try:
            chunk = sock.recv(count - len(chunks))
        except OSError:
            return None
        if not chunk:
            return None
        chunks.extend(chunk)
    return bytes(chunks)


def _read_remaining_length(sock: socket.socket) -> int | None:
    multiplier = 1
    value = 0
    while True:
        raw = _read_exact(sock, 1)
        if raw is None:
            return None
        byte = raw[0]
        value += (byte & 0x7F) * multiplier
        if not byte & 0x80:
            return value
        multiplier *= 128
        if multiplier > 128 ** 3:
            return None


def _read_string(data: bytes, offset: int) -> tuple[str, int]:
    (length,) = struct.unpack_from(">H", data, offset)
    offset += 2
    return data[offset:offset + length].decode("utf-8", "replace"), offset + length


def topic_matches(topic_filter: str, topic: str) -> bool:
    """MQTT topic filter match, including ``+`` and ``#`` wildcards."""
    filter_parts = topic_filter.split("/")
    topic_parts = topic.split("/")
    for index, part in enumerate(filter_parts):
        if part == "#":
            return True
        if index >= len(topic_parts):
            return False
        if part != "+" and part != topic_parts[index]:
            return False
    return len(filter_parts) == len(topic_parts)


class _Client:
    """One connected socket plus the subscriptions it registered."""

    def __init__(self, sock: socket.socket, client_id: str) -> None:
        self.sock = sock
        self.client_id = client_id
        self.subscriptions: dict[str, int] = {}
        self.packet_id = 0
        self.will_topic: str | None = None
        self.will_payload: bytes = b""
        self.will_retain = False
        self.clean_disconnect = False
        self._write_lock = threading.Lock()

    # -- writing ---------------------------------------------------------
    def send(self, packet: bytes) -> bool:
        with self._write_lock:
            try:
                self.sock.sendall(packet)
                return True
            except OSError:
                return False

    def next_packet_id(self) -> int:
        self.packet_id = self.packet_id % 65535 + 1
        return self.packet_id

    def deliver_publish(self, topic: str, payload: bytes, qos: int, retain: bool) -> None:
        granted = min(qos, self.subscriptions_qos(topic))
        if granted < 0:
            return
        header = bytearray()
        flags = (min(granted, 1) << 1) | (1 if retain else 0)
        header.append((PUBLISH << 4) | flags)
        variable = bytearray()
        encoded_topic = topic.encode("utf-8")
        variable += struct.pack(">H", len(encoded_topic)) + encoded_topic
        if granted:
            variable += struct.pack(">H", self.next_packet_id())
        body = bytes(variable) + payload
        header += _encode_remaining_length(len(body))
        self.send(bytes(header) + body)

    def subscriptions_qos(self, topic: str) -> int:
        best = -1
        for topic_filter, qos in self.subscriptions.items():
            if topic_matches(topic_filter, topic):
                best = max(best, qos)
        return best


class _BrokerState:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.clients: set[_Client] = set()
        self.retained: dict[str, bytes] = {}
        self.history: list[tuple[str, bytes, bool]] = []

    # -- delivery --------------------------------------------------------
    def publish(self, topic: str, payload: bytes, qos: int = 0, retain: bool = False) -> None:
        with self.lock:
            if retain:
                if payload:
                    self.retained[topic] = payload
                else:
                    self.retained.pop(topic, None)
            self.history.append((topic, payload, retain))
            for client in list(self.clients):
                client.deliver_publish(topic, payload, qos, retain)

    def retained_for(self, topic_filter: str) -> list[tuple[str, bytes]]:
        with self.lock:
            return [(topic, payload) for topic, payload in self.retained.items()
                    if topic_matches(topic_filter, topic)]


class _Handler(socketserver.BaseRequestHandler):
    def handle(self) -> None:  # noqa: C901 - protocol dispatch stays in one place
        broker: MqttTestBroker = self.server.broker  # type: ignore[attr-defined]
        sock: socket.socket = self.request
        sock.settimeout(None)

        raw = _read_exact(sock, 1)
        if raw is None:
            return
        packet_type = raw[0] >> 4
        length = _read_remaining_length(sock)
        if length is None or packet_type != CONNECT:
            return
        body = _read_exact(sock, length)
        if body is None:
            return

        protocol_level = body[6] if len(body) > 6 else 4
        flags = body[7] if len(body) > 7 else 0
        offset = 8 + 2  # protocol header + keepalive
        client_id, offset = _read_string(body, offset)

        will_topic = None
        will_payload = b""
        will_retain = False
        if flags & 0x04:  # will flag
            will_topic, offset = _read_string(body, offset)
            (will_len,) = struct.unpack_from(">H", body, offset)
            offset += 2
            will_payload = body[offset:offset + will_len]
            offset += will_len
            will_retain = bool(flags & 0x20)

        client = _Client(sock, client_id or f"anon-{id(sock)}")
        client.will_topic = will_topic
        client.will_payload = will_payload
        client.will_retain = will_retain
        with broker.state.lock:
            broker.state.clients.add(client)

        client.send(bytes([CONNACK << 4, 2, 0, 0]))  # session present 0, accepted

        try:
            while not broker.stopped:
                header = _read_exact(sock, 1)
                if header is None:
                    break
                packet_type = header[0] >> 4
                qos = (header[0] >> 1) & 0x03
                length = _read_remaining_length(sock)
                if length is None:
                    break
                if length:
                    body = _read_exact(sock, length)
                    if body is None:
                        break
                else:
                    body = b""

                if packet_type == PUBLISH:
                    topic, offset = _read_string(body, 0)
                    packet_id = None
                    if qos:
                        (packet_id,) = struct.unpack_from(">H", body, offset)
                        offset += 2
                    payload = body[offset:]
                    broker.state.publish(topic, payload, qos=qos, retain=bool(header[0] & 0x01))
                    if packet_id is not None:
                        client.send(bytes([PUBACK << 4, 2]) + struct.pack(">H", packet_id))
                elif packet_type == SUBSCRIBE:
                    (packet_id,) = struct.unpack_from(">H", body, 0)
                    offset = 2
                    granted: list[int] = []
                    filters: list[str] = []
                    while offset < len(body):
                        topic_filter, offset = _read_string(body, offset)
                        requested_qos = body[offset] & 0x03
                        offset += 1
                        client.subscriptions[topic_filter] = min(requested_qos, 1)
                        granted.append(min(requested_qos, 1))
                        filters.append(topic_filter)
                    client.send(bytes([SUBACK << 4]) + _encode_remaining_length(2 + len(granted))
                                + struct.pack(">H", packet_id) + bytes(granted))
                    for topic_filter in filters:
                        for topic, payload in broker.state.retained_for(topic_filter):
                            client.deliver_publish(topic, payload, 0, True)
                elif packet_type == UNSUBSCRIBE:
                    (packet_id,) = struct.unpack_from(">H", body, 0)
                    offset = 2
                    while offset < len(body):
                        topic_filter, offset = _read_string(body, offset)
                        client.subscriptions.pop(topic_filter, None)
                    client.send(bytes([UNSUBACK << 4, 2]) + struct.pack(">H", packet_id))
                elif packet_type == PINGREQ:
                    client.send(bytes([PINGRESP << 4, 0]))
                elif packet_type in (PUBACK, 5, 6, 7):  # PUBACK / PUBREC / PUBREL / PUBCOMP
                    continue  # QoS 1 acknowledgements: nothing to do, the subset is fire and forget
                elif packet_type == DISCONNECT:
                    client.clean_disconnect = True
                    break
                else:
                    # a packet type this subset does not implement: drop the session
                    break
        finally:
            with broker.state.lock:
                broker.state.clients.discard(client)
            if not client.clean_disconnect and client.will_topic:
                broker.state.publish(client.will_topic, client.will_payload, retain=client.will_retain)
            try:
                sock.close()
            except OSError:
                pass


class _Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


class MqttTestBroker:
    """Threaded MQTT broker that tests can start, poke and stop.

    ``publish()`` injects a message from the test side (that is how a test acts
    as Home Assistant), ``history`` records everything the device sent, and
    ``retained`` exposes the retained set so a test can assert on availability.
    """

    def __init__(self, host: str = "127.0.0.1") -> None:
        self.state = _BrokerState()
        self._server = _Server((host, 0), _Handler)
        self._server.broker = self  # type: ignore[attr-defined]
        self.host, self.port = self._server.server_address[:2]
        self._thread: threading.Thread | None = None
        self.stopped = False

    # -- lifecycle -------------------------------------------------------
    def start(self) -> "MqttTestBroker":
        self._thread = threading.Thread(target=self._server.serve_forever, name="mqtt-test-broker", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self.stopped = True
        self._server.shutdown()
        self._server.server_close()
        if self._thread:
            self._thread.join(timeout=5)

    def __enter__(self) -> "MqttTestBroker":
        return self.start()

    def __exit__(self, *exc_info: object) -> None:
        self.stop()

    # -- test side -------------------------------------------------------
    def publish(self, topic: str, payload: str | bytes, retain: bool = False, qos: int = 0) -> None:
        data = payload.encode("utf-8") if isinstance(payload, str) else payload
        self.state.publish(topic, data, qos=qos, retain=retain)

    @property
    def retained(self) -> dict[str, bytes]:
        with self.state.lock:
            return dict(self.state.retained)

    def clear_history(self) -> None:
        with self.state.lock:
            self.state.history.clear()

    def messages(self, topic: str | None = None) -> list[tuple[str, bytes]]:
        with self.state.lock:
            history = list(self.state.history)
        if topic is None:
            return [(t, p) for t, p, _ in history]
        return [(t, p) for t, p, _ in history if topic_matches(topic, t)]

    def wait_for(self, topic: str, predicate=None, timeout: float = 5.0) -> bytes | None:
        """Wait until a message matching ``topic`` (and ``predicate``) was published."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            for message_topic, payload in self.messages(topic):
                if predicate is None or predicate(payload):
                    return payload
            time.sleep(0.02)
        return None

    @property
    def client_count(self) -> int:
        with self.state.lock:
            return len(self.state.clients)
