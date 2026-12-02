"""Retry a failed filament load, like the "Retry" button on the printer.

When the AMS cannot load filament (assist motor overloaded, filament not fed
out or not into the extruder) the printer stops and offers "Retry", which sends
ams_control "resume". With load retries above 0 the app does that for you, a
few seconds after the error appears and at most that many times per print.
Off by default: pushing again against a real jam can grind the filament.
"""

from __future__ import annotations

import itertools
import logging
import time
from collections.abc import Callable

from . import codes
from .diagnostics import Diagnostics
from .events import NullReporter, Reporter
from .printer_mqtt import Link
from .state import Snapshot

_LOGGER = logging.getLogger(__name__)

# Low 16 bits of the AMS print errors 0x07UU8005 (feed out failed),
# 0x07UU8006 (not fed into the extruder) and 0x07UU8010 (assist motor overloaded).
LOAD_ERRORS = frozenset({0x8005, 0x8006, 0x8010})
_AMS_PATH_MODULE = 0x07
DELAY_SECONDS = 5.0
# A "resume" that did not clear the error within this time counts as failed.
STILL_FAILING_SECONDS = 60.0
MAX_TRIES = 5
SEQUENCE_IDS = range(50_000, 60_000)


def is_load_error(print_error: int) -> bool:
    return (print_error >> 24) & 0xFF == _AMS_PATH_MODULE and print_error & 0xFFFF in LOAD_ERRORS


class LoadRetry:
    def __init__(
        self,
        link: Link,
        diagnostics: Diagnostics,
        *,
        can_send: Callable[[], str | None],
        on_sent: Callable[[], None] = lambda: None,
        reporter: Reporter | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._link = link
        self._diag = diagnostics
        self._can_send = can_send
        self._on_sent = on_sent
        self._reporter: Reporter = reporter or NullReporter()
        self._clock = clock
        self._seq = itertools.cycle(SEQUENCE_IDS)
        self.max_tries = 0
        self.tries = 0
        self._job: str | None = None
        self._gcode_state: str | None = None
        self._error = 0
        self._due: float | None = None
        self._sent_at: float | None = None
        self._gave_up = False

    def tick(self, snap: Snapshot | None) -> None:
        if snap is None:
            return
        now = self._clock()
        self._follow_job(snap)
        error = snap.print_error
        if not (snap.busy and is_load_error(error)):
            self._error = 0
            self._due = None
            self._sent_at = None
            return
        if error != self._error:
            self._error = error
            self._failed(now, snap)
        elif self._due is not None and now >= self._due:
            self._send(now, snap)
        elif self._sent_at is not None and now - self._sent_at >= STILL_FAILING_SECONDS:
            self._sent_at = None
            self._failed(now, snap)

    def _follow_job(self, snap: Snapshot) -> None:
        starting = snap.gcode_state == "PREPARE" and self._gcode_state != "PREPARE"
        renamed = snap.busy and snap.subtask_name != self._job
        self._gcode_state = snap.gcode_state
        if starting or renamed:
            self._job = snap.subtask_name
            self.tries = 0
            self._gave_up = False

    def _failed(self, now: float, snap: Snapshot) -> None:
        code = codes.format_print_error(snap.print_error)
        if self.max_tries <= 0:
            _LOGGER.info(
                "Filament load failed (%s: %s); automatic load retry is off",
                code,
                codes.describe_print_error(snap.print_error),
            )
            return
        if self.tries >= self.max_tries:
            if not self._gave_up:
                self._gave_up = True
                _LOGGER.error(
                    "Filament load still fails (%s) after %d automatic retries; "
                    "check the filament path",
                    code,
                    self.tries,
                )
                self._diag.event("load_retry_exhausted", code=code, tries=self.tries)
                self._reporter.emit(
                    "load_retry_exhausted",
                    {"code": code, "tries": self.tries, "job": snap.subtask_name},
                )
            return
        self._due = now + DELAY_SECONDS
        _LOGGER.warning(
            "Filament load failed (%s: %s); pressing Retry in %.0f s (try %d of %d)",
            code,
            codes.describe_print_error(snap.print_error),
            DELAY_SECONDS,
            self.tries + 1,
            self.max_tries,
        )
        self._diag.capture(f"load failed {code}")

    def _send(self, now: float, snap: Snapshot) -> None:
        self._due = None
        reason = self._can_send()
        if reason is not None:
            _LOGGER.warning("Not retrying the filament load: %s", reason)
            return
        payload = {
            "print": {
                "sequence_id": str(next(self._seq)),
                "command": "ams_control",
                "param": "resume",
            }
        }
        if not self._link.publish(payload):
            _LOGGER.warning("Could not send the filament load retry")
            return
        self._on_sent()
        self.tries += 1
        self._sent_at = now
        code = codes.format_print_error(snap.print_error)
        _LOGGER.warning(
            "Pressed Retry for the filament load (try %d of %d)", self.tries, self.max_tries
        )
        self._diag.event("load_retry", code=code, attempt=self.tries)
        self._reporter.emit(
            "load_retry",
            {
                "code": code,
                "attempt": self.tries,
                "max_tries": self.max_tries,
                "job": snap.subtask_name,
            },
        )
