"""Diagnostic JSONL files in /data/diagnostics (one file per UTC day).

Events are always written. Raw MQTT messages are kept in a small ring buffer
and only written around interesting moments (a print job sent, a print error),
so the files stay small while a print runs for hours.
"""

from __future__ import annotations

import json
import logging
import time
from collections import deque
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .redact import Redactor

_LOGGER = logging.getLogger(__name__)

DEFAULT_DIRECTORY = Path("/data/diagnostics")
RETENTION_DAYS = 7
MAX_FILE_BYTES = 10 * 1024 * 1024
RING_SIZE = 60
CAPTURE_SECONDS = 120.0


class Diagnostics:
    def __init__(
        self,
        redactor: Redactor,
        directory: Path = DEFAULT_DIRECTORY,
        retention_days: int = RETENTION_DAYS,
        max_file_bytes: int = MAX_FILE_BYTES,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._redactor = redactor
        self._directory = directory
        self._retention_days = retention_days
        self._max_file_bytes = max_file_bytes
        self._clock = clock
        self._ring: deque[dict[str, Any]] = deque(maxlen=RING_SIZE)
        self._capture_until = 0.0
        self._full_warned_for: str | None = None
        self._write_failed = False

    @property
    def directory(self) -> Path:
        return self._directory

    def event(self, kind: str, **fields: Any) -> None:
        """Write one event record (always kept)."""
        self._write({"kind": kind, **fields}, essential=True)

    def message(self, topic: str, payload: Any) -> None:
        """Remember a raw message; write it if a capture window is open."""
        record = {"kind": "msg", "topic": topic, "payload": payload, "ts": self._timestamp()}
        if self._clock() < self._capture_until:
            self._write(record, essential=False)
        else:
            self._ring.append(record)

    def capture(self, reason: str, seconds: float = CAPTURE_SECONDS) -> None:
        """Write the buffered messages and keep writing new ones for a while."""
        now = self._clock()
        if now >= self._capture_until:
            buffered = list(self._ring)
            self._ring.clear()
            self._write({"kind": "capture_start", "reason": reason}, essential=True)
            for record in buffered:
                self._write(record, essential=False)
        self._capture_until = max(self._capture_until, now + seconds)

    def prune(self) -> None:
        """Delete files older than the retention period."""
        if not self._directory.is_dir():
            return
        cutoff = (self._now() - timedelta(days=self._retention_days)).date()
        for path in self._directory.glob("*.jsonl"):
            try:
                day = datetime.strptime(path.stem, "%Y-%m-%d").replace(tzinfo=UTC).date()
            except ValueError:
                continue
            if day < cutoff:
                try:
                    path.unlink()
                except OSError as err:
                    _LOGGER.warning("Cannot delete old diagnostics file %s: %s", path.name, err)

    def _now(self) -> datetime:
        return datetime.fromtimestamp(self._clock(), tz=UTC)

    def _timestamp(self) -> str:
        return self._now().isoformat(timespec="milliseconds")

    def _write(self, record: dict[str, Any], essential: bool) -> None:
        record.setdefault("ts", self._timestamp())
        name = f"{self._now():%Y-%m-%d}.jsonl"
        path = self._directory / name
        line = json.dumps(self._redactor.payload(record), separators=(",", ":"), default=str)
        try:
            self._directory.mkdir(parents=True, exist_ok=True)
            size = path.stat().st_size if path.exists() else 0
            if not essential and size + len(line) > self._max_file_bytes:
                if self._full_warned_for != name:
                    self._full_warned_for = name
                    _LOGGER.warning("Diagnostics file %s is full, raw messages are skipped", name)
                return
            with path.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
            self._write_failed = False
        except OSError as err:
            if not self._write_failed:
                _LOGGER.warning("Cannot write diagnostics to %s: %s", path, err)
            self._write_failed = True
