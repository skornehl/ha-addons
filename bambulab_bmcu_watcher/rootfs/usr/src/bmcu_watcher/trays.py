"""The slots of the BMCU (AMS 0) as the printer reports them."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

AMS_ID = 0
SLOTS = 4


@dataclass(frozen=True)
class Tray:
    index: int  # 0-3
    filament_id: str
    type: str
    color: str  # RRGGBBAA
    temp_min: int | None
    temp_max: int | None
    state: int | None = None
    cali_idx: int | None = None  # chosen K (flow dynamics) profile, -1 = default

    @property
    def empty(self) -> bool:
        """No spool in the slot, as far as the printer can tell."""
        if self.state is not None:
            return self.state == 0
        return not (self.filament_id or self.type)


def read_trays(data: Mapping[str, Any]) -> list[Tray]:
    """Trays of AMS 0 (the BMCU) from the merged printer state."""
    ams = data.get("ams")
    units = ams.get("ams") if isinstance(ams, Mapping) else None
    if not isinstance(units, list):
        return []
    unit = next(
        (u for u in units if isinstance(u, Mapping) and str(u.get("id", "")) == str(AMS_ID)),
        None,
    )
    if unit is None or not isinstance(unit.get("tray"), list):
        return []
    trays = []
    for item in unit["tray"]:
        if not isinstance(item, Mapping):
            continue
        try:
            index = int(item.get("id", -1))
        except (TypeError, ValueError):
            continue
        if not 0 <= index < SLOTS:
            continue
        trays.append(
            Tray(
                index=index,
                filament_id=str(item.get("tray_info_idx") or ""),
                type=str(item.get("tray_type") or ""),
                color=str(item.get("tray_color") or ""),
                temp_min=_int(item.get("nozzle_temp_min")),
                temp_max=_int(item.get("nozzle_temp_max")),
                state=_state(item.get("state")),
                cali_idx=_state(item.get("cali_idx")),
            )
        )
    return sorted(trays, key=lambda t: t.index)


def active_slot(data: Mapping[str, Any]) -> int | None:
    """The BMCU slot (0-3) the printer feeds from; None for the external spool or none."""
    ams = data.get("ams")
    if not isinstance(ams, Mapping):
        return None
    try:
        tray_now = int(str(ams.get("tray_now")))
    except ValueError:
        return None
    return tray_now if 0 <= tray_now < SLOTS else None


def _int(value: Any) -> int | None:
    try:
        number = int(float(str(value)))
    except (TypeError, ValueError):
        return None
    return number or None


def _state(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        return int(str(value))
    except ValueError:
        return None
