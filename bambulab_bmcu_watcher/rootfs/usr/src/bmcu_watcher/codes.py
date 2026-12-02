"""Bambu Lab error codes: decoding and the few codes this app cares about."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

# print_error values
PRINT_ERROR_TASK_CANCELLED = 0x0300400C
PRINT_ERROR_DEVICE_BUSY = 0x05004004

# HMS long codes (attr + code, 16 hex digits)
HMS_MQTT_VERIFY_FAILED = "0500050000010007"

_AMS_MODULE = 0x05
# Filament path errors of an AMS: print_error 0x07UU8xxx, HMS 07UU_2S00_xxxx_xxxx
# (UU = AMS unit, S = slot 0-3).
_AMS_PATH_MODULE = 0x07
_HEX = frozenset("0123456789ABCDEF")

_SLOT_HMS = {
    "00020001": "ran out of filament; insert new filament",
    "00020002": "is empty; insert filament",
    "00020003": "filament may be broken inside the AMS",
    "00020004": "filament may be broken or stuck in the tool head",
    "00020005": (
        "ran out of filament and purging the old filament failed; "
        "check the tool head for stuck filament"
    ),
    "00030001": "ran out of filament; the printer uses up what is left in the tube",
    "00030002": "ran out of filament; switched to a slot with the same filament",
}
# Run-out codes that end in a pause unless the filament comes back.
SLOT_RUNOUT_CODES = frozenset({"00030001", "00020001"})

_AMS_PRINT_ERRORS = {
    0x8001: "failed to cut the filament; check the cutter",
    0x8002: "the filament cutter is stuck",
    0x8003: (
        "failed to pull the filament out of the extruder; the extruder may be clogged "
        "or the filament is broken or stuck in the tool head"
    ),
    0x8004: (
        "failed to pull the filament back; the spool or the filament end may be stuck in the path"
    ),
    0x8005: "failed to feed the filament out; check the filament tip and the PTFE tubes",
    0x8006: (
        "could not feed the filament into the extruder; the filament may be tangled "
        "or the spool stuck"
    ),
    0x8007: "extruding the filament failed; the extruder may be clogged",
    0x8010: "the assist motor is overloaded; the filament may be tangled or the spool stuck",
}


@dataclass(frozen=True)
class SlotHms:
    """An HMS code about one AMS slot."""

    ams: int
    slot: int  # 0-3
    code: str  # the last 8 hex digits


def ams_letter(index: int) -> str:
    """0 -> 'A', the way Bambu names AMS units."""
    return chr(ord("A") + index) if 0 <= index < 26 else str(index)


def to_int(value: Any) -> int | None:
    """Coerce a JSON value (int or numeric string) to int."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        text = value.strip()
        try:
            return int(text, 16) if text.lower().startswith("0x") else int(text)
        except ValueError:
            return None
    return None


def print_error_hex(value: int) -> str:
    """0x0500409D -> '0500409D'."""
    return f"{value & 0xFFFFFFFF:08X}"


def format_print_error(value: int) -> str:
    """0x0500409D -> '0500_409D' (the way Bambu writes it)."""
    code = print_error_hex(value)
    return f"{code[:4]}_{code[4:]}"


def hms_code(attr: int, code: int) -> str:
    """Build the 16-digit HMS code from the attr and code fields."""
    return f"{attr & 0xFFFFFFFF:08X}{code & 0xFFFFFFFF:08X}"


def format_hms(long_code: str) -> str:
    """'0500040000010044' -> '0500_0400_0001_0044'."""
    code = long_code.upper()
    return "_".join(code[i : i + 4] for i in range(0, len(code), 4))


def parse_hms(value: Any) -> tuple[str, ...]:
    """Turn the report's hms list into sorted long codes; malformed entries are skipped."""
    if not isinstance(value, list):
        return ()
    codes = set()
    for item in value:
        if not isinstance(item, dict):
            continue
        attr = to_int(item.get("attr"))
        code = to_int(item.get("code"))
        if attr is None or code is None:
            continue
        codes.add(hms_code(attr, code))
    return tuple(sorted(codes))


def ams_index(print_error: int) -> int | None:
    """AMS unit index encoded in an AMS print_error (0x050X....), else None."""
    if (print_error >> 24) & 0xFF != _AMS_MODULE:
        return None
    return (print_error >> 16) & 0xFF


def is_bmcu_start_error(print_error: int, configured: frozenset[int]) -> bool:
    return print_error in configured


def describe_print_error(value: int) -> str:
    if value == 0:
        return "no error"
    if value == PRINT_ERROR_TASK_CANCELLED:
        return "task cancelled"
    if value == PRINT_ERROR_DEVICE_BUSY:
        return "device busy, cannot start a new task"
    if value & 0xFF00FFFF == 0x0500409D:
        return (
            f"firmware of AMS {ams_index(value)} does not match the printer, print start rejected"
        )
    if (value >> 24) & 0xFF == _AMS_PATH_MODULE and value & 0xFFFF in _AMS_PRINT_ERRORS:
        return f"AMS {ams_letter((value >> 16) & 0xFF)}: {_AMS_PRINT_ERRORS[value & 0xFFFF]}"
    return "unknown"


def parse_slot_hms(long_code: str) -> SlotHms | None:
    """Split 07UU_2S00_xxxx_xxxx into AMS unit, slot and code; None for other codes."""
    code = long_code.upper()
    if len(code) != 16 or not all(c in _HEX for c in code):
        return None
    if int(code[:2], 16) != _AMS_PATH_MODULE or code[4] != "2" or code[6:8] != "00":
        return None
    if code[5] not in "0123":
        return None
    return SlotHms(ams=int(code[2:4], 16), slot=int(code[5]), code=code[8:])


def describe_hms(long_code: str) -> str:
    code = long_code.upper()
    if code == HMS_MQTT_VERIFY_FAILED:
        return "MQTT command verification failed (printer rejects unsigned commands)"
    if code.startswith("050") and code[4:] == "040000010044":
        return f"firmware of AMS {code[3]} does not match the printer"
    if code.startswith("050") and code[4:] == "060000010010":
        return f"AMS {code[3]} warning that OrcaStudio hides (meaning unknown)"
    slot = parse_slot_hms(code)
    if slot is not None and slot.code in _SLOT_HMS:
        return f"AMS {ams_letter(slot.ams)} slot {slot.slot + 1} {_SLOT_HMS[slot.code]}"
    return "unknown"
