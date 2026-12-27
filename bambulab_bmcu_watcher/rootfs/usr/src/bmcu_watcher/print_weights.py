"""The slicer's filament weight per tray, read from the Bambu Lab integration.

The printer never reports it over MQTT. The integration (ha-bambulab) loads the
print file anyway and shows the weight as a sensor with one attribute per tray
("AMS 1 Tray 3": 198.0). Reading that sensor costs the printer nothing; a
second FTP download during a print start would.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol

from .trays import AMS_ID, SLOTS

_TRAY_RE = re.compile(r"^AMS (\d+) Tray (\d+)$")
_EXTERNAL_RE = re.compile(r"^External Spool( \d+)?$")

# Weight sensors on the integration's device with this serial number. The app's
# own weight sensors sit on an MQTT device and do not match.
_FIND_TEMPLATE = """
{%- set ns = namespace(found=[]) -%}
{%- for s in states.sensor
      if s.attributes.get('device_class') == 'weight'
      and s.attributes.get('unit_of_measurement') == 'g' -%}
  {%- set ids = device_attr(s.entity_id, 'identifiers') | string -%}
  {%- if "'bambu_lab'" in ids and serial in ids -%}
    {%- set ns.found = ns.found + [s.entity_id] -%}
  {%- endif -%}
{%- endfor -%}
{{ ns.found | to_json }}
"""


class CoreReader(Protocol):
    def render_template(self, template: str, variables: Mapping[str, Any]) -> str: ...

    def get_state(self, entity_id: str) -> Mapping[str, Any]: ...


@dataclass(frozen=True)
class WeightsResult:
    """One reading: grams per slot 0-3, None while nothing usable is there."""

    entity_id: str | None
    weights: dict[int, float] | None


class PrintWeights:
    """Blocking; runs in the background caller's thread."""

    def __init__(self, core: CoreReader, serial: str) -> None:
        self._core = core
        self._serial = serial
        self._entity_id: str | None = None

    def read(self) -> WeightsResult:
        if self._entity_id is not None:
            weights = parse(self._core.get_state(self._entity_id))
            if weights is not None:
                return WeightsResult(self._entity_id, weights)
        found = self._find()
        for entity_id in found:
            weights = parse(self._core.get_state(entity_id))
            if weights is not None:
                self._entity_id = entity_id
                return WeightsResult(entity_id, weights)
        return WeightsResult(found[0] if found else None, None)

    def _find(self) -> list[str]:
        text = self._core.render_template(_FIND_TEMPLATE, {"serial": self._serial})
        found = json.loads(text)
        return [e for e in found if isinstance(e, str) and e.startswith("sensor.")]


def parse(state: Mapping[str, Any]) -> dict[int, float] | None:
    """Grams per slot of the BMCU from the sensor's attributes."""
    attributes = state.get("attributes")
    if not isinstance(attributes, Mapping):
        return None
    weights: dict[int, float] = {}
    usable = False
    for name, value in attributes.items():
        tray = _TRAY_RE.match(str(name))
        if tray is None and not _EXTERNAL_RE.match(str(name)):
            continue
        try:
            grams = float(value)
        except (TypeError, ValueError):
            continue
        usable = True
        if tray is None or int(tray[1]) != AMS_ID + 1 or not 1 <= int(tray[2]) <= SLOTS:
            continue  # the external spool or another AMS
        if grams > 0:
            weights[int(tray[2]) - 1] = grams
    return weights if usable else None
