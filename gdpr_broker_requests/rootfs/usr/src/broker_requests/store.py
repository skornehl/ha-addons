"""SQLite store in /data: one row per sent request, plus its messages."""

from __future__ import annotations

import contextlib
import hashlib
import sqlite3
import threading
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, fields
from datetime import date, datetime
from pathlib import Path
from typing import Any

from .directory import name_key

DEFAULT_PATH = Path("/data/requests.sqlite3")
SCHEMA_VERSION = 1
MAX_LOOKUP_IDS = 50  # Message-IDs looked up per mail (a hostile header can carry thousands)
# Columns added after the first schema: added to an existing database on start.
_ADDED_COLUMNS = {
    "sent_on": "TEXT NOT NULL DEFAULT ''",
    "pending": "INTEGER NOT NULL DEFAULT 0",
    "person_id": "TEXT NOT NULL DEFAULT ''",
    "posted_on": "TEXT",
    "post_asked": "INTEGER NOT NULL DEFAULT 0",
    "admonition_posted_on": "TEXT",
}

# sent -> reply_received / action_needed / done; sent or reply_received -> overdue
STATUSES = ("sent", "reply_received", "action_needed", "overdue", "done")
OPEN_STATUSES = ("sent", "reply_received", "action_needed", "overdue")
WAITING_STATUSES = ("sent", "reply_received")  # the broker has to act, the deadline runs

_SCHEMA = """
CREATE TABLE IF NOT EXISTS requests (
    id INTEGER PRIMARY KEY,
    reference TEXT NOT NULL UNIQUE,
    broker_slug TEXT NOT NULL,
    broker_name TEXT NOT NULL,
    kind TEXT NOT NULL,
    recipient TEXT NOT NULL,
    cycle INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL,
    status_note TEXT,
    message_id TEXT,
    sent_at TEXT NOT NULL,
    sent_on TEXT NOT NULL,
    deadline TEXT NOT NULL,
    reply_at TEXT,
    reminded_at TEXT,
    overdue_at TEXT,
    admonition_text TEXT,
    admonition_sent_at TEXT,
    admonition_deadline TEXT,
    admonition_reminded_at TEXT,
    closed_at TEXT,
    updated_at TEXT NOT NULL,
    pending INTEGER NOT NULL DEFAULT 0,
    person_id TEXT NOT NULL DEFAULT '',
    posted_on TEXT,
    post_asked INTEGER NOT NULL DEFAULT 0,
    admonition_posted_on TEXT
);
CREATE INDEX IF NOT EXISTS requests_broker ON requests (broker_slug, kind, cycle);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY,
    request_id INTEGER NOT NULL REFERENCES requests (id),
    direction TEXT NOT NULL,
    at TEXT NOT NULL,
    subject TEXT,
    sender TEXT,
    message_id TEXT,
    body TEXT,
    classification TEXT
);
CREATE INDEX IF NOT EXISTS messages_request ON messages (request_id);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);

CREATE TABLE IF NOT EXISTS insights (
    message_id INTEGER PRIMARY KEY REFERENCES messages (id) ON DELETE CASCADE,
    state TEXT NOT NULL,
    tries INTEGER NOT NULL DEFAULT 0,
    next_try TEXT,
    model TEXT,
    at TEXT NOT NULL,
    result TEXT,
    error TEXT
);
"""


@dataclass
class Request:
    id: int
    reference: str
    broker_slug: str
    broker_name: str
    kind: str
    recipient: str
    cycle: int
    status: str
    status_note: str | None
    message_id: str | None
    sent_at: str
    sent_on: str  # the local date, as in the letter ("Datum:")
    deadline: str
    reply_at: str | None
    reminded_at: str | None
    overdue_at: str | None
    admonition_text: str | None
    admonition_sent_at: str | None
    admonition_deadline: str | None
    admonition_reminded_at: str | None
    closed_at: str | None
    updated_at: str
    pending: int = 0  # 1 while the mail is on its way to the server
    person_id: str = ""  # the person's chosen id (config.Identity.key)
    posted_on: str | None = None  # the local date the request went by post (last time)
    post_asked: int = 0  # 1 once a reply asked for a letter by post
    admonition_posted_on: str | None = None  # the local date the admonition went by post

    @property
    def sent_date(self) -> date:
        return date.fromisoformat(self.sent_on)

    @property
    def deadline_date(self) -> date:
        return date.fromisoformat(self.deadline)

    @property
    def posted_date(self) -> date | None:
        return date.fromisoformat(self.posted_on) if self.posted_on else None

    @property
    def admonition_deadline_date(self) -> date | None:
        return date.fromisoformat(self.admonition_deadline) if self.admonition_deadline else None

    @property
    def is_open(self) -> bool:
        return self.status in OPEN_STATUSES


@dataclass
class Message:
    id: int
    request_id: int
    direction: str
    at: str
    subject: str | None
    sender: str | None
    message_id: str | None
    body: str | None
    classification: str | None


# What the language model made of a company's mail (see insights): queued (to be
# read, at next_try at the earliest), done (result: JSON), failed (gave up) or
# skipped (nothing to read, e.g. a delivery report).
INSIGHT_STATES = ("queued", "done", "failed", "skipped")


@dataclass
class Insight:
    message_id: int
    state: str
    tries: int
    next_try: str | None
    model: str | None
    at: str
    result: str | None
    error: str | None


@dataclass
class Attachment:
    """A PDF kept with a company's mail (without its bytes)."""

    id: int
    message_id: int  # the row of the mail in messages
    name: str
    size: int


# PDF attachments (0.14.0), created in the migration so that the mails stored before
# are queued for a lookup in the same transaction. A file is kept once however many
# mails carry it; the trigger drops it with its last attachment row.
_PDF_SCHEMA = (
    """CREATE TABLE attachments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id INTEGER NOT NULL REFERENCES messages (id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    size INTEGER NOT NULL,
    sha256 TEXT NOT NULL
)""",
    "CREATE INDEX attachments_message ON attachments (message_id)",
    "CREATE INDEX attachments_file ON attachments (sha256)",
    "CREATE TABLE pdf_files (sha256 TEXT PRIMARY KEY, data BLOB NOT NULL)",
    """CREATE TRIGGER attachments_unused AFTER DELETE ON attachments BEGIN
    DELETE FROM pdf_files WHERE sha256 = OLD.sha256
        AND NOT EXISTS (SELECT 1 FROM attachments WHERE sha256 = OLD.sha256);
END""",
    # Mails stored before 0.14.0 (text only) still to be looked up in the mailbox.
    """CREATE TABLE pdf_lookups (
    message_id INTEGER PRIMARY KEY REFERENCES messages (id) ON DELETE CASCADE,
    failures INTEGER NOT NULL DEFAULT 0
)""",
)


class NoRoom(Exception):
    """The PDF files kept take the most the app keeps."""


_REQUEST_COLUMNS = [f.name for f in fields(Request)]
_MESSAGE_COLUMNS = [f.name for f in fields(Message)]


class Store:
    def __init__(self, path: Path | str = DEFAULT_PATH) -> None:
        if isinstance(path, Path):
            path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._db.execute("PRAGMA foreign_keys = ON")
        # What is deleted (an attachment, a request) is overwritten in the file, not
        # just marked free.
        self._db.execute("PRAGMA secure_delete = ON")
        with self._lock:
            self._db.executescript(_SCHEMA)
            with self.transaction():
                self._migrate()
                self._db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    def _migrate(self) -> None:
        tables = {
            row[0]
            for row in self._db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        if "attachments" not in tables:
            for ddl in _PDF_SCHEMA:
                self._db.execute(ddl)
            self.queue_pdf_lookups()
        have = {row[1] for row in self._db.execute("PRAGMA table_info(requests)")}
        for name, ddl in _ADDED_COLUMNS.items():
            if name not in have:
                self._db.execute(f"ALTER TABLE requests ADD COLUMN {name} {ddl}")
                if name == "sent_on":
                    self._fill_sent_on()
        self._db.execute(
            "CREATE INDEX IF NOT EXISTS requests_person ON requests"
            " (person_id, broker_slug, kind, cycle)"
        )

    def adopt(self, person_id: str) -> int:
        """Give requests from before persons existed to ``person_id``. Returns how many."""
        with self.transaction():
            cursor = self._db.execute(
                "UPDATE requests SET person_id = ? WHERE person_id = ''", (person_id,)
            )
        return cursor.rowcount

    def _fill_sent_on(self) -> None:
        """The local day each request went out (sent_at is UTC)."""
        rows = self._db.execute("SELECT id, sent_at FROM requests").fetchall()
        for request_id, sent_at in rows:
            try:
                day = datetime.fromisoformat(sent_at).astimezone().date().isoformat()
            except (TypeError, ValueError):
                day = str(sent_at)[:10]
            self._db.execute("UPDATE requests SET sent_on = ? WHERE id = ?", (day, request_id))

    def close(self) -> None:
        with self._lock:
            self._db.close()

    @contextlib.contextmanager
    def transaction(self) -> Iterator[None]:
        """All or nothing for writes that belong together (nested: the outer one counts)."""
        with self._lock:
            if self._db.in_transaction:
                yield
                return
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield
                self._db.execute("COMMIT")
            except BaseException:
                # SQLite may have rolled back by itself (disk full, I/O error): keep the
                # original error rather than "cannot rollback".
                if self._db.in_transaction:
                    with contextlib.suppress(sqlite3.Error):
                        self._db.execute("ROLLBACK")
                raise

    # requests -------------------------------------------------------------------

    def add_request(
        self,
        *,
        reference: str,
        broker_slug: str,
        broker_name: str,
        kind: str,
        recipient: str,
        cycle: int,
        message_id: str | None,
        sent_at: datetime,
        sent_on: date,
        deadline: date,
        body: str,
        subject: str,
        pending: bool = False,
        person_id: str = "",
    ) -> Request:
        now = sent_at.isoformat(timespec="seconds")
        with self.transaction():
            cursor = self._db.execute(
                "INSERT INTO requests (reference, broker_slug, broker_name, kind, recipient, cycle,"
                " status, message_id, sent_at, sent_on, deadline, updated_at, pending, person_id)"
                " VALUES (?, ?, ?, ?, ?, ?, 'sent', ?, ?, ?, ?, ?, ?, ?)",
                (
                    reference,
                    broker_slug,
                    broker_name,
                    kind,
                    recipient,
                    cycle,
                    message_id,
                    now,
                    sent_on.isoformat(),
                    deadline.isoformat(),
                    now,
                    int(pending),
                    person_id,
                ),
            )
            request_id = int(cursor.lastrowid or 0)
            self.add_message(
                request_id,
                direction="out",
                at=sent_at,
                subject=subject,
                sender=None,
                message_id=message_id,
                body=body,
                classification=kind,
            )
            request = self.get(request_id)
        if request is None:
            raise RuntimeError("request vanished right after the insert")
        return request

    def delete_request(self, request_id: int) -> None:
        """Remove a request whose mail did not go out after all."""
        with self.transaction():
            self._db.execute("DELETE FROM messages WHERE request_id = ?", (request_id,))
            self._db.execute("DELETE FROM requests WHERE id = ?", (request_id,))

    def get(self, request_id: int) -> Request | None:
        return self._one("SELECT * FROM requests WHERE id = ?", (request_id,))

    def by_reference(self, reference: str) -> Request | None:
        return self._one("SELECT * FROM requests WHERE reference = ?", (reference,))

    def by_message_ids(
        self, message_ids: Iterable[str], *, any_direction: bool = False
    ) -> list[Request]:
        """The requests one of these mails belongs to: the request's own mail or one
        sent later (with ``any_direction`` also one the company sent)."""
        ids = list(dict.fromkeys(m for m in message_ids if m))[:MAX_LOOKUP_IDS]
        if not ids:
            return []
        marks = ",".join("?" for _ in ids)
        direction = "" if any_direction else "direction = 'out' AND "
        return self._all(
            f"SELECT * FROM requests WHERE message_id IN ({marks})"  # noqa: S608 - only marks
            f" OR id IN (SELECT request_id FROM messages WHERE {direction}"
            f"message_id IN ({marks}))",
            (*ids, *ids),
        )

    def latest(self, broker_slug: str, kind: str, person_id: str | None = None) -> Request | None:
        """The newest request of this kind to this broker (for this person; None: anyone)."""
        where, params = _person_filter(person_id)
        return self._one(
            f"SELECT * FROM requests WHERE broker_slug = ? AND kind = ?{where}"  # noqa: S608
            " ORDER BY cycle DESC, id DESC LIMIT 1",
            (broker_slug, kind, *params),
        )

    def latest_to(
        self, recipient: str, kind: str | None = None, person_id: str | None = None
    ) -> Request | None:
        """The newest request (of this kind, for this person) to this address, any broker."""
        where, params = _person_filter(person_id)
        if kind is not None:
            where += " AND kind = ?"
            params = (*params, kind)
        return self._one(
            f"SELECT * FROM requests WHERE lower(recipient) = ?{where}"  # noqa: S608
            " ORDER BY sent_at DESC, id DESC LIMIT 1",
            (recipient.lower(), *params),
        )

    def pending(self) -> list[Request]:
        """Requests whose mail was on its way when the app stopped."""
        return self._all("SELECT * FROM requests WHERE pending = 1", ())

    def person_ids(self) -> list[str]:
        """The persons that have requests."""
        with self._lock:
            rows = self._db.execute("SELECT DISTINCT person_id FROM requests").fetchall()
        return [row[0] for row in rows]

    def all(self) -> list[Request]:
        """Every request: by company name (see ``directory.name_key``), person, kind,
        newest cycle first."""
        return sorted(
            self._all("SELECT * FROM requests", ()),
            key=lambda r: (name_key(r.broker_name), r.person_id, r.kind, -r.cycle),
        )

    def open(self) -> list[Request]:
        marks = ",".join("?" for _ in OPEN_STATUSES)
        return self._all(
            f"SELECT * FROM requests WHERE status IN ({marks}) ORDER BY deadline",  # noqa: S608
            OPEN_STATUSES,
        )

    def update(self, request_id: int, now: datetime, **values: Any) -> None:
        unknown = set(values) - set(_REQUEST_COLUMNS)
        if unknown:
            raise ValueError(f"unknown columns {unknown}")
        values["updated_at"] = now.isoformat(timespec="seconds")
        assignments = ", ".join(f"{k} = ?" for k in values)
        with self._lock:
            self._db.execute(
                f"UPDATE requests SET {assignments} WHERE id = ?",  # noqa: S608 - checked names
                (*values.values(), request_id),
            )

    # messages -------------------------------------------------------------------

    def add_message(
        self,
        request_id: int,
        *,
        direction: str,
        at: datetime,
        subject: str | None,
        sender: str | None,
        message_id: str | None,
        body: str | None,
        classification: str | None,
    ) -> int:
        """Store a mail; returns its row id."""
        with self._lock:
            cursor = self._db.execute(
                "INSERT INTO messages (request_id, direction, at, subject, sender, message_id,"
                " body, classification) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    request_id,
                    direction,
                    at.isoformat(timespec="seconds"),
                    subject,
                    sender,
                    message_id,
                    body,
                    classification,
                ),
            )
        return int(cursor.lastrowid or 0)

    def incoming_senders(self) -> list[tuple[int, int, str | None]]:
        """Every incoming mail as (row id, request id, sender), without its text."""
        with self._lock:
            rows = self._db.execute(
                "SELECT id, request_id, sender FROM messages WHERE direction = 'in' ORDER BY id"
            ).fetchall()
        return [(int(r[0]), int(r[1]), r[2]) for r in rows]

    def relabel_message(self, row: int, *, direction: str, classification: str | None) -> None:
        """Change what a stored mail counts as (e.g. your own answer, not the company's)."""
        with self._lock:
            self._db.execute(
                "UPDATE messages SET direction = ?, classification = ? WHERE id = ?",
                (direction, classification, row),
            )

    def delete_message(self, request_id: int, message_id: str) -> None:
        """Remove a stored outgoing mail that did not go out after all."""
        with self._lock:
            self._db.execute(
                "DELETE FROM messages"
                " WHERE request_id = ? AND message_id = ? AND direction = 'out'",
                (request_id, message_id),
            )

    def messages(self, request_id: int) -> list[Message]:
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM messages WHERE request_id = ? ORDER BY at, id", (request_id,)
            ).fetchall()
        return [Message(*row) for row in rows]

    def message(self, message_id: int) -> Message | None:
        """A stored mail by its row id."""
        with self._lock:
            row = self._db.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()
        return None if row is None else Message(*row)

    def add_attachment(
        self, message_row: int, name: str, data: bytes, *, max_total: int
    ) -> int | None:
        """Keep a PDF with a stored mail; None if that mail has the same file already.
        Raises NoRoom if a new file would make all of them larger than max_total."""
        digest = hashlib.sha256(data).hexdigest()
        with self.transaction():
            if self._db.execute(
                "SELECT 1 FROM attachments WHERE message_id = ? AND sha256 = ?",
                (message_row, digest),
            ).fetchone():
                return None
            if not self._db.execute(
                "SELECT 1 FROM pdf_files WHERE sha256 = ?", (digest,)
            ).fetchone():
                total = self._db.execute(
                    "SELECT coalesce(sum(length(data)), 0) FROM pdf_files"
                ).fetchone()[0]
                if total + len(data) > max_total:
                    raise NoRoom
                self._db.execute(
                    "INSERT INTO pdf_files (sha256, data) VALUES (?, ?)", (digest, data)
                )
            cursor = self._db.execute(
                "INSERT INTO attachments (message_id, name, size, sha256) VALUES (?, ?, ?, ?)",
                (message_row, name, len(data), digest),
            )
        return cursor.lastrowid

    def attachments_of(self, request_id: int) -> list[Attachment]:
        with self._lock:
            rows = self._db.execute(
                "SELECT a.id, a.message_id, a.name, a.size FROM attachments a"
                " JOIN messages m ON m.id = a.message_id WHERE m.request_id = ?"
                " ORDER BY a.id",
                (request_id,),
            ).fetchall()
        return [Attachment(*row) for row in rows]

    def attachment(self, attachment_id: int) -> tuple[Attachment, int, bytes] | None:
        """The attachment, the id of its request and its bytes."""
        with self._lock:
            row = self._db.execute(
                "SELECT a.id, a.message_id, a.name, a.size, m.request_id, f.data"
                " FROM attachments a JOIN messages m ON m.id = a.message_id"
                " JOIN pdf_files f ON f.sha256 = a.sha256 WHERE a.id = ?",
                (attachment_id,),
            ).fetchone()
        if row is None:
            return None
        return Attachment(*row[:4]), int(row[4]), bytes(row[5])

    def attachment_request(self, attachment_id: int) -> int | None:
        """The id of the request an attachment belongs to (without reading the file)."""
        with self._lock:
            row = self._db.execute(
                "SELECT m.request_id FROM attachments a JOIN messages m ON m.id = a.message_id"
                " WHERE a.id = ?",
                (attachment_id,),
            ).fetchone()
        return None if row is None else int(row[0])

    def delete_attachment(self, attachment_id: int) -> None:
        with self._lock:
            self._db.execute("DELETE FROM attachments WHERE id = ?", (attachment_id,))

    def queue_pdf_lookups(self) -> None:
        """Queue the stored company mails for a lookup of their PDFs in the mailbox
        (the migration to 0.14.0: they were kept as text only)."""
        with self._lock:
            self._db.execute(
                "INSERT OR IGNORE INTO pdf_lookups (message_id) SELECT id FROM messages"
                " WHERE direction = 'in' AND message_id IS NOT NULL"
            )

    def pdf_lookups(self, limit: int) -> list[tuple[int, str]]:
        """Queued mails, oldest first: (row, Message-ID). Rows that are no company mail
        any more (relabelled as your own answer) leave the queue."""
        with self._lock:
            self._db.execute(
                "DELETE FROM pdf_lookups WHERE message_id IN (SELECT id FROM messages"
                " WHERE direction != 'in' OR message_id IS NULL)"
            )
            rows = self._db.execute(
                "SELECT m.id, m.message_id FROM pdf_lookups l JOIN messages m"
                " ON m.id = l.message_id ORDER BY m.id LIMIT ?",
                (limit,),
            ).fetchall()
        return [(int(r[0]), str(r[1])) for r in rows]

    def pdf_lookup_queued(self, row: int) -> bool:
        with self._lock:
            found = self._db.execute(
                "SELECT 1 FROM pdf_lookups WHERE message_id = ?", (row,)
            ).fetchone()
        return found is not None

    def pdf_lookup_done(self, row: int) -> None:
        with self._lock:
            self._db.execute("DELETE FROM pdf_lookups WHERE message_id = ?", (row,))

    def pdf_lookup_failed(self, row: int) -> int:
        """Count a failed lookup of this mail; returns how many failed so far."""
        with self._lock:
            self._db.execute(
                "UPDATE pdf_lookups SET failures = failures + 1 WHERE message_id = ?", (row,)
            )
            found = self._db.execute(
                "SELECT failures FROM pdf_lookups WHERE message_id = ?", (row,)
            ).fetchone()
        return int(found[0]) if found else 0

    def has_message(self, request_id: int, message_id: str) -> bool:
        with self._lock:
            row = self._db.execute(
                "SELECT 1 FROM messages WHERE request_id = ? AND message_id = ?",
                (request_id, message_id),
            ).fetchone()
        return row is not None

    # insights (what the language model made of a company's mail) -------------------

    def insight(self, message_id: int) -> Insight | None:
        with self._lock:
            row = self._db.execute(
                "SELECT * FROM insights WHERE message_id = ?", (message_id,)
            ).fetchone()
        return None if row is None else Insight(*row)

    def insights_of(self, request_id: int) -> dict[int, Insight]:
        """The insights of a request's mails, by message row id."""
        with self._lock:
            rows = self._db.execute(
                "SELECT i.* FROM insights i JOIN messages m ON m.id = i.message_id"
                " WHERE m.request_id = ?",
                (request_id,),
            ).fetchall()
        return {row[0]: Insight(*row) for row in rows}

    def set_insight(
        self,
        message_id: int,
        now: datetime,
        *,
        state: str,
        tries: int = 0,
        next_try: datetime | None = None,
        model: str | None = None,
        result: str | None = None,
        error: str | None = None,
    ) -> None:
        if state not in INSIGHT_STATES:
            raise ValueError(f"unknown insight state {state!r}")
        with self._lock:
            self._db.execute(
                "INSERT INTO insights (message_id, state, tries, next_try, model, at, result,"
                " error) VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (message_id) DO UPDATE SET"
                " state = excluded.state, tries = excluded.tries, next_try = excluded.next_try,"
                " model = excluded.model, at = excluded.at, result = excluded.result,"
                " error = excluded.error",
                (
                    message_id,
                    state,
                    tries,
                    next_try.isoformat(timespec="seconds") if next_try else None,
                    model,
                    now.isoformat(timespec="seconds"),
                    result,
                    error,
                ),
            )

    def insight_queue(
        self, since_id: int, now: datetime | None = None, first: Iterable[int] = ()
    ) -> list[int]:
        """Company mails the language model should read, in order: those in ``first``,
        then the newest. A mail without an insight counts if its request is open or
        its row id is ``since_id`` or later (older closed ones are left alone); a queued
        one once its next try is due at ``now`` (None: any time)."""
        marks = ",".join("?" for _ in OPEN_STATUSES)
        due = "" if now is None else " AND (i.next_try IS NULL OR i.next_try <= ?)"
        params: tuple[Any, ...] = (*OPEN_STATUSES, since_id)
        if now is not None:
            params = (*params, now.isoformat(timespec="seconds"))
        with self._lock:
            rows = self._db.execute(
                "SELECT m.id FROM messages m JOIN requests r ON r.id = m.request_id"  # noqa: S608 - only marks
                " LEFT JOIN insights i ON i.message_id = m.id WHERE m.direction = 'in' AND ("
                f"(i.message_id IS NULL AND (r.status IN ({marks}) OR m.id >= ?))"
                f" OR (i.state = 'queued'{due})) ORDER BY m.id DESC",
                params,
            ).fetchall()
        ids = [row[0] for row in rows]
        present = set(ids)
        wanted = [i for i in dict.fromkeys(first) if i in present]
        return [*wanted, *(i for i in ids if i not in set(wanted))]

    def last_message_id(self) -> int:
        with self._lock:
            row = self._db.execute("SELECT max(id) FROM messages").fetchone()
        return int(row[0] or 0)

    # meta -----------------------------------------------------------------------

    def get_meta(self, key: str) -> str | None:
        with self._lock:
            row = self._db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return None if row is None else str(row[0])

    def set_meta(self, key: str, value: str | None) -> None:
        with self._lock:
            if value is None:
                self._db.execute("DELETE FROM meta WHERE key = ?", (key,))
            else:
                self._db.execute(
                    "INSERT INTO meta (key, value) VALUES (?, ?)"
                    " ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                    (key, value),
                )

    # helpers --------------------------------------------------------------------

    def _one(self, sql: str, params: tuple[Any, ...]) -> Request | None:
        rows = self._all(sql, params)
        return rows[0] if rows else None

    def _all(self, sql: str, params: tuple[Any, ...]) -> list[Request]:
        with self._lock:
            cursor = self._db.execute(sql, params)
            names = [d[0] for d in cursor.description]
            rows = cursor.fetchall()
        return [Request(**{k: v for k, v in zip(names, row, strict=True)}) for row in rows]


def _person_filter(person_id: str | None) -> tuple[str, tuple[str, ...]]:
    return ("", ()) if person_id is None else (" AND person_id = ?", (person_id,))
