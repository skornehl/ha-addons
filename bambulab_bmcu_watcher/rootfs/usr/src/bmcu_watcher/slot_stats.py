"""Print time, prints and feed dropouts per BMCU slot.

The BMCU reports no filament usage (remain stays -1), so this counts what the
app can see: how long each slot fed a running print, in how many prints it
was used and how many short "empty" reports it had (see feed.py). Kept in the
app's storage, so the numbers survive restarts and updates.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Mapping
from typing import Any, Protocol

from .state import Snapshot
from .store import Store
from .trays import SLOTS, active_slot

STATS_KEY = "slot_stats"
SAVE_SECONDS = 300.0
# Longer gaps between ticks (app paused, clock jump) do not count as print time.
MAX_STEP_SECONDS = 5.0

Entity = tuple[str, str, dict[str, Any]]


class PrinterView(Protocol):
    @property
    def last_snapshot(self) -> Snapshot | None: ...

    def printer_data(self) -> dict[str, Any]: ...


class SlotStats:
    def __init__(
        self,
        base: str,
        store: Store,
        printer: PrinterView,
        *,
        publish: Callable[[bool], None] = lambda _discovery: None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._base = base
        self._store = store
        self._printer = printer
        self.publish = publish
        self._clock = clock
        saved = store.get(STATS_KEY) or {}
        self.slots: dict[int, dict[str, float]] = {}
        for index in range(SLOTS):
            row = saved.get(str(index + 1)) or {}
            self.slots[index] = {
                "seconds": float(row.get("seconds", 0.0)),
                "prints": float(row.get("prints", 0)),
                "dropouts": float(row.get("dropouts", 0)),
            }
        self._last_tick: float | None = None
        self._last_save = self._clock()
        self._used: set[int] = set()
        self._job: str | None = None
        self._printing = False
        self._view: tuple[Any, ...] = ()

    # Reporter: count the feed dropouts -------------------------------------------------

    def emit(self, kind: str, data: Mapping[str, Any]) -> None:
        if kind != "feed_warning":
            return
        slot = data.get("slot")
        if isinstance(slot, int) and 1 <= slot <= SLOTS:
            self.slots[slot - 1]["dropouts"] += 1
            self._save()

    # main loop --------------------------------------------------------------------------

    def tick(self) -> None:
        now = self._clock()
        step = 0.0 if self._last_tick is None else now - self._last_tick
        self._last_tick = now
        snap = self._printer.last_snapshot
        if snap is None:
            return
        busy = snap.busy
        if busy and snap.subtask_name != self._job:
            self._end_print()
            self._job = snap.subtask_name
        if self._printing and not busy:
            self._end_print()
        self._printing = busy
        slot = active_slot(self._printer.printer_data())
        if snap.gcode_state == "RUNNING" and slot is not None:
            self._used.add(slot)
            if 0 < step <= MAX_STEP_SECONDS:
                self.slots[slot]["seconds"] += step
        if now - self._last_save >= SAVE_SECONDS:
            self._save()
        self._refresh()

    def _end_print(self) -> None:
        for slot in self._used:
            self.slots[slot]["prints"] += 1
        if self._used:
            self._save()
        self._used = set()
        self._job = None

    def _save(self) -> None:
        self._last_save = self._clock()
        self._store.set(
            STATS_KEY,
            {
                str(index + 1): {
                    "seconds": round(row["seconds"], 1),
                    "prints": int(row["prints"]),
                    "dropouts": int(row["dropouts"]),
                }
                for index, row in self.slots.items()
            },
        )

    def _refresh(self) -> None:
        view = tuple(self.states())
        if view != self._view:
            self._view = view
            self.publish(False)

    # entities ---------------------------------------------------------------------------

    def entities(self) -> list[Entity]:
        base = self._base
        return [
            (
                "sensor",
                f"slot_{number}_print_time",
                {
                    "name": f"Slot {number} print time",
                    "state_topic": f"{base}/slot_{number}_print_time",
                    "json_attributes_topic": f"{base}/slot_{number}_print_time/attributes",
                    "unit_of_measurement": "h",
                    "device_class": "duration",
                    "state_class": "total_increasing",
                    "suggested_display_precision": 1,
                    "entity_category": "diagnostic",
                    "icon": "mdi:timer-outline",
                },
            )
            for number in range(1, SLOTS + 1)
        ]

    def states(self) -> list[tuple[str, str]]:
        base = self._base
        messages = []
        for index, row in self.slots.items():
            number = index + 1
            messages.append((f"{base}/slot_{number}_print_time", f"{row['seconds'] / 3600:.1f}"))
            messages.append(
                (
                    f"{base}/slot_{number}_print_time/attributes",
                    json.dumps({"prints": int(row["prints"]), "dropouts": int(row["dropouts"])}),
                )
            )
        return messages
