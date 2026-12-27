"""The filament library: spools with an estimated amount of filament left.

Kept in the app's storage. Weights are grams of filament without the empty
spool. ``remaining`` is what was left after the last finished print; what the
running print used so far is added by filament.py.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, fields, replace
from typing import Any

from .store import Store

LIBRARY_KEY = "spools"
MAX_SPOOLS = 200
MAX_GRAMS = 20_000.0
DEFAULT_FULL_GRAMS = 1000.0

_COLOR_RE = re.compile(r"^#?([0-9A-Fa-f]{6})([0-9A-Fa-f]{2})?$")
_FILAMENT_ID_RE = re.compile(r"^[A-Za-z0-9]{1,16}$")
_TEXT_LIMITS = {"name": 60, "type": 20, "note": 200}


class LibraryError(ValueError):
    """A value that cannot be stored; the message is shown on the page."""


@dataclass(frozen=True)
class Spool:
    id: str
    name: str
    type: str = ""
    color: str = ""  # RRGGBBAA, as the printer uses it
    filament_id: str = ""  # preset id (tray_info_idx)
    temp_min: int | None = None
    temp_max: int | None = None
    full: float = DEFAULT_FULL_GRAMS
    tare: float | None = None  # weight of the empty spool
    remaining: float = DEFAULT_FULL_GRAMS
    note: str = ""
    created: float = 0.0
    emptied: float | None = None
    # What the estimate still said when the slot ran out (the size of the error).
    left_at_runout: float | None = None

    @property
    def label(self) -> str:
        return f"#{self.id} {self.name}"


class SpoolLibrary:
    def __init__(self, store: Store, *, wall_clock: Callable[[], float] = time.time) -> None:
        self._store = store
        self._wall = wall_clock
        saved = store.get(LIBRARY_KEY)
        saved = saved if isinstance(saved, Mapping) else {}
        self._next = int(saved.get("next") or 1)
        self._spools: dict[str, Spool] = {}
        known = {f.name for f in fields(Spool)}
        for item in saved.get("items") or []:
            if isinstance(item, Mapping) and item.get("id") and item.get("name"):
                spool = Spool(**{k: v for k, v in item.items() if k in known})
                self._spools[spool.id] = spool

    def __len__(self) -> int:
        return len(self._spools)

    def all(self) -> list[Spool]:
        return sorted(self._spools.values(), key=lambda s: int(s.id))

    def get(self, spool_id: str | None) -> Spool | None:
        return self._spools.get(spool_id) if spool_id else None

    def by_label(self, label: str) -> Spool | None:
        return next((s for s in self._spools.values() if s.label == label), None)

    def add(self, values: Mapping[str, Any]) -> Spool:
        if len(self._spools) >= MAX_SPOOLS:
            raise LibraryError(f"the library is full ({MAX_SPOOLS} spools)")
        clean = _clean(values)
        if not clean.get("name"):
            raise LibraryError("name is missing")
        clean.setdefault("remaining", clean.get("full", DEFAULT_FULL_GRAMS))
        spool = Spool(id=str(self._next), created=self._wall(), **clean)
        self._next += 1
        self._spools[spool.id] = spool
        self._save()
        return spool

    def update(self, spool_id: str, values: Mapping[str, Any]) -> Spool:
        """Change the given fields; everything else stays."""
        spool = self._spools.get(spool_id)
        if spool is None:
            raise LibraryError("this spool does not exist")
        clean = _clean(values)
        if "name" in clean and not clean["name"]:
            raise LibraryError("name is missing")
        if clean.get("remaining", 0.0) > 0:
            clean |= {"emptied": None, "left_at_runout": None}
        return self._put(replace(spool, **clean))

    def use(self, spool_id: str, grams: float) -> None:
        spool = self._spools.get(spool_id)
        if spool is not None and grams > 0:
            self._put(replace(spool, remaining=round(max(0.0, spool.remaining - grams), 2)))

    def ran_out(self, spool_id: str, estimate: float) -> None:
        spool = self._spools.get(spool_id)
        if spool is not None:
            self._put(
                replace(
                    spool,
                    remaining=0.0,
                    emptied=self._wall(),
                    left_at_runout=round(estimate, 1),
                )
            )

    def remove(self, spool_id: str) -> None:
        if self._spools.pop(spool_id, None) is not None:
            self._save()

    def _put(self, spool: Spool) -> Spool:
        self._spools[spool.id] = spool
        self._save()
        return spool

    def _save(self) -> None:
        self._store.set(LIBRARY_KEY, {"next": self._next, "items": [asdict(s) for s in self.all()]})


def clean_color(value: Any) -> str:
    """RRGGBBAA from "#rrggbb", "rrggbb" or "rrggbbaa"; "" stays empty."""
    text = str(value or "").strip()
    if not text:
        return ""
    match = _COLOR_RE.match(text)
    if match is None:
        raise LibraryError("color must look like #1A2B3C")
    return (match[1] + (match[2] or "FF")).upper()


def clean_grams(value: Any, name: str) -> float:
    if isinstance(value, bool):
        raise LibraryError(f"{name} must be a number")
    try:
        grams = float(value)
    except (TypeError, ValueError):
        raise LibraryError(f"{name} must be a number") from None
    if not 0 <= grams <= MAX_GRAMS:  # also refuses NaN
        raise LibraryError(f"{name} must be 0 to {MAX_GRAMS:.0f} g")
    return round(grams, 2)


def _clean(values: Mapping[str, Any]) -> dict[str, Any]:
    clean: dict[str, Any] = {}
    for key, limit in _TEXT_LIMITS.items():
        if key in values:
            clean[key] = " ".join(str(values[key] or "").split())[:limit]
    if "color" in values:
        clean["color"] = clean_color(values["color"])
    if "filament_id" in values:
        filament_id = str(values["filament_id"] or "").strip()
        if filament_id and not _FILAMENT_ID_RE.match(filament_id):
            raise LibraryError("filament_id is not a preset id")
        clean["filament_id"] = filament_id
    for key in ("temp_min", "temp_max"):
        if key in values:
            clean[key] = _clean_temperature(values[key], key)
    if "full" in values:
        clean["full"] = clean_grams(values["full"], "full")
        if clean["full"] <= 0:
            raise LibraryError("full must be more than 0 g")
    if "tare" in values:
        raw = values["tare"]
        clean["tare"] = None if raw in (None, "") else clean_grams(raw, "tare")
    if "remaining" in values:
        clean["remaining"] = clean_grams(values["remaining"], "remaining")
    return clean


def _clean_temperature(value: Any, name: str) -> int | None:
    if value in (None, ""):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise LibraryError(f"{name} must be a whole number") from None
    if not 100 <= number <= 400:
        raise LibraryError(f"{name} must be 100 to 400 °C")
    return number
