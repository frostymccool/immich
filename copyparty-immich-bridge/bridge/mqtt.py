"""Publish-only MQTT 3.1.1 client (no dependency): retained state under one prefix, a last will, events.

Off unless `mqtt_url` (env MQTT_URL) is set, e.g. mqtt://broker:1883 or mqtt://user:pass@broker:1883.
"""

from __future__ import annotations

import json
import logging
import queue
import socket
import struct
import threading
import time
from collections.abc import Callable
from urllib.parse import urlparse

log = logging.getLogger(__name__)
PREFIX = "ImmichBridge/"
KEEPALIVE = 60


def _str(s: str) -> bytes:
    b = s.encode()
    return struct.pack("!H", len(b)) + b


def _remaining(n: int) -> bytes:
    out = bytearray()
    while True:
        byte, n = n % 128, n // 128
        out.append(byte | (0x80 if n else 0))
        if not n:
            return bytes(out)


def connect_packet(client_id: str, will_topic: str, will_payload: str, user: str = "", password: str = "") -> bytes:
    """will_topic "" = no last will (used by the one-shot clearing connection)."""
    flags = 0x02 | ((0x04 | 0x20) if will_topic else 0)  # clean session (+ will, will retained, QoS 0)
    payload = _str(client_id) + (_str(will_topic) + _str(will_payload) if will_topic else b"")
    if user:
        flags |= 0x80
        payload += _str(user)
        if password:
            flags |= 0x40
            payload += _str(password)
    var = _str("MQTT") + bytes([4, flags]) + struct.pack("!H", KEEPALIVE)
    return bytes([0x10]) + _remaining(len(var) + len(payload)) + var + payload


def publish_packet(topic: str, payload: str, retain: bool) -> bytes:
    body = _str(topic) + payload.encode()
    return bytes([0x30 | (0x01 if retain else 0)]) + _remaining(len(body)) + body


def subscribe_packet(topic: str) -> bytes:
    body = struct.pack("!H", 1) + _str(topic) + b"\x00"  # packet id 1, QoS 0
    return bytes([0x82]) + _remaining(len(body)) + body


def listen(url: Callable[[], str], topic: Callable[[], str], notice: Callable[[], None], stop: threading.Event) -> None:
    """Calls notice() for every message on `topic`, and once after each (re)connect. The payload is not read: a notice
    only says that something changed. Runs until `stop`; "" for url or topic waits."""
    wait = 5
    while not stop.is_set():
        where, what = url(), topic()
        if not where or not what:
            stop.wait(10)
            continue
        u = urlparse(where)
        try:
            sock = socket.create_connection((u.hostname, u.port or 1883), timeout=10)
            try:
                sock.sendall(connect_packet(f"immich-bridge-sub-{socket.gethostname()}"[:23], "", "", u.username or "", u.password or ""))
                ack = sock.recv(4)
                if len(ack) < 4 or ack[0] != 0x20 or ack[3] != 0:
                    raise OSError(f"broker refused the connection (CONNACK {ack.hex()})")
                sock.sendall(subscribe_packet(what))
                notice()
                sock.settimeout(1)
                buf, last_ping, wait = b"", time.time(), 5
                while not stop.is_set() and url() == where and topic() == what:
                    if time.time() - last_ping >= KEEPALIVE / 2:
                        sock.sendall(b"\xc0\x00")  # PINGREQ
                        last_ping = time.time()
                    try:
                        data = sock.recv(4096)
                    except socket.timeout:
                        continue
                    if not data:
                        raise OSError("connection closed by the broker")
                    buf += data
                    while True:
                        packet, buf = _take_packet(buf)
                        if packet is None:
                            break
                        if packet[0] >> 4 == 3:  # PUBLISH
                            notice()
            finally:
                sock.close()
        except Exception as ex:  # noqa: BLE001 - reconnect; the periodic comparison covers the gap
            log.warning("MQTT notices: %s (retry in %d s)", str(ex)[:200], wait)
            stop.wait(wait)
            wait = min(wait * 2, 300)


def _take_packet(buf: bytes) -> tuple[bytes | None, bytes]:
    """(first whole MQTT packet or None, the rest)."""
    size, shift = 0, 0
    for i in range(1, min(len(buf), 5)):
        size |= (buf[i] & 0x7F) << shift
        shift += 7
        if not buf[i] & 0x80:
            end = i + 1 + size
            return (buf[:end], buf[end:]) if len(buf) >= end else (None, buf)
    if len(buf) >= 5 or size > 1 << 20:
        raise OSError("bad packet from the broker")
    return None, buf


class MqttPublisher:
    def __init__(self, url: Callable[[], str], snapshot: Callable[[], dict], every_s: int = 60,
                 register: Callable[[], str | None] | None = None, prefix: Callable[[], str] = lambda: PREFIX,
                 online: Callable[[], tuple[str, str]] = lambda: ("node", "ON"),
                 will: Callable[[], tuple[str, str]] = lambda: ("node", "OFF"), tag: str = "",
                 retired: Callable[[], str] = lambda: ""):
        """prefix: topic root (a function, so a changed setting reconnects under the new root; "" = publish nothing);
        online/will: (topic under the prefix, payload) sent retained on connect / left as the last will;
        tag: added to the client id so a second publisher (the envelope topics) has its own connection and will;
        retired: a root whose retained topics are cleared once while prefix() is "" (a topic tree switched off for good:
        nothing stale is left on the broker)."""
        self._url, self._snapshot, self._every, self._register = url, snapshot, every_s, register
        self._prefix, self._online, self._will, self._tag, self._retired = prefix, online, will, tag, retired
        self._cleared = ""
        self._q: queue.Queue = queue.Queue(maxsize=1000)
        self._stop = threading.Event()
        self.connected = False
        self.last_error = ""

    def url(self) -> str:
        return self._url()

    def event(self, level: str, msg: str) -> None:
        self._put(("event", json.dumps({"t": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "level": level, "src": "bridge", "msg": msg}), False))

    def refresh(self) -> None:
        self._put(("refresh", "", False))

    def _put(self, item) -> None:
        try:
            self._q.put_nowait(item)
        except queue.Full:
            pass

    def _state_messages(self) -> list[tuple[str, str, bool]]:
        s = self._snapshot()
        out = [(*self._online(), True)]
        if not self._tag:  # the legacy tree only; the envelope topics carry their own timestamp
            out.append(("state/updated", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), True))
        for k, v in s.items():
            # an empty retained payload would DELETE the topic on the broker, so nothing is ever sent empty
            out.append((k, (v if isinstance(v, str) else json.dumps(v)) or "none", True))
        return out

    def _session(self, url: str, prefix: str) -> None:
        u = urlparse(url)
        will_topic, will_payload = self._will()
        sock = socket.create_connection((u.hostname, u.port or 1883), timeout=10)
        try:
            sock.sendall(connect_packet(f"immich-bridge{self._tag}-{socket.gethostname()}"[:23], prefix + will_topic, will_payload,
                                        u.username or "", u.password or ""))
            ack = sock.recv(4)
            if len(ack) < 4 or ack[0] != 0x20 or ack[3] != 0:
                raise OSError(f"broker refused the connection (CONNACK {ack.hex()})")
            self.connected, self.last_error = True, ""
            log.info("MQTT connected to %s:%s, publishing under %s", u.hostname, u.port or 1883, prefix)
            reg = sent_reg = self._register() if self._register else None
            if reg:  # a network device index can list the bridge from this retained message
                sock.sendall(publish_packet("netdocs/immich-bridge/register", reg, True))
            last_state = last_ping = 0.0
            while not self._stop.is_set() and self._url() == url and self._prefix() == prefix:
                now = time.time()
                if now - last_state >= self._every:
                    reg = self._register() if self._register else None
                    if reg and reg != sent_reg:
                        sock.sendall(publish_packet("netdocs/immich-bridge/register", reg, True))
                        sent_reg = reg
                    for t, p, r in self._state_messages():
                        sock.sendall(publish_packet(prefix + t, p, r))
                    last_state = now
                if now - last_ping >= KEEPALIVE / 2:
                    sock.sendall(b"\xc0\x00")  # PINGREQ
                    last_ping = now
                try:
                    kind, payload, retain = self._q.get(timeout=1)
                except queue.Empty:
                    continue
                if kind == "refresh":
                    last_state = 0.0
                else:
                    sock.sendall(publish_packet(prefix + kind, payload, retain))
            if self._url() != url or self._prefix() != prefix or self._stop.is_set():
                sock.sendall(publish_packet(prefix + will_topic, self._will()[1], True))
                sock.sendall(b"\xe0\x00")  # DISCONNECT
        finally:
            self.connected = False
            sock.close()

    def run(self) -> None:
        wait = 5
        while not self._stop.is_set():
            url, prefix = self._url(), self._prefix()
            if not url or not prefix:
                gone = self._retired() if url and not prefix else ""
                if gone and gone != self._cleared:
                    try:
                        self.clear(url, gone)
                        self._cleared = gone
                    except Exception as ex:  # noqa: BLE001 - retried on the next pass
                        log.warning("MQTT%s: clearing %s failed: %s", self._tag, gone, str(ex)[:200])
                self._stop.wait(10)
                continue
            try:
                self._session(url, prefix)
                wait = 5
            except Exception as ex:  # noqa: BLE001 - nothing (a broken snapshot included) may end this thread for good
                self.last_error = str(ex)[:200]
                (log.warning if isinstance(ex, (OSError, ValueError)) else log.exception)(
                    "MQTT%s: %s (retry in %d s)", self._tag, self.last_error, wait)
                self._stop.wait(wait)
                wait = min(wait * 2, 300)

    def retained_topics(self) -> list[str]:
        """Every retained topic this publisher writes under its root (relative), for clearing."""
        return sorted({self._online()[0], self._will()[0], *(t for t, _, retained in self._state_messages() if retained)})

    def clear(self, url: str, root: str) -> int:
        """Deletes this publisher's retained topics under root (an empty retained payload removes a topic), over a
        short connection with no last will, so the switched-off tree leaves nothing stale behind."""
        u = urlparse(url)
        topics = self.retained_topics()
        sock = socket.create_connection((u.hostname, u.port or 1883), timeout=10)
        try:
            sock.sendall(connect_packet(f"immich-bridge{self._tag}-clr-{socket.gethostname()}"[:23], "", "", u.username or "", u.password or ""))
            ack = sock.recv(4)
            if len(ack) < 4 or ack[0] != 0x20 or ack[3] != 0:
                raise OSError(f"broker refused the connection (CONNACK {ack.hex()})")
            for t in topics:
                sock.sendall(publish_packet(root + t, "", True))
            sock.sendall(b"\xe0\x00")  # DISCONNECT
        finally:
            sock.close()
        log.info("MQTT%s: retired %s: cleared %d retained topics", self._tag, root, len(topics))
        return len(topics)

    def start(self) -> None:
        threading.Thread(target=self.run, name=f"mqtt{self._tag}", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()
