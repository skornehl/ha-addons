"""Printer state assembled from push_status reports.

P1 printers send a full report after pushall and only changed fields after
that, so every report is merged into what we already have.
"""

from __future__ import annotations

from collections.abc import Mapping, MutableMapping
from dataclasses import dataclass
from typing import Any

from .codes import parse_hms, to_int

ACTIVE_STATES = frozenset({"PREPARE", "SLICING", "RUNNING", "PAUSE"})
READY_STATES = frozenset({"IDLE", "FINISH", "FAILED"})


def deep_merge(target: MutableMapping[str, Any], delta: Mapping[str, Any]) -> None:
    """Merge delta into target. Nested objects merge, everything else is replaced."""
    for key, value in delta.items():
        current = target.get(key)
        if isinstance(value, Mapping) and isinstance(current, MutableMapping):
            deep_merge(current, value)
        elif isinstance(value, Mapping):
            fresh: dict[str, Any] = {}
            deep_merge(fresh, value)
            target[key] = fresh
        else:
            target[key] = value


@dataclass(frozen=True)
class Snapshot:
    """The fields the watcher looks at."""

    gcode_state: str | None
    print_error: int
    hms: tuple[str, ...]
    subtask_id: str | None
    job_id: str | None
    subtask_name: str | None
    gcode_file: str | None

    @property
    def busy(self) -> bool:
        return self.gcode_state in ACTIVE_STATES


class PrinterState:
    """Merged contents of the print section of push_status reports."""

    def __init__(self) -> None:
        self.data: dict[str, Any] = {}
        self.reports = 0

    def merge(self, print_section: Mapping[str, Any]) -> Snapshot:
        deep_merge(self.data, print_section)
        self.reports += 1
        return self.snapshot()

    @property
    def has_data(self) -> bool:
        return self.reports > 0

    def snapshot(self) -> Snapshot:
        data = self.data
        return Snapshot(
            gcode_state=_text(data.get("gcode_state")),
            print_error=to_int(data.get("print_error")) or 0,
            hms=parse_hms(data.get("hms")),
            subtask_id=_text(data.get("subtask_id")),
            job_id=_text(data.get("job_id")),
            subtask_name=_text(data.get("subtask_name")),
            gcode_file=_text(data.get("gcode_file")),
        )


# home_flag bits (as OrcaSlicer reads them)
FLAG_AMS_BACKUP = 10  # AMS filament backup ("auto refill") is on
FLAG_TANGLE_SUPPORTED = 19
FLAG_TANGLE_ON = 20


def home_flag(data: Mapping[str, Any]) -> int | None:
    """The printer's feature/settings bit field, or None before it was reported."""
    value = to_int(data.get("home_flag"))
    return None if value is None else value & 0xFFFFFFFF


def flag(value: int, bit: int) -> bool:
    return bool((value >> bit) & 1)


def _text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value)
    return text or None
