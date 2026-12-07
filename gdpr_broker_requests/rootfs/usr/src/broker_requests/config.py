"""Load and validate the app options from /data/options.json.

The options hold personal data (name, addresses, birth date, e-mail) and the
mailbox passwords. None of it is logged; ``repr`` of the dataclasses hides it.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any

from .directory import PACK_ADDRESS_BROKERS, PACK_CREDIT_AGENCIES, Broker, Element

OPTIONS_PATH = Path("/data/options.json")

MODES = ("dry_run", "send")
KINDS = ("erasure", "objection", "access")
LOG_LEVELS = ("debug", "info", "warning", "error")
SMTP_SECURITY = ("starttls", "ssl", "none")
IMAP_SECURITY = ("ssl", "starttls")

_EMAIL_RE = re.compile(r"^[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+$")
_HOST_RE = re.compile(r"^[A-Za-z0-9.\-:]+$")
_NOTIFY_RE = re.compile(r"^notify\.[a-z0-9_]+$")
_SLUG_RE = re.compile(r"[^a-z0-9]+")

# Shown instead of missing personal data while the app only previews mails.
PLACEHOLDER_NAME = "Max Mustermann"
PLACEHOLDER_EMAIL = "max.mustermann@example.org"
PLACEHOLDER_ADDRESS = "Musterstraße 1, 12345 Musterstadt"
PLACEHOLDER_BIRTH_DATE = date(1970, 1, 1)


class ConfigError(ValueError):
    """Raised when the options are missing or invalid."""


@dataclass(frozen=True, repr=False)
class Identity:
    name: str
    email: str
    address: str
    previous_addresses: tuple[str, ...] = ()
    birth_date: date | None = None
    placeholder: bool = False

    def __repr__(self) -> str:
        return "Identity(<personal data>)"


@dataclass(frozen=True)
class Smtp:
    host: str
    port: int
    security: str
    username: str
    password: str = field(repr=False)
    from_address: str = field(repr=False, default="")


@dataclass(frozen=True)
class Imap:
    host: str
    port: int
    security: str
    username: str
    password: str = field(repr=False)
    folder: str = "INBOX"
    sent_folder: str | None = None


@dataclass(frozen=True)
class Config:
    mode: str
    identity: Identity
    smtp: Smtp | None = None
    imap: Imap | None = None
    packs: tuple[str, ...] = (PACK_ADDRESS_BROKERS, PACK_CREDIT_AGENCIES)
    exclude_brokers: frozenset[str] = frozenset()
    custom_brokers: tuple[Broker, ...] = ()
    resend_months: int = 6
    check_interval_minutes: int = 30
    send_pause_seconds: int = 20
    ha_mqtt_discovery: bool = True
    notify_service: str | None = None
    log_level: str = "info"
    warnings: tuple[str, ...] = ()

    @property
    def dry_run(self) -> bool:
        return self.mode != "send"

    def redact(self, text: object) -> str:
        """``text`` without your name, address or logins (for logs and notifications).

        Server messages often repeat the sender address ("<max@...>: Sender
        address rejected"); the log must not carry it.
        """
        out = str(text)
        secrets = {self.identity.name, self.identity.email}
        for server in (self.smtp, self.imap):
            if server is not None:
                secrets.add(server.username)
        if self.smtp is not None:
            secrets.add(self.smtp.from_address)
        for secret in sorted((s for s in secrets if s and len(s) >= 3), key=len, reverse=True):
            out = re.sub(re.escape(secret), "<you>", out, flags=re.IGNORECASE)
        return out


def load(path: Path = OPTIONS_PATH) -> Config:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as err:
        raise ConfigError(f"options file {path} not found") from err
    except (OSError, json.JSONDecodeError) as err:
        raise ConfigError(f"cannot read options file {path}: {err}") from err
    if not isinstance(raw, dict):
        raise ConfigError("options file does not contain an object")
    return from_mapping(raw)


def parse_birth_date(value: str) -> date:
    for fmt in ("%Y-%m-%d", "%d.%m.%Y"):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            continue
    raise ValueError(value)


def slugify(name: str) -> str:
    return "custom-" + (_SLUG_RE.sub("-", name.lower()).strip("-") or "broker")


def from_mapping(options: Mapping[str, Any]) -> Config:
    """Validate the options. Collects all problems at once."""
    problems: list[str] = []
    warnings: list[str] = []

    mode = str(options.get("mode") or "dry_run").lower()
    if mode not in MODES:
        problems.append(f"mode must be one of {', '.join(MODES)}")
        mode = "dry_run"
    sending = mode == "send"

    identity = _identity(options, sending, problems, warnings)
    smtp = _smtp(options, identity, problems, warnings)
    if sending and smtp is None:
        problems.append("mode send needs smtp_host, smtp_username and smtp_password")
    imap = _imap(options, smtp, problems, warnings)
    if sending and imap is None:
        warnings.append("no IMAP mailbox set: replies are not matched, set the status by hand")

    packs = []
    if options.get("address_brokers", True) is True:
        packs.append(PACK_ADDRESS_BROKERS)
    if options.get("credit_agencies", True) is True:
        packs.append(PACK_CREDIT_AGENCIES)

    exclude = frozenset(
        str(s).strip().lower()
        for s in _list(options, "exclude_brokers", problems)
        if str(s).strip()
    )
    custom = _custom_brokers(_list(options, "custom_brokers", problems), problems)

    resend = _int(options, "resend_months", 6, (0, 36), problems)
    interval = _int(options, "check_interval_minutes", 30, (5, 1440), problems)
    pause = _int(options, "send_pause_seconds", 20, (1, 600), problems)

    discovery = options.get("ha_mqtt_discovery", True)
    if not isinstance(discovery, bool):
        problems.append("ha_mqtt_discovery must be true or false")
        discovery = True
    notify_service = str(options.get("notify_service") or "").strip() or None
    if notify_service is not None and not _NOTIFY_RE.match(notify_service):
        problems.append("notify_service must look like notify.mobile_app_phone")
    log_level = str(options.get("log_level") or "info").lower()
    if log_level not in LOG_LEVELS:
        problems.append(f"log_level must be one of {', '.join(LOG_LEVELS)}")
        log_level = "info"

    if problems:
        raise ConfigError("; ".join(problems))
    return Config(
        mode=mode,
        identity=identity,
        smtp=smtp,
        imap=imap,
        packs=tuple(packs),
        exclude_brokers=exclude,
        custom_brokers=custom,
        resend_months=resend,
        check_interval_minutes=interval,
        send_pause_seconds=pause,
        ha_mqtt_discovery=discovery,
        notify_service=notify_service,
        log_level=log_level,
        warnings=tuple(warnings),
    )


def _text(options: Mapping[str, Any], name: str) -> str:
    value = options.get(name)
    return "" if value is None else str(value).strip()


def _identity(
    options: Mapping[str, Any], sending: bool, problems: list[str], warnings: list[str]
) -> Identity:
    name = _text(options, "full_name")
    email = _text(options, "email")
    address = _text(options, "address")
    previous = tuple(
        str(a).strip() for a in _list(options, "previous_addresses", problems) if str(a).strip()
    )
    birth_raw = _text(options, "birth_date")
    birth: date | None = None
    if birth_raw:
        try:
            birth = parse_birth_date(birth_raw)
        except ValueError:
            problems.append("birth_date must look like 1970-01-31 or 31.01.1970")
    if email and not _EMAIL_RE.match(email):
        problems.append("email is not an e-mail address")

    missing = [n for n, v in (("full_name", name), ("email", email), ("address", address)) if not v]
    if not missing:
        return Identity(name, email, address, previous, birth)
    if sending:
        problems.append(f"mode send needs {', '.join(missing)}")
        return Identity(name, email, address, previous, birth)
    warnings.append(f"{', '.join(missing)} not set: the preview uses placeholder data")
    return Identity(
        name or PLACEHOLDER_NAME,
        email or PLACEHOLDER_EMAIL,
        address or PLACEHOLDER_ADDRESS,
        previous,
        birth if birth_raw else PLACEHOLDER_BIRTH_DATE,
        placeholder=True,
    )


def _smtp(
    options: Mapping[str, Any], identity: Identity, problems: list[str], warnings: list[str]
) -> Smtp | None:
    host = _text(options, "smtp_host")
    if not host:
        return None
    if not _HOST_RE.match(host):
        problems.append("smtp_host must be a plain host name")
    security = _text(options, "smtp_security").lower() or "starttls"
    if security not in SMTP_SECURITY:
        problems.append(f"smtp_security must be one of {', '.join(SMTP_SECURITY)}")
    default_port = 465 if security == "ssl" else 587
    port = _int(options, "smtp_port", default_port, (1, 65535), problems)
    port = _fit_port("smtp", port, security, {"ssl": 465, "starttls": 587}, warnings)
    username = _text(options, "smtp_username")
    password = str(options.get("smtp_password") or "")
    if not username or not password:
        problems.append("smtp_username and smtp_password are needed with smtp_host")
    from_address = _text(options, "from_address") or identity.email
    if from_address and not _EMAIL_RE.match(from_address):
        problems.append("from_address is not an e-mail address")
    return Smtp(host, port, security, username, password, from_address)


def _imap(
    options: Mapping[str, Any], smtp: Smtp | None, problems: list[str], warnings: list[str]
) -> Imap | None:
    host = _text(options, "imap_host")
    if not host:
        return None
    if not _HOST_RE.match(host):
        problems.append("imap_host must be a plain host name")
    security = _text(options, "imap_security").lower() or "ssl"
    if security not in IMAP_SECURITY:
        problems.append(f"imap_security must be one of {', '.join(IMAP_SECURITY)}")
    port = _int(options, "imap_port", 993 if security == "ssl" else 143, (1, 65535), problems)
    port = _fit_port("imap", port, security, {"ssl": 993, "starttls": 143}, warnings)
    username = _text(options, "imap_username") or (smtp.username if smtp else "")
    password = str(options.get("imap_password") or "") or (smtp.password if smtp else "")
    if not username or not password:
        problems.append("imap_username and imap_password are needed with imap_host")
    folder = _text(options, "imap_folder") or "INBOX"
    sent = _text(options, "imap_sent_folder") or None
    return Imap(host, port, security, username, password, folder, sent)


def _fit_port(
    name: str, port: int, security: str, standard: Mapping[str, int], warnings: list[str]
) -> int:
    """Swap the other mode's standard port for this one's (587 with ssl -> 465).

    The options always carry a port, so picking ``ssl`` for SMTP while 587
    stays in the form would otherwise fail with a TLS handshake error.
    """
    wanted = standard.get(security)
    if wanted is None or port == wanted or port not in standard.values():
        return port
    warnings.append(f"{name}_port {port} does not fit {security}; using {wanted}.")
    return wanted


def _custom_brokers(items: list[Any], problems: list[str]) -> tuple[Broker, ...]:
    out = []
    for index, item in enumerate(items, start=1):
        if not isinstance(item, Mapping):
            problems.append(f"custom_brokers entry {index} must have name and email")
            continue
        name = str(item.get("name") or "").strip()
        email = str(item.get("email") or "").strip()
        if not name or not _EMAIL_RE.match(email):
            problems.append(f"custom_brokers entry {index} needs a name and a valid email")
            continue
        kinds_raw = str(item.get("requests") or "erasure,objection")
        kinds = tuple(k.strip().lower() for k in kinds_raw.split(",") if k.strip())
        if not kinds or any(k not in KINDS for k in kinds):
            problems.append(
                f"custom_brokers entry {index}: requests must be a comma list of "
                + ", ".join(KINDS)
            )
            continue
        out.append(
            Broker(
                slug=slugify(name),
                name=name,
                email=email,
                elements=(Element("name", "Name"), Element("address", "Adresse")),
                source="custom",
                requests=tuple(dict.fromkeys(kinds)),
            )
        )
    return tuple(out)


def _list(options: Mapping[str, Any], name: str, problems: list[str]) -> list[Any]:
    value = options.get(name) or []
    if isinstance(value, str) or not isinstance(value, Iterable):
        problems.append(f"{name} must be a list")
        return []
    return list(value)


def _int(
    options: Mapping[str, Any],
    name: str,
    default: int,
    bounds: tuple[int, int],
    problems: list[str],
) -> int:
    low, high = bounds
    value = options.get(name, default)
    if value is None or value == "":
        return default
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        problems.append(f"{name} must be a whole number from {low} to {high}")
        return default
    return value
