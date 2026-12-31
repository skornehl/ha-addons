"""Load and validate the app options from /data/options.json."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

_LOGGER = logging.getLogger(__name__)

# Seconds between a BMCU start error and the resend. Field data from a P1S
# (01.10.00.00) with a BMCU, 2026-11-30 to 12-02: of 11 starts 5-7 s after a
# 0500-409D, 1 printed, 3 got the error again and 7 made the printer restart its
# network module. Of 8 starts 75-262 s after the error, 4 printed and none
# restarted anything.
DEFAULT_WAIT_SECONDS = 90
MIN_WAIT_SECONDS = 60
MAX_WAIT_SECONDS = 300

OPTIONS_PATH = Path("/data/options.json")

PRINTER_PORT = 8883
PRINTER_USERNAME = "bblp"

# print_error 0x050X409D: print start rejected by the AMS/BMCU check (X = AMS index 0-3).
DEFAULT_ERROR_CODES = ("0500409D", "0501409D", "0502409D", "0503409D")
# HMS 050X_0400_0001_0044: "The firmware of AMS X does not match the printer" (warning only).
DEFAULT_SUPPRESS_HMS_CODES = (
    "0500040000010044",
    "0501040000010044",
    "0502040000010044",
    "0503040000010044",
)
LOG_LEVELS = ("debug", "info", "warning", "error")
MODES = ("observe", "retry")

_SERIAL_RE = re.compile(r"^[0-9A-Z]{10,20}$")
_HOST_RE = re.compile(r"^[A-Za-z0-9.\-:]+$")
_ERROR_CODE_RE = re.compile(r"^[0-9A-Fa-f]{8}$")
_HMS_CODE_RE = re.compile(r"^[0-9A-Fa-f]{16}$")
_NOTIFY_RE = re.compile(r"^notify\.[a-z0-9_]+$")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class ConfigError(ValueError):
    """Raised when the options are missing or invalid."""


@dataclass(frozen=True)
class Config:
    """Validated app options."""

    printer_host: str
    printer_serial: str
    access_code: str = field(repr=False)
    error_codes: frozenset[int] = frozenset(int(c, 16) for c in DEFAULT_ERROR_CODES)
    suppress_hms_codes: frozenset[str] = frozenset(DEFAULT_SUPPRESS_HMS_CODES)
    log_level: str = "info"
    mode: str = "observe"
    max_retries: int = 5
    retry_countdown_seconds: int = DEFAULT_WAIT_SECONDS
    ready_timeout_seconds: int = 20
    ha_mqtt_discovery: bool = True
    notify_service: str | None = None
    bambu_email: str | None = field(default=None, repr=False)
    bambu_password: str | None = field(default=None, repr=False)
    update_spools_on_refresh: bool = False
    cold_pull_enabled: bool = False

    @property
    def report_topic(self) -> str:
        return f"device/{self.printer_serial}/report"

    @property
    def request_topic(self) -> str:
        return f"device/{self.printer_serial}/request"


def load(path: Path = OPTIONS_PATH) -> Config:
    """Read the options file written by the Supervisor."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as err:
        raise ConfigError(f"options file {path} not found") from err
    except (OSError, json.JSONDecodeError) as err:
        raise ConfigError(f"cannot read options file {path}: {err}") from err
    if not isinstance(raw, dict):
        raise ConfigError("options file does not contain an object")
    return from_mapping(raw)


def from_mapping(options: Mapping[str, Any]) -> Config:
    """Validate the options and build a Config. Collects all problems at once."""
    problems: list[str] = []

    host = str(options.get("printer_host") or "").strip()
    if not host:
        problems.append("printer_host is empty")
    elif not _HOST_RE.match(host):
        problems.append(
            "printer_host must be a plain IP address or host name "
            "(no scheme, no port, no brackets around IPv6)"
        )

    serial = str(options.get("printer_serial") or "").strip().upper()
    if not _SERIAL_RE.match(serial):
        problems.append("printer_serial must be 10-20 characters A-Z/0-9")

    access_code = str(options.get("access_code") or "").strip()
    if not access_code:
        problems.append("access_code is empty")

    error_codes = _parse_codes(
        options.get("error_codes", DEFAULT_ERROR_CODES), _ERROR_CODE_RE, "error_codes", problems
    )
    suppress_hms = _parse_codes(
        options.get("suppress_hms_codes", DEFAULT_SUPPRESS_HMS_CODES),
        _HMS_CODE_RE,
        "suppress_hms_codes",
        problems,
    )

    log_level = str(options.get("log_level") or "info").lower()
    if log_level not in LOG_LEVELS:
        problems.append(f"log_level must be one of {', '.join(LOG_LEVELS)}")

    mode = str(options.get("mode") or "observe").lower()
    if mode not in MODES:
        problems.append(f"mode must be one of {', '.join(MODES)}")
    max_retries = _parse_int(options, "max_retries", 5, (1, 10), problems)
    countdown = _parse_int(
        options, "retry_countdown_seconds", DEFAULT_WAIT_SECONDS, (1, MAX_WAIT_SECONDS), problems
    )
    if countdown < MIN_WAIT_SECONDS:
        # Up to 0.7.x this counted from "printer ready" and defaulted to 3 s.
        _LOGGER.warning(
            "retry_countdown_seconds %d is shorter than %d s; fast resends fail and can make "
            "the printer restart its network module, using %d s",
            countdown,
            MIN_WAIT_SECONDS,
            DEFAULT_WAIT_SECONDS,
        )
        countdown = DEFAULT_WAIT_SECONDS
    ready_timeout = _parse_int(options, "ready_timeout_seconds", 20, (5, 120), problems)

    discovery = options.get("ha_mqtt_discovery", True)
    if not isinstance(discovery, bool):
        problems.append("ha_mqtt_discovery must be true or false")
        discovery = True
    notify_service = str(options.get("notify_service") or "").strip() or None
    if notify_service is not None and not _NOTIFY_RE.match(notify_service):
        problems.append("notify_service must look like notify.mobile_app_phone")

    bambu_email = str(options.get("bambu_email") or "").strip() or None
    if bambu_email is not None and not _EMAIL_RE.match(bambu_email):
        problems.append("bambu_email must be the e-mail address of the Bambu account")
    bambu_password = str(options.get("bambu_password") or "") or None
    update_spools = options.get("update_spools_on_refresh", False)
    if not isinstance(update_spools, bool):
        problems.append("update_spools_on_refresh must be true or false")
        update_spools = False

    cold_pull = options.get("cold_pull_enabled", False)
    if not isinstance(cold_pull, bool):
        problems.append("cold_pull_enabled must be true or false")
        cold_pull = False

    if problems:
        raise ConfigError("; ".join(problems))

    return Config(
        printer_host=host,
        printer_serial=serial,
        access_code=access_code,
        error_codes=frozenset(int(c, 16) for c in error_codes),
        suppress_hms_codes=frozenset(c.upper() for c in suppress_hms),
        log_level=log_level,
        mode=mode,
        max_retries=max_retries,
        retry_countdown_seconds=countdown,
        ready_timeout_seconds=ready_timeout,
        ha_mqtt_discovery=discovery,
        notify_service=notify_service,
        bambu_email=bambu_email,
        bambu_password=bambu_password,
        update_spools_on_refresh=update_spools,
        cold_pull_enabled=cold_pull,
    )


def _parse_int(
    options: Mapping[str, Any],
    name: str,
    default: int,
    bounds: tuple[int, int],
    problems: list[str],
) -> int:
    low, high = bounds
    value = options.get(name, default)
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        problems.append(f"{name} must be a whole number from {low} to {high}")
        return default
    return value


def _parse_codes(
    value: object, pattern: re.Pattern[str], name: str, problems: list[str]
) -> list[str]:
    if isinstance(value, str) or not isinstance(value, Iterable):
        problems.append(f"{name} must be a list")
        return []
    codes = [str(item).strip() for item in value]
    bad = [code for code in codes if not pattern.match(code)]
    if bad:
        problems.append(f"{name} has invalid entries: {', '.join(bad)}")
    return [code for code in codes if pattern.match(code)]
