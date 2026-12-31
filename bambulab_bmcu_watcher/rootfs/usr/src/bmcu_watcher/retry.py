"""Retry mode: acknowledge the BMCU start error and send the same job again.

The cycle follows OrcaStudio's BMCU auto retry (see docs/HANDOVER.md §7):

    IDLE --BMCU error--> WAIT_READY (clean_print_error, close dialog, ignore)
    WAIT_READY --printer idle, no error--> COUNTDOWN (until the wait after the
        error is over) --> resend --> VERIFY
    VERIFY --RUNNING--> success
    VERIFY --BMCU error again--> next attempt, until max_retries

Guards: never send anything while a print runs or pauses, only react to the
configured BMCU codes, give up on a new job from someone else, on a lost
connection before the resend, a cancelled task, "device busy" or a rejected
command, and never retry the same job again after a cycle ended. A connection
lost after the resend only delays the check whether the print started.
"""

from __future__ import annotations

import itertools
import logging
import time
from collections import deque
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import Any

from . import codes
from .config import DEFAULT_WAIT_SECONDS
from .diagnostics import Diagnostics
from .dispatch import SD_CARD_PREFIX, Dispatch
from .events import NullReporter, Reporter
from .printer_mqtt import Link
from .state import READY_STATES, Snapshot

_LOGGER = logging.getLogger(__name__)

# Our sequence ids stay short, like Bambu Studio's (from 20000 up) and
# ha-bambulab's ("0"). A P1S (AP 01.16.38.70) restarted its network module
# right after a project_file with a ten-digit id. Answers to us are told apart
# by the exact ids we sent, not by their range.
SEQUENCE_IDS = range(10_000, 20_000)
BLOCKING_STATES = frozenset({"RUNNING", "PAUSE"})
VERIFY_FAILED_WINDOW = 15.0
# After a reconnect, give the printer's full status report time to arrive.
RECONNECT_GRACE_SECONDS = 15.0
# How long to wait for the connection to come back after the resend. The P1S
# needed about a minute when its network module restarted.
RECONNECT_WAIT_SECONDS = 90.0
# The P1S sometimes restarts its network module right after a resend and then
# stays idle. Wait at least this long after it is back before the next attempt.
AFTER_RESTART_SECONDS = 30.0
# A job that has been printing this long started fine and is never resent.
STARTED_AFTER_SECONDS = 60.0
# "Send again" from Home Assistant works for a job seen at most this long ago.
MANUAL_MAX_AGE_SECONDS = 12 * 3600.0


class Phase(StrEnum):
    IDLE = "idle"
    WAIT_READY = "wait_ready"
    COUNTDOWN = "countdown"
    VERIFY = "verify"


ACTIVE_PHASES = frozenset({Phase.WAIT_READY, Phase.COUNTDOWN, Phase.VERIFY})


@dataclass(frozen=True)
class RetrySettings:
    max_retries: int = 5
    # Seconds between the BMCU error and the resend.
    countdown_seconds: float = float(DEFAULT_WAIT_SECONDS)
    ready_timeout_seconds: float = 20.0
    verify_timeout_seconds: float = 60.0
    command_spacing_seconds: float = 1.5
    resend_spacing_seconds: float = 2.5
    dispatch_max_age_seconds: float = 600.0


@dataclass
class RetryTotals:
    resends: int = 0
    successes: int = 0
    exhausted: int = 0
    aborted: int = 0
    outcomes: list[str] = field(default_factory=list)


class RetryEngine:
    def __init__(
        self,
        settings: RetrySettings,
        link: Link,
        diagnostics: Diagnostics,
        *,
        clock: Callable[[], float] = time.monotonic,
        reporter: Reporter | None = None,
        enabled: bool = True,
    ) -> None:
        self._settings = settings
        self._reporter: Reporter = reporter or NullReporter()
        self.enabled = enabled
        self._link = link
        self._diag = diagnostics
        self._clock = clock
        self._seq = itertools.cycle(SEQUENCE_IDS)
        self._own_seqs: dict[str, float] = {}
        self._queue: deque[dict[str, Any]] = deque()

        self.phase = Phase.IDLE
        self.attempts = 0
        self.dispatch: Dispatch | None = None
        self.developer_mode_required = False
        # Why nothing may be sent at the moment (a cold pull is running), or None.
        self.hold: Callable[[], str | None] = lambda: None
        self.totals = RetryTotals()
        self._consumed = True
        self._deadline = 0.0
        self._last_send_at = 0.0
        self._last_command_at: float | None = None
        self._last_resend_at: float | None = None
        self._running_since: float | None = None
        self._seen_active = False
        self._handled_because = ""
        self._connected = True
        self._lost_after_resend = False
        self._verify_until = 0.0
        # When the printer last reported a BMCU start error (clock time).
        self._error_at: float | None = None
        # Why the remembered job may not be sent again by hand: it printed, or
        # the printer started another job since.
        self._manual_block = ""

    # settings from Home Assistant -------------------------------------------------

    @property
    def max_retries(self) -> int:
        return self._settings.max_retries

    @property
    def countdown_seconds(self) -> float:
        return self._settings.countdown_seconds

    def set_max_retries(self, value: int) -> None:
        self._settings = replace(self._settings, max_retries=value)

    def set_countdown(self, seconds: float) -> None:
        self._settings = replace(self._settings, countdown_seconds=seconds)

    def command_sent(self) -> None:
        """Another part of the app sent a command: watch for the developer mode HMS."""
        self._last_command_at = self._clock()

    # commands from Home Assistant -----------------------------------------------------

    def manual_blocker(self, snap: Snapshot | None, connected: bool) -> str | None:
        """Why "send again" cannot run now, or None."""
        dispatch = self.dispatch
        if self.developer_mode_required:
            return "developer mode is off on the printer"
        if self.phase in ACTIVE_PHASES:
            return "a retry is in progress"
        held = self.hold()
        if held is not None:
            return held
        if dispatch is None:
            return "no print job was seen since the app started"
        if self._manual_block:
            return self._manual_block
        if not dispatch.resendable:
            return f"the job uses a {dispatch.scheme} URL, only local files are sent again"
        if self._clock() - dispatch.seen_at > MANUAL_MAX_AGE_SECONDS:
            return "the job is older than 12 hours"
        if not connected:
            return "the printer is not connected"
        if snap is None:
            return "the printer state is not known yet"
        if snap.gcode_state not in READY_STATES:
            return f"the printer is {snap.gcode_state or 'busy'}"
        return None

    def resend_now(self, snap: Snapshot | None, connected: bool) -> str | None:
        """Send the remembered job again ("send again" button); returns why not."""
        reason = self.manual_blocker(snap, connected)
        dispatch = self.dispatch
        if reason is not None or dispatch is None or snap is None:
            _LOGGER.warning("Not sending the job again: %s", reason)
            return reason
        self.attempts = 0
        self._consumed = False
        self._seen_active = False
        self._running_since = None
        self._handled_because = ""
        self.phase = Phase.WAIT_READY
        self._deadline = self._clock() + self._settings.ready_timeout_seconds
        if snap.print_error:
            self._queue_acknowledge(snap)
        _LOGGER.warning("Sending '%s' again, requested in Home Assistant", dispatch.name)
        self._diag.event("manual_resend", job=dispatch.name, print_error=snap.print_error)
        self._reporter.emit(
            "retry",
            {
                "job": dispatch.name,
                "attempt": 1,
                "max_retries": self._settings.max_retries,
                "code": "manual",
            },
        )
        return None

    def abort(self) -> str | None:
        """Stop the running retry cycle ("stop retry" button); returns why not."""
        if self.phase not in ACTIVE_PHASES:
            return "no retry is running"
        self._finish("aborted", "stopped in Home Assistant")
        return None

    # inputs from the watcher ---------------------------------------------------

    def set_enabled(self, enabled: bool) -> None:
        """Switch retry on or off at runtime (mode select)."""
        if self.enabled == enabled:
            return
        self.enabled = enabled
        if not enabled and self.phase in ACTIVE_PHASES:
            self._finish("aborted", "retry was switched off")

    def is_own(self, sequence_id: str | None) -> bool:
        return sequence_id is not None and sequence_id in self._own_seqs

    def on_dispatch(self, dispatch: Dispatch) -> None:
        """A print job from someone else (slicer, user, another integration)."""
        current = self.dispatch
        if current is not None and dispatch.is_same_command(current):
            return  # the same command, seen on the request topic and in the answer
        if self.phase in ACTIVE_PHASES:
            self._finish("aborted", "another client sent a new print job")
        self.dispatch = dispatch
        self.attempts = 0
        self._consumed = False
        self._manual_block = ""
        self._running_since = None
        self._seen_active = False
        self._last_send_at = dispatch.seen_at
        self._drop_if_held()

    def on_own_answer(self, body: Mapping[str, Any]) -> None:
        """The printer answered one of our resends."""
        result = str(body.get("result", "")).lower()
        if self.phase is Phase.VERIFY and result and result != "success":
            self._finish("aborted", f"the printer rejected the resend ({body.get('reason', '-')})")

    def on_bmcu_error(self, snap: Snapshot) -> None:
        # Also in observe mode: "send again" waits for the same time after it.
        self._error_at = self._clock()
        if not self.enabled:
            return
        if self.developer_mode_required:
            _LOGGER.warning("Not retrying: the printer needs developer mode for commands")
            return
        held = self.hold()
        if held is not None:
            if self.phase in ACTIVE_PHASES:
                self._finish("aborted", held)
            else:
                _LOGGER.warning("Not retrying: %s", held)
            return
        if self.phase in (Phase.WAIT_READY, Phase.COUNTDOWN):
            return  # already acknowledging this error
        reason = self._why_not(snap)
        if reason is not None:
            if self.phase is Phase.VERIFY:
                self._finish("aborted", reason)
            else:
                _LOGGER.info("Not retrying: %s", reason)
            return
        dispatch = self.dispatch
        if dispatch is None:  # pragma: no cover - _why_not checks this
            return
        if self.attempts >= self._settings.max_retries:
            self._finish(
                "exhausted",
                f"still failing after {self.attempts} resends; send the job again by hand "
                "or reset the BMCU",
            )
            return
        self.phase = Phase.WAIT_READY
        self._deadline = self._clock() + self._settings.ready_timeout_seconds
        self._queue_acknowledge(snap)
        _LOGGER.warning(
            "Retrying '%s' (attempt %d of %d): acknowledging %s",
            dispatch.name,
            self.attempts + 1,
            self._settings.max_retries,
            codes.format_print_error(snap.print_error),
        )
        self._diag.event(
            "retry_start",
            attempt=self.attempts + 1,
            code=codes.format_print_error(snap.print_error),
        )
        self._reporter.emit(
            "retry",
            {
                "job": dispatch.name,
                "attempt": self.attempts + 1,
                "max_retries": self._settings.max_retries,
                "code": codes.format_print_error(snap.print_error),
            },
        )

    def _drop_if_held(self) -> None:
        """Never retry a job from a time when nothing may be sent (the tool head is open)."""
        held = self.hold()
        if held is not None and self.dispatch is not None and not self._consumed:
            self._retire(held)

    def on_snapshot(self, snap: Snapshot) -> None:
        self._drop_if_held()
        if self.phase is Phase.IDLE:
            self._track_manual(snap)
            self._track_job(snap)
            return
        if snap.print_error == codes.PRINT_ERROR_TASK_CANCELLED:
            self._finish("aborted", "the task was cancelled")
        elif snap.print_error == codes.PRINT_ERROR_DEVICE_BUSY:
            self._finish("aborted", "the printer reported 'device busy'")
        elif self.phase is Phase.VERIFY and snap.gcode_state == "RUNNING" and snap.print_error == 0:
            self._finish("success", "the print is running")

    def on_hms(self, added: Iterable[str]) -> None:
        if codes.HMS_MQTT_VERIFY_FAILED not in added or self._last_command_at is None:
            return
        if self._clock() - self._last_command_at > VERIFY_FAILED_WINDOW:
            return
        self.developer_mode_required = True
        _LOGGER.error(
            "The printer rejected our command (MQTT command verification failed). Retry mode "
            "needs developer mode on the printer; no more commands are sent until the app restarts"
        )
        self._diag.event("developer_mode_required")
        self._reporter.emit("developer_mode_required", {})
        if self.phase in ACTIVE_PHASES:
            self._finish("aborted", "developer mode is off")

    def on_connect(self) -> None:
        self._connected = True
        if self.phase is Phase.VERIFY:
            self._deadline = max(self._verify_until, self._clock() + RECONNECT_GRACE_SECONDS)

    def on_disconnect(self) -> None:
        self._connected = False
        if self.phase is Phase.VERIFY:
            # Nothing is left to send; only the check whether the print started
            # has to wait for the connection.
            self._lost_after_resend = True
            now = self._clock()
            self._deadline = max(self._verify_until, now + RECONNECT_WAIT_SECONDS)
            since = now - (self._last_resend_at or now)
            _LOGGER.warning(
                "Lost the connection %.0f s after the resend; checking whether the print "
                "started once the printer is back",
                since,
            )
            self._diag.event("verify_disconnected", seconds_after_resend=round(since, 1))
        elif self.phase in ACTIVE_PHASES:
            self._finish("aborted", "the connection to the printer was lost")

    def tick(self, snap: Snapshot | None) -> None:
        now = self._clock()
        self._expire_own_seqs(now)
        if self.phase is Phase.IDLE or snap is None:
            return
        held = self.hold()
        if held is not None:
            self._finish("aborted", held)
            return
        if self.phase is not Phase.VERIFY and snap.gcode_state in BLOCKING_STATES:
            self._finish("aborted", "a print started in the meantime")
            return
        self._send_queued(now)

        if self.phase is Phase.WAIT_READY:
            if not self._queue and self._ready(snap):
                self.phase = Phase.COUNTDOWN
                self._deadline = self._after_error(now)
                _LOGGER.info(
                    "Printer is ready, resending in %.0f s (%.0f s after the BMCU error)",
                    self._deadline - now,
                    self._settings.countdown_seconds,
                )
            elif now >= self._deadline:
                self._finish(
                    "exhausted",
                    f"the printer did not become ready within "
                    f"{self._settings.ready_timeout_seconds:.0f} s",
                )
        elif self.phase is Phase.COUNTDOWN and now >= self._deadline:
            if not self._ready(snap):
                self._finish("exhausted", "the printer was not ready when the countdown ended")
            elif (
                self._last_resend_at is None
                or now - self._last_resend_at >= self._settings.resend_spacing_seconds
            ):
                self._resend(now)
        elif self.phase is Phase.VERIFY and now >= self._deadline:
            if not self._connected:
                self._finish("aborted", "the connection to the printer was lost after the resend")
            elif snap.gcode_state == "PREPARE" and snap.print_error == 0:
                self._finish("success", "no error while the printer prepares the print")
            elif self._lost_after_resend:
                self._after_restart(snap, now)
            else:
                self._finish("exhausted", "the printer did not start the job")

    # internals --------------------------------------------------------------------

    def _after_restart(self, snap: Snapshot, now: float) -> None:
        """The printer dropped the connection after the resend and is idle again."""
        reason = (
            "the printer did not start the job and dropped the connection after the resend "
            "(it may have restarted)"
        )
        dispatch = self.dispatch
        if dispatch is None or self.attempts >= self._settings.max_retries:
            self._finish("exhausted", reason)
            return
        if not self._ready(snap):
            self._finish("exhausted", f"{reason}; it is not ready for another attempt")
            return
        self._lost_after_resend = False
        self.phase = Phase.COUNTDOWN
        self._deadline = max(now + AFTER_RESTART_SECONDS, self._after_error(now))
        _LOGGER.warning(
            "The printer dropped the connection after the resend and is idle again; "
            "sending '%s' once more in %.0f s (attempt %d of %d)",
            dispatch.name,
            self._deadline - now,
            self.attempts + 1,
            self._settings.max_retries,
        )
        self._diag.event("retry_after_restart", attempt=self.attempts + 1)
        self._reporter.emit(
            "retry",
            {
                "job": dispatch.name,
                "attempt": self.attempts + 1,
                "max_retries": self._settings.max_retries,
                "code": "restart",
            },
        )

    def _why_not(self, snap: Snapshot) -> str | None:
        dispatch = self.dispatch
        if dispatch is None:
            return "no print job was seen, so there is nothing to resend"
        if self._consumed:
            return f"the job '{dispatch.name}' was already handled ({self._handled_because})"
        name = dispatch.body.get("subtask_name")
        if snap.subtask_name and name and snap.subtask_name != name:
            return (
                f"the failing job '{snap.subtask_name}' is not the one the app saw "
                f"('{dispatch.name}')"
            )
        if not dispatch.resendable:
            return f"the job uses a {dispatch.scheme} URL, only local files are resent"
        if self._clock() - self._last_send_at > self._settings.dispatch_max_age_seconds:
            return f"the job '{dispatch.name}' is too old"
        if snap.gcode_state in BLOCKING_STATES:
            return "a print is running"
        return None

    def _track_job(self, snap: Snapshot) -> None:
        """Retire the remembered job once it clearly started, ended or was replaced.

        Otherwise a later BMCU error on a print started elsewhere (touchscreen,
        SD card) could make the app resend this older job.
        """
        dispatch = self.dispatch
        if dispatch is None or self._consumed:
            return
        name = dispatch.body.get("subtask_name")
        if snap.gcode_state in ("PREPARE", "RUNNING"):
            if snap.subtask_name and name and snap.subtask_name != name:
                self._retire(f"the printer started another job ('{snap.subtask_name}')")
                return
            self._seen_active = True
        if not self._seen_active:
            # FINISH, FAILED or a cancel code left over from the previous print
            # say nothing about this job, which has not started yet.
            return
        if snap.gcode_state == "FINISH" or snap.print_error == codes.PRINT_ERROR_TASK_CANCELLED:
            self._retire("the job ended")
        elif snap.gcode_state == "RUNNING":
            now = self._clock()
            if self._running_since is None:
                self._running_since = now
            elif now - self._running_since >= STARTED_AFTER_SECONDS:
                self._retire("the job is printing")
        else:
            self._running_since = None

    def _track_manual(self, snap: Snapshot) -> None:
        """Block "send again" once the job printed or another job started.

        Unlike _track_job this also runs after a retry cycle ended, so a print
        started on the touchscreen later still blocks sending the old job.
        """
        dispatch = self.dispatch
        if dispatch is None or self._manual_block:
            return
        if snap.gcode_state not in ("PREPARE", "RUNNING"):
            return
        name = dispatch.body.get("subtask_name")
        if snap.subtask_name and name and snap.subtask_name != name:
            self._manual_block = f"the printer started another job ('{snap.subtask_name}')"
        elif snap.gcode_state == "RUNNING":
            self._manual_block = "the job was printed"

    def _retire(self, reason: str) -> None:
        self._consumed = True
        self._handled_because = reason
        self._running_since = None
        _LOGGER.info(
            "Not resending '%s' any more: %s", self.dispatch.name if self.dispatch else "?", reason
        )

    def _after_error(self, now: float) -> float:
        """The earliest time for a resend: the configured wait after the last BMCU error."""
        if self._error_at is None:
            return now
        return max(now, self._error_at + self._settings.countdown_seconds)

    @staticmethod
    def _ready(snap: Snapshot) -> bool:
        return snap.gcode_state in READY_STATES and snap.print_error == 0

    def _next_seq(self) -> str:
        seq = str(next(self._seq))
        self._own_seqs[seq] = self._clock()
        return seq

    def _expire_own_seqs(self, now: float) -> None:
        for seq, sent in list(self._own_seqs.items()):
            if now - sent > 600:
                del self._own_seqs[seq]

    def _queue_acknowledge(self, snap: Snapshot) -> None:
        error = snap.print_error
        self._queue.append(
            {
                "print": {
                    "command": "clean_print_error",
                    "subtask_id": snap.subtask_id or "0",
                    "print_error": error,
                }
            }
        )
        self._queue.append(
            {
                "system": {
                    "command": "uiop",
                    "name": "print_error",
                    "action": "close",
                    "source": 1,
                    "type": "dialog",
                    "err": codes.print_error_hex(error),
                }
            }
        )
        if snap.job_id and snap.job_id != "0":
            self._queue.append(
                {
                    "print": {
                        "command": "ignore",
                        "err": str(error),
                        "param": "reserve",
                        "job_id": snap.job_id,
                    }
                }
            )

    def _send_queued(self, now: float) -> None:
        if not self._queue:
            return
        if (
            self._last_command_at is not None
            and now - self._last_command_at < self._settings.command_spacing_seconds
        ):
            return
        payload = self._queue.popleft()
        ((section, body),) = payload.items()
        body = {**body, "sequence_id": self._next_seq()}
        if self._link.publish({section: body}):
            self._last_command_at = now
            _LOGGER.info("Sent %s.%s", section, body["command"])
        else:
            self._finish("aborted", f"could not send {body['command']}")

    def _resend(self, now: float) -> None:
        dispatch = self.dispatch
        if dispatch is None:  # pragma: no cover - guarded by on_bmcu_error
            self._finish("aborted", "no job to resend")
            return
        payload = dispatch.resend_payload(self._next_seq())
        if not self._link.publish(payload):
            self._finish("aborted", "could not send the print job")
            return
        self.attempts += 1
        self.totals.resends += 1
        self._last_command_at = now
        self._last_resend_at = now
        self._last_send_at = now
        self.phase = Phase.VERIFY
        self._deadline = now + self._settings.verify_timeout_seconds
        self._verify_until = self._deadline
        self._lost_after_resend = False
        from_sd = str(payload["print"].get("url", "")).startswith(SD_CARD_PREFIX)
        _LOGGER.warning(
            "Resent '%s'%s (attempt %d of %d)",
            dispatch.name,
            " from the SD card" if from_sd else "",
            self.attempts,
            self._settings.max_retries,
        )
        self._diag.event("resend", attempt=self.attempts, payload=payload)
        self._reporter.emit("resend", {"job": dispatch.name, "attempt": self.attempts})

    def _finish(self, outcome: str, reason: str) -> None:
        name = self.dispatch.name if self.dispatch else "?"
        self.phase = Phase.IDLE
        self._queue.clear()
        self._consumed = True
        self._handled_because = f"its retry cycle ended: {outcome}"
        self._lost_after_resend = False
        self.totals.outcomes.append(outcome)
        if outcome == "success":
            self.totals.successes += 1
            self._manual_block = "the job was printed"
            _LOGGER.info(
                "Retry succeeded for '%s' after %d resend(s): %s", name, self.attempts, reason
            )
        elif outcome == "exhausted":
            self.totals.exhausted += 1
            _LOGGER.error("Retry gave up on '%s': %s", name, reason)
        else:
            self.totals.aborted += 1
            _LOGGER.warning("Retry stopped for '%s': %s", name, reason)
        self._diag.event("retry_end", outcome=outcome, reason=reason, attempts=self.attempts)
        self._reporter.emit(outcome, {"job": name, "attempts": self.attempts, "reason": reason})
