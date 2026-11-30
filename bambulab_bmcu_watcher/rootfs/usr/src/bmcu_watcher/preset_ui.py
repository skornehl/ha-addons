"""Home Assistant entities for the cloud login, the preset choice and the trays.

Choosing works as a chain of selects: tray -> vendor -> product line -> variety.
Each list fills once the one above is chosen; a list with a single entry
chooses itself. "Write preset to tray" sends ams_filament_setting for the chosen
tray and keeps the tray's colour.
"""

from __future__ import annotations

import itertools
import json
import logging
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from .cloud_service import STATUSES, CloudPresets
from .presets import Preset
from .printer_mqtt import Link

_LOGGER = logging.getLogger(__name__)

TRAYS = ["1", "2", "3", "4"]
AMS_ID = 0
NONE = "-"
DEFAULT_COLOR = "FFFFFFFF"
# Short ids like the slicer's; retry uses 10000-19999.
SEQUENCE_IDS = range(40_000, 50_000)
PRESS = "PRESS"

Entity = tuple[str, str, dict[str, Any]]


@dataclass(frozen=True)
class Tray:
    index: int  # 0-3
    filament_id: str
    type: str
    color: str  # RRGGBBAA
    temp_min: int | None
    temp_max: int | None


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
        if not 0 <= index < len(TRAYS):
            continue
        trays.append(
            Tray(
                index=index,
                filament_id=str(item.get("tray_info_idx") or ""),
                type=str(item.get("tray_type") or ""),
                color=str(item.get("tray_color") or ""),
                temp_min=_int(item.get("nozzle_temp_min")),
                temp_max=_int(item.get("nozzle_temp_max")),
            )
        )
    return sorted(trays, key=lambda t: t.index)


def _int(value: Any) -> int | None:
    try:
        number = int(float(str(value)))
    except (TypeError, ValueError):
        return None
    return number or None


def _hex_color(color: str) -> str | None:
    return f"#{color[:6].upper()}" if len(color) >= 6 else None


class PresetUi:
    """State of the preset selects and what they publish."""

    def __init__(
        self,
        base: str,
        cloud: CloudPresets,
        link: Link,
        *,
        trays: Callable[[], list[Tray]],
        write_blocker: Callable[[], str | None],
        publish: Callable[[bool], None] = lambda _discovery: None,
    ) -> None:
        self._base = base
        self._cloud = cloud
        self._link = link
        self._trays = trays
        self._write_blocker = write_blocker
        self._publish = publish
        self._lock = threading.RLock()
        self._seq = itertools.cycle(SEQUENCE_IDS)
        self.tray = TRAYS[0]
        self.vendor = NONE
        self.line = NONE
        self.variety = NONE
        self.write_status = "nothing written yet"
        self._tray_view: tuple[Any, ...] = ()

    # commands from Home Assistant ---------------------------------------------------

    def handle(self, key: str, value: str) -> bool:
        """Apply a command from a select, button or text entity; False if not ours."""
        value = value.strip()
        discovery = False
        with self._lock:
            catalog = self._cloud.catalog
            if key == "bambu_code":
                if value:
                    self._cloud.submit_code(value)
            elif key == "reload_presets":
                self._cloud.reload()
            elif key == "write_preset":
                self._write()
            elif key == "preset_tray":
                if value not in TRAYS:
                    return True
                self.tray = value
                self._preselect()
                discovery = True
            elif key == "preset_vendor":
                self.vendor = value if value in catalog.vendors() else NONE
                self.line = self.variety = NONE
                self._autoselect()
                discovery = True
            elif key == "preset_line":
                self.line = value if value in catalog.lines(self.vendor) else NONE
                self.variety = NONE
                self._autoselect()
                discovery = True
            elif key == "preset_variety":
                self.variety = value if value in catalog.varieties(self.vendor, self.line) else NONE
            else:
                return False
        self._publish(discovery)
        return True

    # updates from the app -------------------------------------------------------------

    def on_catalog_changed(self) -> None:
        with self._lock:
            catalog = self._cloud.catalog
            if self.vendor not in catalog.vendors():
                self.vendor = self.line = self.variety = NONE
            elif self.line not in catalog.lines(self.vendor):
                self.line = self.variety = NONE
            elif self.variety not in catalog.varieties(self.vendor, self.line):
                self.variety = NONE
            if self.vendor == NONE:
                self._preselect()
        self._publish(True)

    def on_printer_update(self) -> None:
        """Publish the tray sensors when a tray changed."""
        view = tuple(self._trays())
        if view == self._tray_view:
            return
        self._tray_view = view
        self._publish(False)

    # selection helpers ------------------------------------------------------------------

    def selected(self) -> Preset | None:
        return self._cloud.catalog.find(self.vendor, self.line, self.variety)

    def _preselect(self) -> None:
        """Show the chosen tray's current preset, if it is one of the account's."""
        tray = self._tray(int(self.tray) - 1)
        place = self._cloud.catalog.locate(tray.filament_id) if tray else None
        if place is None:
            self.vendor = self.line = self.variety = NONE
            self._autoselect()
        else:
            self.vendor, self.line, self.variety = place

    def _autoselect(self) -> None:
        catalog = self._cloud.catalog
        if self.vendor == NONE and len(catalog.vendors()) == 1:
            self.vendor = catalog.vendors()[0]
        if self.vendor != NONE and self.line == NONE and len(catalog.lines(self.vendor)) == 1:
            self.line = catalog.lines(self.vendor)[0]
        if (
            self.line != NONE
            and self.variety == NONE
            and len(catalog.varieties(self.vendor, self.line)) == 1
        ):
            self.variety = catalog.varieties(self.vendor, self.line)[0]

    def _tray(self, index: int) -> Tray | None:
        return next((t for t in self._trays() if t.index == index), None)

    # writing -------------------------------------------------------------------------

    def _write(self) -> None:
        tray_no = int(self.tray)
        preset = self.selected()
        if preset is None:
            self.write_status = "choose vendor, product line and variety first"
            return
        reason = self._write_blocker()
        tray = self._tray(tray_no - 1)
        if reason is None and tray is None:
            reason = f"the printer does not report tray {tray_no}"
        if reason is not None or tray is None:
            self.write_status = f"not written: {reason}"
            _LOGGER.warning("Preset not written to tray %d: %s", tray_no, reason)
            return
        payload = {
            "print": {
                "sequence_id": str(next(self._seq)),
                "command": "ams_filament_setting",
                "ams_id": AMS_ID,
                "tray_id": tray.index,
                "tray_info_idx": preset.filament_id,
                "tray_color": tray.color or DEFAULT_COLOR,
                "nozzle_temp_min": preset.temp_min or tray.temp_min or 0,
                "nozzle_temp_max": preset.temp_max or tray.temp_max or 0,
                "tray_type": preset.type or tray.type,
            }
        }
        if not self._link.publish(payload):
            self.write_status = "not written: could not send to the printer"
            _LOGGER.warning("Preset not written to tray %d: could not send", tray_no)
            return
        self.write_status = f"tray {tray_no} set to {preset.name}"
        _LOGGER.info(
            "Wrote preset '%s' (%s, %s-%s °C) to tray %d",
            preset.name,
            preset.filament_id,
            payload["print"]["nozzle_temp_min"],
            payload["print"]["nozzle_temp_max"],
            tray_no,
        )

    # entities ---------------------------------------------------------------------

    def entities(self) -> list[Entity]:
        base = self._base
        with self._lock:
            catalog = self._cloud.catalog
            vendors = catalog.vendors()
            lines = catalog.lines(self.vendor) if self.vendor != NONE else []
            varieties = catalog.varieties(self.vendor, self.line) if self.line != NONE else []
        entities: list[Entity] = [
            (
                "sensor",
                "cloud_login",
                {
                    "name": "Bambu Cloud login",
                    "state_topic": f"{base}/cloud_login",
                    "json_attributes_topic": f"{base}/cloud_login/attributes",
                    "device_class": "enum",
                    "options": STATUSES,
                    "icon": "mdi:cloud-key-outline",
                },
            ),
            (
                "text",
                "bambu_code",
                {
                    "name": "Bambu login code",
                    "command_topic": f"{base}/bambu_code/set",
                    "state_topic": f"{base}/bambu_code",
                    "mode": "password",
                    "min": 0,
                    "max": 12,
                    "icon": "mdi:email-lock-outline",
                },
            ),
            (
                "button",
                "reload_presets",
                {
                    "name": "Reload presets",
                    "command_topic": f"{base}/reload_presets/set",
                    "payload_press": PRESS,
                    "icon": "mdi:cloud-refresh-outline",
                },
            ),
            _select(base, "preset_tray", "Preset tray", TRAYS, "mdi:tray"),
            _select(base, "preset_vendor", "Preset vendor", [NONE, *vendors], "mdi:factory"),
            _select(
                base,
                "preset_line",
                "Preset product line",
                [NONE, *lines],
                "mdi:format-list-bulleted",
            ),
            _select(
                base, "preset_variety", "Preset variety", [NONE, *varieties], "mdi:palette-outline"
            ),
            (
                "sensor",
                "selected_preset",
                {
                    "name": "Selected preset",
                    "state_topic": f"{base}/selected_preset",
                    "json_attributes_topic": f"{base}/selected_preset/attributes",
                    "icon": "mdi:printer-3d-nozzle-outline",
                },
            ),
            (
                "button",
                "write_preset",
                {
                    "name": "Write preset to tray",
                    "command_topic": f"{base}/write_preset/set",
                    "payload_press": PRESS,
                    "icon": "mdi:content-save-move-outline",
                },
            ),
        ]
        entities.extend(
            (
                "sensor",
                f"tray_{number}_filament",
                {
                    "name": f"Tray {number} filament",
                    "state_topic": f"{base}/tray_{number}_filament",
                    "json_attributes_topic": f"{base}/tray_{number}_filament/attributes",
                    "icon": "mdi:printer-3d-nozzle",
                },
            )
            for number in TRAYS
        )
        return entities

    def states(self) -> list[tuple[str, str]]:
        base = self._base
        with self._lock:
            preset = self.selected()
            selected_attrs: dict[str, Any] = {"write_status": self.write_status, "tray": self.tray}
            if preset is not None:
                selected_attrs |= {
                    "filament_id": preset.filament_id,
                    "type": preset.type,
                    "nozzle_temp_min": preset.temp_min,
                    "nozzle_temp_max": preset.temp_max,
                    "full_name": preset.full_name,
                }
            messages = [
                (f"{base}/cloud_login", self._cloud.status),
                (
                    f"{base}/cloud_login/attributes",
                    json.dumps(
                        {
                            "message": self._cloud.message,
                            "presets": len(self._cloud.catalog),
                            "presets_for_printer": self._cloud.catalog.fitting,
                            "presets_updated": self._cloud.catalog.fetched_at,
                        }
                    ),
                ),
                (f"{base}/bambu_code", ""),
                (f"{base}/preset_tray", self.tray),
                (f"{base}/preset_vendor", self.vendor),
                (f"{base}/preset_line", self.line),
                (f"{base}/preset_variety", self.variety),
                (f"{base}/selected_preset", preset.name if preset else "none"),
                (f"{base}/selected_preset/attributes", json.dumps(selected_attrs)),
            ]
            trays = {t.index: t for t in self._trays()}
            for number in TRAYS:
                state, attrs = self._tray_state(trays.get(int(number) - 1))
                messages.append((f"{base}/tray_{number}_filament", state))
                messages.append((f"{base}/tray_{number}_filament/attributes", json.dumps(attrs)))
        return messages

    def _tray_state(self, tray: Tray | None) -> tuple[str, dict[str, Any]]:
        if tray is None:
            return ("not reported", {})
        attrs: dict[str, Any] = {
            "filament_id": tray.filament_id or None,
            "type": tray.type or None,
            "color": _hex_color(tray.color),
            "nozzle_temp_min": tray.temp_min,
            "nozzle_temp_max": tray.temp_max,
        }
        if not tray.filament_id:
            return ("not set", attrs)
        preset = self._cloud.catalog.get(tray.filament_id)
        if preset is None:
            return (f"Unknown ({tray.filament_id})", attrs)
        attrs |= {"vendor": preset.vendor, "preset": preset.full_name}
        return (preset.name, attrs)


def _select(base: str, key: str, name: str, options: list[str], icon: str) -> Entity:
    return (
        "select",
        key,
        {
            "name": name,
            "state_topic": f"{base}/{key}",
            "command_topic": f"{base}/{key}/set",
            "options": options,
            "icon": icon,
        },
    )
