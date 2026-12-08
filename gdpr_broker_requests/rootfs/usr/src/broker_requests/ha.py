"""Home Assistant side: MQTT discovery sensors, events and notifications.

Sensors live on the HA broker (Mosquitto app) under the device "GDPR Broker
Requests": totals, and per person (by the person's chosen id) open, overdue,
action needed and done. Without a broker the app still fires events and
creates notifications through the Supervisor. Events, topics and entity IDs
carry person ids, broker names, request kinds and references, never names or
other personal data.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import queue
import threading
import urllib.request
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

import paho.mqtt.client as mqtt
from paho.mqtt.enums import CallbackAPIVersion

from . import __version__
from .directory import name_key
from .tracker import Summary

_LOGGER = logging.getLogger(__name__)

SUPERVISOR_URL = "http://supervisor"
TIMEOUT_SECONDS = 10
SLUG = "gdpr_broker_requests"
EVENT_PREFIX = SLUG + "_"
BASE_TOPIC = SLUG
DISCOVERY_PREFIX = "homeassistant"
NOTIFICATION_PREFIX = SLUG + "_"
COUNTERS = (
    ("open", "Open requests", "mdi:email-fast-outline"),
    ("overdue", "Overdue requests", "mdi:email-alert-outline"),
    ("action_needed", "Requests needing action", "mdi:account-alert-outline"),
    ("done", "Done requests", "mdi:email-check-outline"),
)


@dataclass(frozen=True)
class MqttService:
    host: str
    port: int
    username: str | None
    password: str | None
    ssl: bool


class SupervisorApi:
    def __init__(self, token: str | None = None, base_url: str = SUPERVISOR_URL) -> None:
        self._token = token if token is not None else os.environ.get("SUPERVISOR_TOKEN", "")
        self._base = base_url

    @property
    def available(self) -> bool:
        return bool(self._token)

    def mqtt_service(self) -> MqttService | None:
        try:
            data = self._request("GET", "/services/mqtt")
        except (OSError, ValueError) as err:
            _LOGGER.info("No MQTT broker from the Supervisor (%s); sensors are disabled", err)
            return None
        body = data.get("data") if isinstance(data, Mapping) else None
        if not isinstance(body, Mapping) or not body.get("host"):
            _LOGGER.info("No MQTT broker from the Supervisor; sensors are disabled")
            return None
        return MqttService(
            host=str(body["host"]),
            port=int(body.get("port") or 1883),
            username=body.get("username"),
            password=body.get("password"),
            ssl=bool(body.get("ssl")),
        )

    def fire_event(self, event_type: str, data: Mapping[str, Any]) -> None:
        self._request("POST", f"/core/api/events/{event_type}", dict(data))

    def call_service(self, domain: str, service: str, data: Mapping[str, Any]) -> None:
        self._request("POST", f"/core/api/services/{domain}/{service}", dict(data))

    def _request(self, method: str, path: str, payload: Any = None) -> Any:
        body = None if payload is None else json.dumps(payload).encode()
        request = urllib.request.Request(  # noqa: S310 - fixed http://supervisor URL
            self._base + path,
            data=body,
            method=method,
            headers={
                "Authorization": f"Bearer {self._token}",
                "Content-Type": "application/json",
            },
        )
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:  # noqa: S310
            raw = response.read()
        return json.loads(raw) if raw else None


class BackgroundCaller:
    """Runs Core API calls one after another in a daemon thread."""

    def __init__(self) -> None:
        self._queue: queue.Queue[Callable[[], None] | None] = queue.Queue()
        self._thread = threading.Thread(target=self._run, name="core-api", daemon=True)
        self._failed: set[str] = set()

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._queue.put(None)

    def join(self, timeout: float) -> None:
        """Wait for the calls still queued (before the store closes)."""
        self._thread.join(timeout)

    def submit(self, label: str, call: Callable[[], None]) -> None:
        def wrapped() -> None:
            try:
                call()
                self._failed.discard(label)
            except Exception as err:  # one bad call must not stop the worker
                if label not in self._failed:
                    _LOGGER.warning("Home Assistant call '%s' failed: %s", label, err)
                self._failed.add(label)

        self._queue.put(wrapped)

    def _run(self) -> None:
        while True:
            job = self._queue.get()
            if job is None:
                return
            job()


class Caller(Protocol):
    def submit(self, label: str, call: Callable[[], None]) -> None: ...


class CoreApi(Protocol):
    def fire_event(self, event_type: str, data: Mapping[str, Any]) -> None: ...

    def call_service(self, domain: str, service: str, data: Mapping[str, Any]) -> None: ...


class Publisher(Protocol):
    def publish(self, topic: str, payload: str, retain: bool = False) -> None: ...


class HaBridge:
    """Reporter for the tracker: HA events, notifications and sensor states."""

    def __init__(
        self,
        summary: Callable[[str | None], Summary],
        mode: str,
        *,
        core: CoreApi | None,
        caller: Caller | None,
        notify_service: str | None = None,
        persons: Sequence[str] = (),
        retired: Sequence[str] = (),
        retired_gone: Callable[[], None] | None = None,
    ) -> None:
        self._summary = summary
        self._mode = mode
        self._persons = tuple(persons)
        self._retired = tuple(retired)  # persons removed from the options: sensors go
        self._retired_gone = retired_gone  # called once their sensors are deleted
        self._core = core
        self._caller = caller
        self._notify_service = notify_service
        self._publisher: Publisher | None = None
        self._listeners: list[Callable[[], None]] = []

    def attach(self, publisher: Publisher | None) -> None:
        self._publisher = publisher

    def add_listener(self, listener: Callable[[], None]) -> None:
        """Called after each change, like the sensors (e.g. the to-do list)."""
        self._listeners.append(listener)

    # Reporter ---------------------------------------------------------------------

    def event(self, kind: str, data: Mapping[str, Any]) -> None:
        core, caller = self._core, self._caller
        if core is None or caller is None:
            return
        event_type = EVENT_PREFIX + kind
        payload = _plain(data)
        caller.submit(event_type, lambda: core.fire_event(event_type, payload))

    def notify(self, key: str, title: str, message: str) -> None:
        core, caller = self._core, self._caller
        if core is None or caller is None:
            return
        notification = {
            "title": title,
            "message": message,
            "notification_id": NOTIFICATION_PREFIX + key,
        }
        caller.submit(
            "persistent_notification",
            lambda: core.call_service("persistent_notification", "create", notification),
        )
        if self._notify_service:
            domain, _, service = self._notify_service.partition(".")
            caller.submit(
                self._notify_service,
                lambda: core.call_service(domain, service, {"title": title, "message": message}),
            )

    def dismiss(self, key: str) -> None:
        core, caller = self._core, self._caller
        if core is None or caller is None:
            return
        data = {"notification_id": NOTIFICATION_PREFIX + key}
        caller.submit(
            "persistent_notification",
            lambda: core.call_service("persistent_notification", "dismiss", data),
        )

    def changed(self) -> None:
        self.publish_states()
        for listener in self._listeners:
            listener()

    # MQTT discovery ---------------------------------------------------------------

    def discovery_messages(self) -> list[tuple[str, dict[str, Any]]]:
        uid = SLUG
        device = {
            "identifiers": [uid],
            "name": "GDPR Broker Requests",
            "manufacturer": "ha-addons",
            "model": "Home Assistant app",
            "sw_version": __version__,
        }
        common = {
            "availability_topic": f"{BASE_TOPIC}/availability",
            "device": device,
            "origin": {
                "name": "GDPR Broker Requests",
                "sw_version": __version__,
                "support_url": "https://github.com/skornehl/ha-addons/tree/main/gdpr_broker_requests",
            },
        }
        entities: list[tuple[str, str, dict[str, Any]]] = [
            (
                "sensor",
                key,
                {
                    "name": name,
                    "state_topic": f"{BASE_TOPIC}/{key}",
                    "json_attributes_topic": f"{BASE_TOPIC}/{key}/attributes",
                    "state_class": "measurement",
                    "icon": icon,
                },
            )
            for key, name, icon in COUNTERS
        ]
        for person in self._persons:
            entities.extend(
                (
                    "sensor",
                    f"{person}_{key}",
                    {
                        "name": f"{name} {person}",
                        "state_topic": f"{BASE_TOPIC}/{person}/{key}",
                        "json_attributes_topic": f"{BASE_TOPIC}/{person}/{key}/attributes",
                        "state_class": "measurement",
                        "icon": icon,
                    },
                )
                for key, name, icon in COUNTERS
            )
        entities.append(
            (
                "sensor",
                "next_deadline",
                {
                    "name": "Next deadline",
                    "state_topic": f"{BASE_TOPIC}/next_deadline",
                    "json_attributes_topic": f"{BASE_TOPIC}/next_deadline/attributes",
                    "device_class": "date",
                    "icon": "mdi:calendar-clock",
                },
            )
        )
        entities.append(
            (
                "sensor",
                "mode",
                {
                    "name": "Mode",
                    "state_topic": f"{BASE_TOPIC}/mode",
                    "device_class": "enum",
                    "options": ["dry_run", "send"],
                    "entity_category": "diagnostic",
                    "icon": "mdi:send-lock-outline",
                },
            )
        )
        messages = []
        for component, key, config in entities:
            payload = {
                **common,
                **config,
                "unique_id": f"{uid}_{key}",
                "default_entity_id": f"{component}.{SLUG}_{key}",
            }
            messages.append((f"{DISCOVERY_PREFIX}/{component}/{uid}/{key}/config", payload))
        return messages

    def retired_messages(self) -> list[str]:
        """Topics of removed persons: an empty retained payload deletes the sensor
        (discovery) and the retained states."""
        return [
            topic
            for person in self._retired
            for key, _name, _icon in COUNTERS
            for topic in (
                f"{DISCOVERY_PREFIX}/sensor/{SLUG}/{person}_{key}/config",
                f"{BASE_TOPIC}/{person}/{key}",
                f"{BASE_TOPIC}/{person}/{key}/attributes",
            )
        ]

    def state_messages(self) -> list[tuple[str, str]]:
        summary = self._summary(None)
        messages = _counter_messages(BASE_TOPIC, summary)
        for person in self._persons:
            messages.extend(_counter_messages(f"{BASE_TOPIC}/{person}", self._summary(person)))
        return [
            *messages,
            (
                f"{BASE_TOPIC}/next_deadline",
                summary.next_deadline.isoformat() if summary.next_deadline else "None",
            ),
            (
                f"{BASE_TOPIC}/next_deadline/attributes",
                json.dumps({"request": summary.next_deadline_broker}),
            ),
            (f"{BASE_TOPIC}/mode", self._mode),
        ]

    def publish_discovery(self) -> None:
        publisher = self._publisher
        if publisher is None:
            return
        for topic in self.retired_messages():
            publisher.publish(topic, "", retain=True)
        if self._retired and self._retired_gone is not None:
            self._retired_gone()
        for topic, payload in self.discovery_messages():
            publisher.publish(topic, json.dumps(payload), retain=True)

    def publish_states(self) -> None:
        publisher = self._publisher
        if publisher is None:
            return
        try:
            messages = self.state_messages()
        except Exception as err:  # a state glitch must not break the caller
            _LOGGER.warning("Cannot build the sensor states: %s", err)
            return
        for topic, payload in messages:
            publisher.publish(topic, payload, retain=True)


class HaMqtt:
    """Connection to the Home Assistant broker for the discovery sensors."""

    def __init__(self, service: MqttService, bridge: HaBridge) -> None:
        self._bridge = bridge
        client = mqtt.Client(
            callback_api_version=CallbackAPIVersion.VERSION2,
            client_id=f"{SLUG}_{uuid.uuid4().hex[:12]}",
            protocol=mqtt.MQTTv311,
        )
        if service.username:
            client.username_pw_set(service.username, service.password)
        if service.ssl:
            client.tls_set()
        client.will_set(f"{BASE_TOPIC}/availability", "offline", retain=True)
        client.reconnect_delay_set(5, 300)
        client.on_connect = self._on_connect
        client.on_message = self._on_message
        self._client = client
        self._service = service

    def start(self) -> None:
        _LOGGER.info("Connecting to the Home Assistant MQTT broker for sensors")
        self._client.connect_async(self._service.host, self._service.port, 60)
        self._client.loop_start()

    def stop(self) -> None:
        info = self._client.publish(f"{BASE_TOPIC}/availability", "offline", retain=True)
        with contextlib.suppress(RuntimeError, ValueError):
            info.wait_for_publish(timeout=2)
        self._client.disconnect()
        self._client.loop_stop()

    def publish(self, topic: str, payload: str, retain: bool = False) -> None:
        self._client.publish(topic, payload, qos=0, retain=retain)

    def _on_connect(
        self, client: mqtt.Client, _userdata: Any, _flags: Any, reason_code: Any, _props: Any
    ) -> None:
        if reason_code.is_failure:
            _LOGGER.warning("Home Assistant MQTT broker refused the connection: %s", reason_code)
            return
        client.subscribe(f"{DISCOVERY_PREFIX}/status")
        self._announce()

    def _announce(self) -> None:
        self._bridge.publish_discovery()
        self._bridge.publish_states()
        self.publish(f"{BASE_TOPIC}/availability", "online", retain=True)

    def _on_message(self, _client: mqtt.Client, _userdata: Any, message: mqtt.MQTTMessage) -> None:
        payload = bytes(message.payload).decode(errors="replace").strip()
        if message.topic == f"{DISCOVERY_PREFIX}/status" and payload == "online":
            self._announce()  # Home Assistant restarted


def _counter_messages(base: str, summary: Summary) -> list[tuple[str, str]]:
    by_status = summary.by_status
    open_names = [
        name
        for status in ("sent", "reply_received", "action_needed", "overdue")
        for name in by_status.get(status, [])
    ]
    return [
        (f"{base}/open", str(summary.open)),
        (f"{base}/open/attributes", json.dumps({"requests": sorted(open_names, key=name_key)})),
        (f"{base}/overdue", str(summary.overdue)),
        (f"{base}/overdue/attributes", json.dumps({"requests": by_status.get("overdue", [])})),
        (f"{base}/action_needed", str(summary.action_needed)),
        (
            f"{base}/action_needed/attributes",
            json.dumps({"requests": by_status.get("action_needed", [])}),
        ),
        (f"{base}/done", str(summary.done)),
        (f"{base}/done/attributes", json.dumps({"requests": by_status.get("done", [])})),
    ]


def _plain(data: Mapping[str, Any]) -> dict[str, Any]:
    """Keep only JSON-friendly values for HA events."""
    out: dict[str, Any] = {}
    for key, value in data.items():
        if isinstance(value, (str, int, float, bool)) or value is None:
            out[key] = value
    return out
