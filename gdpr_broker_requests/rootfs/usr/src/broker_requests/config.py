"""Load and validate the app options from /data/options.json.

The options hold personal data of one or more persons (name, addresses, birth
date, e-mail) and the mailbox passwords. None of it is logged; ``repr`` of the
dataclasses hides it. Each person has a short ``id`` of their own choosing: that
id, never the name, is what logs, events, MQTT topics and entity IDs carry.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .directory import (
    DEFAULT_PACKS,
    PACK_ADDRESS_BROKERS,
    PACK_CREDIT_AGENCIES,
    PACK_MARKETING_TRADERS,
    PACK_MORE_ADDRESS_BROKERS,
    PACK_MORE_CREDIT_AGENCIES,
    PACKS,
    Broker,
    Element,
)

OPTIONS_PATH = Path("/data/options.json")

MODES = ("dry_run", "send")
KINDS = ("erasure", "objection", "access")
LOG_LEVELS = ("debug", "info", "warning", "error")
SMTP_SECURITY = ("starttls", "ssl", "none")
IMAP_SECURITY = ("ssl", "starttls")
# self: the person writes; guardian: a parent for a minor; attorney: with a power of attorney.
REPRESENTATIONS = ("self", "guardian", "attorney")
# Per-person pack switches and their default.
PACK_OPTIONS = (
    ("address_brokers", PACK_ADDRESS_BROKERS, True),
    ("credit_agencies", PACK_CREDIT_AGENCIES, True),
    ("more_address_brokers", PACK_MORE_ADDRESS_BROKERS, False),
    ("more_credit_agencies", PACK_MORE_CREDIT_AGENCIES, False),
    ("marketing_traders", PACK_MARKETING_TRADERS, False),
)

_EMAIL_RE = re.compile(r"^[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+$")
_PHONE_RE = re.compile(r"^\+?[0-9(][0-9 ()/.-]{4,28}[0-9]$")
_HOST_RE = re.compile(r"^[A-Za-z0-9.\-:]+$")
_NOTIFY_RE = re.compile(r"^notify\.[a-z0-9_]+$")
_TODO_RE = re.compile(r"^todo\.[a-z0-9_]+$")
_HTTP_URL_RE = re.compile(r"^https?://[^\s/?#]+(?::\d+)?(?:/[^\s?#]*)?$")
_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,99}$")
DEFAULT_OLLAMA_MODEL = "qwen2.5:7b"
SUMMARY_LANGUAGES = ("de", "en")
_SLUG_RE = re.compile(r"[^a-z0-9]+")
PERSON_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_]{0,23}$")

# Shown instead of missing personal data while the app only previews mails.
PLACEHOLDER_NAME = "Max Mustermann"
PLACEHOLDER_EMAIL = "max.mustermann@example.org"
PLACEHOLDER_ADDRESS = "Musterstraße 1, 12345 Musterstadt"
PLACEHOLDER_BIRTH_DATE = date(1970, 1, 1)
PLACEHOLDER_ID = "max"


class ConfigError(ValueError):
    """Raised when the options are missing or invalid."""


@dataclass(frozen=True, repr=False)
class Identity:
    """One person requests are made for.

    ``email`` is where the person is reached: their own ``reply_to`` or the
    shared mailbox. ``representative`` writes and signs for a represented person.
    """

    name: str
    email: str
    address: str
    previous_addresses: tuple[str, ...] = ()
    birth_date: date | None = None
    placeholder: bool = False
    key: str = PLACEHOLDER_ID
    representation: str = "self"
    representative: str = ""
    reply_to: str | None = None
    packs: tuple[str, ...] = DEFAULT_PACKS
    other_emails: tuple[str, ...] = ()
    # Profile pages of the person at companies whose web form asks for one (ContactOut).
    profile_urls: tuple[str, ...] = ()
    # Only sent when you choose it with "Send details" on a request's page.
    phone: str = ""

    @property
    def represented(self) -> bool:
        return self.representation != "self"

    @property
    def sender(self) -> str:
        """The name the mails come from: the person, or who writes for them."""
        return self.representative if self.represented and self.representative else self.name

    def __repr__(self) -> str:
        return f"Identity({self.key}, <personal data>)"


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
    persons: tuple[Identity, ...]
    smtp: Smtp | None = None
    imap: Imap | None = None
    exclude_brokers: frozenset[str] = frozenset()
    custom_brokers: tuple[Broker, ...] = ()
    resend_months: int = 6
    check_interval_minutes: int = 30
    send_pause_seconds: int = 20
    ha_mqtt_discovery: bool = True
    notify_service: str | None = None
    todo_entity: str | None = None  # the to-do list for the steps you have to take
    # Send a known web form without a human check by itself (Growbots), mode send only.
    submit_web_forms: bool = False
    # Open the confirmation link in the mail after such a form, once, on the company's domain.
    open_confirmation_links: bool = False
    # Your own Brave Search API key: the app checks itself whether a company such as
    # ContactOut has a profile of a person who writes for themselves (see profiles).
    brave_search_api_key: str = field(default="", repr=False)
    # A local language model (Ollama) reads the companies' mails: "" = off.
    ollama_url: str = ""
    ollama_model: str = DEFAULT_OLLAMA_MODEL
    summary_language: str = "de"
    log_level: str = "info"
    warnings: tuple[str, ...] = ()

    @property
    def dry_run(self) -> bool:
        return self.mode != "send"

    @property
    def identity(self) -> Identity:
        """The first person (also the default signer)."""
        return self.persons[0]

    def person(self, key: str) -> Identity | None:
        return next((p for p in self.persons if p.key == key), None)

    @property
    def packs(self) -> tuple[str, ...]:
        """Packs any person wants (the broker list is built from these)."""
        return tuple(pack for pack in PACKS if any(pack in p.packs for p in self.persons))

    def redact(self, text: object) -> str:
        """``text`` without names, addresses or logins (for logs and notifications).

        Server messages often repeat the sender address ("<max@...>: Sender
        address rejected"); the log must not carry it. A person's name becomes
        their id.
        """
        out = str(text)
        secrets: dict[str, str] = {}
        owners: dict[str, set[str]] = {}
        for person in self.persons:
            secrets[person.name] = f"<{person.key}>"
            for value in (person.address, *person.previous_addresses):
                owners.setdefault(value.lower(), set()).add(person.key)
                # an address the family shares names nobody in particular
                many = len(owners[value.lower()]) > 1
                secrets[value] = "<address>" if many else f"<{person.key}>"
            if person.birth_date is not None:
                secrets[person.birth_date.isoformat()] = "<birth date>"
                secrets[f"{person.birth_date:%d.%m.%Y}"] = "<birth date>"
            secrets[person.email] = "<you>"
            for other in person.other_emails:
                secrets[other] = "<you>"
            for url in person.profile_urls:
                secrets[url] = "<profile>"
            if person.phone:
                secrets[person.phone] = "<phone>"
            if person.reply_to:
                secrets[person.reply_to] = "<you>"
            if person.representative:
                secrets[person.representative] = "<you>"
        for server in (self.smtp, self.imap):
            if server is not None:
                secrets[server.username] = "<you>"
        if self.smtp is not None:
            secrets[self.smtp.from_address] = "<you>"
        if self.brave_search_api_key:
            secrets[self.brave_search_api_key] = "<key>"
        for secret in sorted((s for s in secrets if s and len(s) >= 3), key=len, reverse=True):
            out = re.sub(re.escape(secret), secrets[secret], out, flags=re.IGNORECASE)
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

    email = _text(options, "email")
    if email and not _EMAIL_RE.match(email):
        problems.append("email is not an e-mail address")
    if not email:
        if sending:
            problems.append("mode send needs email (the mailbox requests are sent from)")
        else:
            warnings.append("email not set: the preview uses a placeholder address")
    persons = _persons(options, email or PLACEHOLDER_EMAIL, sending, problems, warnings)
    smtp = _smtp(options, email, problems, warnings)
    if sending and smtp is None:
        problems.append("mode send needs smtp_host, smtp_username and smtp_password")
    imap = _imap(options, smtp, problems, warnings)
    if sending and imap is None:
        warnings.append("no IMAP mailbox set: replies are not matched, set the status by hand")

    exclude = frozenset(
        str(s).strip().lower()
        for s in _list(options, "exclude_brokers", problems)
        if str(s).strip()
    )
    custom = _custom_brokers(_list(options, "custom_brokers", problems), problems)

    resend = _int(options, "resend_months", 6, (0, 36), problems)
    interval = _int(options, "check_interval_minutes", 30, (5, 1440), problems)
    pause = _int(options, "send_pause_seconds", 20, (1, 600), problems)

    discovery = _bool(options, "ha_mqtt_discovery", True, problems)
    submit_forms = _bool(options, "submit_web_forms", False, problems)
    open_links = _bool(options, "open_confirmation_links", False, problems)
    if (submit_forms or open_links) and not sending:
        warnings.append(
            "submit_web_forms and open_confirmation_links only work in mode send: the dry run "
            "sends no form and opens no link"
        )
    if open_links and not submit_forms:
        warnings.append(
            "open_confirmation_links only opens links after a form the app sent itself: turn "
            "on submit_web_forms too"
        )
    brave_key = _text(options, "brave_search_api_key")
    if brave_key and not sending:
        warnings.append(
            "brave_search_api_key only works in mode send: the dry run searches nothing"
        )
    notify_service = str(options.get("notify_service") or "").strip() or None
    if notify_service is not None and not _NOTIFY_RE.match(notify_service):
        problems.append("notify_service must look like notify.mobile_app_phone")
    todo_entity = str(options.get("todo_entity") or "").strip() or None
    if todo_entity is not None and not _TODO_RE.match(todo_entity):
        problems.append("todo_entity must look like todo.gdpr_requests")
    ollama_url = _text(options, "ollama_url").rstrip("/")
    if ollama_url and not _HTTP_URL_RE.match(ollama_url):
        problems.append("ollama_url must look like http://76e18fb5-ollama:11434")
    ollama_model = _text(options, "ollama_model") or DEFAULT_OLLAMA_MODEL
    if not _MODEL_RE.match(ollama_model):
        problems.append("ollama_model must be a model name such as qwen2.5:7b")
    summary_language = (_text(options, "summary_language") or "de").lower()
    if summary_language not in SUMMARY_LANGUAGES:
        problems.append(f"summary_language must be one of {', '.join(SUMMARY_LANGUAGES)}")
        summary_language = "de"
    log_level = str(options.get("log_level") or "info").lower()
    if log_level not in LOG_LEVELS:
        problems.append(f"log_level must be one of {', '.join(LOG_LEVELS)}")
        log_level = "info"

    if problems:
        raise ConfigError("; ".join(problems))
    return Config(
        mode=mode,
        persons=persons,
        smtp=smtp,
        imap=imap,
        exclude_brokers=exclude,
        custom_brokers=custom,
        resend_months=resend,
        check_interval_minutes=interval,
        send_pause_seconds=pause,
        ha_mqtt_discovery=discovery,
        notify_service=notify_service,
        todo_entity=todo_entity,
        submit_web_forms=submit_forms,
        open_confirmation_links=open_links,
        brave_search_api_key=brave_key,
        ollama_url=ollama_url,
        ollama_model=ollama_model,
        summary_language=summary_language,
        log_level=log_level,
        warnings=tuple(warnings),
    )


def _text(options: Mapping[str, Any], name: str) -> str:
    value = options.get(name)
    return "" if value is None else str(value).strip()


def _persons(
    options: Mapping[str, Any],
    mailbox: str,
    sending: bool,
    problems: list[str],
    warnings: list[str],
) -> tuple[Identity, ...]:
    """The ``persons`` list. Problems name the entry by number or id, never by name."""
    out: list[Identity] = []
    for index, item in enumerate(_list(options, "persons", problems), start=1):
        if not isinstance(item, Mapping):
            problems.append(f"persons entry {index} must have id, full_name and address")
            continue
        key = _text(item, "id")
        if not PERSON_ID_RE.match(key):
            problems.append(
                f"persons entry {index}: id must be 1 to 24 of a-z, 0-9 and _ "
                "(a short name you choose, not the real name)"
            )
            continue
        if any(p.key == key for p in out):
            problems.append(f"persons entry {index}: id {key} is used twice")
            continue
        person = _person(item, key, mailbox, sending=sending, problems=problems, warnings=warnings)
        if person is not None:
            out.append(person)
    if not out and not problems:
        if sending:
            problems.append("mode send needs at least one entry in persons")
        else:
            warnings.append("persons is empty: the preview uses a placeholder person")
            out.append(
                Identity(
                    PLACEHOLDER_NAME,
                    mailbox,
                    PLACEHOLDER_ADDRESS,
                    birth_date=PLACEHOLDER_BIRTH_DATE,
                    placeholder=True,
                )
            )
    representative = _text(options, "sender_name") or next(
        (p.name for p in out if not p.represented), ""
    )
    if any(p.represented for p in out) and not representative:
        if sending:
            problems.append(
                "persons with representation guardian or attorney need sender_name "
                "(who writes for them) or a person with representation self"
            )
        else:
            warnings.append("sender_name not set: the preview signs with a placeholder name")
            representative = PLACEHOLDER_NAME
    return tuple(replace(p, representative=representative) for p in out)


def _person(
    item: Mapping[str, Any],
    key: str,
    mailbox: str,
    *,
    sending: bool,
    problems: list[str],
    warnings: list[str],
) -> Identity | None:
    label = f"persons {key}"
    name = _text(item, "full_name")
    address = _text(item, "address")
    previous_raw = item.get("previous_addresses") or []
    if isinstance(previous_raw, str):  # also "old address 1; old address 2"
        previous_raw = re.split(r"[;\n]", previous_raw)
    if not isinstance(previous_raw, Iterable):
        problems.append(f"{label}: previous_addresses must be a list")
        previous_raw = []
    previous = tuple(str(a).strip() for a in previous_raw if str(a).strip())
    others_raw = item.get("other_emails") or []
    if isinstance(others_raw, str):  # also "a@example.org, b@example.org"
        others_raw = re.split(r"[;,\s]+", others_raw)
    if not isinstance(others_raw, Iterable):
        problems.append(f"{label}: other_emails must be a list")
        others_raw = []
    others: list[str] = []
    for raw in others_raw:
        value = str(raw).strip()
        if not value:
            continue
        if not _EMAIL_RE.match(value):
            problems.append(f"{label}: other_emails has an entry that is not an e-mail address")
        elif value.lower() not in (o.lower() for o in others):
            others.append(value)
    profiles = _profile_urls(item.get("profile_urls"), label, problems)
    phone = _text(item, "phone")
    if phone and not _PHONE_RE.match(phone):
        phone = ""
        problems.append(f"{label}: phone must be a phone number like +49 30 1234567")
    birth_raw = _text(item, "birth_date")
    birth: date | None = None
    if birth_raw:
        try:
            birth = parse_birth_date(birth_raw)
        except ValueError:
            problems.append(f"{label}: birth_date must look like 1970-01-31 or 31.01.1970")
    reply_to = _text(item, "reply_to") or None
    if reply_to is not None and not _EMAIL_RE.match(reply_to):
        problems.append(f"{label}: reply_to is not an e-mail address")
    representation = _text(item, "representation").lower() or "self"
    if representation not in REPRESENTATIONS:
        problems.append(f"{label}: representation must be one of {', '.join(REPRESENTATIONS)}")
        representation = "self"
    packs: list[str] = []
    for option, pack, default in PACK_OPTIONS:
        wanted = item.get(option, default)
        if not isinstance(wanted, bool):
            problems.append(f"{label}: {option} must be true or false")
        elif wanted:
            packs.append(pack)

    person = Identity(
        name,
        reply_to or mailbox,
        address,
        previous,
        birth,
        key=key,
        representation=representation,
        reply_to=reply_to,
        packs=tuple(packs),
        other_emails=tuple(others),
        profile_urls=profiles,
        phone=phone,
    )
    missing = [n for n, v in (("full_name", name), ("address", address)) if not v]
    if not missing:
        return person
    if sending:
        problems.append(f"{label}: mode send needs {', '.join(missing)}")
        return None
    warnings.append(f"{label}: {', '.join(missing)} not set, the preview uses placeholder data")
    return replace(
        person,
        name=name or PLACEHOLDER_NAME,
        address=address or PLACEHOLDER_ADDRESS,
        birth_date=birth if birth_raw else PLACEHOLDER_BIRTH_DATE,
        placeholder=True,
    )


def _smtp(
    options: Mapping[str, Any], mailbox: str, problems: list[str], warnings: list[str]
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
    from_address = _text(options, "from_address") or mailbox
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
                # for a letter by post; one line with commas or several lines
                postal_address=str(item.get("address") or "").strip() or None,
            )
        )
    return tuple(out)


def _bool(options: Mapping[str, Any], name: str, default: bool, problems: list[str]) -> bool:
    value = options.get(name, default)
    if value is None:
        return default
    if not isinstance(value, bool):
        problems.append(f"{name} must be true or false")
        return default
    return value


def _profile_urls(raw: Any, label: str, problems: list[str]) -> tuple[str, ...]:
    """``profile_urls``: https links to the person's profile pages. Problems never quote one."""
    if isinstance(raw, str):  # also "https://a.example/x https://b.example/y"
        raw = raw.split()
    if not raw:
        return ()
    if not isinstance(raw, Iterable):
        problems.append(f"{label}: profile_urls must be a list")
        return ()
    out: list[str] = []
    for item in raw:
        value = str(item).strip()
        if not value:
            continue
        try:
            parts = urlsplit(value)
            host = parts.hostname
        except ValueError:  # "https://[x"
            host = None
        if not host or parts.scheme != "https" or any(c.isspace() for c in value):
            problems.append(f"{label}: profile_urls has an entry that is not an https link")
        elif value not in out:
            out.append(value)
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
