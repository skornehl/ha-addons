"""The account's own filament presets, as Bambu Studio syncs them to the cloud.

The printer only knows a tray's ``tray_info_idx``. For an own preset that is
``P`` plus seven hex digits, derived from the preset's name and the account, so
it cannot be turned back into a name; the cloud list can.

Choices for the trays are offered as vendor -> product line -> variety, split
from the preset name: "Sunlu PLA 2.0 Silk @Bambu Lab P1S 0.4 nozzle" becomes
Sunlu / PLA 2.0 / Silk.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass
from typing import Any

PRINTER_MODEL = "P1S"
NOZZLE = "0.4"
OTHER_VENDOR = "Other"
STANDARD_VARIETY = "Standard"
# Tokens that belong to the product line rather than the variety: versions
# ("2.0", "V2") and common line suffixes.
_LINE_SUFFIX = re.compile(r"^(\d+(\.\d+)*|v\d+(\.\d+)*|\+|plus|pro|hf|hs|max|lite|ii)$", re.I)


@dataclass(frozen=True)
class Preset:
    name: str  # without the " @printer" part
    filament_id: str
    setting_id: str
    vendor: str
    type: str
    temp_min: int | None
    temp_max: int | None
    printer: str  # the " @..." part, "" if none
    fits: bool  # usable on a P1S with a 0.4 mm nozzle

    @property
    def full_name(self) -> str:
        return f"{self.name} @{self.printer}" if self.printer else self.name


def _int(value: Any) -> int | None:
    if isinstance(value, list):
        value = value[0] if value else None
    try:
        return int(float(str(value)))
    except (TypeError, ValueError):
        return None


def _text(value: Any) -> str:
    if isinstance(value, list):
        return ", ".join(str(v) for v in value)
    return "" if value is None else str(value)


def printer_fits(printers: str) -> bool:
    """Whether a printer description ("Bambu Lab P1S 0.4 nozzle") means our printer."""
    lowered = printers.lower()
    return PRINTER_MODEL.lower() in lowered and f"{NOZZLE} nozzle" in lowered


def needs_details(item: Mapping[str, Any]) -> bool:
    """A preset without " @printer" in its name: only its details say where it fits."""
    return " @" not in str(item.get("name") or "")


def details_fit(details: Mapping[str, Any]) -> bool:
    setting = details.get("setting")
    if not isinstance(setting, Mapping):
        return False
    printers = _text(setting.get("compatible_printers")).strip()
    # Empty means "all printers" in Bambu Studio.
    return not printers or printer_fits(printers)


def parse(settings: Mapping[str, Any], fitting_details: Iterable[str] = ()) -> list[Preset]:
    """Own filament presets from the slicer settings list.

    fitting_details: setting ids of presets without " @printer" whose details
    say they fit the P1S with 0.4 mm nozzle.
    """
    fitting = set(fitting_details)
    filament = settings.get("filament")
    private = filament.get("private") if isinstance(filament, Mapping) else None
    presets: list[Preset] = []
    for item in private if isinstance(private, list) else []:
        if not isinstance(item, Mapping):
            continue
        filament_id = str(item.get("filament_id") or "").strip()
        full = str(item.get("name") or "").strip()
        if not filament_id or not full:
            continue
        name, _, printer = full.partition(" @")
        temps = item.get("nozzle_temperature")
        low = _int(temps[0]) if isinstance(temps, list) and temps else None
        high = _int(temps[1]) if isinstance(temps, list) and len(temps) > 1 else low
        setting_id = str(item.get("setting_id") or "")
        presets.append(
            Preset(
                name=name.strip(),
                filament_id=filament_id,
                setting_id=setting_id,
                vendor=str(item.get("filament_vendor") or "").strip() or OTHER_VENDOR,
                type=str(item.get("filament_type") or "").strip(),
                temp_min=low,
                temp_max=high,
                printer=printer.strip(),
                fits=printer_fits(printer) if printer else setting_id in fitting,
            )
        )
    return presets


def split_name(preset: Preset) -> tuple[str, str]:
    """(product line, variety) from the preset name, without the vendor."""
    rest = preset.name
    vendor = preset.vendor
    if vendor != OTHER_VENDOR and rest.lower().startswith(vendor.lower()):
        rest = rest[len(vendor) :]
    tokens = rest.split()
    if not tokens:
        return (preset.type or OTHER_VENDOR, STANDARD_VARIETY)
    start = 0
    kind = preset.type.upper()
    if kind and not tokens[0].upper().startswith(kind):
        for index, token in enumerate(tokens):
            if token.upper().startswith(kind):
                start = index
                break
    end = start + 1
    while end < len(tokens) and _LINE_SUFFIX.match(tokens[end]):
        end += 1
    line = " ".join(tokens[start:end])
    variety = " ".join(tokens[:start] + tokens[end:]) or STANDARD_VARIETY
    return (line, variety)


class Catalog:
    """Presets by id, and the vendor -> line -> variety tree of those that fit."""

    def __init__(self, presets: Iterable[Preset] = (), fetched_at: float | None = None) -> None:
        self.presets = list(presets)
        self.fetched_at = fetched_at
        self._by_id: dict[str, Preset] = {}
        for preset in self.presets:
            known = self._by_id.get(preset.filament_id)
            if known is None or (preset.fits and not known.fits):
                self._by_id[preset.filament_id] = preset
        self._tree: dict[str, dict[str, dict[str, Preset]]] = {}
        for preset in sorted((p for p in self.presets if p.fits), key=lambda p: p.name.lower()):
            line, variety = split_name(preset)
            varieties = self._tree.setdefault(preset.vendor, {}).setdefault(line, {})
            label = variety if variety not in varieties else f"{variety} ({preset.filament_id})"
            varieties[label] = preset

    def __len__(self) -> int:
        return len(self.presets)

    @property
    def fitting(self) -> int:
        return sum(1 for p in self.presets if p.fits)

    def vendors(self) -> list[str]:
        return sorted(self._tree, key=str.lower)

    def lines(self, vendor: str) -> list[str]:
        return sorted(self._tree.get(vendor, {}), key=str.lower)

    def varieties(self, vendor: str, line: str) -> list[str]:
        return sorted(self._tree.get(vendor, {}).get(line, {}), key=str.lower)

    def find(self, vendor: str, line: str, variety: str) -> Preset | None:
        return self._tree.get(vendor, {}).get(line, {}).get(variety)

    def locate(self, filament_id: str) -> tuple[str, str, str] | None:
        """Where a filament id sits in the tree, for preselecting a tray's preset."""
        for vendor, lines in self._tree.items():
            for line, varieties in lines.items():
                for variety, preset in varieties.items():
                    if preset.filament_id == filament_id:
                        return (vendor, line, variety)
        return None

    def get(self, filament_id: str) -> Preset | None:
        return self._by_id.get(filament_id)

    # persistence -------------------------------------------------------------------

    def to_json(self) -> dict[str, Any]:
        return {"fetched_at": self.fetched_at, "presets": [asdict(p) for p in self.presets]}

    @classmethod
    def from_json(cls, data: Any) -> Catalog:
        if not isinstance(data, Mapping):
            return cls()
        presets = []
        for item in data.get("presets") or []:
            try:
                presets.append(Preset(**item))
            except TypeError:
                continue
        fetched_at = data.get("fetched_at")
        return cls(presets, fetched_at if isinstance(fetched_at, (int, float)) else None)
