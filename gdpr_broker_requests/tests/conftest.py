"""Shared fixtures. Only placeholder personal data (Max Mustermann, example.org)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import UTC, date, datetime, timedelta
from email.message import EmailMessage
from typing import Any

import pytest

from broker_requests import config, directory
from broker_requests.config import Config
from broker_requests.directory import Broker, Snapshot
from broker_requests.mailbox import MaybeSent, NotSent
from broker_requests.profiles import Search
from broker_requests.store import Store
from broker_requests.tracker import Tracker
from broker_requests.webclient import Http, Page

NAME = "Max Mustermann"
EMAIL = "max.mustermann@example.org"
ADDRESS = "Musterstraße 1, 12345 Musterstadt"
OLD_ADDRESS = "Altweg 2, 54321 Altstadt"
BIRTH = "1970-01-01"

# A second, represented person (a minor); invented like the first.
CHILD_NAME = "Erika Mustermann"
CHILD_ADDRESS = ADDRESS
CHILD_BIRTH = "2015-05-05"

ME: dict[str, Any] = {
    "id": "max",
    "full_name": NAME,
    "address": ADDRESS,
    "previous_addresses": [OLD_ADDRESS],
    "birth_date": BIRTH,
    "representation": "self",
    "address_brokers": True,
    "credit_agencies": True,
}
CHILD: dict[str, Any] = {
    "id": "kind1",
    "full_name": CHILD_NAME,
    "address": CHILD_ADDRESS,
    "previous_addresses": [],
    "birth_date": CHILD_BIRTH,
    "representation": "guardian",
    "address_brokers": True,
    "credit_agencies": False,
}

BASE_OPTIONS: dict[str, Any] = {
    "mode": "send",
    "email": EMAIL,
    "persons": [ME],
    "exclude_brokers": [],
    "custom_brokers": [],
    "smtp_host": "smtp.example.org",
    "smtp_port": 587,
    "smtp_security": "starttls",
    "smtp_username": "max",
    "smtp_password": "secret-smtp",
    "imap_host": "imap.example.org",
    "imap_port": 993,
    "imap_security": "ssl",
    "imap_username": "",
    "imap_password": "",
    "imap_folder": "INBOX",
    "imap_sent_folder": "",
    "resend_months": 6,
    "check_interval_minutes": 30,
    "ha_mqtt_discovery": True,
    "log_level": "info",
}


def options(**overrides: Any) -> dict[str, Any]:
    return {**BASE_OPTIONS, **overrides}


def person_options(**person: Any) -> dict[str, Any]:
    """Options with the first person changed."""
    return options(persons=[{**ME, **person}])


class Clock:
    """UTC clock; the local day is the UTC day in tests."""

    def __init__(self, now: datetime | None = None) -> None:
        self.now = now or datetime(2026, 12, 7, 9, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def today(self) -> date:
        return self.now.date()

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)

    def set_day(self, day: date) -> None:
        self.now = datetime(day.year, day.month, day.day, 9, 0, tzinfo=UTC)


class FakeSender:
    """Records sent mail. ``fail_for``: refused recipients (5xx unless ``temporary``);
    ``down``: the server cannot be reached; ``maybe``: the confirmation got lost;
    ``error``: raised after the server took it."""

    def __init__(self, fail_for: set[str] | None = None) -> None:
        self.sent: list[EmailMessage] = []
        self.tried: list[str] = []
        self.attempts = 0
        self.fail_for = fail_for or set()
        self.temporary = False
        self.down: str | None = None
        self.maybe = False
        self.error: Exception | None = None

    def send(self, message: EmailMessage) -> None:
        self.attempts += 1
        self.tried.append(str(message["To"]))
        if self.down:
            raise NotSent(self.down, server=True, permanent=False)
        if str(message["To"]) in self.fail_for:
            code = "450" if self.temporary else "550"
            raise NotSent(f"{code} mailbox unavailable", server=False, permanent=not self.temporary)
        self.sent.append(message)
        if self.maybe:
            raise MaybeSent("SMTPServerDisconnected: Connection unexpectedly closed")
        if self.error is not None:
            raise self.error


class NoNetwork:
    """The web client of every test rig: a test never reaches a real form or link."""

    def get(self, url: str) -> Page:
        raise AssertionError(f"a test tried to open {url}")

    def post(self, url: str, data: Mapping[str, str]) -> Page:
        raise AssertionError(f"a test tried to send to {url}")


class FakeReporter:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []
        self.notifications: list[tuple[str, str, str]] = []
        self.dismissed: list[str] = []
        self.changes = 0

    def event(self, kind: str, data: Mapping[str, Any]) -> None:
        self.events.append((kind, dict(data)))

    def notify(self, key: str, title: str, message: str) -> None:
        self.notifications.append((key, title, message))

    def dismiss(self, key: str) -> None:
        self.dismissed.append(key)

    def changed(self) -> None:
        self.changes += 1

    def kinds(self) -> list[str]:
        return [kind for kind, _ in self.events]


@pytest.fixture(scope="session")
def snapshot() -> Snapshot:
    return directory.load_bundled()


@pytest.fixture
def cfg() -> Config:
    return config.from_mapping(options())


@pytest.fixture
def clock() -> Clock:
    return Clock()


class Rig:
    def __init__(
        self,
        snapshot: Snapshot,
        cfg: Config,
        clock: Clock,
        brokers: list[Broker] | None = None,
        web: Callable[[], Http] = NoNetwork,
        *,
        search: Search | None = None,
    ) -> None:
        self.cfg = cfg
        self.clock = clock
        self.store = Store(":memory:")
        self.sender = FakeSender()
        self.reporter = FakeReporter()
        self.slept: list[float] = []
        self.tracker = Tracker(
            cfg,
            self.store,
            brokers if brokers is not None else directory.brokers(snapshot),
            snapshot.templates,
            sender=self.sender,
            reporter=self.reporter,
            clock=clock,
            sleep=self.slept.append,
            local_today=clock.today,
            web=web,
            search=search,
        )
        # as at the start of the app, after the first mailbox check
        self.tracker.sync_brokers(hold_new=False)
        self.store.set_meta("imap_last_uid", "0")


@pytest.fixture
def rig(snapshot: Snapshot, cfg: Config, clock: Clock) -> Rig:
    return Rig(snapshot, cfg, clock)


def broker(slug: str = "acme", email: str = "datenschutz@acme.example", **kw: Any) -> Broker:
    return Broker(slug=slug, name=kw.pop("name", "ACME Adress GmbH"), email=email, **kw)
