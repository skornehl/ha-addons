"""Small client for the Supervisor API (MQTT service, Core events and services).

Calls to Home Assistant Core go through a worker thread, so a slow or
restarting Core never blocks the main loop.
"""

from __future__ import annotations

import json
import logging
import os
import queue
import threading
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

_LOGGER = logging.getLogger(__name__)

SUPERVISOR_URL = "http://supervisor"
TIMEOUT_SECONDS = 10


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
        """Broker credentials of the MQTT app (Mosquitto), or None."""
        try:
            data = self._request("GET", "/services/mqtt")
        except (OSError, ValueError) as err:
            _LOGGER.info("No MQTT broker from the Supervisor (%s); entities are disabled", err)
            return None
        body = data.get("data") if isinstance(data, Mapping) else None
        if not isinstance(body, Mapping) or not body.get("host"):
            _LOGGER.info("No MQTT broker from the Supervisor; entities are disabled")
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

    def get_state(self, entity_id: str) -> Mapping[str, Any]:
        state = self._request("GET", f"/core/api/states/{quote(entity_id, safe='')}")
        return state if isinstance(state, Mapping) else {}

    def render_template(self, template: str, variables: Mapping[str, Any]) -> str:
        """The rendered text; Core answers with plain text, not JSON."""
        payload = {"template": template, "variables": dict(variables)}
        return self._send("POST", "/core/api/template", payload).decode()

    def _request(self, method: str, path: str, payload: Any = None) -> Any:
        raw = self._send(method, path, payload)
        return json.loads(raw) if raw else None

    def _send(self, method: str, path: str, payload: Any = None) -> bytes:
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
            return bytes(response.read())


class BackgroundCaller:
    """Runs Core API calls one after another in a daemon thread."""

    def __init__(self) -> None:
        self._queue: queue.Queue[Callable[[], None] | None] = queue.Queue()
        self._thread = threading.Thread(target=self._run, name="core-api", daemon=True)
        self._failed: set[str] = set()

    def start(self) -> None:
        self._thread.start()

    def stop(self, wait: float = 0.0) -> None:
        """End the worker; wait lets calls that are already queued go out."""
        self._queue.put(None)
        if wait > 0:
            self._thread.join(wait)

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
