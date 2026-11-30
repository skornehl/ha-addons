"""Find out whether the printer lets us read its request topic.

Reading device/<serial>/request is how the app sees the print job a slicer
sends. Some brokers refuse that subscription with a SUBACK error, others drop
the connection shortly after. Three outcomes, cached in /data/state.json:

- active:   SUBACK ok and the connection stayed up for PROBE_SECONDS
- rejected: SUBACK error, or DISABLE_AFTER disconnects within PROBE_SECONDS
            of the subscribe request (with or without a SUBACK)
- unknown:  not tried yet / still waiting
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Any

from .store import Store

_LOGGER = logging.getLogger(__name__)

STORE_KEY = "request_topic"
PROBE_SECONDS = 10.0
DISABLE_AFTER = 3
RECHECK_AFTER_SECONDS = 24 * 3600

ACTIVE = "active"
REJECTED = "rejected"
UNKNOWN = "unknown"


class RequestTopicProbe:
    def __init__(
        self,
        store: Store,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        self._store = store
        self._clock = clock
        self._wall = wall_clock
        cached: dict[str, Any] = store.get(STORE_KEY) or {}
        self.status: str = cached.get("status", UNKNOWN)
        self.reason: str = cached.get("reason", "")
        self._failures: int = int(cached.get("failures", 0))
        self._checked_at: float = float(cached.get("checked_at", 0.0))
        self._requested_at: float | None = None
        self._granted = False

    @property
    def should_subscribe(self) -> bool:
        """Checked on every (re)connect; a rejection is retried after a day."""
        if self.status == REJECTED and self._wall() - self._checked_at > RECHECK_AFTER_SECONDS:
            _LOGGER.info("Request topic was rejected over a day ago, trying again")
            self.status = UNKNOWN
            self._failures = 0
        return self.status != REJECTED

    @property
    def active(self) -> bool:
        return self.status == ACTIVE

    def requested(self) -> None:
        """The subscribe request went out; the probe window starts now."""
        self._requested_at = self._clock()
        self._granted = False

    def subscribed(self, granted: bool, reason: str) -> str | None:
        """SUBACK received. Returns a status change to report, if any."""
        if not granted:
            self._requested_at = None
            return self._set(REJECTED, f"subscription refused ({reason})")
        self._granted = True
        return None

    def tick(self) -> str | None:
        """Promote to active once the connection survived the probe window."""
        if self._requested_at is None or not self._granted:
            return None
        if self._clock() - self._requested_at < PROBE_SECONDS:
            return None
        self._requested_at = None
        self._failures = 0
        if self.status == ACTIVE:
            self._save()
            return None
        return self._set(ACTIVE, "subscription accepted")

    def disconnected(self) -> str | None:
        """Connection lost. Counts as a strike if it happened right after subscribing."""
        if self._requested_at is None:
            return None
        quick = self._clock() - self._requested_at < PROBE_SECONDS
        self._requested_at = None
        self._granted = False
        if not quick:
            return None
        self._failures += 1
        if self._failures >= DISABLE_AFTER:
            return self._set(
                REJECTED, f"printer closed the connection {self._failures}x right after subscribing"
            )
        self._save()
        return None

    def _set(self, status: str, reason: str) -> str | None:
        changed = status != self.status
        self.status = status
        self.reason = reason
        self._checked_at = self._wall()
        self._save()
        return status if changed else None

    def _save(self) -> None:
        self._store.set(
            STORE_KEY,
            {
                "status": self.status,
                "reason": self.reason,
                "failures": self._failures,
                "checked_at": self._checked_at,
            },
        )
