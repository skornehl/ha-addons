from __future__ import annotations

import os
import sqlite3
import time
from collections.abc import Iterator
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from broker_requests.store import Store

NOW = datetime(2026, 12, 7, 9, 0, tzinfo=UTC)


def _add(store: Store, reference: str = "2026-AAAAAAAA", **kw: object) -> None:
    store.add_request(
        reference=reference,
        broker_slug=str(kw.get("slug", "acme")),
        broker_name="ACME",
        kind="erasure",
        recipient=str(kw.get("recipient", "datenschutz@acme.example")),
        cycle=1,
        message_id=f"<{reference}@example.org>",
        sent_at=NOW,
        sent_on=date(2026, 12, 7),
        deadline=date(2027, 1, 7),
        body="text",
        subject="subject",
    )


def test_a_request_and_its_message_are_stored_together(monkeypatch: pytest.MonkeyPatch) -> None:
    store = Store(":memory:")

    def broken(*_a: object, **_kw: object) -> None:
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr(store, "add_message", broken)
    with pytest.raises(sqlite3.OperationalError):
        _add(store)
    assert store.all() == []


def test_lookups_by_many_message_ids() -> None:
    store = Store(":memory:")
    _add(store)
    ids = [f"<x{i}@spam>" for i in range(20000)] + ["<2026-AAAAAAAA@example.org>"]
    assert store.by_message_ids(ids) == []  # capped, and no "too many SQL variables"
    assert len(store.by_message_ids(["<2026-AAAAAAAA@example.org>", *ids])) == 1


def test_latest_to_an_address() -> None:
    store = Store(":memory:")
    _add(store, recipient="DSB@Group.example")
    _add(store, "2026-BBBBBBBB", slug="other", recipient="dsb@group.example")
    latest = store.latest_to("dsb@group.example", "erasure")
    assert latest is not None and latest.reference == "2026-BBBBBBBB"
    assert store.latest_to("dsb@group.example", "access") is None


@pytest.fixture
def berlin() -> Iterator[None]:
    old = os.environ.get("TZ")
    os.environ["TZ"] = "Europe/Berlin"
    time.tzset()
    yield
    if old is None:
        os.environ.pop("TZ", None)
    else:
        os.environ["TZ"] = old
    time.tzset()


@pytest.mark.usefixtures("berlin")
def test_an_older_database_gets_the_new_columns(tmp_path: Path) -> None:
    path = tmp_path / "requests.sqlite3"
    db = sqlite3.connect(path)
    db.executescript(
        """
        CREATE TABLE requests (
            id INTEGER PRIMARY KEY, reference TEXT NOT NULL UNIQUE, broker_slug TEXT NOT NULL,
            broker_name TEXT NOT NULL, kind TEXT NOT NULL, recipient TEXT NOT NULL,
            cycle INTEGER NOT NULL DEFAULT 1, status TEXT NOT NULL, status_note TEXT,
            message_id TEXT, sent_at TEXT NOT NULL, deadline TEXT NOT NULL, reply_at TEXT,
            reminded_at TEXT, overdue_at TEXT, admonition_text TEXT, admonition_sent_at TEXT,
            admonition_deadline TEXT, admonition_reminded_at TEXT, closed_at TEXT,
            updated_at TEXT NOT NULL
        );
        INSERT INTO requests (reference, broker_slug, broker_name, kind, recipient, status,
            sent_at, deadline, updated_at)
        VALUES ('2026-AAAAAAAA', 'acme', 'ACME', 'erasure', 'a@acme.example', 'sent',
            '2026-12-07T09:00:00+00:00', '2027-01-07', '2026-12-07T09:00:00+00:00');
        INSERT INTO requests (reference, broker_slug, broker_name, kind, recipient, status,
            sent_at, deadline, updated_at)
        VALUES ('2026-LATELATE', 'acme', 'ACME', 'objection', 'a@acme.example', 'sent',
            '2026-12-06T23:30:00+00:00', '2027-01-07', '2026-12-06T23:30:00+00:00');
        """
    )
    db.commit()
    db.close()
    store = Store(path)
    request = store.by_reference("2026-AAAAAAAA")
    assert request is not None and request.sent_date == date(2026, 12, 7)
    late = store.by_reference("2026-LATELATE")
    assert late is not None and late.sent_date == date(2026, 12, 7)  # local day, not UTC
    assert request.pending == 0
    _add(store, "2026-BBBBBBBB")
    store.close()


def test_a_failed_commit_keeps_the_original_error() -> None:
    store = Store(":memory:")
    with pytest.raises(sqlite3.OperationalError, match="disk is full"), store.transaction():
        _add(store)
        store._db.execute("ROLLBACK")  # as SQLite does by itself on SQLITE_FULL
        raise sqlite3.OperationalError("database or disk is full")
    assert store.all() == []
    _add(store)  # the connection is usable again
    assert len(store.all()) == 1
