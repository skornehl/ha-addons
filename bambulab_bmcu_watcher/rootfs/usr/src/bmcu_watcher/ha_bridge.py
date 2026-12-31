"""Home Assistant side: MQTT discovery entities, HA events and notifications.

Entities live on the HA broker (Mosquitto app) under their own device
"BMCU Helper (<serial>)" and unique_id prefix bambulab_bmcu_watcher_, never in
the bambu_lab namespace. Without a broker the app still fires events and
creates notifications.
"""

from __future__ import annotations

import contextlib
import json
import logging
import queue
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any, Protocol

import paho.mqtt.client as mqtt
from paho.mqtt.enums import CallbackAPIVersion

from . import __version__
from .events import EntityCommand, ModeCommand
from .store import Store
from .supervisor import MqttService

_LOGGER = logging.getLogger(__name__)

EVENT_PREFIX = "bambulab_bmcu_watcher_"
FIRED_EVENTS = frozenset(
    {
        "error",
        "retry",
        "success",
        "exhausted",
        "aborted",
        "cloud_login",
        "feed_warning",
        "runout",
        "filament_short",
        "load_retry",
        "load_retry_exhausted",
        "cold_pull",
    }
)
NOTIFY_EVENTS = frozenset({"exhausted", "developer_mode_required", "cold_pull_alert"})
STATUS_OPTIONS = ["disconnected", "watching", "retrying", "exhausted", "developer_mode_required"]
MODES = ["observe", "retry"]
DISCOVERY_PREFIX = "homeassistant"
STATS_KEY = "stats"
NOTIFICATION_ID = "bambulab_bmcu_watcher"
COLD_PULL_NOTIFICATION_ID = "bambulab_bmcu_watcher_cold_pull"
COLD_PULL_ALERTS = {
    "connection_lost": (
        "BMCU Helper: the nozzle may still be hot",
        "The app has no contact with the printer since a cold pull. The nozzle may still be hot: "
        "switch the heater off on the printer's display. The app switches it off itself once "
        "the printer answers again.",
    ),
    "not_off": (
        "BMCU Helper: heater not confirmed off",
        "The printer has not confirmed that the nozzle heater is off after a cold pull. "
        "Switch it off on the printer's display.",
    ),
    "print_started": (
        "BMCU Helper: print started during a cold pull",
        "A print was started before the cold pull was finished. The PTFE tube at the tool head "
        "is probably still off and the nozzle may be hot: stop the print on the printer, unless "
        "the tube is attached. The app sends nothing to this print and does not retry it.",
    ),
    "still_hot": (
        "BMCU Helper: the nozzle is still heated",
        "The nozzle still has the temperature of the cold pull, and the app must not switch it "
        "off because the printer reports a print. Stop the print and switch the heater off on "
        "the printer's display.",
    ),
    "off": (
        "BMCU Helper: the heater is off",
        "The printer confirms that the nozzle heater is off after the cold pull.",
    ),
    "restarted": (
        "BMCU Helper: cold pull stopped",
        "The app restarted during a cold pull and has switched the nozzle heater off. "
        "Put the PTFE tube and the cover back on.",
    ),
}


class Caller(Protocol):
    def submit(self, label: str, call: Callable[[], None]) -> None: ...


class CoreApi(Protocol):
    def fire_event(self, event_type: str, data: Mapping[str, Any]) -> None: ...

    def call_service(self, domain: str, service: str, data: Mapping[str, Any]) -> None: ...


class Publisher(Protocol):
    def publish(self, topic: str, payload: str, retain: bool = False) -> None: ...


class EntityProvider(Protocol):
    """More entities on the same device (component, key, config) and their states."""

    def entities(self) -> list[tuple[str, str, dict[str, Any]]]: ...

    def states(self) -> list[tuple[str, str]]: ...


class HaBridge:
    """Turns watcher/retry events into entity states, HA events and notifications."""

    def __init__(
        self,
        serial: str,
        mode: str,
        store: Store,
        *,
        core: CoreApi | None,
        caller: Caller | None,
        notify_service: str | None = None,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        self.serial = serial
        self.base = f"bambulab_bmcu_watcher/{serial}"
        self._store = store
        self._core = core
        self._caller = caller
        self._notify_service = notify_service
        self._wall = wall_clock
        self._lock = threading.Lock()
        self._publisher: Publisher | None = None
        self._providers: list[EntityProvider] = []
        self._retired: list[tuple[str, str]] = []
        stats = store.get(STATS_KEY) or {}
        self.state: dict[str, Any] = {
            "status": "disconnected",
            "retry_status": "watching",
            "connected": False,
            "request_topic": None,
            "mode": mode,
            "last_error": None,
            "last_error_attributes": {},
            "retries_total": int(stats.get("retries_total", 0)),
            "retries_success_total": int(stats.get("retries_success_total", 0)),
            "feed_dropouts": 0,
            "feed_dropouts_total": int(stats.get("feed_dropouts_total", 0)),
            "feed_attributes": {},
        }

    # wiring ---------------------------------------------------------------------

    def attach(self, publisher: Publisher | None) -> None:
        with self._lock:
            self._publisher = publisher

    def add_provider(self, provider: EntityProvider) -> None:
        self._providers.append(provider)

    def retire(self, component: str, key: str) -> None:
        """Remove an entity that an earlier start announced."""
        self._retired.append((component, key))

    def refresh(self, discovery: bool = False) -> None:
        """Publish again after a provider changed (discovery when select options changed)."""
        if discovery:
            self.publish_discovery()
        self.publish_states()

    # Reporter ---------------------------------------------------------------------

    def emit(self, kind: str, data: Mapping[str, Any]) -> None:
        with self._lock:
            changed = self._apply(kind, data)
        if changed:
            self.publish_states()
        if kind in FIRED_EVENTS:
            self._fire(kind, data)
        if kind in NOTIFY_EVENTS:
            self._notify(kind, data)

    def _apply(self, kind: str, data: Mapping[str, Any]) -> bool:
        state = self.state
        before = dict(state)
        if kind == "connected":
            state["connected"] = True
        elif kind == "disconnected":
            state["connected"] = False
        elif kind == "request_topic":
            state["request_topic"] = data.get("status") == "active"
        elif kind == "mode":
            state["mode"] = data.get("mode", state["mode"])
        elif kind == "error":
            state["last_error"] = data.get("code")
            state["last_error_attributes"] = {
                "time": datetime.fromtimestamp(self._wall(), tz=UTC).isoformat(timespec="seconds"),
                "job": data.get("job"),
                "print_error": data.get("print_error"),
                "attempt": data.get("attempt", 0),
            }
        elif kind == "retry":
            state["retry_status"] = "retrying"
            state["last_error_attributes"] = {
                **state["last_error_attributes"],
                "attempt": data.get("attempt"),
            }
        elif kind == "resend":
            state["retries_total"] += 1
            self._save_stats()
        elif kind == "success":
            state["retries_success_total"] += 1
            state["retry_status"] = "watching"
            self._save_stats()
        elif kind == "aborted":
            if state["retry_status"] == "retrying":
                state["retry_status"] = "watching"
        elif kind == "exhausted":
            state["retry_status"] = "exhausted"
        elif kind == "dispatch":
            if state["retry_status"] == "exhausted":
                state["retry_status"] = "watching"
        elif kind == "developer_mode_required":
            state["retry_status"] = "developer_mode_required"
        elif kind in {"feed_reset", "feed_warning", "runout"}:
            self._apply_feed(kind, data)
        # The retry outcome survives connection hiccups; only developer mode
        # trumps "disconnected", because it needs action at the printer.
        if state["retry_status"] == "developer_mode_required" or state["connected"]:
            state["status"] = state["retry_status"]
        else:
            state["status"] = "disconnected"
        return state != before

    def _apply_feed(self, kind: str, data: Mapping[str, Any]) -> None:
        state = self.state
        if kind == "feed_reset":
            state["feed_dropouts"] = 0
            state["feed_attributes"] = {"job": data.get("job")}
            return
        now = datetime.fromtimestamp(self._wall(), tz=UTC).isoformat(timespec="seconds")
        attributes = {**state["feed_attributes"], "job": data.get("job")}
        if kind == "feed_warning":
            state["feed_dropouts"] = int(data.get("dropouts") or 0)
            state["feed_dropouts_total"] += 1
            attributes.update(
                last_dropout=now,
                last_slot=data.get("slot"),
                last_duration_s=data.get("duration_s"),
                last_layer=data.get("layer"),
            )
            self._save_stats()
        else:
            attributes.update(
                runout=now,
                runout_slot=data.get("slot"),
                runout_slot_reports_spool=data.get("slot_reports_spool"),
            )
        state["feed_attributes"] = attributes

    def _save_stats(self) -> None:
        self._store.set(
            STATS_KEY,
            {
                "retries_total": self.state["retries_total"],
                "retries_success_total": self.state["retries_success_total"],
                "feed_dropouts_total": self.state["feed_dropouts_total"],
            },
        )

    # Home Assistant Core --------------------------------------------------------

    def _fire(self, kind: str, data: Mapping[str, Any]) -> None:
        core, caller = self._core, self._caller
        if core is None or caller is None:
            return
        event_type = EVENT_PREFIX + kind
        payload = {"serial": self.serial, **_plain(data)}
        caller.submit(event_type, lambda: core.fire_event(event_type, payload))

    def _notify(self, kind: str, data: Mapping[str, Any]) -> None:
        core, caller = self._core, self._caller
        if core is None or caller is None:
            return
        notification_id = NOTIFICATION_ID
        if kind == "cold_pull_alert":
            title, message = COLD_PULL_ALERTS[str(data["alert"])]
            notification_id = COLD_PULL_NOTIFICATION_ID
        elif kind == "exhausted":
            title = "BMCU Helper: retry gave up"
            message = (
                f"The automatic retry for '{data.get('job', '?')}' gave up: "
                f"{data.get('reason', 'unknown reason')}. Send the job again by hand if needed."
            )
        else:
            title = "BMCU Helper: developer mode needed"
            message = (
                "The printer rejected a command from the BMCU Helper. Retry mode needs "
                "developer mode on the printer (Settings, LAN only, Developer Mode). "
                "Restart the app after switching it on."
            )
        notification = {"title": title, "message": message, "notification_id": notification_id}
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

    # MQTT discovery -------------------------------------------------------------

    @property
    def _uid(self) -> str:
        return f"bambulab_bmcu_watcher_{self.serial}"

    def discovery_messages(self) -> list[tuple[str, dict[str, Any]]]:
        uid = self._uid
        device = {
            "identifiers": [uid],
            "name": f"BMCU Helper ({self.serial})",
            "manufacturer": "bambulab-bmcu-helper",
            "model": "Home Assistant app",
            "sw_version": __version__,
        }
        common = {
            "availability_topic": f"{self.base}/availability",
            "device": device,
            "origin": {
                "name": "Bambu Lab BMCU Helper",
                "sw_version": __version__,
                "support_url": "https://github.com/skornehl/ha-addons/tree/main/bambulab_bmcu_watcher",
            },
        }
        entities: list[tuple[str, str, dict[str, Any]]] = [
            (
                "sensor",
                "status",
                {
                    "name": "Status",
                    "state_topic": f"{self.base}/status",
                    "device_class": "enum",
                    "options": STATUS_OPTIONS,
                    "icon": "mdi:printer-3d-nozzle-alert",
                },
            ),
            (
                "sensor",
                "last_error",
                {
                    "name": "Last error",
                    "state_topic": f"{self.base}/last_error",
                    "json_attributes_topic": f"{self.base}/last_error/attributes",
                    "icon": "mdi:alert-circle-outline",
                },
            ),
            (
                "sensor",
                "retries_total",
                {
                    "name": "Retries",
                    "state_topic": f"{self.base}/retries_total",
                    "state_class": "total_increasing",
                    "icon": "mdi:restart",
                },
            ),
            (
                "sensor",
                "retries_success_total",
                {
                    "name": "Successful retries",
                    "state_topic": f"{self.base}/retries_success_total",
                    "state_class": "total_increasing",
                    "icon": "mdi:check-circle-outline",
                },
            ),
            (
                "sensor",
                "feed_dropouts",
                {
                    "name": "Feed dropouts",
                    "state_topic": f"{self.base}/feed_dropouts",
                    "json_attributes_topic": f"{self.base}/feed_dropouts/attributes",
                    "state_class": "measurement",
                    "icon": "mdi:tray-alert",
                },
            ),
            (
                "select",
                "mode",
                {
                    "name": "Mode",
                    "state_topic": f"{self.base}/mode",
                    "command_topic": f"{self.base}/mode/set",
                    "options": MODES,
                    "icon": "mdi:auto-fix",
                },
            ),
            (
                "binary_sensor",
                "request_topic_available",
                {
                    "name": "Request topic readable",
                    "state_topic": f"{self.base}/request_topic",
                    "entity_category": "diagnostic",
                },
            ),
            (
                "binary_sensor",
                "printer_connected",
                {
                    "name": "Printer connected",
                    "state_topic": f"{self.base}/connected",
                    "device_class": "connectivity",
                    "entity_category": "diagnostic",
                },
            ),
        ]
        for provider in self._providers:
            entities.extend(provider.entities())
        messages = []
        for component, key, config in entities:
            payload = {
                **common,
                **config,
                "unique_id": f"{uid}_{key}",
                "default_entity_id": f"{component}.bmcu_watcher_{key}",
            }
            messages.append((f"{DISCOVERY_PREFIX}/{component}/{uid}/{key}/config", payload))
        return messages

    def state_messages(self) -> list[tuple[str, str]]:
        with self._lock:
            state = dict(self.state)
        request_topic = state["request_topic"]
        extra = [message for provider in self._providers for message in provider.states()]
        return [
            (f"{self.base}/status", state["status"]),
            (f"{self.base}/last_error", state["last_error"] or "none"),
            (f"{self.base}/last_error/attributes", json.dumps(state["last_error_attributes"])),
            (f"{self.base}/retries_total", str(state["retries_total"])),
            (f"{self.base}/retries_success_total", str(state["retries_success_total"])),
            (f"{self.base}/feed_dropouts", str(state["feed_dropouts"])),
            (
                f"{self.base}/feed_dropouts/attributes",
                json.dumps({**state["feed_attributes"], "total": state["feed_dropouts_total"]}),
            ),
            (f"{self.base}/mode", state["mode"]),
            (f"{self.base}/connected", "ON" if state["connected"] else "OFF"),
            (f"{self.base}/request_topic", "ON" if request_topic else "OFF"),
            *extra,
        ]

    def publish_discovery(self) -> None:
        publisher = self._publisher
        if publisher is None:
            return
        for topic, payload in self.discovery_messages():
            publisher.publish(topic, json.dumps(payload), retain=True)
        for component, key in self._retired:
            topic = f"{DISCOVERY_PREFIX}/{component}/{self._uid}/{key}/config"
            publisher.publish(topic, "", retain=True)

    def publish_states(self) -> None:
        publisher = self._publisher
        if publisher is None:
            return
        for topic, payload in self.state_messages():
            publisher.publish(topic, payload, retain=True)


class HaMqtt:
    """Connection to the Home Assistant broker for discovery and the mode select."""

    def __init__(self, service: MqttService, bridge: HaBridge, events: queue.Queue[Any]) -> None:
        self._bridge = bridge
        self._events = events
        client = mqtt.Client(
            callback_api_version=CallbackAPIVersion.VERSION2,
            client_id=f"bambulab_bmcu_watcher_{uuid.uuid4().hex[:12]}",
            protocol=mqtt.MQTTv311,
        )
        if service.username:
            client.username_pw_set(service.username, service.password)
        if service.ssl:
            client.tls_set()
        client.will_set(f"{bridge.base}/availability", "offline", retain=True)
        client.reconnect_delay_set(5, 300)
        client.on_connect = self._on_connect
        client.on_message = self._on_message
        self._client = client
        self._service = service

    def start(self) -> None:
        _LOGGER.info("Connecting to the Home Assistant MQTT broker for entities")
        self._client.connect_async(self._service.host, self._service.port, 60)
        self._client.loop_start()

    def stop(self) -> None:
        info = self._client.publish(f"{self._bridge.base}/availability", "offline", retain=True)
        # A clean disconnect suppresses the will, so make sure this one goes out.
        # Not connected: nothing to wait for, the broker sends the will itself.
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
        client.subscribe(f"{self._bridge.base}/+/set")
        client.subscribe(f"{DISCOVERY_PREFIX}/status")
        self._announce()

    def _announce(self) -> None:
        self._bridge.publish_discovery()
        self._bridge.publish_states()
        self.publish(f"{self._bridge.base}/availability", "online", retain=True)

    def _on_message(self, _client: mqtt.Client, _userdata: Any, message: mqtt.MQTTMessage) -> None:
        payload = bytes(message.payload).decode(errors="replace").strip()
        if message.topic == f"{DISCOVERY_PREFIX}/status":
            if payload == "online":
                self._announce()  # Home Assistant restarted
        else:
            command = route(self._bridge.base, message.topic, payload)
            if command is not None:
                self._events.put(command)


def route(base: str, topic: str, payload: str) -> ModeCommand | EntityCommand | None:
    """Turn "<base>/<key>/set" into a command for the main loop."""
    prefix, suffix = f"{base}/", "/set"
    if not (topic.startswith(prefix) and topic.endswith(suffix)):
        return None
    key = topic[len(prefix) : -len(suffix)]
    if not key or "/" in key:
        return None
    if key == "mode":
        return ModeCommand(payload) if payload in MODES else None
    return EntityCommand(key, payload)


def _plain(data: Mapping[str, Any]) -> dict[str, Any]:
    """Keep only JSON-friendly values for HA events."""
    out: dict[str, Any] = {}
    for key, value in data.items():
        if isinstance(value, (str, int, float, bool)) or value is None:
            out[key] = value
    return out
