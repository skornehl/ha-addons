"""Guided cold pull: the app heats, feeds and cools, a person at the printer pulls.

    IDLE --start--> HEATING --> PUSHING --> FLOW ("does filament come out?")
        --yes--> COOLING --> PULL --pulled--> STOPPING --> RESULT
    any heated step --abort, timeout, problem--> STOPPING --> IDLE
    any step --no status report--> LOST --printer is back--> STOPPING
    any step --someone starts a print--> YIELDED (nothing is sent any more)

Off by default. The heater is the reason for most of the code here:

- The heater is switched off on every way out, and a way out only ends once the
  printer reports the target as off.
- "A cold pull is running" is saved before the first heating command. After a
  crash or a restart the app only switches off, it never goes on.
- While someone else's print runs, nothing is sent, not even "heater off". If
  that print never starts (the BMCU start error), the heater is switched off.
- Until the last page is closed the tube at the tool head is probably still off, so
  the other parts of the app stay blocked a little longer (hold()).
- Only M104, and M83 together with one G0 E move of at most 10 mm, are ever sent,
  at most one command every two seconds.

Everything runs in the main thread; inputs only store what arrived and tick()
decides.
"""

from __future__ import annotations

import itertools
import json
import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, fields, replace
from enum import StrEnum
from typing import Any, Protocol

from .diagnostics import Diagnostics
from .events import NullReporter, Reporter
from .printer_mqtt import HeaterLink
from .spools import LibraryError
from .state import READY_STATES, Snapshot
from .store import Store

_LOGGER = logging.getLogger(__name__)

STORE_KEY = "cold_pull"
ENTITIES_KEY = "cold_pull_entities"
SEQUENCE_IDS = range(90_000, 100_000)
PRESS = "PRESS"

MAX_NOZZLE = 260  # never asked for more, whatever the settings say
TOO_HOT = 275.0
# Bambu Studio refuses extruder moves below this (TEMP_THRESHOLD_ALLOW_E_CTRL).
MIN_FEED_NOZZLE = 170.0
MAX_FEED_MM = 10.0
# "Off" may show as 38 instead of 0 on some printers.
OFF_MAX = 40.0

COMMAND_SECONDS = 2.0
SILENCE_SECONDS = 20.0  # no status report for this long: the connection counts as lost
QUIET_SECONDS = 12.0  # nothing changed for so long: ask for a report before giving up
FRESH_SECONDS = 10.0  # feed only while reports come in
APPLIED_SECONDS = 10.0  # the printer must report the new target within this time
HOT_SECONDS = 600.0  # at melting temperature, per round
REQUEST_SECONDS = 15.0
RECONNECT_SECONDS = 60.0
OFF_RETRIES = 3
OFF_RETRY_SECONDS = 30.0
SETTLE_SECONDS = 5.0
SETTLE_AFTER_LOSS_SECONDS = 30.0  # commands from before the loss may still arrive
DISPATCH_SECONDS = 30.0  # a print job was sent: time for the printer to start it
RUNNING_SECONDS = 60.0
STILL_HOT_SECONDS = 180.0  # a print that neither runs nor ends with our temperature set
RETRACT_SECONDS = 3.0  # a press on "pull back" must not move anything later than this
ASK_OFF_SECONDS = 3.0
SERIES_SECONDS = 1800.0
SHUTDOWN_SEND_SECONDS = 2.0

HEAT_TOLERANCE = 3.0
PUSHES = 5
PUSH_MM = 10.0
MAX_PUSH_SERIES = 2  # 2 x 5 cm, or the piece of filament gets too short to hold
NUDGE_FROM = 200.0
NUDGE_UNTIL = 160.0
NUDGE_SECONDS = 3.0
MAX_NUDGE_MM = 40
PULL_READY = 2.0
RETRACT_TOLERANCE = 5.0
RETRACT_SPEED = 300  # mm/min
MAX_RETRACTS = 3
MAX_ROUNDS = 5
TORN_STEP = 5

CONFIRMATIONS = ("unloaded", "tube", "filament", "space", "present", "danger")


class Phase(StrEnum):
    IDLE = "idle"
    HEATING = "heating"
    PUSHING = "pushing"
    FLOW = "flow"
    COOLING = "cooling"
    PULL = "pull"
    STOPPING = "stopping"
    RESULT = "result"
    LOST = "connection_lost"
    YIELDED = "print_started"


HOT_PHASES = frozenset({Phase.HEATING, Phase.PUSHING, Phase.FLOW})
TIMEOUTS = {
    Phase.HEATING: 300.0,
    Phase.PUSHING: 180.0,
    Phase.FLOW: 180.0,
    Phase.COOLING: 900.0,
    Phase.PULL: 600.0,
    Phase.RESULT: 1800.0,
}

# How a cold pull ended; the page has a text for each.
REASONS = (
    "success",
    "aborted",
    "timeout",
    "not_applied",
    "developer_mode",
    "rejected",
    "switched_off",
    "target_changed",
    "printer_error",
    "no_temperature",
    "too_hot",
    "connection_lost",
    "print_started",
    "restarted",
    "not_off",
    "error",
)
UNKNOWN = "the printer state is not known yet, try again in a few seconds"
# Why something is refused; the page translates these sentences too.
REFUSALS = (
    "the cold pull is switched off in the app options",
    "a cold pull is running",
    "confirm every point of the list first",
    "the temperatures or lengths are out of range",
    "the page is out of date, look at the current step",
    "this is not possible in this step",
    "the printer is not connected",
    UNKNOWN,
    "the printer is not idle",
    "the printer shows an error",
    "the running state cannot be saved",
    "a retry is in progress",
    "developer mode is off on the printer",
    "the nozzle is still too hot for this",
    "wait until the last move is done",
    "no more retracts in this round, pull by hand",
    "no more filament may be fed in this round",
    "five rounds are enough, stop here",
)


class ColdPullError(LibraryError):
    """An action on the page that is not possible now."""


class PrinterView(Protocol):
    """What the cold pull needs from the watcher."""

    @property
    def connected(self) -> bool: ...

    @property
    def last_snapshot(self) -> Snapshot | None: ...

    def printer_data(self) -> dict[str, Any]: ...

    def request_full_report(self) -> None: ...


@dataclass(frozen=True)
class Settings:
    """Defaults for PLA; the reasons for the numbers are in DOCS.md."""

    melt: int = 230  # °C
    pull: int = 70  # °C
    push_speed: int = 60  # mm/min
    nudge: int = 2  # mm
    retract: int = 10  # mm


LIMITS = {
    "melt": (200, MAX_NOZZLE),
    "pull": (50, 110),
    "push_speed": (30, 200),
    "nudge": (1, 3),
    "retract": (5, 10),
}


def read_settings(values: object) -> Settings:
    if not isinstance(values, Mapping):
        raise ColdPullError("the temperatures or lengths are out of range")
    clean: dict[str, int] = {}
    for item in fields(Settings):
        low, high = LIMITS[item.name]
        value = values.get(item.name, item.default)
        if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
            raise ColdPullError("the temperatures or lengths are out of range")
        clean[item.name] = value
    return Settings(**clean)


def heat_gcode(target: int) -> str:
    if not 0 <= target <= MAX_NOZZLE:
        raise ValueError(f"nozzle target {target} is out of range")
    return f"M104 S{target}\n"


def feed_gcode(length: float, speed: int) -> str:
    """One relative extruder move, sent as one command like Bambu Studio does it.

    M83 and the move must stay together: a move whose M83 got lost would be absolute.
    """
    if not 0 < abs(length) <= MAX_FEED_MM:
        raise ValueError(f"extruder move of {length} mm is out of range")
    return f"M83\nG0 E{length:.1f} F{speed}\n"


def move_seconds(length: float, speed: int) -> float:
    return abs(length) / speed * 60.0 + 1.0


class ColdPull:
    def __init__(
        self,
        base: str,
        link: HeaterLink,
        printer: PrinterView,
        store: Store,
        diagnostics: Diagnostics,
        *,
        enabled: bool = False,
        start_blocker: Callable[[], str | None] = lambda: None,
        rejected: Callable[[], bool] = lambda: False,
        on_sent: Callable[[], None] = lambda: None,
        reporter: Reporter | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._base = base
        self._link = link
        self._printer = printer
        self._store = store
        self._diag = diagnostics
        self.enabled = enabled
        self._start_blocker = start_blocker
        self._developer_mode_off = rejected
        self._on_sent = on_sent
        self._reporter: Reporter = reporter or NullReporter()
        self._clock = clock
        self.publish: Callable[[bool], None] = lambda _discovery: None
        self._seq = itertools.cycle(SEQUENCE_IDS)

        self.phase = Phase.IDLE
        self.settings = Settings()
        self.round = 1
        self.outcome: str | None = None  # how the last one ended, until the page closes it
        self.step = 1  # changes with every phase, so an old page cannot answer a new question
        self._since = clock()

        # What the printer reported since the last connect.
        self._seen: set[str] = set()
        self._last_report: float | None = None
        self._target_seen: float | None = None
        self._dropped = False
        self._dispatch_at: float | None = None

        self._last_command: float | None = None
        self._sent: dict[str, str] = {}
        self._reset_round()

        marker = store.get(STORE_KEY)
        if isinstance(marker, Mapping) and marker.get("running"):
            self._recover(marker)

    def _reset_round(self) -> None:
        self._goal: int | None = None
        self._goal_sent: float | None = None
        self._goal_seen = False
        self._hot_since = self._clock()
        self._targets: tuple[int, ...] = ()
        self._refused = False
        self._reason = ""
        self._was_lost = False
        self._alerted: set[str] = set()
        self._warned = False  # about a hot nozzle, so say when it is off
        self._push_series = 0
        self._pushes = 0
        self._fed = 0.0
        self._nudged = 0
        self._nudging = True
        self._retracts = 0
        self._retract_wanted: float | None = None  # when the button was pressed
        self._move_until = 0.0
        self._next_nudge = 0.0
        self._off_sent: float | None = None
        self._off_count = 0
        self._requested: float | None = None
        self._reconnected: float | None = None
        self._running_since: float | None = None

    def _recover(self, marker: Mapping[str, Any]) -> None:
        """The app ended while a cold pull was running: only switch off, never go on."""
        targets = marker.get("targets")
        numbers = [t for t in targets if isinstance(t, int)] if isinstance(targets, list) else []
        self._targets = tuple(numbers) or (self.settings.melt, self.settings.pull)
        self._reason = "restarted"
        self._was_lost = True
        self.phase = Phase.LOST
        self._link.set_fast_reconnect(True)
        _LOGGER.warning(
            "The app ended during a cold pull; checking the nozzle heater once the printer answers"
        )

    # state for the other parts of the app -----------------------------------------

    @property
    def active(self) -> bool:
        return self.phase is not Phase.IDLE

    def hold(self) -> str | None:
        """Nothing else may send commands while the tube is off and the nozzle may be hot."""
        if self.active:
            return "a cold pull is running"
        if self.enabled and (self.round > 1 or self.outcome is not None):
            return "the cold pull is not finished on the page yet"
        return None

    # inputs from the watcher ------------------------------------------------------

    def on_connect(self) -> None:
        self._forget_reports()
        self._reconnected = self._clock()
        if self.active:
            # The printer may have started a print meanwhile: ask for everything again.
            self._requested = self._clock()
            self._printer.request_full_report()

    def on_disconnect(self) -> None:
        self._forget_reports()
        self._dropped = True

    def on_report(self, section: Mapping[str, Any]) -> None:
        now = self._clock()
        self._last_report = now
        self._seen.update(
            key
            for key in ("gcode_state", "nozzle_temper", "nozzle_target_temper")
            if key in section
        )
        if "nozzle_target_temper" in section:
            self._target_seen = now

    def on_answer(self, body: Mapping[str, Any]) -> None:
        """The printer answered a command; only refusals of our own ones matter."""
        what = self._sent.get(str(body.get("sequence_id")))
        result = str(body.get("result") or "").lower()
        if what is None or not result or result == "success":
            return
        _LOGGER.warning("The printer refused a cold pull command (%s)", body.get("reason", "-"))
        self._diag.event("cold_pull_refused", what=what, reason=body.get("reason"))
        if what == "nudge":
            self._nudging = False
        elif what != "retract":
            self._refused = True

    def on_dispatch(self) -> None:
        """Someone sent a print job; the printer reports the new state a little later."""
        self._dispatch_at = self._clock()

    def _forget_reports(self) -> None:
        self._seen.clear()
        self._last_report = None
        self._target_seen = None

    # what the printer says --------------------------------------------------------

    @property
    def nozzle(self) -> float | None:
        return _number(self._printer.printer_data().get("nozzle_temper"))

    @property
    def target(self) -> float | None:
        return _number(self._printer.printer_data().get("nozzle_target_temper"))

    def _known(self) -> bool:
        """The printer reported everything needed since the last connect."""
        return self._printer.connected and len(self._seen) == 3

    def _alive(self, now: float, seconds: float = SILENCE_SECONDS) -> bool:
        return (
            self._printer.connected
            and self._last_report is not None
            and now - self._last_report <= seconds
        )

    def _busy(self) -> bool:
        """Anything but a plainly idle printer counts as printing."""
        snap = self._printer.last_snapshot
        return snap is None or snap.gcode_state not in READY_STATES

    def _ours(self, target: float | None) -> bool:
        return target is not None and any(abs(target - t) <= 1 for t in self._targets)

    # actions from the page and Home Assistant -------------------------------------

    def act(self, action: str, body: Mapping[str, Any]) -> None:
        """Carry out a button of the page; raises ColdPullError when it is not possible."""
        if action == "abort":  # always, whatever step the page still shows
            self.abort()
            return
        actions: dict[str, tuple[Phase, Callable[[Mapping[str, Any]], None]]] = {
            "start": (Phase.IDLE, self._start),
            "close": (Phase.IDLE, self._close),
            "flow_yes": (Phase.FLOW, lambda _: self._enter(Phase.COOLING)),
            "flow_again": (Phase.FLOW, self._push_again),
            "nudge_stop": (Phase.COOLING, self._stop_nudging),
            "retract": (Phase.PULL, self._want_retract),
            "pulled": (Phase.PULL, lambda _: self._stop("pulled")),
            "clean": (Phase.RESULT, lambda _: self._finish("success")),
            "again": (Phase.RESULT, lambda _: self._next_round(self.settings.pull)),
            "torn": (Phase.RESULT, lambda _: self._next_round(self.settings.pull + TORN_STEP)),
        }
        if action not in actions:
            raise ColdPullError("unknown address")
        phase, run = actions[action]
        if body.get("step") != self.step:
            raise ColdPullError("the page is out of date, look at the current step")
        if self.phase is not phase:
            raise ColdPullError("this is not possible in this step")
        run(body)
        self.publish(False)

    def handle(self, key: str, value: str) -> bool:
        """A command from Home Assistant: stopping only, there is no start button."""
        if key != "abort_cold_pull":
            return False
        if value == PRESS:
            self.abort()
        return True

    def abort(self) -> None:
        if self.phase is Phase.IDLE:
            return
        _LOGGER.warning("Cold pull: stop requested")
        if self.phase is Phase.RESULT:
            self._finish("aborted")  # the heater is off already
        elif self.phase in (Phase.STOPPING, Phase.LOST):
            if self._reason != "restarted":
                self._reason = "aborted"
        elif self.phase is not Phase.YIELDED:
            self._stop("aborted")

    def start_refusal(self) -> str | None:
        """Why a cold pull cannot start now, or None."""
        if not self.enabled:
            return "the cold pull is switched off in the app options"
        if self.active:
            return "a cold pull is running"
        if not self._printer.connected:
            return "the printer is not connected"
        reason = self._start_blocker()
        if reason is not None:
            return reason
        snap = self._printer.last_snapshot
        known = self._known() and self._alive(self._clock())
        if snap is None or not known or self.nozzle is None or self.target is None:
            return UNKNOWN
        sent = self._dispatch_at
        if snap.gcode_state not in READY_STATES or (
            sent is not None and self._clock() - sent < DISPATCH_SECONDS
        ):
            return "the printer is not idle"
        if snap.print_error:
            return "the printer shows an error"
        return None

    def _start(self, body: Mapping[str, Any]) -> None:
        settings = read_settings(body.get("settings"))
        confirmed = body.get("confirmed")
        if not isinstance(confirmed, list) or not all(c in confirmed for c in CONFIRMATIONS):
            raise ColdPullError("confirm every point of the list first")
        refusal = self.start_refusal()
        if refusal is not None:
            if refusal == UNKNOWN:
                self._ask_for_report(self._clock())
            raise ColdPullError(refusal)
        # Saved before anything gets hot, so a restart knows about the heater.
        targets = [settings.melt, settings.pull]
        if not self._store.set(STORE_KEY, {"running": True, "targets": targets}):
            self._store.set(STORE_KEY, None)  # not in memory either
            raise ColdPullError("the running state cannot be saved")
        self.settings = settings
        self._reset_round()
        self._targets = tuple(targets)
        self._goal = settings.melt
        self._dispatch_at = None
        self._dropped = False
        self.outcome = None
        self._link.set_fast_reconnect(True)
        self._diag.capture("cold pull", 3600.0)
        _LOGGER.warning(
            "Cold pull started (round %d): %d °C, pull at %d °C",
            self.round,
            settings.melt,
            settings.pull,
        )
        self._enter(Phase.HEATING)

    def _close(self, _body: Mapping[str, Any]) -> None:
        self.round = 1
        self.outcome = None
        self.settings = Settings()
        self.step += 1

    def _push_again(self, _body: Mapping[str, Any]) -> None:
        if self._push_series >= MAX_PUSH_SERIES:
            raise ColdPullError("no more filament may be fed in this round")
        self._enter(Phase.PUSHING)

    def _stop_nudging(self, _body: Mapping[str, Any]) -> None:
        self._nudging = False

    def _want_retract(self, _body: Mapping[str, Any]) -> None:
        if self._retracts >= MAX_RETRACTS:
            raise ColdPullError("no more retracts in this round, pull by hand")
        if self._retract_wanted is not None or self._clock() < self._move_until:
            raise ColdPullError("wait until the last move is done")
        if not self._cool_enough():
            raise ColdPullError("the nozzle is still too hot for this")
        self._retract_wanted = self._clock()

    def _next_round(self, pull: int) -> None:
        if self.round >= MAX_ROUNDS:
            raise ColdPullError("five rounds are enough, stop here")
        self.settings = replace(self.settings, pull=min(pull, LIMITS["pull"][1]))
        self.round += 1
        self._enter(Phase.IDLE)

    # main loop --------------------------------------------------------------------

    def tick(self) -> None:
        now = self._clock()
        try:
            self._tick(now)
        except Exception:
            _LOGGER.exception("Unexpected error in the cold pull, switching the heater off")
            self._crashed(now)

    def _tick(self, now: float) -> None:
        if self.phase is Phase.IDLE:
            if self.hold() is None:
                return
            if self._known() and self._busy():
                self._alert("print_started")  # the tube may still be off
            if now - self._since > SERIES_SECONDS:
                self._close({})
                self.publish(False)
        elif self.phase is Phase.RESULT:
            if self._dispatch_at is not None or (self._known() and self._busy()):
                self._alert("print_started")
                self._finish("print_started")
            elif now - self._since > TIMEOUTS[Phase.RESULT]:
                self._finish("timeout")
        elif self.phase is Phase.LOST:
            self._tick_lost(now)
        elif self._dropped or not self._alive(now):
            self._lose(now)
        elif self.phase is Phase.YIELDED:
            self._tick_yielded(now)
        elif not self._alive(now, QUIET_SECONDS) and self._ask_for_report(now):
            pass  # P1 printers only send what changed, so silence need not be a problem
        elif self._busy() or self._dispatch_at is not None:
            self._yield()
        else:
            if self.phase is not Phase.STOPPING:
                problem = self._problem(now)
                if problem is None:
                    self._run_step(now)
                else:
                    self._stop(problem)
            if self.phase is Phase.STOPPING:
                self._tick_stopping(now)

    def _problem(self, now: float) -> str | None:
        """A reason to stop, checked before every step."""
        snap, nozzle, target = self._printer.last_snapshot, self.nozzle, self.target
        if snap is not None and snap.print_error:
            return "printer_error"
        if self._developer_mode_off():
            return "developer_mode"
        if self._refused:
            return "rejected"
        if nozzle is None or target is None:
            return "no_temperature"
        if nozzle > TOO_HOT:
            return "too_hot"
        if self._goal is not None and self._goal_sent is not None:
            if abs(target - self._goal) <= 1:
                self._goal_seen = True
            elif self._goal_seen:
                return "switched_off" if target <= OFF_MAX else "target_changed"
            elif (self._last_report or 0.0) - self._goal_sent > APPLIED_SECONDS:
                return "not_applied"
        if self.phase in HOT_PHASES and now - self._hot_since > HOT_SECONDS:
            return "timeout"
        if now - self._since > TIMEOUTS[self.phase]:
            return "timeout"
        return None

    def _run_step(self, now: float) -> None:
        nozzle = self.nozzle
        if nozzle is None:  # pragma: no cover - _problem checks this
            return
        if self.phase is Phase.HEATING:
            if self._heat(now) and abs(nozzle - self.settings.melt) <= HEAT_TOLERANCE:
                self._enter(Phase.PUSHING)
        elif self.phase is Phase.PUSHING:
            self._push(now, nozzle)
        elif self.phase is Phase.COOLING:
            self._cool(now, nozzle)
        elif self.phase is Phase.PULL and self._retract_wanted is not None:
            length = -float(self.settings.retract)
            if now - self._retract_wanted > RETRACT_SECONDS:
                self._retract_wanted = None
            elif self._cool_enough() and self._feed(now, length, RETRACT_SPEED, "retract"):
                self._retract_wanted = None
                self._retracts += 1

    def _heat(self, now: float) -> bool:
        """Ask for the goal of this step once; True when the printer took it over."""
        if self._goal is not None and self._goal_sent is None and now >= self._move_until:
            if self._send(now, heat_gcode(self._goal), "heat"):
                self._goal_sent = now
            return False
        return self._goal_seen

    def _push(self, now: float, nozzle: float) -> None:
        if now < self._move_until:
            return
        if self._pushes >= PUSHES:
            self._enter(Phase.FLOW)
        elif nozzle >= max(MIN_FEED_NOZZLE, self.settings.melt - 10) and self._feed(
            now, PUSH_MM, self.settings.push_speed, "push"
        ):
            self._pushes += 1

    def _cool(self, now: float, nozzle: float) -> None:
        if not self._heat(now):
            return
        if nozzle < NUDGE_UNTIL or self._nudged + self.settings.nudge > MAX_NUDGE_MM:
            self._nudging = False
        if (
            self._nudging
            and nozzle <= NUDGE_FROM
            and now >= self._next_nudge
            and self._feed(now, float(self.settings.nudge), self.settings.push_speed, "nudge")
        ):
            self._nudged += self.settings.nudge
            self._next_nudge = now + NUDGE_SECONDS
        if nozzle <= self.settings.pull + PULL_READY:
            self._enter(Phase.PULL)

    def _cool_enough(self) -> bool:
        nozzle = self.nozzle
        return nozzle is not None and nozzle <= self.settings.pull + RETRACT_TOLERANCE

    # leaving ----------------------------------------------------------------------

    def _stop(self, reason: str) -> None:
        """Switch the heater off; the phase ends when the printer reports it as off."""
        self._reason = reason
        self._off_sent = None
        self._off_count = 0
        if reason != "pulled":
            _LOGGER.warning("Cold pull stopped (%s), switching the heater off", reason)
        self._enter(Phase.STOPPING)

    def _tick_stopping(self, now: float) -> None:
        if self._off_confirmed(now):
            self._heater_is_off()
            return
        waited = None if self._off_sent is None else now - self._off_sent
        target = self.target
        if waited is not None and target is not None and target <= OFF_MAX:
            # Off, it seems. P1 printers only send changes, so ask for the target once more.
            if waited < ASK_OFF_SECONDS or self._target_seen_since(self._off_sent):
                return
            self._ask_for_report(now)
            if waited < OFF_RETRY_SECONDS:
                return
            if self._off_count >= OFF_RETRIES:
                self._alert("not_off")
        if self._off_count >= OFF_RETRIES and waited is not None and waited >= APPLIED_SECONDS:
            self._alert("not_off")
            if target is not None and target > OFF_MAX and not self._ours(target):
                # Someone set another temperature at the printer; do not fight over it.
                self._finish("not_off")
                return
        wait = APPLIED_SECONDS if self._off_count < OFF_RETRIES else OFF_RETRY_SECONDS
        if (waited is None or waited >= wait) and self._send(now, heat_gcode(0), "off"):
            self._off_sent = now
            self._off_count += 1

    def _off_confirmed(self, now: float) -> bool:
        target = self.target
        if self._off_sent is None or target is None or target > OFF_MAX or not self._known():
            return False
        settle = SETTLE_AFTER_LOSS_SECONDS if self._was_lost else SETTLE_SECONDS
        return now - self._off_sent >= settle and self._target_seen_since(self._off_sent)

    def _target_seen_since(self, moment: float | None) -> bool:
        seen = self._target_seen
        return moment is not None and seen is not None and seen > moment

    def _heater_is_off(self) -> None:
        self._clear_marker()
        if self._reason == "restarted":
            self._alert("restarted")
        elif self._warned or self._alerted & {"not_off", "still_hot"}:
            self._alert("off")
        if self._reason == "pulled":
            self._enter(Phase.RESULT)
            return
        self._finish(self._reason)

    def _finish(self, outcome: str) -> None:
        self._clear_marker()
        self.outcome = outcome
        if outcome != "success":
            self._diag.event("cold_pull_end", outcome=outcome)
        _LOGGER.warning("Cold pull ended: %s", outcome)
        self._enter(Phase.IDLE)

    def _clear_marker(self) -> None:
        self._link.set_fast_reconnect(False)
        if self._store.get(STORE_KEY):
            self._store.set(STORE_KEY, None)

    def _crashed(self, now: float) -> None:
        """Nothing in here may rely on the code that just failed."""
        if self.phase in (Phase.IDLE, Phase.RESULT):
            return
        if self._off_count >= OFF_RETRIES:
            self._alert("not_off")
        self._reason = "error"
        if self.phase not in (Phase.LOST, Phase.YIELDED, Phase.STOPPING):
            self.phase = Phase.STOPPING
            self.step += 1
        if self._last_command is not None and now - self._last_command < COMMAND_SECONDS:
            return
        if self._off_sent is not None and now - self._off_sent < APPLIED_SECONDS:
            return
        if not self._known() or self._busy() or self._dispatch_at is not None:
            return
        self._last_command = now
        if self._link.publish(self._payload(heat_gcode(0), "off")):
            self._off_sent = now
            self._off_count += 1

    # lost connection and prints started by others ---------------------------------

    def _lose(self, now: float) -> None:
        """Whatever was going on ends here; once the printer is back, only switch off."""
        silent = self._printer.connected and not self._dropped
        self._dropped = False
        if self.phase is not Phase.STOPPING or self._reason == "pulled":
            self._reason = "connection_lost"
        self._was_lost = True
        self._reconnected = now
        _LOGGER.error("Cold pull: no contact with the printer, the nozzle may still be hot")
        self._enter(Phase.LOST)
        self._alert("connection_lost")
        if silent:
            # Do not wait for the keepalive to notice.
            self._forget_reports()
            self._link.reconnect()

    def _tick_lost(self, now: float) -> None:
        self._dropped = False
        if self._reason == "restarted" and now - self._since > SILENCE_SECONDS:
            self._alert("connection_lost")
        if not self._printer.connected:
            return
        alive = self._alive(now)
        if not (self._known() and alive):
            self._ask_for_report(now)
            if not alive and (
                self._reconnected is None or now - self._reconnected > RECONNECT_SECONDS
            ):
                self._reconnected = now
                self._forget_reports()
                self._link.reconnect()
            return
        self._warned = self._warned or "connection_lost" in self._alerted
        self._alerted.discard("connection_lost")  # the next loss is news again
        if self._busy() or self._dispatch_at is not None:
            self._yield()
        elif self._reason == "restarted" and not self._ours(self.target):
            target = self.target
            if self._warned and target is not None and target <= OFF_MAX:
                self._alert("off")
            self._finish("restarted")  # already off, or used by someone else by now
        else:
            self._stop(self._reason)

    def _ask_for_report(self, now: float) -> bool:
        if self._requested is not None and now - self._requested < REQUEST_SECONDS:
            return False
        self._requested = now
        self._printer.request_full_report()
        return True

    def _yield(self) -> None:
        """A print was started: the heater belongs to it now."""
        self._running_since = None
        self._reason = "print_started"
        _LOGGER.error("Cold pull: someone started a print, nothing more is sent to the printer")
        self._enter(Phase.YIELDED)
        self._alert("print_started")

    def _tick_yielded(self, now: float) -> None:
        if not self._known():
            self._ask_for_report(now)
            return
        ours = self._ours(self.target)
        if ours and now - self._since > STILL_HOT_SECONDS:
            self._alert("still_hot")
        if self._busy():
            self._dispatch_at = None
            snap = self._printer.last_snapshot
            if snap is None or snap.gcode_state != "RUNNING":
                self._running_since = None
            elif self._running_since is None:
                self._running_since = now
            printing = (
                self._running_since is not None and now - self._running_since >= RUNNING_SECONDS
            )
            if printing or not ours:
                self._finish("print_started")
            return
        if self._dispatch_at is not None and now - self._dispatch_at < DISPATCH_SECONDS:
            return
        # The print did not start (the BMCU start error) or is over already.
        self._dispatch_at = None
        if ours:
            self._stop("print_started")
        else:
            self._finish("print_started")

    # end of the app ---------------------------------------------------------------

    def shutdown(self) -> bool:
        """Switch off before the app ends; True when the printer should confirm it soon.

        The saved marker stays until the printer confirmed, so the next start checks again.
        """
        if self.phase in (Phase.IDLE, Phase.RESULT):
            return False
        if self._known() and (self._busy() or self._dispatch_at is not None):
            if self._ours(self.target):
                self._alert("still_hot")
            return False  # the heater belongs to a print
        now = self._clock()
        if self._known() and self._link.publish_and_wait(
            self._payload(heat_gcode(0), "off"), SHUTDOWN_SEND_SECONDS
        ):
            _LOGGER.warning("Cold pull: the app ends, the heater was told to switch off")
            if self._off_sent is None:
                self._off_sent = now
            return True
        self.shutdown_unconfirmed()
        return False

    def shutdown_confirmed(self) -> bool:
        target = self.target
        if target is None or target > OFF_MAX or not self._target_seen_since(self._off_sent):
            return False
        self._clear_marker()
        return True

    def shutdown_unconfirmed(self) -> None:
        self._alerted.discard("not_off")
        self._alert("not_off")

    # sending ----------------------------------------------------------------------

    def _feed(self, now: float, length: float, speed: int, what: str) -> bool:
        if now < self._move_until or not self._alive(now, FRESH_SECONDS):
            return False
        if not self._send(now, feed_gcode(length, speed), what):
            return False
        self._move_until = now + move_seconds(length, speed)
        self._fed += max(0.0, length)
        return True

    def _send(self, now: float, gcode: str, what: str) -> bool:
        if self._last_command is not None and now - self._last_command < COMMAND_SECONDS:
            return False
        if not self._link.publish(self._payload(gcode, what)):
            # The connection is gone; start over with a new one.
            self._dropped = True
            self._forget_reports()
            self._link.reconnect()
            return False
        self._last_command = now
        self._on_sent()
        nozzle, target = self.nozzle, self.target
        self._guard(
            lambda: self._diag.event("cold_pull_command", gcode=gcode, nozzle=nozzle, target=target)
        )
        return True

    def _payload(self, gcode: str, what: str) -> dict[str, Any]:
        sequence_id = str(next(self._seq))
        self._sent[sequence_id] = what
        while len(self._sent) > 100:
            del self._sent[next(iter(self._sent))]
        return {"print": {"sequence_id": sequence_id, "command": "gcode_line", "param": gcode}}

    # telling others ---------------------------------------------------------------

    def _enter(self, phase: Phase) -> None:
        self.phase = phase
        self.step += 1
        self._since = self._clock()
        if phase is Phase.PUSHING:
            self._pushes = 0
            self._push_series += 1
        elif phase is Phase.COOLING:
            self._goal = self.settings.pull
            self._goal_sent = None
            self._goal_seen = False
        data = {
            "step": str(phase),
            "round": self.round,
            "nozzle": self.nozzle,
            "outcome": self.outcome if phase is Phase.IDLE else None,
            "alert": None,
        }
        _LOGGER.info("Cold pull: %s", phase)
        self._tell("cold_pull", data)

    def _alert(self, alert: str) -> None:
        """Something the person at the printer must know now, once per round."""
        if alert in self._alerted:
            return
        self._alerted.add(alert)
        data = {
            "step": str(self.phase),
            "round": self.round,
            "nozzle": self.nozzle,
            "outcome": None,
            "alert": alert,
        }
        self._tell("cold_pull", data)
        self._tell("cold_pull_alert", data)

    def _tell(self, kind: str, data: dict[str, Any]) -> None:
        """Telling others must never get in the way of switching off."""
        self._guard(lambda: self._reporter.emit(kind, data))
        self._guard(lambda: self._diag.event(kind, **data))
        self._guard(lambda: self.publish(False))

    @staticmethod
    def _guard(call: Callable[[], None]) -> None:
        try:
            call()
        except Exception:
            _LOGGER.exception("Could not report the state of the cold pull")

    def view(self) -> dict[str, Any]:
        """Everything the page shows."""
        now = self._clock()
        limit = TIMEOUTS.get(self.phase)
        left = None if limit is None else limit - (now - self._since)
        if left is not None and self.phase in HOT_PHASES:
            left = min(left, HOT_SECONDS - (now - self._hot_since))
        refusal = self.start_refusal() if self.phase is Phase.IDLE else None
        return {
            "enabled": self.enabled,
            "phase": str(self.phase),
            "step": self.step,
            "round": self.round,
            "max_rounds": MAX_ROUNDS,
            "outcome": self.outcome,
            "reason": self._reason,
            "refusal": refusal,
            # Pressing "start" is what asks the printer for its state then.
            "may_ask": refusal == UNKNOWN,
            "connected": self._printer.connected,
            "nozzle": self.nozzle,
            "target": self.target,
            "seconds_left": None if left is None else max(0, round(left)),
            "pushes": self._pushes,
            "max_pushes": PUSHES,
            "may_push_again": self._push_series < MAX_PUSH_SERIES,
            "nudging": self._nudging,
            "fed": round(self._fed),
            "can_retract": (
                self.phase is Phase.PULL
                and self._retracts < MAX_RETRACTS
                and self._retract_wanted is None
                and now >= self._move_until
                and self._cool_enough()
            ),
            "settings": asdict(self.settings),
            "limits": LIMITS,
            "confirmations": CONFIRMATIONS,
        }

    # entities ---------------------------------------------------------------------

    def entities(self) -> list[tuple[str, str, dict[str, Any]]]:
        base = self._base
        return [
            (
                "sensor",
                "cold_pull",
                {
                    "name": "Cold pull",
                    "state_topic": f"{base}/cold_pull",
                    "json_attributes_topic": f"{base}/cold_pull/attributes",
                    "device_class": "enum",
                    "options": [str(phase) for phase in Phase],
                    "icon": "mdi:printer-3d-nozzle-heat-outline",
                },
            ),
            (
                "button",
                "abort_cold_pull",
                {
                    "name": "Stop cold pull, heater off",
                    "command_topic": f"{base}/abort_cold_pull/set",
                    "payload_press": PRESS,
                    "icon": "mdi:stop-circle-outline",
                },
            ),
        ]

    def states(self) -> list[tuple[str, str]]:
        attributes = {"round": self.round, "last_outcome": self.outcome}
        return [
            (f"{self._base}/cold_pull", str(self.phase)),
            (f"{self._base}/cold_pull/attributes", json.dumps(attributes)),
        ]


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        number = float(value)
    except ValueError:
        return None
    return number if -50.0 <= number <= 1000.0 else None
