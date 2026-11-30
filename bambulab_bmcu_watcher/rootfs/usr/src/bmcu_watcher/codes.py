"""Bambu Lab error codes: decoding and the few codes this app cares about."""

from __future__ import annotations

from typing import Any

# print_error values
PRINT_ERROR_TASK_CANCELLED = 0x0300400C
PRINT_ERROR_DEVICE_BUSY = 0x05004004

# HMS long codes (attr + code, 16 hex digits)
HMS_MQTT_VERIFY_FAILED = "0500050000010007"

_AMS_MODULE = 0x05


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
    return "unknown"


def describe_hms(long_code: str) -> str:
    code = long_code.upper()
    if code == HMS_MQTT_VERIFY_FAILED:
        return "MQTT command verification failed (printer rejects unsigned commands)"
    if code.startswith("050") and code[4:] == "040000010044":
        return f"firmware of AMS {code[3]} does not match the printer"
    if code.startswith("050") and code[4:] == "060000010010":
        return f"AMS {code[3]} warning that OrcaStudio hides (meaning unknown)"
    return "unknown"
