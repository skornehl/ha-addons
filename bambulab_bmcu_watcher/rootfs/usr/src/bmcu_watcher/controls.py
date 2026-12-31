"""Home Assistant controls for the retry and the AMS options of the printer.

- numbers: max retries, wait before a resend, filament load retries
- buttons: send the last job again, stop a running retry
- sensor: the last job and whether it can be sent again
- switches: AMS filament backup and filament tangle detection, read from the
  printer's home_flag and set with print_option (only shown once the printer
  reported them; tangle detection only when the printer supports it)

Values chosen here are kept across restarts until the matching app option
changes, like the mode select.
"""

from __future__ import annotations

import itertools
import json
import logging
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, Protocol

from .config import DEFAULT_WAIT_SECONDS, MAX_WAIT_SECONDS, MIN_WAIT_SECONDS
from .load_retry import MAX_TRIES, LoadRetry
from .printer_mqtt import Link
from .retry import RetryEngine
from .state import (
    FLAG_AMS_BACKUP,
    FLAG_TANGLE_ON,
    FLAG_TANGLE_SUPPORTED,
    Snapshot,
    flag,
    home_flag,
)
from .store import Store

_LOGGER = logging.getLogger(__name__)

SETTINGS_KEY = "settings"
PRESS = "PRESS"
SEQUENCE_IDS = range(60_000, 70_000)
MAX_RETRIES_RANGE = (1, 10)
COUNTDOWN_RANGE = (MIN_WAIT_SECONDS, MAX_WAIT_SECONDS)

Entity = tuple[str, str, dict[str, Any]]


class PrinterView(Protocol):
    """What the controls need from the watcher."""

    @property
    def connected(self) -> bool: ...

    @property
    def last_snapshot(self) -> Snapshot | None: ...

    def printer_data(self) -> dict[str, Any]: ...


class Controls:
    def __init__(
        self,
        base: str,
        retry: RetryEngine,
        load_retry: LoadRetry,
        printer: PrinterView,
        *,
        link: Link,
        store: Store,
        options: dict[str, int] | None = None,
        publish: Callable[[bool], None],
        hold: Callable[[], str | None] = lambda: None,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        self._base = base
        self._retry = retry
        self._load = load_retry
        self._printer = printer
        self._link = link
        self._store = store
        # App options (or defaults) the values from Home Assistant are tied to.
        self._options = {
            "max_retries": 5,
            "retry_countdown": DEFAULT_WAIT_SECONDS,
            "load_retries": 0,
            **(options or {}),
        }
        self._publish = publish
        self._hold = hold
        self._clock = clock
        self._wall = wall_clock
        self._seq = itertools.cycle(SEQUENCE_IDS)
        self.last_result = "nothing sent yet"
        self._entity_view: tuple[str, ...] = ()
        self._state_view: tuple[Any, ...] = ()

        retry.set_max_retries(self._resolve("max_retries", MAX_RETRIES_RANGE))
        retry.set_countdown(self._resolve("retry_countdown", COUNTDOWN_RANGE))
        load_retry.max_tries = self._resolve("load_retries", (0, MAX_TRIES))

    # settings ------------------------------------------------------------------------

    def _resolve(self, key: str, bounds: tuple[int, int]) -> int:
        """A value set in Home Assistant wins until the app option changes."""
        option = _clamp(self._options[key], bounds)
        saved = (self._store.get(SETTINGS_KEY) or {}).get(key) or {}
        if saved.get("option") == option and isinstance(saved.get("value"), int):
            return _clamp(saved["value"], bounds)
        return option

    def _save(self, key: str, value: int) -> None:
        settings = dict(self._store.get(SETTINGS_KEY) or {})
        settings[key] = {"value": value, "option": self._options[key]}
        self._store.set(SETTINGS_KEY, settings)

    # commands from Home Assistant -------------------------------------------------------

    def handle(self, key: str, value: str) -> bool:
        """Handle a command for one of these entities; False when the key is not ours."""
        if key == "max_retries":
            number = _number(value, MAX_RETRIES_RANGE)
            if number is not None:
                self._retry.set_max_retries(number)
                self._save(key, number)
                _LOGGER.info("Max retries set to %d in Home Assistant", number)
        elif key == "retry_countdown":
            number = _number(value, COUNTDOWN_RANGE)
            if number is not None:
                self._retry.set_countdown(number)
                self._save(key, number)
                _LOGGER.info("Wait before a resend set to %d s in Home Assistant", number)
        elif key == "load_retries":
            number = _number(value, (0, MAX_TRIES))
            if number is not None:
                self._load.max_tries = number
                self._save(key, number)
                _LOGGER.info("Filament load retries set to %d in Home Assistant", number)
        elif key == "resend_job":
            if value == PRESS:
                self._resend()
        elif key == "abort_retry":
            if value == PRESS:
                reason = self._retry.abort()
                self.last_result = "retry stopped" if reason is None else f"not stopped: {reason}"
        elif key in ("ams_backup", "tangle_detect"):
            self._switch(key, value)
        else:
            return False
        self.refresh(force=True)
        return True

    def _resend(self) -> None:
        dispatch = self._retry.dispatch
        reason = self._retry.resend_now(self._printer.last_snapshot, self._printer.connected)
        if reason is None and dispatch is not None:
            self.last_result = f"sending '{dispatch.name}' again"
        else:
            self.last_result = f"not sent: {reason}"

    def _switch(self, key: str, value: str) -> None:
        if value not in ("ON", "OFF"):
            return
        reason = self._command_blocker()
        option = "auto_switch_filament" if key == "ams_backup" else "filament_tangle_detect"
        if reason is not None:
            _LOGGER.warning("Not changing %s: %s", option, reason)
            self.last_result = f"{option} not changed: {reason}"
            return
        payload = {
            "print": {
                "sequence_id": str(next(self._seq)),
                "command": "print_option",
                option: value == "ON",
            }
        }
        if not self._link.publish(payload):
            self.last_result = f"{option} not changed: could not send"
            return
        self._retry.command_sent()
        self.last_result = f"{option} set to {value.lower()}"
        _LOGGER.info("Set %s to %s", option, value.lower())

    def _command_blocker(self) -> str | None:
        if not self._printer.connected:
            return "the printer is not connected"
        if self._retry.developer_mode_required:
            return "developer mode is off on the printer"
        return self._hold()

    # entities -------------------------------------------------------------------------

    def _flags(self) -> int | None:
        return home_flag(self._printer.printer_data())

    def entities(self) -> list[Entity]:
        base = self._base
        entities: list[Entity] = [
            _number_entity(
                base, "max_retries", "Max retries", MAX_RETRIES_RANGE, icon="mdi:restart"
            ),
            _number_entity(
                base,
                "retry_countdown",
                "Wait before resend",
                COUNTDOWN_RANGE,
                icon="mdi:timer-sand",
                unit="s",
            ),
            _number_entity(
                base,
                "load_retries",
                "Filament load retries",
                (0, MAX_TRIES),
                icon="mdi:tray-arrow-up",
            ),
            _button_entity(base, "resend_job", "Send last job again", "mdi:send"),
            _button_entity(base, "abort_retry", "Stop retry", "mdi:stop-circle-outline"),
            (
                "sensor",
                "last_job",
                {
                    "name": "Last job",
                    "state_topic": f"{base}/last_job",
                    "json_attributes_topic": f"{base}/last_job/attributes",
                    "icon": "mdi:file-send-outline",
                },
            ),
        ]
        flags = self._flags()
        if flags is not None:
            entities.append(
                _switch_entity(base, "ams_backup", "AMS filament backup", "mdi:swap-horizontal")
            )
            if flag(flags, FLAG_TANGLE_SUPPORTED):
                entities.append(
                    _switch_entity(
                        base, "tangle_detect", "Filament tangle detection", "mdi:vector-polyline"
                    )
                )
        return entities

    def states(self) -> list[tuple[str, str]]:
        base = self._base
        dispatch = self._retry.dispatch
        blocker = self._retry.manual_blocker(self._printer.last_snapshot, self._printer.connected)
        attributes: dict[str, Any] = {
            "can_send_again": blocker is None,
            "why_not": blocker,
            "last_result": self.last_result,
        }
        if dispatch is not None:
            age = self._clock() - dispatch.seen_at
            seen = datetime.fromtimestamp(self._wall() - age, tz=UTC)
            attributes.update(
                seen=seen.isoformat(timespec="seconds"),
                file=dispatch.body.get("param"),
                source=dispatch.source,
            )
        states = [
            (f"{base}/max_retries", str(self._retry.max_retries)),
            (f"{base}/retry_countdown", str(round(self._retry.countdown_seconds))),
            (f"{base}/load_retries", str(self._load.max_tries)),
            (f"{base}/last_job", dispatch.name if dispatch is not None else "none"),
            (f"{base}/last_job/attributes", json.dumps(attributes)),
        ]
        flags = self._flags()
        if flags is not None:
            states.append((f"{base}/ams_backup", _on_off(flag(flags, FLAG_AMS_BACKUP))))
            if flag(flags, FLAG_TANGLE_SUPPORTED):
                states.append((f"{base}/tangle_detect", _on_off(flag(flags, FLAG_TANGLE_ON))))
        return states

    def refresh(self, force: bool = False) -> None:
        """Publish again when entities or states changed (called every tick)."""
        entity_view = tuple(key for _, key, _ in self.entities())
        discovery = entity_view != self._entity_view
        self._entity_view = entity_view
        state_view = tuple(self.states())
        if not (force or discovery or state_view != self._state_view):
            return
        self._state_view = state_view
        self._publish(discovery)


def _clamp(value: int, bounds: tuple[int, int]) -> int:
    return max(bounds[0], min(bounds[1], value))


def _number(value: str, bounds: tuple[int, int]) -> int | None:
    try:
        number = round(float(value))
    except ValueError:
        return None
    return _clamp(number, bounds)


def _on_off(value: bool) -> str:
    return "ON" if value else "OFF"


def _number_entity(
    base: str, key: str, name: str, bounds: tuple[int, int], *, icon: str, unit: str | None = None
) -> Entity:
    config: dict[str, Any] = {
        "name": name,
        "state_topic": f"{base}/{key}",
        "command_topic": f"{base}/{key}/set",
        "min": bounds[0],
        "max": bounds[1],
        "step": 1,
        "mode": "box",
        "entity_category": "config",
        "icon": icon,
    }
    if unit:
        config["unit_of_measurement"] = unit
    return ("number", key, config)


def _button_entity(base: str, key: str, name: str, icon: str) -> Entity:
    return (
        "button",
        key,
        {
            "name": name,
            "command_topic": f"{base}/{key}/set",
            "payload_press": PRESS,
            "icon": icon,
        },
    )


def _switch_entity(base: str, key: str, name: str, icon: str) -> Entity:
    return (
        "switch",
        key,
        {
            "name": name,
            "state_topic": f"{base}/{key}",
            "command_topic": f"{base}/{key}/set",
            "payload_on": "ON",
            "payload_off": "OFF",
            "entity_category": "config",
            "icon": icon,
        },
    )
