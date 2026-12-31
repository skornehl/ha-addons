"""MQTT connection to the printer.

paho runs its network loop in a background thread. Its callbacks only turn
what happened into events on a queue; all decisions are made by the watcher
in the main thread.
"""

from __future__ import annotations

import contextlib
import json
import logging
import queue
import socket
import ssl
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Protocol

import paho.mqtt.client as mqtt
from paho.mqtt.enums import CallbackAPIVersion

from .config import PRINTER_PORT, PRINTER_USERNAME, Config

_LOGGER = logging.getLogger(__name__)

KEEPALIVE_SECONDS = 60
RECONNECT_MIN_SECONDS = 5
RECONNECT_MAX_SECONDS = 300
# While a cold pull runs the nozzle may be hot, so do not wait long.
FAST_RECONNECT_MIN_SECONDS = 2
FAST_RECONNECT_MAX_SECONDS = 10
CLIENT_ID_PREFIX = "bmcu-watcher-"


@dataclass(frozen=True)
class Connected:
    at: float = field(default_factory=time.monotonic)


@dataclass(frozen=True)
class ConnectFailed:
    reason: str
    auth_error: bool = False
    at: float = field(default_factory=time.monotonic)


@dataclass(frozen=True)
class Disconnected:
    reason: str
    at: float = field(default_factory=time.monotonic)


@dataclass(frozen=True)
class Subscribed:
    topic: str
    granted: bool
    reason: str
    at: float = field(default_factory=time.monotonic)


@dataclass(frozen=True)
class Message:
    topic: str
    payload: Any  # decoded JSON, or None if the payload was not JSON
    size: int
    own: bool = False
    at: float = field(default_factory=time.monotonic)


Event = Connected | ConnectFailed | Disconnected | Subscribed | Message


class Link(Protocol):
    """What the watcher needs from the connection (a fake in tests)."""

    def subscribe(self, topic: str) -> bool: ...

    def publish(self, payload: dict[str, Any]) -> bool: ...


class HeaterLink(Link, Protocol):
    """What the cold pull needs on top."""

    def publish_and_wait(self, payload: dict[str, Any], timeout: float) -> bool: ...

    def set_fast_reconnect(self, fast: bool) -> None: ...

    def reconnect(self) -> None: ...


def insecure_tls_context() -> ssl.SSLContext:
    """The printer uses a self-signed certificate; there is no CA to check against."""
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return context


class PrinterClient:
    """One MQTT connection to the printer with its own client ID."""

    def __init__(self, cfg: Config, events: queue.Queue[Event | None]) -> None:
        self._cfg = cfg
        self._events = events
        self.client_id = CLIENT_ID_PREFIX + str(uuid.uuid4())
        self._pending_subs: dict[int, str] = {}
        self._early_acks: dict[int, tuple[bool, str]] = {}
        self._sent: deque[bytes] = deque(maxlen=32)
        self._lock = threading.Lock()

        client = mqtt.Client(
            callback_api_version=CallbackAPIVersion.VERSION2,
            client_id=self.client_id,
            protocol=mqtt.MQTTv311,
            clean_session=True,
        )
        client.username_pw_set(PRINTER_USERNAME, cfg.access_code)
        client.tls_set_context(insecure_tls_context())
        client.reconnect_delay_set(RECONNECT_MIN_SECONDS, RECONNECT_MAX_SECONDS)
        client.on_connect = self._on_connect
        client.on_connect_fail = self._on_connect_fail
        client.on_disconnect = self._on_disconnect
        client.on_subscribe = self._on_subscribe
        client.on_message = self._on_message
        self._client = client

    def start(self) -> None:
        _LOGGER.info(
            "Connecting to %s:%d as %s", self._cfg.printer_host, PRINTER_PORT, self.client_id
        )
        self._client.connect_async(self._cfg.printer_host, PRINTER_PORT, KEEPALIVE_SECONDS)
        self._client.loop_start()

    def stop(self) -> None:
        self._client.disconnect()
        self._client.loop_stop()

    def subscribe(self, topic: str) -> bool:
        # Never hold our lock while calling into paho; a SUBACK that arrives
        # before the mid is stored is parked in _early_acks instead.
        result, mid = self._client.subscribe(topic, qos=0)
        if result != mqtt.MQTT_ERR_SUCCESS or mid is None:
            _LOGGER.warning("Subscribe to %s failed locally: %s", topic, mqtt.error_string(result))
            return False
        with self._lock:
            early = self._early_acks.pop(mid, None)
            if early is None:
                self._pending_subs[mid] = topic
                return True
        self._events.put(Subscribed(topic, granted=early[0], reason=early[1]))
        return True

    def publish(self, payload: dict[str, Any]) -> bool:
        return self._publish(payload) is not None

    def publish_and_wait(self, payload: dict[str, Any], timeout: float) -> bool:
        """Publish and wait until it left the app (used right before the app ends)."""
        info = self._publish(payload)
        if info is None:
            return False
        try:
            info.wait_for_publish(timeout)
            return info.is_published() and info.rc == mqtt.MQTT_ERR_SUCCESS
        except (RuntimeError, ValueError) as err:
            _LOGGER.warning("Publish failed: %s", err)
            return False

    def set_fast_reconnect(self, fast: bool) -> None:
        if fast:
            delays = FAST_RECONNECT_MIN_SECONDS, FAST_RECONNECT_MAX_SECONDS
        else:
            delays = RECONNECT_MIN_SECONDS, RECONNECT_MAX_SECONDS
        self._client.reconnect_delay_set(*delays)

    def reconnect(self) -> None:
        """Drop a silent connection now; paho connects again on its own."""
        sock = self._client.socket()
        if isinstance(sock, socket.socket):
            with contextlib.suppress(OSError):
                # Not SSLSocket.shutdown: that changes the TLS state paho is using.
                socket.socket.shutdown(sock, socket.SHUT_RDWR)

    def _publish(self, payload: dict[str, Any]) -> mqtt.MQTTMessageInfo | None:
        data = json.dumps(payload, separators=(",", ":")).encode()
        with self._lock:
            self._sent.append(data)
        info = self._client.publish(self._cfg.request_topic, data, qos=0)
        if info.rc != mqtt.MQTT_ERR_SUCCESS:
            _LOGGER.warning("Publish failed: %s", mqtt.error_string(info.rc))
            return None
        return info

    # paho callbacks (network thread) -----------------------------------------

    def _on_connect(
        self,
        _client: mqtt.Client,
        _userdata: Any,
        _flags: Any,
        reason_code: Any,
        _properties: Any,
    ) -> None:
        if reason_code.is_failure:
            auth = reason_code.value in (0x86, 0x87)  # bad user name or password, not authorized
            self._events.put(ConnectFailed(str(reason_code), auth_error=auth))
            return
        self._events.put(Connected())

    def _on_connect_fail(self, _client: mqtt.Client, _userdata: Any) -> None:
        self._events.put(ConnectFailed("printer not reachable"))

    def _on_disconnect(
        self,
        _client: mqtt.Client,
        _userdata: Any,
        _flags: Any,
        reason_code: Any,
        _properties: Any,
    ) -> None:
        with self._lock:
            self._pending_subs.clear()
            self._early_acks.clear()
        self._events.put(Disconnected(str(reason_code)))

    def _on_subscribe(
        self,
        _client: mqtt.Client,
        _userdata: Any,
        mid: int,
        reason_codes: list[Any],
        _properties: Any,
    ) -> None:
        failed = [rc for rc in reason_codes if rc.is_failure]
        granted = bool(reason_codes) and not failed
        reason = str(failed[0]) if failed else str(reason_codes[0]) if reason_codes else "no reason"
        with self._lock:
            topic = self._pending_subs.pop(mid, None)
            if topic is None:
                self._early_acks[mid] = (granted, reason)
                return
        self._events.put(Subscribed(topic, granted=granted, reason=reason))

    def _on_message(self, _client: mqtt.Client, _userdata: Any, message: mqtt.MQTTMessage) -> None:
        raw = bytes(message.payload)
        own = False
        if message.topic == self._cfg.request_topic:
            with self._lock:
                if raw in self._sent:
                    self._sent.remove(raw)
                    own = True
        try:
            payload = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError):
            payload = None
        self._events.put(Message(message.topic, payload, len(raw), own=own))
