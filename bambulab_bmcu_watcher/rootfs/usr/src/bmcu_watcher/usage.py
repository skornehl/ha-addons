"""How much of a print each spool has fed.

The printer reports no filament usage with a BMCU, only its progress in
percent. The slicer's weight per tray is known (print_weights.py), so the
ledger remembers which spool fed which share of the print and turns the shares
into grams whenever they are asked for. The weights may therefore arrive late
or change while the print runs.

Progress in percent follows the print time, not the filament, so the numbers
are estimates while a print runs. A finished print counts with its full weight.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from .trays import SLOTS

NO_SPOOL = ""  # share of slots without a spool from the library
# The progress can only fall this much without meaning that a new print started.
PERCENT_JITTER = 5.0

SpoolOf = Callable[[int], str | None]


class Ledger:
    def __init__(self, job: str | None, *, percent: float | None, fresh: bool) -> None:
        """fresh: the start of the print was seen, so it counts from 0 %.

        Otherwise the app came in later and counts from the current progress.
        The printer still reports the old print's progress for a moment after a
        start; it does not count until it changes.
        """
        self.job = job
        self.last: float | None = 0.0 if fresh else percent
        self.stale: float | None = percent if fresh and percent else None
        self.slot: int | None = None  # the slot that fed last
        self.runout: int | None = None  # ran out, a replacement is expected
        # Which slot feeds what the slicer planned for tray 0-3 (changes on a run-out).
        self.source: list[int] = list(range(SLOTS))
        self.fed: set[int] = set()  # planned trays that were in use
        self.single: dict[str, float] = {}  # shares when only one tray is planned
        self.shares: dict[int, dict[str, float]] = {i: {} for i in range(SLOTS)}
        self.spools: set[str] = set()  # spools that fed this print
        self.settled: set[str] = set()  # weighed during this print, purge already included

    # progress ---------------------------------------------------------------------------

    def active(self, slot: int | None, planned: Mapping[int, float] | None = None) -> None:
        """The printer feeds from this slot now."""
        if slot is None:
            return
        if self.runout is not None and slot != self.runout:
            # In a print with several filaments another planned tray is a normal change.
            if slot not in (planned or {}):
                self.source = [slot if s == self.runout else s for s in self.source]
            self.runout = None
        self.slot = slot
        self.fed.update(i for i, s in enumerate(self.source) if s == slot)

    def restarted(self, percent: float | None) -> bool:
        """The progress fell back: a print this ledger does not know."""
        return (
            percent is not None
            and self.stale is None
            and self.last is not None
            and percent < self.last - PERCENT_JITTER
        )

    def advance(self, percent: float | None, spool_of: SpoolOf) -> bool:
        """Book the progress since the last call; True when something was booked."""
        if percent is None:
            return False
        if self.stale is not None:
            if percent == self.stale:
                return False
            self.stale = None
        if self.last is None:
            self.last = percent
            return False
        step = percent - self.last
        if step <= 0:
            return False
        self.last = percent
        share = step / 100.0
        feeding = spool_of(self.slot) if self.slot is not None else None
        _add(self.single, feeding, share)
        if feeding:
            self.spools.add(feeding)
        for index, slot in enumerate(self.source):
            _add(self.shares[index], spool_of(slot), share)
        return True

    def finish(self, spool_of: SpoolOf) -> None:
        """The print finished: book the rest up to 100 %."""
        if self.stale is None and self.last is not None:
            self.advance(100.0, spool_of)

    def forget(self, spool_id: str) -> None:
        """The spool was set to a known weight; what it fed so far no longer counts."""
        self.settled.add(spool_id)
        for row in (self.single, *self.shares.values()):
            share = row.pop(spool_id, 0.0)
            if share:
                _add(row, None, share)

    # grams ------------------------------------------------------------------------------

    @property
    def started(self) -> bool:
        return any(self.single.values()) or any(any(r.values()) for r in self.shares.values())

    def used(self, weights: Mapping[int, float] | None, purge: float = 0.0) -> dict[str, float]:
        """Grams per spool so far; purge is added once for every spool that fed."""
        grams: dict[str, float] = {}
        if not weights:
            return grams
        if len(weights) == 1:
            total = next(iter(weights.values()))
            for spool, share in self.single.items():
                _add(grams, spool, total * share)
        else:
            for index, total in weights.items():
                if index in self.fed:
                    for spool, share in self.shares.get(index, {}).items():
                        _add(grams, spool, total * share)
        return {
            spool: amount + (purge if spool in self.spools - self.settled else 0.0)
            for spool, amount in grams.items()
            if spool != NO_SPOOL and amount > 0
        }

    def needs(self, slot: int, weights: Mapping[int, float] | None) -> float | None:
        """Grams this slot still has to feed, or None when the weights are unknown."""
        if weights is None:
            return None
        rest = 1.0 - (self.last or 0.0) / 100.0
        if len(weights) == 1:
            index, total = next(iter(weights.items()))
            feeding = self.slot if self.slot is not None else self.source[index]
            return total * rest if slot == feeding else 0.0
        return sum(w * rest for i, w in weights.items() if self.source[i] == slot)

    # storage ----------------------------------------------------------------------------

    def to_json(self) -> dict[str, Any]:
        return {
            "job": self.job,
            "last": self.last,
            "stale": self.stale,
            "slot": self.slot,
            "runout": self.runout,
            "source": self.source,
            "fed": sorted(self.fed),
            "single": self.single,
            "shares": {str(i): row for i, row in self.shares.items()},
            "spools": sorted(self.spools),
            "settled": sorted(self.settled),
        }

    @classmethod
    def from_json(cls, data: Any) -> Ledger | None:
        if not isinstance(data, Mapping):
            return None
        try:
            ledger = cls(data.get("job"), percent=None, fresh=False)
            ledger.last = _float(data.get("last"))
            ledger.stale = _float(data.get("stale"))
            ledger.slot = _slot(data.get("slot"))
            ledger.runout = _slot(data.get("runout"))
            source = [int(s) for s in data["source"]]
            if len(source) != SLOTS or not all(0 <= s < SLOTS for s in source):
                return None
            ledger.source = source
            ledger.fed = {int(i) for i in data["fed"]}
            ledger.single = {str(k): float(v) for k, v in data["single"].items()}
            ledger.shares = {
                i: {str(k): float(v) for k, v in (data["shares"].get(str(i)) or {}).items()}
                for i in range(SLOTS)
            }
            ledger.spools = {str(s) for s in data["spools"]}
            ledger.settled = {str(s) for s in data["settled"]}
        except (AttributeError, KeyError, TypeError, ValueError):
            return None
        return ledger


def _add(row: dict[str, float], spool: str | None, amount: float) -> None:
    key = spool or NO_SPOOL
    row[key] = row.get(key, 0.0) + amount


def _float(value: Any) -> float | None:
    return None if value is None else float(value)


def _slot(value: Any) -> int | None:
    return None if value is None else int(value)
