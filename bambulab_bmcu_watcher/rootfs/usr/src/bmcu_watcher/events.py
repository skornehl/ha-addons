"""What the watcher and the retry engine tell the outside world.

Kinds: connected, disconnected, request_topic, dispatch, error, retry, resend,
success, exhausted, aborted, developer_mode_required, mode, cloud_login, feed_reset,
feed_warning, runout, filament_short, load_retry, load_retry_exhausted, cold_pull,
cold_pull_alert.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol


class Reporter(Protocol):
    def emit(self, kind: str, data: Mapping[str, Any]) -> None: ...


class NullReporter:
    def emit(self, kind: str, data: Mapping[str, Any]) -> None:
        return None


class TeeReporter:
    """Hands every event to several reporters."""

    def __init__(self, *reporters: Reporter) -> None:
        self._reporters = reporters

    def emit(self, kind: str, data: Mapping[str, Any]) -> None:
        for reporter in self._reporters:
            reporter.emit(kind, data)


@dataclass(frozen=True)
class ModeCommand:
    """Mode change requested from Home Assistant (select entity)."""

    mode: str


@dataclass(frozen=True)
class EntityCommand:
    """A command for another entity (select, button, text) from Home Assistant."""

    key: str
    value: str


@dataclass
class RecordingReporter:
    """Keeps everything that was emitted (tests, debugging)."""

    events: list[tuple[str, dict[str, Any]]] = field(default_factory=list)

    def emit(self, kind: str, data: Mapping[str, Any]) -> None:
        self.events.append((kind, dict(data)))

    def kinds(self) -> list[str]:
        return [kind for kind, _ in self.events]
