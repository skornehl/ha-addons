"""Early signs of a feed problem at the BMCU while printing.

With a BMCU a jammed filament can look like an empty spool: the slot the
printer feeds from reports "empty" for a second or two, a few times, and
minutes later the printer starts its run-out handling and pauses (seen on
2026-12-01: dropouts at 10:11, 10:12 and 10:13, run-out at 10:19, pause at
10:22). The monitor logs those dropouts and the run-out and tells Home
Assistant. It never sends anything to the printer.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from . import codes
from .diagnostics import Diagnostics
from .events import NullReporter, Reporter
from .state import Snapshot
from .trays import AMS_ID, active_slot, read_trays

_LOGGER = logging.getLogger(__name__)

# Longer than this the slot was really empty (spool changed, ran out), not a dropout.
DROPOUT_MAX_SECONDS = 30.0
PRINTING = "RUNNING"
# ams_status: high byte = main state (1 = changing filament, 3 = feeding while printing).
AMS_CHANGING_FILAMENT = 0x01


class FeedMonitor:
    def __init__(
        self,
        diagnostics: Diagnostics,
        *,
        reporter: Reporter | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._diag = diagnostics
        self._reporter: Reporter = reporter or NullReporter()
        self._clock = clock
        self._gcode_state: str | None = None
        self._job: str | None = None
        self._empty: dict[int, bool] = {}
        self._empty_since: dict[int, float] = {}
        self._active: int | None = None
        self._inactive_since: float | None = None
        self._runouts: set[tuple[int, int, str]] = set()
        self.dropouts = 0

    def set_reporter(self, reporter: Reporter) -> None:
        self._reporter = reporter

    def on_report(
        self, data: Mapping[str, Any], snap: Snapshot, prev: Snapshot | None = None
    ) -> None:
        """Look at the merged printer state after every report."""
        now = self._clock()
        self._follow_job(snap)
        printing = snap.gcode_state == PRINTING
        self._follow_active(data, printing, now)
        # Slots come and go while the AMS changes filament; only watch steady printing.
        changing = (codes.to_int(data.get("ams_status")) or 0) >> 8 == AMS_CHANGING_FILAMENT
        self._follow_trays(data, snap, printing and not changing, now)
        if prev is not None and snap.hms != prev.hms:
            self._on_hms([c for c in snap.hms if c not in prev.hms], data, snap)

    # print job ------------------------------------------------------------------

    def _follow_job(self, snap: Snapshot) -> None:
        starting = snap.gcode_state == "PREPARE" and self._gcode_state != "PREPARE"
        renamed = snap.busy and snap.subtask_name != self._job
        self._gcode_state = snap.gcode_state
        if not (starting or renamed):
            return
        self._job = snap.subtask_name
        self.dropouts = 0
        self._runouts.clear()
        self._empty_since.clear()
        self._active = None
        self._inactive_since = None
        self._reporter.emit("feed_reset", {"job": snap.subtask_name})

    # slot the printer feeds from ----------------------------------------------------

    def _follow_active(self, data: Mapping[str, Any], printing: bool, now: float) -> None:
        slot = active_slot(data)
        if slot is None:
            if printing and self._active is not None and self._inactive_since is None:
                self._inactive_since = now
            return
        since, self._inactive_since = self._inactive_since, None
        if since is not None and printing and slot == self._active:
            gap = now - since
            if gap <= DROPOUT_MAX_SECONDS:
                _LOGGER.info(
                    "The AMS briefly reported no active slot (%.1f s) while printing from slot %d",
                    gap,
                    slot + 1,
                )
                self._diag.event("ams_inactive", slot=slot + 1, duration_s=round(gap, 1))
        if printing:
            self._active = slot

    # slot dropouts --------------------------------------------------------------------

    def _follow_trays(
        self, data: Mapping[str, Any], snap: Snapshot, watching: bool, now: float
    ) -> None:
        for tray in read_trays(data):
            was_empty = self._empty.get(tray.index)
            self._empty[tray.index] = tray.empty
            if was_empty is None or was_empty == tray.empty:
                continue
            if tray.empty:
                if watching:
                    self._empty_since[tray.index] = now
                continue
            started = self._empty_since.pop(tray.index, None)
            if started is not None:
                self._dropout(tray.index, now - started, data, snap)

    def _dropout(
        self, index: int, duration: float, data: Mapping[str, Any], snap: Snapshot
    ) -> None:
        slot = index + 1
        layer = data.get("layer_num")
        if duration > DROPOUT_MAX_SECONDS:
            _LOGGER.info("Slot %d reports a spool again after %.0f s", slot, duration)
            return
        active = index == self._active
        if active:
            self.dropouts += 1
        self._diag.event(
            "feed_dropout",
            slot=slot,
            duration_s=round(duration, 1),
            active=active,
            job=snap.subtask_name,
            layer=layer,
            dropouts=self.dropouts,
        )
        if not active:
            _LOGGER.info(
                "Slot %d reported empty for %.1f s while printing from another slot",
                slot,
                duration,
            )
            return
        _LOGGER.warning(
            "Slot %d reported empty for %.1f s while printing '%s' (layer %s, dropout %d in "
            "this print); the filament may be jamming, or the spool is nearly empty",
            slot,
            duration,
            snap.subtask_name or "?",
            layer if layer is not None else "?",
            self.dropouts,
        )
        self._diag.capture(f"feed dropout slot {slot}")
        self._reporter.emit(
            "feed_warning",
            {
                "ams": codes.ams_letter(AMS_ID),
                "slot": slot,
                "duration_s": round(duration, 1),
                "dropouts": self.dropouts,
                "job": snap.subtask_name,
                "layer": layer,
            },
        )

    # run-out ------------------------------------------------------------------------

    def _on_hms(self, added: Iterable[str], data: Mapping[str, Any], snap: Snapshot) -> None:
        if not snap.busy:
            return
        trays = {t.index: t for t in read_trays(data)}
        for code in added:
            hms = codes.parse_slot_hms(code)
            if hms is None or hms.code not in codes.SLOT_RUNOUT_CODES:
                continue
            key = (hms.ams, hms.slot, hms.code)
            if key in self._runouts:
                continue
            self._runouts.add(key)
            tray = trays.get(hms.slot) if hms.ams == AMS_ID else None
            loaded = tray is not None and not tray.empty
            layer = data.get("layer_num")
            letter = codes.ams_letter(hms.ams)
            _LOGGER.warning(
                "AMS %s slot %d ran out of filament while printing '%s' (layer %s)%s",
                letter,
                hms.slot + 1,
                snap.subtask_name or "?",
                layer if layer is not None else "?",
                "; the slot still reports a spool, so the filament is probably stuck"
                if loaded
                else "",
            )
            self._diag.event(
                "runout",
                code=codes.format_hms(code),
                ams=letter,
                slot=hms.slot + 1,
                slot_reports_spool=loaded,
                dropouts=self.dropouts,
                job=snap.subtask_name,
                layer=layer,
            )
            self._diag.capture(f"run-out slot {hms.slot + 1}")
            self._reporter.emit(
                "runout",
                {
                    "code": codes.format_hms(code),
                    "ams": letter,
                    "slot": hms.slot + 1,
                    "slot_reports_spool": loaded,
                    "dropouts": self.dropouts,
                    "job": snap.subtask_name,
                    "layer": layer,
                },
            )
