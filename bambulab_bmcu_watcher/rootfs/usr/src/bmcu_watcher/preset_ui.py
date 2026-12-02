"""Home Assistant entities for the cloud login, the preset choice and the trays.

Choosing works as a chain of selects: tray -> vendor -> product line -> variety.
Each list fills once the one above is chosen; a list with a single entry
chooses itself. "Write preset to tray" sends ams_filament_setting for the chosen
tray and keeps the tray's colour.

On printers with K (flow dynamics) profiles (cali_version >= 0) a fifth select
offers the printer's profiles for the chosen filament; writing also selects
that profile (extrusion_cali_sel, "Default" = -1). When a tray later reports
the default profile again for the same filament (e.g. after a printer
restart), the app selects the written profile once more while the printer is
idle.
"""

from __future__ import annotations

import itertools
import json
import logging
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from . import codes
from .cloud_service import STATUSES, CloudPresets
from .presets import Preset
from .printer_mqtt import Link
from .store import Store
from .trays import AMS_ID, SLOTS, Tray

_LOGGER = logging.getLogger(__name__)

TRAYS = [str(n) for n in range(1, SLOTS + 1)]
NONE = "-"
DEFAULT_COLOR = "FFFFFFFF"
# Short ids like the slicer's; retry uses 10000-19999.
SEQUENCE_IDS = range(40_000, 50_000)
PRESS = "PRESS"
K_DEFAULT = "Default"
K_STORE_KEY = "k_profiles"
K_REQUEST_SECONDS = 300.0
K_RESTORE_SECONDS = 600.0
DEFAULT_NOZZLE = "0.4"


@dataclass(frozen=True)
class KProfile:
    name: str
    cali_idx: int
    k_value: float | None
    filament_id: str

    @property
    def label(self) -> str:
        k = f" (K {self.k_value:.3f})" if self.k_value is not None else ""
        return f"{self.name}{k} #{self.cali_idx}"


Entity = tuple[str, str, dict[str, Any]]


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
        printer_data: Callable[[], Mapping[str, Any]] = dict,
        request_blocker: Callable[[], str | None] = lambda: None,
        store: Store | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._base = base
        self._cloud = cloud
        self._link = link
        self._trays = trays
        self._write_blocker = write_blocker
        self._publish = publish
        self._printer_data = printer_data
        self._request_blocker = request_blocker
        self._store = store
        self._clock = clock
        self.k_profile = K_DEFAULT
        self._k_profiles: dict[str, list[KProfile]] = {}
        self._k_requested: dict[str, float] = {}
        self._k_restored: dict[int, float] = {}
        self._k_supported_view = False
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
                # The K profile list follows the chosen preset.
                discovery = self._k_supported()
                self.k_profile = K_DEFAULT
                self._request_profiles()
            elif key == "preset_k_profile":
                labels = [p.label for p in self._profiles_for_selected()]
                self.k_profile = value if value in labels else K_DEFAULT
            else:
                return False
            if key in ("preset_tray", "preset_vendor", "preset_line"):
                self.k_profile = K_DEFAULT
                self._request_profiles()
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
        supported = self._k_supported()
        if supported != self._k_supported_view:
            self._k_supported_view = supported
            self._publish(True)
        view = tuple(self._trays())
        if view == self._tray_view:
            return
        self._tray_view = view
        self._restore_k_profiles()
        self._publish(False)

    def on_message(self, payload: Mapping[str, Any]) -> None:
        """Pick up the printer's answer with the K profiles."""
        section = payload.get("print")
        if not isinstance(section, Mapping) or section.get("command") != "extrusion_cali_get":
            return
        items = section.get("filaments")
        if not isinstance(items, list):
            return
        found: dict[str, list[KProfile]] = {}
        for item in items:
            profile = _k_profile(item)
            if profile is not None:
                found.setdefault(profile.filament_id, []).append(profile)
        requested = section.get("filament_id")
        with self._lock:
            if isinstance(requested, str) and requested:
                self._k_profiles[requested] = found.get(requested, [])
            for filament_id, profiles in found.items():
                self._k_profiles[filament_id] = profiles
            labels = [p.label for p in self._profiles_for_selected()]
            if self.k_profile not in labels:
                self.k_profile = K_DEFAULT
        _LOGGER.info(
            "The printer has %d K profile(s) for %s",
            sum(len(v) for v in found.values()),
            requested or "all filaments",
        )
        self._publish(True)

    # K profiles -----------------------------------------------------------------------

    def _k_supported(self) -> bool:
        version = codes.to_int(self._printer_data().get("cali_version"))
        return version is not None and version >= 0

    def _nozzle(self) -> str:
        value = self._printer_data().get("nozzle_diameter")
        return str(value) if value else DEFAULT_NOZZLE

    def _profiles_for_selected(self) -> list[KProfile]:
        preset = self.selected()
        if preset is None:
            return []
        return self._k_profiles.get(preset.filament_id, [])

    def _chosen_profile(self) -> KProfile | None:
        return next((p for p in self._profiles_for_selected() if p.label == self.k_profile), None)

    def _request_profiles(self) -> None:
        preset = self.selected()
        if preset is None or not self._k_supported():
            return
        now = self._clock()
        last = self._k_requested.get(preset.filament_id)
        if last is not None and now - last < K_REQUEST_SECONDS:
            return
        if self._request_blocker() is not None:
            return
        payload = {
            "print": {
                "sequence_id": str(next(self._seq)),
                "command": "extrusion_cali_get",
                "filament_id": preset.filament_id,
                "nozzle_diameter": self._nozzle(),
            }
        }
        if self._link.publish(payload):
            self._k_requested[preset.filament_id] = now

    def _select_k(self, tray: Tray, filament_id: str, cali_idx: int) -> bool:
        payload = {
            "print": {
                "sequence_id": str(next(self._seq)),
                "command": "extrusion_cali_sel",
                "ams_id": AMS_ID,
                "tray_id": tray.index,
                "slot_id": tray.index,
                "cali_idx": cali_idx,
                "filament_id": filament_id,
                "nozzle_diameter": self._nozzle(),
            }
        }
        return self._link.publish(payload)

    def _remember_k(self, slot: int, filament_id: str, cali_idx: int) -> None:
        if self._store is None:
            return
        saved = dict(self._store.get(K_STORE_KEY) or {})
        saved[str(slot)] = {"filament_id": filament_id, "cali_idx": cali_idx}
        self._store.set(K_STORE_KEY, saved)

    def _restore_k_profiles(self) -> None:
        """Select a written K profile again when a tray fell back to the default."""
        if self._store is None or not self._k_supported():
            return
        saved = self._store.get(K_STORE_KEY) or {}
        now = self._clock()
        for tray in self._trays():
            entry = saved.get(str(tray.index + 1)) or {}
            cali_idx = entry.get("cali_idx")
            if not isinstance(cali_idx, int) or cali_idx < 0 or tray.cali_idx != -1:
                continue
            if entry.get("filament_id") != tray.filament_id:
                continue
            last = self._k_restored.get(tray.index)
            if last is not None and now - last < K_RESTORE_SECONDS:
                continue
            if self._write_blocker() is not None:
                return
            self._k_restored[tray.index] = now
            if self._select_k(tray, tray.filament_id, cali_idx):
                _LOGGER.info(
                    "Tray %d fell back to the default K profile; selecting #%d again",
                    tray.index + 1,
                    cali_idx,
                )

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
        if not self._k_supported():
            return
        profile = self._chosen_profile()
        cali_idx = profile.cali_idx if profile is not None else -1
        filament_id = profile.filament_id if profile is not None else preset.filament_id
        if self._select_k(tray, filament_id, cali_idx):
            self._remember_k(tray_no, filament_id, cali_idx)
            name = profile.name if profile is not None else "default"
            self.write_status += f", K profile {name}"
            _LOGGER.info("Selected K profile %s (#%d) for tray %d", name, cali_idx, tray_no)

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
        ]
        if self._k_supported():
            with self._lock:
                labels = [p.label for p in self._profiles_for_selected()]
            entities.append(
                _select(
                    base,
                    "preset_k_profile",
                    "Preset K profile",
                    [K_DEFAULT, *labels],
                    "mdi:chart-bell-curve-cumulative",
                )
            )
        entities += [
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
                (f"{base}/preset_k_profile", self.k_profile),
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


def _k_profile(item: Any) -> KProfile | None:
    if not isinstance(item, Mapping):
        return None
    cali_idx = codes.to_int(item.get("cali_idx"))
    filament_id = item.get("filament_id")
    if cali_idx is None or not isinstance(filament_id, str) or not filament_id:
        return None
    raw = item.get("k_value")
    try:
        k_value = float(raw) if raw is not None else None
    except (TypeError, ValueError):
        k_value = None
    return KProfile(str(item.get("name") or "K profile"), cali_idx, k_value, filament_id)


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
