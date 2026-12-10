"""The request life cycle: send, match replies, deadlines, admonitions, re-sends.

Nothing here sends in dry-run mode. Admonitions are drafts until you press
"Send admonition" on the status page; complaints to a supervisory authority
are only ever drafts.
"""

from __future__ import annotations

import calendar
import contextlib
import json
import logging
import re
import sqlite3
import threading
import time
import traceback
from collections import deque
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from email.utils import parseaddr
from typing import Any, Protocol

from . import letters, pdf, profiles, replies, webforms
from .config import Config, Identity
from .directory import (
    ACCESS_ONLY,
    CLOSED_PREFIX,
    REMOVED,
    REMOVED_NOTE,
    Broker,
    Element,
    mail_domain,
    name_key,
)
from .mailbox import IncomingMail, MaybeSent, NotSent, Pdf, Sender, Unreadable
from .store import (
    OPEN_STATUSES,
    STATUSES,
    WAITING_STATUSES,
    Message,
    NoRoom,
    Request,
    Store,
)

_LOGGER = logging.getLogger(__name__)

ADMONITION_DAYS = 14
META_IMAP_UID = "imap_last_uid"
META_IMAP_VALIDITY = "imap_uid_validity"
# Where reading the sent folder (imap_sent_folder) stands, like the two above.
META_SENT_UID = "imap_sent_last_uid"
META_SENT_VALIDITY = "imap_sent_uid_validity"
# Letters by post the user was told about: "person/slug/kind/cycle" keys.
META_POST_NOTICE = "post_due_notice"
# Both hold "person/slug" keys (a company is new for each person on its own).
META_HELD = "held_brokers"
META_KNOWN = "mailable_brokers"
# Paused companies: "slug" (for every person) or "person/slug". Nothing new goes to them.
META_PAUSED = "paused_brokers"
# References of letters by post printed but not yet marked as posted:
# JSON {"person/slug/kind/cycle": [reference, day printed]}, so the paper and the
# request agree, and a reply to the paper is not lost.
META_POST_REFERENCES = "post_references"
DETAILS_CLASSIFICATION = "details"  # an answer with details the company asked for
OWN_ANSWER = "own answer"  # your answer from your mail program, seen in the mailbox
# The statuses in which your answer makes a request wait for the company again.
WAITS_FOR_YOU = ("action_needed", "reply_received")


class DetailsNotSent(ValueError):
    """The mail server refused the details: nothing went out, nothing changed."""


# Delivery reports: no answer of the company
_DAEMON = re.compile(r"(?i)^(mailer-daemon|postmaster)$")
# Nobody reads mail to these
_NOT_A_PERSON = re.compile(r"(?i)^(mailer-daemon|postmaster)$|no[-_.]?reply|do[-_.]?not[-_.]?reply")
DETAIL_NAMES = {  # for notes and the log; the mail uses letters.DETAIL_LABELS
    "birth_date": "birth date",
    "address": "address",
    "previous_addresses": "previous addresses",
    "other_emails": "other e-mail addresses",
    "phone": "phone number",
}
# Requests you deleted on the page: {"<person>/<slug>/<kind>": {"on": day, "company":
# name}}. The app does not send that request again until you allow it again.
META_DELETED = "deleted_requests"
# Sperrvermerke: companies that keep a person's data blocked instead of deleting it.
# "<person>/<slug>" -> {"on", "company", "to", "by" (hand or reply), "ref", "note"}.
META_BLOCKED = "blocked_instead_of_deleted"
BLOCKED_PREFIX = "Sperrvermerk: "
BLOCKED_NOTE = (
    BLOCKED_PREFIX + "{company} keeps the data blocked instead of deleting it. The app sends "
    "it no erasure request any more, as one would lift the block."
)
BLOCK_HINT = (
    "Check: it may say the data is blocked instead of deleted; if so, set the "
    "Sperrvermerk on the page."
)
# The references and Message-IDs of deleted requests and their mails: a mail that
# names one is not matched to another request of the company by its domain.
META_DELETED_MAILS = "deleted_mail_ids"
MAX_DELETED_MAILS = 2000
# The own addresses whose old mails were last turned into your answers (adopt_own_answers).
META_ADOPTED = "own_answers_adopted"
# The PDF attachments of the mails stored before 0.14.0 are looked up in the mailbox
# once (Store.pdf_lookups): this many mails per check, a mail given up after that
# many failed lookups.
PDF_BACKFILL_BATCH = 25
PDF_LOOKUP_TRIES = 3
# All PDF files kept together (in /data, so in every backup); later ones stay in the
# mailbox only.
MAX_PDF_TOTAL_BYTES = 300_000_000
# Statuses the overview hides, as you chose them on the page: "done,sent".
META_HIDDEN_STATUSES = "hidden_statuses"
META_PROFILES = "profile_checks"  # "<person>/<slug>" -> found, checked, by (profiles)
SEARCH_RETRY = timedelta(days=1)  # a profile search that got no answer is tried again
PROFILE_FIRST = "first check whether {company} has a profile (see the overview)"
# How far back the day a letter was posted may be.
POST_DAYS_BACK = 60
# After a failed login or connection, sending pauses 5 min, then 10, 20, ... up to 6 h.
SERVER_BACKOFF = (timedelta(minutes=5), timedelta(hours=6))
# A recipient the server refused for now (4xx): 30 min, then 1 h, 2 h, ... up to 12 h.
RECIPIENT_BACKOFF = (timedelta(minutes=30), timedelta(hours=12))
# This many different addresses refused in a row, and no mail went out recently:
# the server refuses us, not them.
REFUSED_IN_A_ROW = 3
# A mail the server took this recently shows that it works: refusals are real then.
SERVER_PROVEN = timedelta(hours=24)
# Skipped replies listed on the status page (also sent as notifications).
MAX_SKIPPED = 20
# A mail that fails to apply is read again this often, then skipped (store errors
# are never skipped: the check stops there and runs again later).
APPLY_ATTEMPTS = 3
MAYBE_SENT_NOTE = (
    "The connection broke while the mail server confirmed this mail. It most likely went "
    "out and is not sent again; if the company never answers, the admonition follows as usual."
)
ERROR_NOTE = (
    "Sending stopped with an unexpected error after the mail was handed over. It may have "
    "gone out and is not sent again; if the company never answers, the admonition follows."
)
GUESSED_NOTE = (
    "A reply without our reference, matched by the sender's domain to several requests. "
    "It may say one of them is done: read it and set the status by hand."
)
INTERRUPTED_NOTE = (
    "The app stopped while sending this mail. It may not have gone out and is not sent "
    "again; if the company never answers, the admonition follows as usual."
)
POSTED_NOTE = "Sent by post on {day}."
FORM_SENT_NOTE = "Submitted via the web form on {day}."
MAX_CONFIRMATION = 20000  # characters of a pasted confirmation kept with the request
POSTED_BY_REPLY_NOTE = (
    "The company answered the printed letter before it was marked as posted; taken as "
    "posted on {day}, the day it was printed."
)


class Reporter(Protocol):
    def event(self, kind: str, data: Mapping[str, Any]) -> None: ...

    def notify(self, key: str, title: str, message: str) -> None: ...

    def dismiss(self, key: str) -> None:
        """Take back the notification ``key`` (Home Assistant's, not a push message)."""
        ...

    def changed(self) -> None: ...


class NullReporter:
    def event(self, kind: str, data: Mapping[str, Any]) -> None:
        pass

    def notify(self, key: str, title: str, message: str) -> None:
        pass

    def dismiss(self, key: str) -> None:
        pass

    def changed(self) -> None:
        pass


class SentCopy(Protocol):
    def append_sent(self, message: Any) -> None: ...


def add_months(day: date, months: int) -> date:
    """Same day ``months`` later, or the month's last day (31 Jan + 1 = 28/29 Feb)."""
    month_index = day.month - 1 + months
    year, month = day.year + month_index // 12, month_index % 12 + 1
    return date(year, month, min(day.day, calendar.monthrange(year, month)[1]))


@dataclass(frozen=True)
class Planned:
    """A request that is due now (first time or the next cycle)."""

    broker: Broker
    kind: str
    cycle: int
    person: Identity
    by_post: bool = False  # the company takes letters only, or got the last one by post

    @property
    def hold_key(self) -> str:
        return f"{self.person.key}/{self.broker.slug}"

    @property
    def post_key(self) -> str:
        return f"{self.person.key}/{self.broker.slug}/{self.kind}/{self.cycle}"


@dataclass
class Blocked:
    """Sending is paused after a failure."""

    failures: int
    reason: str
    retry_at: datetime | None  # None: not before a restart or a broker list update


def _backoff(failures: int, limits: tuple[timedelta, timedelta]) -> timedelta:
    first, longest = limits
    return min(first * 2 ** min(failures - 1, 16), longest)


@dataclass
class Summary:
    open: int = 0
    overdue: int = 0
    action_needed: int = 0
    done: int = 0
    next_deadline: date | None = None
    next_deadline_broker: str | None = None
    by_status: dict[str, list[str]] = field(default_factory=dict)


class Tracker:
    def __init__(
        self,
        cfg: Config,
        store: Store,
        brokers: list[Broker],
        templates: Mapping[str, str],
        *,
        sender: Sender | None = None,
        sent_copy: SentCopy | None = None,
        reporter: Reporter | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        sleep: Callable[[float], Any] = time.sleep,
        local_today: Callable[[], date] | None = None,
        stopping: Callable[[], bool] = lambda: False,
        search: profiles.Search | None = None,
    ) -> None:
        self.cfg = cfg
        self.store = store
        self.templates = templates
        self.brokers = {b.slug: b for b in brokers}
        self._sender = sender
        self._sent_copy = sent_copy
        self._reporter: Reporter = reporter or NullReporter()
        self._clock = clock
        self._sleep = sleep
        self._today = local_today or (lambda: self._clock().astimezone().date())
        self._stopping = stopping
        self.lock = threading.RLock()
        self._server_block: Blocked | None = None
        self._blocked: dict[tuple[str, str, str], Blocked] = {}
        self._last_server_failure: tuple[str, str, str] | None = None
        # Addresses refused just before a server failure: unclear whose fault, so
        # they go last next time and are judged after a mail went through.
        self._suspects: set[str] = set()
        self._last_accepted: datetime | None = None
        self._undeleted: set[int] = set()  # unsent requests the store could not delete
        self._apply_failures: dict[int, int] = {}
        self._sent_failures: dict[int, int] = {}  # the same for the sent folder
        self._pdfs_full_told = False  # the warning that no more PDFs are kept
        self._skipped: deque[str] = deque(maxlen=MAX_SKIPPED)
        self._search = search
        # "<person>/<slug>" -> the profile link a search found: shown until a restart,
        # never stored (the search's terms allow only transient storage)
        self._found_links: dict[str, str] = {}
        self._search_next: dict[str, datetime] = {}  # searches that failed: not before
        # Takes a "needs you" notification to send it once the mail is read (insights):
        # (message row id, key, title, message) -> True if it took it.
        self.notice_hold: Callable[[int, str, str, str], bool] | None = None

    def today(self) -> date:
        """The local day (letters are dated with it)."""
        return self._today()

    # planning ---------------------------------------------------------------------

    def set_brokers(
        self, brokers: list[Broker], *, hold_new: bool = False
    ) -> list[tuple[str, Broker]]:
        """Replace the broker list (after an update). Returns the newly held
        (person id, broker) pairs."""
        with self.lock:
            self.brokers = {b.slug: b for b in brokers}
            # The address may have changed: try refused recipients again.
            self._blocked = {k: v for k, v in self._blocked.items() if v.retry_at is not None}
        return self.sync_brokers(hold_new=hold_new)

    def sync_brokers(self, *, hold_new: bool) -> list[tuple[str, Broker]]:
        """Hold brokers that can be mailed now but could not be before, per person.

        That is a broker new in the list (a list update, a new app version, a
        pack switched on), one that had no e-mail address before, or any broker
        for a person added to the options. With ``hold_new`` (send mode) nothing
        goes to them until you release them on the page, after reading their
        mails there. Your ``custom_brokers`` are not held, nor is a broker that
        only got a new slug (its address already has these requests under the old
        one). The first start takes the list as it is. Returns the newly held
        (person id, broker) pairs. The dry-run placeholder person changes nothing
        here, so the first real person starts from the stored list.
        """
        if self.cfg.persons[0].placeholder:
            return []
        with self.lock:
            mailable = {
                f"{person.key}/{b.slug}": (person, b)
                for person in self.cfg.persons
                for b in self.email_brokers()
                if letters.plan(b, person.packs)
            }
            known_raw = self.store.get_meta(META_KNOWN)
            held = self.held() & set(mailable)
            new: list[tuple[str, Broker]] = []
            if known_raw is not None and hold_new:
                known = self._keys(known_raw)
                known_persons = {k.split("/", 1)[0] for k in known}
                for key, (person, b) in mailable.items():
                    if (
                        key not in known
                        and key not in held
                        # your own brokers are not held, except for a person just added
                        and (b.source != "custom" or person.key not in known_persons)
                        and not self._renamed(person, b)
                    ):
                        held.add(key)
                        new.append((person.key, b))
            self._set_held(held)
            self.store.set_meta(META_KNOWN, ",".join(sorted(mailable)))
        return new

    def _keys(self, raw: str) -> set[str]:
        """Stored "person/slug" keys; a bare slug (before persons) is the first person's."""
        first = self.cfg.persons[0].key
        return {k if "/" in k else f"{first}/{k}" for k in raw.split(",") if k}

    def _renamed(self, person: Identity, broker: Broker) -> bool:
        """Whether this address got every kind of request under a slug that is gone."""
        if not broker.email:
            return False
        for kind in letters.plan(broker, person.packs):
            earlier = self.store.latest_to(broker.email, kind, person.key)
            if earlier is None or earlier.broker_slug in self.brokers:
                return False
        return True

    def held(self) -> set[str]:
        """Held "person/slug" keys."""
        return self._keys(self.store.get_meta(META_HELD) or "")

    def _set_held(self, keys: set[str]) -> None:
        self.store.set_meta(META_HELD, ",".join(sorted(keys)) or None)

    def release(self, keys: Iterable[str] | None = None) -> list[str]:
        """Let held brokers be sent to at the next run. Returns their names.

        ``keys``: the "person/slug" keys the page showed (one held after the page
        was loaded stays held); None releases all.
        """
        with self.lock:
            held = self.held()
            chosen = held if keys is None else held & set(keys)
            names = sorted(
                {
                    self._label(p.broker.name, p.person.key)
                    for p in self.held_due()
                    if p.hold_key in chosen
                },
                key=name_key,
            )
            self._set_held(held - chosen)
        self._reporter.changed()
        return names

    def paused(self) -> set[str]:
        """Paused keys: "slug" for every person, "person/slug" for one."""
        return {k for k in (self.store.get_meta(META_PAUSED) or "").split(",") if k}

    def is_paused(self, person: str, slug: str, paused: set[str] | None = None) -> bool:
        keys = self.paused() if paused is None else paused
        return slug in keys or f"{person}/{slug}" in keys

    def request_broker(self, request: Request) -> Broker | None:
        """The company of a request on the list: under its slug, or, when that slug is
        gone (a list update, your own entry the list replaced), the one with its address."""
        broker = self.brokers.get(request.broker_slug)
        if broker is not None:
            return broker
        address = (request.recipient or "").lower()
        if not address:
            return None
        same = [b for b in self.brokers.values() if (b.email or "").lower() == address]
        return min(same, key=lambda b: b.slug) if same else None

    def request_domain(self, request: Request) -> str | None:
        """The mail domain a reply to this request may come from (matched by it when it
        names no request): its company's, else that of the address it went to."""
        broker = self.request_broker(request)
        return broker.domain if broker is not None else mail_domain(request.recipient)

    def request_paused(self, request: Request) -> bool:
        """Whether the company of a sent request is paused, also under a slug it got since."""
        slugs = {request.broker_slug}
        address = (request.recipient or "").lower()
        if request.broker_slug not in self.brokers and address:
            slugs |= {b.slug for b in self.brokers.values() if (b.email or "").lower() == address}
        paused = self.paused()
        return any(self.is_paused(request.person_id, slug, paused) for slug in slugs)

    def pause(self, slug: str, person: str | None = None) -> str:
        """Send nothing new to a company (for one person, or for everybody).

        Requests already sent stay as they are: replies are matched and deadlines
        run, but no new request, re-send or admonition goes out. Returns its name.
        """
        broker = self.brokers.get(slug)
        if broker is None:
            raise KeyError(f"no company {slug!r} in the broker list")
        if person is not None and self.cfg.person(person) is None:
            raise KeyError(f"no person {person!r} in the options")
        with self.lock:
            keys = self.paused() | {slug if person is None else f"{person}/{slug}"}
            self.store.set_meta(META_PAUSED, ",".join(sorted(keys)))
        _LOGGER.info("Paused %s%s", broker.name, f" for {person}" if person else "")
        self._reporter.changed()
        return broker.name

    def resume(self, slug: str, person: str | None = None) -> str:
        """Undo ``pause``. Without a person it resumes the company for everybody."""
        with self.lock:
            keys = self.paused()
            if person is None:
                keys = {k for k in keys if k != slug and k.split("/", 1)[-1] != slug}
            else:
                keys.discard(f"{person}/{slug}")
            self.store.set_meta(META_PAUSED, ",".join(sorted(keys)) or None)
        name = self.brokers[slug].name if slug in self.brokers else slug
        _LOGGER.info("Resumed %s%s", name, f" for {person}" if person else "")
        self._reporter.changed()
        return name

    def email_brokers(self) -> list[Broker]:
        return [b for b in self.brokers.values() if b.by_email]

    def letter_only(self) -> list[Broker]:
        return [b for b in self.brokers.values() if not b.by_email]

    def due(self) -> list[Planned]:
        """Requests to send now: never sent, or done and older than the re-send cycle."""
        held, paused = self.held(), self.paused()
        return [
            p
            for p in self._due()
            if p.hold_key not in held
            and not self.is_paused(p.person.key, p.broker.slug, paused)
            and not self._waits_for_profile(p)
        ]

    def profile_waiting(self) -> list[Planned]:
        """Due requests, by e-mail or by post, that wait for the check whether the
        company has a profile of the person (profiles.CHECKS), or that it found none."""
        held, paused = self.held(), self.paused()
        return [
            p
            for p in self._planned()
            if (p.by_post or p.hold_key not in held)
            and not self.is_paused(p.person.key, p.broker.slug, paused)
            and self._waits_for_profile(p)
        ]

    def held_due(self) -> list[Planned]:
        """Due requests to held brokers (see sync_brokers)."""
        held, paused = self.held(), self.paused()
        return [
            p
            for p in self._due()
            if p.hold_key in held and not self.is_paused(p.person.key, p.broker.slug, paused)
        ]

    def paused_due(self) -> list[Planned]:
        """Due requests that wait for a paused company."""
        paused = self.paused()
        return [p for p in self._due() if self.is_paused(p.person.key, p.broker.slug, paused)]

    def _due(self) -> list[Planned]:
        return [p for p in self._planned() if not p.by_post]

    def _planned(self) -> list[Planned]:
        """Every request due now, by e-mail or by post (none you deleted, see
        ``delete_request``)."""
        today = self._today()
        deleted = self.deleted()
        blocks = self.blocked()
        # A company deleted under the slug it had before a list update: by its address.
        deleted_to = set()
        for key, entry in deleted.items():
            who, slug, kind = [*key.split("/"), "", ""][:3]
            if entry.get("to") and slug not in self.brokers:
                deleted_to.add((who, entry["to"].lower(), kind))
        out = []
        for person in self.cfg.persons:
            for broker in self.brokers.values():
                for kind in letters.plan(broker, person.packs):
                    if f"{person.key}/{broker.slug}/{kind}" in deleted or (
                        broker.email and (person.key, broker.email.lower(), kind) in deleted_to
                    ):
                        continue
                    if kind == "erasure" and self.is_blocked(
                        person.key, broker.slug, broker.email, blocks
                    ):
                        continue  # a Sperrvermerk: an erasure would lift the block
                    latest = self.store.latest(broker.slug, kind, person.key)
                    if latest is None and broker.email:
                        earlier = self.store.latest_to(broker.email, kind, person.key)
                        if earlier is not None and earlier.broker_slug not in self.brokers:
                            latest = earlier  # the same company under the slug it had before
                    # A company that got the last request by post gets the next one so too.
                    by_post = not broker.email or (latest is not None and bool(latest.posted_on))
                    if latest is None:
                        out.append(Planned(broker, kind, 1, person, by_post))
                    elif (
                        latest.status == "done"
                        and self.cfg.resend_months > 0
                        and add_months(latest.sent_date, self.cfg.resend_months) <= today
                    ):
                        out.append(Planned(broker, kind, latest.cycle + 1, person, by_post))
        return out

    def post_due(self) -> list[Planned]:
        """Letters due by post: to companies that take letters only, and re-sends to
        companies that got the last request by post. The app cannot send them; you
        print them and mark them as posted."""
        paused = self.paused()
        return [
            p
            for p in self._planned()
            if p.by_post
            and not self.is_paused(p.person.key, p.broker.slug, paused)
            and not self._waits_for_profile(p)
        ]

    def preview(self, planned: Planned, reference: str | None = None) -> letters.Letter:
        today = self._today()
        return letters.request_letter(
            self.templates,
            planned.broker,
            planned.person,
            kind=planned.kind,
            reference=reference or f"{today.year}-XXXXXXXX",
            today=today,
        )

    # sending ----------------------------------------------------------------------

    def send_due(self, limit: int | None = None) -> int:
        """Send what is due. Returns the number of mails sent.

        A failed login or connection stops the batch and pauses sending (5 min,
        doubling up to 6 h); a refused recipient pauses only that request, unless
        several in a row are refused (then the server refuses us, not them).
        With a mailbox set, nothing goes out before its first check.
        """
        if self.cfg.dry_run or self._sender is None or self.cfg.smtp is None:
            return 0
        if self.cfg.imap is not None and not self.inbox_started():
            # The mailbox position is set before the first mail goes out, so bounces
            # and auto-replies to the first batch are read too.
            return 0
        self._post_notice()
        self._delete_unsent()
        sent = attempted = 0
        refused: list[tuple[Planned, NotSent]] = []  # refused since the last mail that went out
        for planned in self._send_order(self.due())[:limit]:
            now = self._clock()
            if self._server_paused(now):
                break
            with self.lock:
                block = self._blocked.get(_key(planned))
            if block is not None and (block.retry_at is None or now < block.retry_at):
                continue
            if self._withheld(planned):
                continue
            if attempted:
                self._sleep(self.cfg.send_pause_seconds)
            if self._stopping():
                break
            if self._withheld(planned):  # paused or held on the page during the pause
                continue
            attempted += 1
            try:
                self._send(planned)
            except NotSent as err:
                if err.server:
                    self._server_failed(err, planned, unsure=[p for p, _ in refused])
                    refused = []
                    break
                refused.append((planned, err))
                addresses = {(p.broker.email or "").lower() for p, _ in refused}
                if len(addresses) >= REFUSED_IN_A_ROW and not self._server_works(now):
                    self._server_failed(
                        NotSent(
                            f"{len(addresses)} addresses in a row refused (last: {err}). Either "
                            "the mail server refuses us or they are outdated; others go first "
                            "next time",
                            server=True,
                            permanent=False,
                        ),
                        planned,
                        unsure=[p for p, _ in refused],
                    )
                    refused = []
                    break
                continue
            except Exception as err:  # the store or something unexpected: stop for now
                _LOGGER.warning(
                    "Sending the %s request to %s stopped: %s",
                    planned.kind,
                    planned.broker.name,
                    self.cfg.redact(err),
                )
                break
            self._accepted(planned, now)
            for item in refused:  # this one went through: those were real refusals
                self._recipient_failed(*item)
            refused = []
            sent += 1
            # Publish after every mail: a first run sends ~28 mails 20 s apart, and the
            # counts in Home Assistant would otherwise stay at 0 for about ten minutes.
            self._reporter.changed()
        for item in refused:
            self._recipient_failed(*item)
        if sent and refused:
            self._reporter.changed()
        return sent

    def _withheld(self, planned: Planned) -> bool:
        """Whether a request of the running batch was paused or held since it started,
        its company's profile check found no profile meanwhile, or an erasure's company
        got a Sperrvermerk."""
        return (
            planned.hold_key in self.held()
            or self.is_paused(planned.person.key, planned.broker.slug)
            or self._waits_for_profile(planned)
            or (
                planned.kind == "erasure"
                and self.is_blocked(planned.person.key, planned.broker.slug, planned.broker.email)
            )
        )

    def _send_order(self, due: list[Planned]) -> list[Planned]:
        """Requests behind the last server failure go last, so they cannot block the rest."""
        last = self._last_server_failure
        return sorted(
            due,
            key=lambda p: _key(p) == last or (p.broker.email or "").lower() in self._suspects,
        )

    def _server_works(self, now: datetime) -> bool:
        """Whether the server took a mail recently (and failed for us since)."""
        return (
            self._server_block is None
            and self._last_accepted is not None
            and now - self._last_accepted < SERVER_PROVEN
        )

    def _accepted(self, planned: Planned, now: datetime) -> None:
        self._last_accepted = now
        self._suspects.discard((planned.broker.email or "").lower())
        with self.lock:
            self._blocked.pop(_key(planned), None)
        self._server_ok()

    def _server_paused(self, now: datetime) -> bool:
        block = self._server_block
        return block is not None and block.retry_at is not None and now < block.retry_at

    def send_problems(self) -> list[str]:
        """Why sending is paused, and replies that could not be matched (status page)."""
        out = []
        if not self.cfg.dry_run and self.cfg.imap is not None and not self.inbox_started():
            out.append(
                "Sending waits for the first mailbox check, which sets where reply tracking "
                "starts. If this stays, check the IMAP options."
            )
        if self._server_block is not None:
            when = self._server_block.retry_at
            out.append(
                f"Sending paused after {self._server_block.failures} failed attempt(s): "
                f"{self._server_block.reason}"
                + (f" Next try {when.astimezone():%H:%M}." if when else "")
            )
        with self.lock:
            blocked = list(self._blocked.items())
        rows = []
        for (person_id, slug, kind), block in blocked:
            name = self._label(self.brokers[slug].name if slug in self.brokers else slug, person_id)
            rows.append((name_key(name), kind, name, block))
        for _, kind, name, block in sorted(rows, key=lambda row: row[:2]):
            later = (
                f"next try {block.retry_at.astimezone():%d.%m. %H:%M}"
                if block.retry_at
                else "not tried again before a restart or a broker list update"
            )
            out.append(f"{name} ({kind}) refused: {block.reason} ({later})")
        out.extend(self._skipped)
        return out

    def _server_failed(
        self, err: NotSent, planned: Planned | None = None, unsure: Iterable[Planned] = ()
    ) -> None:
        # Refusals just before it may be the server's fault too: not blamed, tried last.
        self._suspects |= {(p.broker.email or "").lower() for p in unsure}
        failures = (self._server_block.failures if self._server_block else 0) + 1
        wait = _backoff(failures, SERVER_BACKOFF)
        reason = self.cfg.redact(err)
        self._server_block = Blocked(failures, reason, self._clock() + wait)
        self._last_server_failure = _key(planned) if planned else None
        minutes = int(wait.total_seconds() // 60)
        _LOGGER.warning("Sending failed: %s. Trying again in %d min.", reason, minutes)
        if failures == 1:
            self._reporter.notify(
                "send_failed",
                "GDPR requests: sending failed",
                f"The mail server did not take the mails ({reason}). The app tries again in "
                f"{minutes} minutes, then less often; check the SMTP options.",
            )
            self._reporter.changed()

    def _server_ok(self) -> None:
        if self._server_block is not None:
            _LOGGER.info("Sending works again")
            self._server_block = None

    def _recipient_failed(self, planned: Planned, err: NotSent) -> None:
        key = _key(planned)
        reason = self.cfg.redact(err)
        self._suspects.discard((planned.broker.email or "").lower())
        with self.lock:
            failures = (self._blocked[key].failures if key in self._blocked else 0) + 1
            retry_at = (
                None if err.permanent else self._clock() + _backoff(failures, RECIPIENT_BACKOFF)
            )
            self._blocked[key] = Blocked(failures, reason, retry_at)
        _LOGGER.warning(
            "%s refused the %s request for %s: %s (%s)",
            planned.broker.name,
            planned.kind,
            planned.person.key,
            reason,
            "not tried again before a restart or a broker list update"
            if retry_at is None
            else f"trying again at {retry_at.astimezone():%H:%M}",
        )
        if err.permanent:
            label = self._label(planned.broker.name, planned.person.key)
            self._reporter.notify(
                f"refused_{planned.person.key}_{planned.broker.slug}",
                f"GDPR request: {label} refused the mail",
                f"The mail server refused the {planned.kind} request to "
                f"{label} ({reason}). The address "
                "may be outdated: update the broker list or write to them another way.",
            )
            self._reporter.event(
                "action_needed",
                {
                    "person": planned.person.key,
                    "broker": planned.broker.name,
                    "broker_slug": planned.broker.slug,
                    "kind": planned.kind,
                    "reason": "refused",
                },
            )

    def _send(self, planned: Planned) -> Request:
        if self._sender is None or self.cfg.smtp is None:
            raise RuntimeError("no SMTP server set")
        now = self._clock()
        today = self._today()
        reference = self._free_reference(today)
        letter = self.preview(planned, reference)
        message = letters.to_message(letter, planned.person, self.cfg.smtp.from_address, now)
        with self.lock:
            # Stored before it goes out: if anything fails after the server took the
            # mail (the store, the connection, a restart), it is never sent twice.
            request = self.store.add_request(
                reference=reference,
                broker_slug=planned.broker.slug,
                broker_name=planned.broker.name,
                kind=planned.kind,
                recipient=letter.to or "",
                cycle=planned.cycle,
                message_id=str(message["Message-ID"]),
                sent_at=now,
                sent_on=today,
                deadline=add_months(today, 1),
                body=letter.body,
                subject=letter.subject,
                pending=True,
                person_id=planned.person.key,
            )
        try:
            self._sender.send(message)
        except NotSent:
            self._delete_unsent(request.id)
            raise
        except MaybeSent as err:
            self.store.update(request.id, now, pending=0, status_note=MAYBE_SENT_NOTE)
            _LOGGER.warning(
                "The connection broke while the server confirmed the %s request to %s (%s): "
                "%s. It most likely went out and is not sent again.",
                planned.kind,
                planned.broker.name,
                reference,
                self.cfg.redact(err),
            )
        except Exception:
            self.store.update(request.id, now, pending=0, status_note=ERROR_NOTE)
            raise
        else:
            self.store.update(request.id, now, pending=0)
        self._copy_to_sent(message)
        _LOGGER.info(
            "Sent the %s request to %s for %s (%s), deadline %s",
            planned.kind,
            planned.broker.name,
            planned.person.key,
            reference,
            request.deadline,
        )
        self._reporter.event("sent", self._event_data(request))
        return request

    def _free_reference(self, today: date) -> str:
        """A new reference, not used by a request or a printed letter."""
        printed = {ref for ref, _day in self._printed().values()}
        while True:
            reference = letters.new_reference(today)
            if reference not in printed and self.store.by_reference(reference) is None:
                return reference

    def _delete_unsent(self, request_id: int | None = None) -> None:
        """Remove requests whose mail did not go out (kept for later if the store fails)."""
        if request_id is not None:
            self._undeleted.add(request_id)
        for rid in sorted(self._undeleted):
            try:
                self.store.delete_request(rid)
            except Exception as err:
                _LOGGER.warning(
                    "Could not remove an unsent request (%s); trying again later",
                    type(err).__name__,
                )
                return
            self._undeleted.discard(rid)

    def recover_pending(self) -> list[Request]:
        """At start: requests whose mail was on its way when the app stopped.

        They stay as sent (sending them again could deliver them twice) with a
        note, and you get one notification.
        """
        stuck = [r for r in self.store.pending() if r.id not in self._undeleted]
        now = self._clock()
        for request in stuck:
            self.store.update(request.id, now, pending=0, status_note=INTERRUPTED_NOTE)
        if stuck:
            _LOGGER.warning("Sending was interrupted for: %s", self._names(stuck))
            self._reporter.notify(
                "interrupted",
                "GDPR requests: sending was interrupted",
                f"The app stopped while sending to {self._names(stuck)}. These may not have gone "
                "out; they are not sent again. If a company never answers, the admonition "
                "follows as usual.",
            )
        return stuck

    def _copy_to_sent(self, message: Any) -> None:
        if self._sent_copy is None:
            return
        try:
            self._sent_copy.append_sent(message)
        except Exception as err:
            _LOGGER.warning("Could not put a copy into the sent folder: %s", self.cfg.redact(err))

    def _post_notice(self) -> None:
        """Tell once about letters that became due by post (first time, a re-send, a
        person added)."""
        due = self.post_due()
        known = set((self.store.get_meta(META_POST_NOTICE) or "").split(","))
        new = [p for p in due if p.post_key not in known]
        self.store.set_meta(META_POST_NOTICE, ",".join(sorted(p.post_key for p in due)) or None)
        if not new:
            return
        many = self.several_persons()
        names = sorted({self._label(p.broker.name, p.person.key, many) for p in new}, key=name_key)
        self._reporter.notify(
            "letter_only",
            "GDPR requests: send by letter",
            "Letters to post, the app cannot send them: "
            + ", ".join(names)
            + ". Print them on the app's page and mark them as posted there.",
        )
        for person_key, slug in dict.fromkeys((p.person.key, p.broker.slug) for p in new):
            self._reporter.event(
                "action_needed",
                {
                    "person": person_key,
                    "broker": self.brokers[slug].name,
                    "broker_slug": slug,
                    "reason": "letter_only",
                },
            )

    def send_admonition(self, reference: str) -> Request:
        """Send the admonition draft of an overdue request (status page button)."""
        with self.lock:
            request = self.store.by_reference(reference)
            if request is None:
                raise KeyError(reference)
            if request.status != "overdue" or not request.admonition_text:
                raise ValueError("only overdue requests with an admonition draft")
            if request.admonition_sent_at:
                raise ValueError("the admonition was already sent")
            if self.cfg.dry_run or self._sender is None or self.cfg.smtp is None:
                raise ValueError("dry run: nothing is sent")
            if not request.recipient:
                raise ValueError(
                    f"{request.broker_name} takes letters only: print the admonition and mark "
                    "it as posted"
                )
            person = self.cfg.person(request.person_id)
            if person is None:
                raise ValueError(f"person {request.person_id} is no longer in the options")
            if self.request_paused(request):
                raise ValueError(f"{request.broker_name} is paused: resume it on the page first")
            waits = self.profile_first(request)
            if waits is not None:
                raise ValueError(waits)
            letter = self.admonition(request)
            now = self._clock()
            message = letters.to_message(letter, person, self.cfg.smtp.from_address, now)
            today = self._today()
            # Marked as sent first, like requests: a failure after the server took it
            # must not offer the button again.
            self.store.update(
                request.id,
                now,
                admonition_text=letter.body,
                admonition_sent_at=now.isoformat(timespec="seconds"),
                admonition_deadline=(today + timedelta(days=ADMONITION_DAYS)).isoformat(),
                admonition_posted_on=None,
            )
            try:
                self._sender.send(message)
            except NotSent as err:
                self.store.update(
                    request.id, now, admonition_sent_at=None, admonition_deadline=None
                )
                raise ValueError(
                    f"the mail server did not take it: {self.cfg.redact(err)}"
                ) from err
            except MaybeSent as err:
                _LOGGER.warning(
                    "The connection broke while the server confirmed the admonition to %s (%s):"
                    " %s. It most likely went out and is not sent again.",
                    request.broker_name,
                    reference,
                    self.cfg.redact(err),
                )
            self.store.add_message(
                request.id,
                direction="out",
                at=now,
                subject=letter.subject,
                sender=None,
                message_id=str(message["Message-ID"]),
                body=letter.body,
                classification="admonition",
            )
        self._copy_to_sent(message)
        _LOGGER.info("Sent the admonition to %s (%s)", request.broker_name, reference)
        self._reporter.event("admonition_sent", self._event_data(request))
        self._reporter.changed()
        return self._reload(request)

    # details a company asked for (Art. 12(6) GDPR) ------------------------------------

    def company_mail(self, request: Request) -> Message | None:
        """The company's latest mail to the request (the one received last, whatever its
        Date header says; delivery reports do not count): the one an answer replies to."""
        mails = [
            m
            for m in self.store.messages(request.id)
            if m.direction == "in" and not _DAEMON.search(self._local_part(m.sender))
        ]
        return max(mails, key=lambda m: m.id) if mails else None

    @staticmethod
    def _local_part(sender: str | None) -> str:
        return parseaddr(sender or "")[1].strip().partition("@")[0]

    def details_blocker(self, request: Request) -> str | None:
        """Why no details can be sent for the request now, or None."""
        if request.status not in OPEN_STATUSES:
            return "the request is closed"
        if self.company_mail(request) is None:
            return f"{request.broker_name} has not answered yet"
        if request.status_note == replies.BOUNCE_NOTE:
            return "the last mail bounced: nobody would read the answer"
        if self.cfg.dry_run or self._sender is None or self.cfg.smtp is None:
            return "dry run: nothing is sent"
        if request.pending:
            return "the request is still on its way to the mail server"
        if self.cfg.person(request.person_id) is None:
            return f"person {request.person_id} is no longer in the options"
        if self.request_paused(request):
            return f"{request.broker_name} is paused: resume it on the page first"
        return self.profile_first(request)

    def detail_values(self, request: Request) -> dict[str, str]:
        """The request's person's value of each detail ("" where the options lack it).
        Never another person's: a child's request only gets the child's details."""
        person = self.cfg.person(request.person_id)
        if person is None:
            return dict.fromkeys(letters.DETAIL_LABELS, "")
        return letters.detail_values(person)

    def details_letter(self, reference: str, details: Iterable[str], text: str) -> letters.Letter:
        """The answer with the chosen details, as it would go out now (nothing is sent)."""
        request = self.store.by_reference(reference)
        if request is None:
            raise KeyError(reference)
        blocker = self.details_blocker(request)
        if blocker is not None:
            raise ValueError(blocker)
        person = self.cfg.person(request.person_id)
        mail = self.company_mail(request)
        if person is None or mail is None:  # details_blocker checked both
            raise ValueError("nothing to answer")
        chosen = set(details)
        unknown = chosen - set(letters.DETAIL_LABELS)
        if unknown:
            raise ValueError(f"unknown details: {', '.join(sorted(unknown))}")
        values = letters.detail_values(person)
        empty = [DETAIL_NAMES[d] for d in letters.DETAIL_LABELS if d in chosen and not values[d]]
        if empty:
            raise ValueError(f"not in the options of {person.key}: {', '.join(empty)}")
        text = text.strip()
        if len(text) > letters.DETAILS_TEXT_MAX:
            raise ValueError(f"the text is longer than {letters.DETAILS_TEXT_MAX} characters")
        if not chosen and not text:
            raise ValueError("choose a detail or write a text")
        return letters.details_letter(
            person,
            to=self._answer_address(request, mail),
            subject=letters.reply_subject(mail.subject, request.reference),
            reference=request.reference,
            details=chosen,
            text=text,
            today=self._today(),
        )

    def details_digest(self, reference: str, letter: letters.Letter) -> str:
        """The check that the answer you looked at goes out unchanged, to the same
        company mail (a newer one would be answered instead)."""
        request = self.store.by_reference(reference)
        mail = self.company_mail(request) if request is not None else None
        return letters.digest(letter, str(mail.id) if mail is not None else "")

    def _answer_address(self, request: Request, mail: Message) -> str:
        """Who sent the company's latest mail; the request's address if that was a
        no-reply address, one of ours or none."""
        sender = parseaddr(mail.sender or "")[1].strip()
        ours = {a.lower() for a in self._own_addresses()}
        if (
            "@" in sender
            and sender.lower() not in ours
            and not _NOT_A_PERSON.search(sender.partition("@")[0])
        ):
            return sender
        if not request.recipient:
            raise ValueError(f"{request.broker_name} has no e-mail address to answer to")
        return request.recipient

    def _own_addresses(self) -> list[str]:
        out = [self.cfg.smtp.from_address] if self.cfg.smtp is not None else []
        for person in self.cfg.persons:
            out += [person.email, *person.other_emails]
            if person.reply_to:
                out.append(person.reply_to)
        return out

    def _day_of(self, stamp: str) -> date:
        """The local day of a stored time, counted back from today (UTC if it has no
        zone; today if it cannot be read)."""
        now = self._clock()
        try:
            moment = datetime.fromisoformat(stamp)
        except ValueError:
            return self._today()
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=UTC)
        return self._today() - (now.astimezone().date() - moment.astimezone().date())

    def _asked_day(self, request: Request, mail: Message, answered: date) -> date:
        """The day of the company's question: from its Date header, but no earlier than
        the request or the last mail you sent before it, and no later than the answer."""
        sent = [
            self._day_of(m.at)
            for m in self.store.messages(request.id)
            if m.direction == "out" and m.id < mail.id
        ]
        return min(max([self._day_of(mail.at), request.sent_date, *sent]), answered)

    def details_rest(self, request: Request, mail: Message, answered: date) -> int:
        """The days the deadline rests for an answer of ``answered`` (Art. 12(6) GDPR;
        EDPB Guidelines 01/2022 para. 159): from the company's question to the answer.

        None unless the request waits for you ("Needs ID/action"): a second answer to
        the same question, or one nobody asked for, does not move it. None if the
        company asked only after the deadline: it did not ask "without undue delay".
        """
        if request.status != "action_needed":
            return 0
        asked = self._asked_day(request, mail, answered)
        if asked > request.deadline_date:
            return 0
        return (answered - asked).days

    def send_details(
        self, reference: str, details: Iterable[str], text: str, digest: str
    ) -> Request:
        """Send the answer you looked at (``digest`` of its preview) and wait for the
        company again.

        The deadline does not start anew: it rests from the company's question to this
        answer (``details_rest``), so it moves by those days. If it had passed already,
        the request stays overdue (with its admonition, if one went out).
        """
        chosen = set(details)
        with self.lock:
            letter = self.details_letter(reference, chosen, text)
            if self.details_digest(reference, letter) != digest:
                raise ValueError("the mail changed since you looked at it: check it again")
            request = self.store.by_reference(reference)
            person = self.cfg.person(request.person_id) if request else None
            mail = self.company_mail(request) if request else None
            if not (request and person and mail and self._sender and self.cfg.smtp):
                raise ValueError("nothing to answer")  # details_letter checked them
            now = self._clock()
            today = self._today()
            message = letters.to_message(letter, person, self.cfg.smtp.from_address, now)
            thread = [request.message_id, *(m.message_id for m in self.store.messages(request.id))]
            ids = [i for i in dict.fromkeys(thread) if i and i != mail.message_id]
            if mail.message_id:
                message["In-Reply-To"] = mail.message_id
                ids.append(mail.message_id)
            if ids:
                message["References"] = " ".join(ids)
            message_id = str(message["Message-ID"])
            names = [DETAIL_NAMES[d] for d in letters.DETAIL_LABELS if d in chosen]
            if text.strip():
                names.append("your text")
            values = self._answer_values(request, mail, today, now)
            values["status_note"] = (
                f"Details sent on {today:%d.%m.%Y} ({', '.join(names)}). " + values["status_note"]
            )
            before = {key: getattr(request, key) for key in values}
            # Stored before it goes out, like requests and admonitions: if anything
            # fails after the server took the mail, it is never sent twice.
            with self.store.transaction():
                self.store.add_message(
                    request.id,
                    direction="out",
                    at=now,
                    subject=letter.subject,
                    sender=None,
                    message_id=message_id,
                    body=letter.body,
                    classification=DETAILS_CLASSIFICATION,
                )
                self.store.update(request.id, now, **values)
            try:
                self._sender.send(message)
            except NotSent as err:
                with self.store.transaction():
                    self.store.delete_message(request.id, message_id)
                    self.store.update(request.id, now, **before)
                raise DetailsNotSent(
                    f"the mail server did not take it: {self.cfg.redact(err)}"
                ) from err
            except MaybeSent as err:
                _LOGGER.warning(
                    "The connection broke while the server confirmed the details to %s (%s):"
                    " %s. They most likely went out and are not sent again.",
                    request.broker_name,
                    reference,
                    self.cfg.redact(err),
                )
        self._copy_to_sent(message)
        done = self._reload(request)
        _LOGGER.info(
            "Sent details to %s (%s): %s; deadline %s",
            request.broker_name,
            reference,
            ", ".join(names),
            f"{done.deadline_date:%d.%m.%Y}",
        )
        self._reporter.event("details_sent", {**self._event_data(done), "details": sorted(chosen)})
        self._answered(request, done)
        self._reporter.changed()
        return done

    def _answer_values(
        self, request: Request, mail: Message, answered: date, now: datetime
    ) -> dict[str, Any]:
        """What changes on the request when you answer the company's question
        (``mail``) on ``answered``, with Send details or from your mail program."""
        today = self._today()
        if request.status != "action_needed":
            return {
                "status_note": 'The request did not wait for you ("Needs ID/action"), so '
                f"the deadline stays {request.deadline_date:%d.%m.%Y}."
            }
        rested = self.details_rest(request, mail, answered)
        deadline = request.deadline_date + timedelta(days=rested)
        days = "1 day" if rested == 1 else f"{rested} days"
        if deadline < today:
            # Asked after the deadline, or answered too late: overdue, a sent
            # admonition stays.
            late = self._asked_day(request, mail, answered) > request.deadline_date
            values: dict[str, Any] = {
                "status": "overdue",
                "status_note": (
                    "The company asked only after the deadline "
                    f"{request.deadline_date:%d.%m.%Y}, so it does not rest"
                    if late
                    else f"The deadline rested {days} (Art. 12(6) GDPR) and passed on "
                    f"{deadline:%d.%m.%Y}"
                )
                + ": overdue, admonition draft ready.",
                "deadline": deadline.isoformat(),
                "overdue_at": request.overdue_at or now.isoformat(timespec="seconds"),
            }
            if not request.admonition_text:
                values["admonition_text"] = self.admonition(request).body
            return values
        return {
            # Back to waiting for the company, as after set_status; a sent admonition
            # stays in the messages.
            "status": "sent",
            "status_note": "The deadline rested while the company waited for your answer "
            f"(Art. 12(6) GDPR): {days} added, now {deadline:%d.%m.%Y}.",
            "deadline": deadline.isoformat(),
            "reminded_at": request.reminded_at if rested == 0 else None,
            "overdue_at": None,
            "admonition_text": None,
            "admonition_sent_at": None,
            "admonition_deadline": None,
            "admonition_reminded_at": None,
            "admonition_posted_on": None,
        }

    def _answered(self, before: Request, after: Request) -> None:
        """Tell what your answer changed: "needs you" goes, overdue is told once."""
        if before.status == "action_needed" and after.status != "action_needed":
            self._reporter.dismiss(f"request_{after.reference}")  # "needs you"
        if after.status == "overdue" and before.overdue_at is None:
            # It asked after the deadline, before the deadline check came: overdue
            # now, told as the check would have.
            self._reporter.event("overdue", {**self._event_data(after), "status": "overdue"})
            self._notify_deadlines([], [after], [])

    # your own answers, from your mail program ------------------------------------------

    def _is_own(self, sender: str | None) -> bool:
        """Whether a mail comes from one of your addresses (the mailbox's, the persons')."""
        address = parseaddr(sender or "")[1].strip().lower()
        return bool(address) and address in {a.lower() for a in self._own_addresses() if a}

    def _own_requests(self, mail: IncomingMail) -> tuple[list[Request], bool]:
        """The requests your own mail belongs to, and whether it answers them for sure.

        By its thread (it answers the company's mail or one the app sent), else by the
        reference in its subject, else by the one reference its text names (only a copy
        in the inbox has its text here). Never by a domain or a guess. A thread that
        covers several persons' requests (a company mail without a reference, matched
        by its domain) is only sure with one's reference in the subject; else the mail
        is kept with each of them and changes none.
        """
        named = {
            r.id: r
            for ref in replies.REFERENCE_RE.findall(mail.subject)
            if (r := self.store.by_reference(ref)) is not None
        }
        found = {r.id: r for r in self.store.by_message_ids(mail.in_reply_to, any_direction=True)}
        if found:
            if len({r.person_id for r in found.values()}) <= 1:
                return list(found.values()), True
            chosen = [r for key, r in found.items() if key in named]
            return (chosen, True) if chosen else (list(found.values()), False)
        if named:
            return list(named.values()), True
        in_text = [
            r
            for ref in dict.fromkeys(replies.REFERENCE_RE.findall(mail.text))
            if (r := self.store.by_reference(ref)) is not None
        ]
        return (in_text if len(in_text) == 1 else []), True

    def apply_own_mail(self, mail: IncomingMail) -> int:
        """Your own mail to a company, from the sent folder or a copy in the mailbox:
        kept as your answer, never read as the company's (``_apply_own_answer``).
        Returns the number of requests it belongs to."""
        if mail.auto_submitted or mail.bounce or replies.is_forward(mail.subject, mail.text):
            # An automatic reply of your mailbox (an away notice, a read receipt) answers
            # nothing, and a forward (to someone else) is no answer to the company.
            return 0
        count = 0
        with self.lock:
            requests, sure = self._own_requests(mail)
            for request in requests:
                if mail.message_id and (
                    self.store.has_message(request.id, mail.message_id)
                    or mail.message_id == request.message_id  # a mail the app sent
                ):
                    continue
                self._apply_own_answer(request, mail, change=sure)
                count += 1
        return count

    def _open_question(self, request: Request) -> Message | None:
        """The company's mail your answer answers: for "Needs ID/action" its last mail
        that asked something (an acknowledgement or auto-reply after it changes
        nothing), else its last mail. Delivery reports do not count."""
        mails = [
            m
            for m in self.store.messages(request.id)
            if m.direction == "in" and not _DAEMON.search(self._local_part(m.sender))
        ]
        asked = [m for m in mails if m.classification == "action_needed"]
        pool = asked if request.status == "action_needed" and asked else mails
        return max(pool, key=lambda m: m.id) if pool else None

    def _apply_own_answer(self, request: Request, mail: IncomingMail, *, change: bool) -> None:
        """Keep your answer as your message. A request that waited for you ("Needs
        ID/action", or "Reply received") waits for the company again
        (``_own_answer_values``), unless the company asked again after your answer (read
        later, from the sent folder) or it is not sure whose request it answers."""
        now = self._clock()
        at = _aware(mail.date or now)
        question = self._open_question(request)
        values = (
            self._own_answer_values(
                request, question, self._day_of(at.isoformat()), now, "from your mail program"
            )
            if change and question is not None and at >= _when(question)
            else {}
        )
        with self.store.transaction():
            self.store.add_message(
                request.id,
                direction="out",
                at=at,
                subject=mail.subject,
                sender=mail.sender,
                message_id=mail.message_id,
                body=mail.text[:20000],
                classification=OWN_ANSWER,
            )
            if values:
                self.store.update(request.id, now, **values)
        self._own_answer_told(request, "Your own answer to %s (%s) is read")

    def _own_answer_values(
        self, request: Request, question: Message | None, day: date, now: datetime, how: str
    ) -> dict[str, Any]:
        """The changes your answer of ``day`` brings: none unless the request waits for
        you and the company wrote to it. "Needs ID/action": as with Send details, the
        deadline rests from the question to the answer. "Reply received": the company
        asked for nothing, so the deadline stays."""
        if request.status not in WAITS_FOR_YOU or question is None:
            return {}
        answered = min(max(day, self._day_of(question.at)), self._today())
        if request.status == "action_needed":
            values = self._answer_values(request, question, answered, now)
        else:
            values = {
                "status": "sent",
                "status_note": 'The company asked for nothing ("Reply received"), so the '
                f"deadline stays {request.deadline_date:%d.%m.%Y}.",
            }
        values["status_note"] = (
            f"Your answer of {answered:%d.%m.%Y} {how}. " + values["status_note"]
        )
        return values

    def _own_answer_told(self, request: Request, line: str) -> None:
        after = self._reload(request)
        _LOGGER.info(
            line + "; status %s, deadline %s",
            request.broker_name,
            request.reference,
            after.status,
            f"{after.deadline_date:%d.%m.%Y}",
        )
        self._answered(request, after)
        self._reporter.changed()

    def answer_offered(self, request: Request) -> bool:
        """Whether the page offers "I answered": the request waits for you, the company
        wrote, and the person is still in the options."""
        return (
            request.status in WAITS_FOR_YOU
            and self.cfg.person(request.person_id) is not None
            and self._open_question(request) is not None
        )

    def answer_earliest(self, request: Request) -> date:
        """The first day "I answered" takes: the day of the mail it answers."""
        question = self._open_question(request)
        return self._day_of(question.at) if question is not None else request.sent_date

    def mark_answered(self, reference: str, day: date) -> Request:
        """You answered the company on ``day`` in a way the app did not see (the page's
        "I answered"): as your own answer from the sent folder, without a mail."""
        with self.lock:
            request = self.store.by_reference(reference)
            if request is None:
                raise KeyError(reference)
            question = self._open_question(request)
            if not self.answer_offered(request) or question is None:
                raise ValueError("the request does not wait for an answer of yours")
            if day > self._today():
                raise ValueError("the day lies ahead")
            asked = self._day_of(question.at)
            if day < asked:
                raise ValueError(f"the company's mail came only on {asked:%d.%m.%Y}")
            now = self._clock()
            values = self._own_answer_values(request, question, day, now, "(marked on the page)")
            self.store.update(request.id, now, **values)
        self._own_answer_told(request, "You marked an answer to %s (%s)")
        return self._reload(request)

    def adopt_own_answers(self) -> int:
        """Mails from your own addresses kept as the company's replies (before 0.13.0,
        or from an address added to the options since) become your answers. A request
        whose latest of them came after the company's last mail waits for the company
        again (see ``_apply_own_answer``). Returns how many mails changed."""
        own = {a.lower() for a in self._own_addresses() if a}
        mark = ",".join(sorted(own))
        if self.store.get_meta(META_ADOPTED) == mark:
            return 0  # done for these addresses: new mails of yours never come in as replies
        found = []
        for row, request_id, sender in self.store.incoming_senders():
            if parseaddr(sender or "")[1].strip().lower() not in own:
                continue
            stored = self.store.message(row)
            if stored is None or replies.is_forward(stored.subject or "", stored.body or ""):
                continue  # a company's reply you forwarded from another mailbox of yours
            found.append((row, request_id))
        if not found:
            self.store.set_meta(META_ADOPTED, mark)
            return 0
        with self.lock:
            for row, _request_id in found:
                self.store.relabel_message(row, direction="out", classification=OWN_ANSWER)
            for request_id in sorted({request_id for _row, request_id in found}):
                request = self.store.get(request_id)
                if request is None:
                    continue
                mine = [
                    m for m in self.store.messages(request_id) if m.classification == OWN_ANSWER
                ]
                if not mine or request.status not in WAITS_FOR_YOU:
                    continue
                last = max(mine, key=lambda m: (_when(m), m.id))
                question = self._open_question(request)
                now = self._clock()
                if question is None:
                    # Only your own mail was there, and it set the status: back to Sent.
                    values: dict[str, Any] = {
                        "status": "sent",
                        "status_note": "Only your own mail was there, read as the company's "
                        "reply before: back to Sent.",
                    }
                elif (_when(last), last.id) < (_when(question), question.id):
                    continue  # the company wrote again after it
                else:
                    values = self._own_answer_values(
                        request, question, self._day_of(last.at), now, "from your mail program"
                    )
                if values:
                    self.store.update(request.id, now, **values)
                    self._own_answer_told(request, "Your own answer to %s (%s) is read")
            self.store.set_meta(META_ADOPTED, mark)
        _LOGGER.info("%d mails from your own addresses are now your answers", len(found))
        return len(found)

    # PDF attachments ------------------------------------------------------------------

    def delete_attachment(self, attachment_id: int) -> Request:
        """Delete one PDF kept with a company's mail (the page's button)."""
        with self.lock:
            request_id = self.store.attachment_request(attachment_id)
            if request_id is None:
                raise KeyError("this attachment is gone already")
            request = self.store.get(request_id)
            if request is None:
                raise KeyError("its request is gone")
            self.store.delete_attachment(attachment_id)
        _LOGGER.info("Deleted a PDF attachment of %s on your word", request.reference)
        self._reporter.changed()
        return request

    def _keep_pdfs(self, row: int, files: tuple[Pdf, ...]) -> int:
        """Keep the PDFs of a stored company mail (in /data only); returns how many."""
        kept = 0
        for file in files:
            try:
                if self.store.add_attachment(
                    row, file.name, file.data, max_total=MAX_PDF_TOTAL_BYTES
                ):
                    kept += 1
            except NoRoom:
                if not self._pdfs_full_told:
                    self._pdfs_full_told = True
                    _LOGGER.warning(
                        "The PDF attachments kept take %d MB, the most the app keeps; "
                        "new ones stay in the mailbox only",
                        MAX_PDF_TOTAL_BYTES // 1_000_000,
                    )
        return kept

    def pdf_backfill_pending(self) -> bool:
        return bool(self.store.pdf_lookups(1))

    def backfill_pdfs(self, reader: Any) -> int:
        """Once after the update to 0.14.0: the PDF attachments of the company mails
        stored before (they kept only the text), read again from the mailbox while the
        mail is still there, PDF_BACKFILL_BATCH mails per check. Returns the number of
        files kept. A failure counts against the first mail not looked up yet."""
        queued = self.store.pdf_lookups(PDF_BACKFILL_BATCH)
        if not queued:
            return 0
        kept = 0
        done: set[str] = set()
        # Connecting fails for all mails alike: that counts against none of them.
        found = reader.find(list(dict.fromkeys(m for _r, m in queued)))
        try:
            with contextlib.closing(found):
                for message_id, mail in found:
                    with self.lock:  # one mail id can be stored with several requests
                        for row, stored_id in queued:
                            if stored_id == message_id:
                                kept += self._backfill_row(row, message_id, mail)
                    done.add(message_id)
        except Exception:
            rest = [row for row, message_id in queued if message_id not in done]
            if rest and self.store.pdf_lookup_failed(rest[0]) >= PDF_LOOKUP_TRIES:
                self.store.pdf_lookup_done(rest[0])
                _LOGGER.warning(
                    "A stored mail could not be looked up in the mailbox %d times; "
                    "its PDF attachments are not read again",
                    PDF_LOOKUP_TRIES,
                )
            raise
        finally:
            if kept:
                _LOGGER.info("Kept %d PDF attachments of earlier mails", kept)
                self._reporter.changed()
        if not self.store.pdf_lookups(1):
            _LOGGER.info("PDF attachments of earlier mails: all looked up")
        return kept

    def _backfill_row(self, row: int, message_id: str, mail: IncomingMail | None) -> int:
        # Still queued and still that mail: a row deleted meanwhile (with its request)
        # left the queue, and a new mail may have its id now.
        stored = self.store.message(row)
        if (
            not self.store.pdf_lookup_queued(row)
            or stored is None
            or stored.direction != "in"
            or stored.message_id != message_id
        ):
            return 0
        kept = self._keep_pdfs(row, mail.pdfs) if mail is not None else 0
        self.store.pdf_lookup_done(row)
        return kept

    # letters by post ----------------------------------------------------------------

    def _printed(self) -> dict[str, tuple[str, date]]:
        """Printed, not yet posted letters: key -> (reference, day last printed)."""
        try:
            raw = json.loads(self.store.get_meta(META_POST_REFERENCES) or "{}")
            return {
                str(key): (str(value[0]), date.fromisoformat(str(value[1])))
                for key, value in dict(raw).items()
            }
        except (TypeError, ValueError, IndexError, KeyError):
            return {}

    def _set_printed(self, printed: dict[str, tuple[str, date]]) -> None:
        data = {key: [ref, day.isoformat()] for key, (ref, day) in printed.items()}
        self.store.set_meta(
            META_POST_REFERENCES, json.dumps(data, sort_keys=True) if data else None
        )

    def _post_planned(self, person: str, slug: str, kind: str) -> Planned:
        found = [
            p
            for p in self.post_due()
            if p.person.key == person and p.broker.slug == slug and p.kind == kind
        ]
        if not found:
            raise KeyError(f"no letter by post due for {person}/{slug} ({kind})")
        return found[0]

    def post_reference(self, planned: Planned, *, printing: bool = False) -> str:
        """The reference of a letter by post that is not posted yet; the same each time
        it is printed, and the request gets it when you mark the letter as posted."""
        with self.lock:
            printed = self._printed()
            reference, day = printed.get(planned.post_key, ("", self._today()))
            if not reference or self.store.by_reference(reference) is not None:
                reference, day = self._free_reference(self._today()), self._today()
            elif printing:
                day = self._today()
            if printed.get(planned.post_key) != (reference, day):
                printed[planned.post_key] = (reference, day)
                self._set_printed(printed)
        return reference

    def post_offered(self, request: Request) -> bool:
        """Whether the page offers this request as a letter by post: the company takes
        letters only, asked for one, or the mail bounced; or it went by post before."""
        if self.cfg.person(request.person_id) is None:
            return False
        return bool(
            request.posted_on
            or request.post_asked
            or not request.recipient
            or request.status_note in (replies.POST_NOTE, replies.BOUNCE_NOTE)
        )

    def can_post_request(self, request: Request) -> bool:
        """Whether "Mark as posted" may record the request (again): open, and no
        admonition running, which posting the request again would undo."""
        return (
            request.is_open
            and not (request.status == "overdue" and request.admonition_sent_at)
            and not self.request_paused(request)
        )

    def postal_address(self, request: Request) -> str | None:
        return self._broker_for(request).postal_address

    def letter_pdf(self, letter: letters.Letter, broker: Broker, person: Identity) -> bytes:
        return pdf.render(pdf.from_letter(letter, broker, person, self._today()))

    def post_pdf(self, person: str, slug: str, kind: str) -> tuple[str, bytes]:
        """File name and PDF of a letter due by post."""
        planned = self._post_planned(person, slug, kind)
        letter = self.preview(planned, self.post_reference(planned, printing=True))
        return _pdf_name(letter), self.letter_pdf(letter, planned.broker, planned.person)

    def request_pdf(self, reference: str, *, admonition: bool = False) -> tuple[str, bytes]:
        """File name and PDF of a sent request (dated today) or of its admonition."""
        request = self.store.by_reference(reference)
        if request is None:
            raise KeyError(reference)
        person = self.person_of(request)
        if admonition:
            if request.status != "overdue" or not request.admonition_text:
                raise ValueError("only overdue requests have an admonition")
            letter = self.admonition(request)
        else:
            letter = self.request_letter(request)
        return _pdf_name(letter), self.letter_pdf(letter, self._broker_for(request), person)

    def request_letter(self, request: Request) -> letters.Letter:
        """The request again, with its reference and today's date (for the paper copy)."""
        return letters.request_letter(
            self.templates,
            self._broker_for(request),
            self.person_of(request),
            kind=request.kind,
            reference=request.reference,
            today=self._today(),
        )

    def _posted_day(self, day: date, not_before: date | None = None) -> date:
        today = self._today()
        if self.cfg.dry_run:
            raise ValueError("dry run: set mode to send to track letters by post")
        if day > today:
            raise ValueError("the day the letter was posted cannot be in the future")
        if day < today - timedelta(days=POST_DAYS_BACK):
            raise ValueError(
                f"the day the letter was posted is more than {POST_DAYS_BACK} days ago"
            )
        if not_before is not None and day < not_before:
            raise ValueError(f"the letter cannot be posted before {not_before:%d.%m.%Y}")
        return day

    def mark_posted(self, person: str, slug: str, kind: str, day: date) -> Request:
        """Record a letter due by post as posted on ``day``.

        It becomes a request like one sent by e-mail: the deadline is a month from
        ``day``, with the reminder, overdue status and admonition draft as usual.
        """
        with self.lock:
            day = self._posted_day(day)
            planned = self._post_planned(person, slug, kind)
            request = self._record_posted(
                planned,
                self.post_reference(planned),
                day,
                POSTED_NOTE.format(day=f"{day:%d.%m.%Y}"),
            )
        self._reporter.changed()
        return request

    def _posted_by_reply(self, reference: str) -> None:
        """A mail quotes the reference of a printed letter not marked as posted: the
        letter went out. Record it, so the reply is matched instead of lost."""
        printed = self._printed()
        key = next((k for k, (ref, _day) in printed.items() if ref == reference), None)
        planned = next((p for p in self.post_due() if p.post_key == key), None)
        if key is None or planned is None:
            return  # not printed here, or no longer due (person or company removed)
        day = min(printed[key][1], self._today())
        self._record_posted(
            planned, reference, day, POSTED_BY_REPLY_NOTE.format(day=f"{day:%d.%m.%Y}")
        )

    def _record_posted(self, planned: Planned, reference: str, day: date, note: str) -> Request:
        letter = self.preview(planned, reference)
        now = self._clock()
        with self.store.transaction():
            request = self.store.add_request(
                reference=reference,
                broker_slug=planned.broker.slug,
                broker_name=planned.broker.name,
                kind=planned.kind,
                recipient=planned.broker.email or "",
                cycle=planned.cycle,
                message_id=None,
                sent_at=now,
                sent_on=day,
                deadline=add_months(day, 1),
                body=letter.body,
                subject=letter.subject,
                person_id=planned.person.key,
            )
            self.store.update(request.id, now, posted_on=day.isoformat(), status_note=note)
            printed = self._printed()
            printed.pop(planned.post_key, None)
            self._set_printed(printed)
        request = self._reload(request)
        _LOGGER.info(
            "Posted the %s letter to %s for %s (%s), deadline %s",
            planned.kind,
            request.broker_name,
            request.person_id,
            reference,
            request.deadline,
        )
        self._reporter.event("sent", {**self._event_data(request), "by_post": True})
        return request

    def mark_request_posted(self, reference: str, day: date) -> Request:
        """Record that a request went (again) by post, e.g. because the company asked.

        The broker has to act again: the request waits, with a new month from ``day``.
        """
        with self.lock:
            request = self.store.by_reference(reference)
            if request is None:
                raise KeyError(reference)
            if not request.is_open:
                raise ValueError("only open requests can be posted")
            if request.status == "overdue" and request.admonition_sent_at:
                raise ValueError(
                    "the admonition is running; posting the request again would undo it"
                )
            if self.request_paused(request):
                raise ValueError(f"{request.broker_name} is paused: resume it on the page first")
            day = self._posted_day(
                day, max(request.sent_date, request.posted_date or request.sent_date)
            )
            letter = self.request_letter(request)
            now = self._clock()
            with self.store.transaction():
                self.store.update(
                    request.id,
                    now,
                    posted_on=day.isoformat(),
                    status="sent",
                    status_note=POSTED_NOTE.format(day=f"{day:%d.%m.%Y}"),
                    deadline=add_months(day, 1).isoformat(),
                    reminded_at=None,
                    overdue_at=None,
                    admonition_text=None,
                    admonition_sent_at=None,
                    admonition_deadline=None,
                    admonition_reminded_at=None,
                    admonition_posted_on=None,
                )
                self.store.add_message(
                    request.id,
                    direction="out",
                    at=now,
                    subject=letter.subject,
                    sender=None,
                    message_id=None,
                    body=letter.body,
                    classification=f"{request.kind}, by post",
                )
            request = self._reload(request)
        _LOGGER.info(
            "Posted the %s request to %s (%s), deadline %s",
            request.kind,
            request.broker_name,
            reference,
            request.deadline,
        )
        self._reporter.event("sent", {**self._event_data(request), "by_post": True})
        self._reporter.changed()
        return request

    def request_text(self, request: Request) -> str:
        """The text the request went out with (for a web form's description)."""
        sent = next((m for m in self.store.messages(request.id) if m.direction == "out"), None)
        if sent is not None and sent.body:
            return sent.body
        return self.request_letter(request).body

    def form_offered(self, request: Request) -> webforms.WebForm | None:
        """The web form the page offers for this request: its company asked for it, or
        it was submitted there before (to record another submission). Not for an
        overdue request: the admonition comes next. Not while the company's profile
        check is due (profile_first)."""
        if self.profile_first(request) is not None:
            return None
        if self.cfg.person(request.person_id) is None or request.status not in (
            "sent",
            "reply_received",
            "action_needed",
        ):
            return None
        asked = webforms.asks_for_form(request)
        if asked is not None:
            return asked
        form = webforms.form_for(request.broker_slug, request.kind)
        if form is None:
            return None
        submitted = any(
            m.direction == "out" and (m.classification or "").endswith(webforms.SUBMITTED)
            for m in self.store.messages(request.id)
        )
        return form if submitted else None

    def form_earliest(self, request: Request) -> date:
        """The first day a form submission can be dated: not before the request went
        out (by mail or post), at most POST_DAYS_BACK days ago."""
        return max(
            request.sent_date,
            request.posted_date or request.sent_date,
            self._today() - timedelta(days=POST_DAYS_BACK),
        )

    def mark_form_submitted(self, reference: str, day: date, confirmation: str = "") -> Request:
        """Record that you sent the request through the company's web form on ``day``.

        Kept as a message of the request (with what the form confirmed, if you paste
        it), and the company has a new month from ``day``, like a letter by post.
        """
        with self.lock:
            request = self.store.by_reference(reference)
            if request is None:
                raise KeyError(reference)
            if webforms.form_for(request.broker_slug, request.kind) is None:
                raise ValueError(f"{request.broker_name} has no web form for this request")
            if not request.is_open:
                raise ValueError("only open requests can be submitted")
            if request.status == "overdue":
                raise ValueError("the request is overdue: the admonition is the next step")
            if self.cfg.dry_run:
                raise ValueError("dry run: set mode to send to track the request")
            if self.request_paused(request):
                raise ValueError(f"{request.broker_name} is paused: resume it on the page first")
            form = self.form_offered(request)
            if form is None:
                raise ValueError(f"{request.broker_name} has not asked for its web form")
            today = self._today()
            earliest = self.form_earliest(request)
            if day > today:
                raise ValueError("the day the form was sent cannot be in the future")
            if day < earliest:
                raise ValueError(
                    "the day the form was sent cannot be before the request went out (or by "
                    f"post) or more than {POST_DAYS_BACK} days ago"
                )
            confirmation = confirmation.strip()[:MAX_CONFIRMATION]
            body = f"Submitted by hand via {form.url} on {day:%d.%m.%Y}."
            if confirmation:
                body += f"\n\nWhat the form confirmed:\n{confirmation}"
            now = self._clock()
            with self.store.transaction():
                self.store.update(
                    request.id,
                    now,
                    status="sent",
                    status_note=FORM_SENT_NOTE.format(day=f"{day:%d.%m.%Y}"),
                    deadline=add_months(day, 1).isoformat(),
                    reminded_at=None,
                    overdue_at=None,
                    admonition_text=None,
                    admonition_sent_at=None,
                    admonition_deadline=None,
                    admonition_reminded_at=None,
                    admonition_posted_on=None,
                )
                self.store.add_message(
                    request.id,
                    direction="out",
                    at=now,
                    subject=f"Web form {form.url}",
                    sender=None,
                    message_id=None,
                    body=body,
                    classification=f"{request.kind}{webforms.SUBMITTED}",
                )
            request = self._reload(request)
        _LOGGER.info(
            "Submitted the %s request to %s via the web form (%s), deadline %s",
            request.kind,
            request.broker_name,
            reference,
            request.deadline,
        )
        self._reporter.event("sent", {**self._event_data(request), "web_form": True})
        self._reporter.changed()
        return request

    def mark_admonition_posted(self, reference: str, day: date) -> Request:
        """Record the admonition of an overdue request as posted on ``day``."""
        with self.lock:
            request = self.store.by_reference(reference)
            if request is None:
                raise KeyError(reference)
            if request.status != "overdue" or not request.admonition_text:
                raise ValueError("only overdue requests with an admonition draft")
            if request.admonition_sent_at:
                raise ValueError("the admonition was already sent")
            if self.request_paused(request):
                raise ValueError(f"{request.broker_name} is paused: resume it on the page first")
            # Not before the deadline passed (or today, for one set overdue by hand).
            day = self._posted_day(
                day, min(request.deadline_date + timedelta(days=1), self._today())
            )
            letter = self.admonition(request)
            now = self._clock()
            with self.store.transaction():
                self.store.update(
                    request.id,
                    now,
                    admonition_text=letter.body,
                    admonition_sent_at=now.isoformat(timespec="seconds"),
                    admonition_deadline=(day + timedelta(days=ADMONITION_DAYS)).isoformat(),
                    admonition_posted_on=day.isoformat(),
                )
                self.store.add_message(
                    request.id,
                    direction="out",
                    at=now,
                    subject=letter.subject,
                    sender=None,
                    message_id=None,
                    body=letter.body,
                    classification="admonition, by post",
                )
            request = self._reload(request)
        _LOGGER.info("Posted the admonition to %s (%s)", request.broker_name, reference)
        self._reporter.event("admonition_sent", {**self._event_data(request), "by_post": True})
        self._reporter.changed()
        return request

    # drafts -----------------------------------------------------------------------

    def _broker_for(self, request: Request) -> Broker:
        return self.brokers.get(request.broker_slug) or Broker(
            slug=request.broker_slug,
            name=request.broker_name,
            email=request.recipient or None,
            # the identification Datenanfragen.de asks for when a record names nothing
            elements=(Element("name", "Name"), Element("address", "Adresse")),
        )

    def person_of(self, request: Request) -> Identity:
        """The request's person; a removed one keeps only the id (no letters for them)."""
        person = self.cfg.person(request.person_id)
        if person is None:
            raise KeyError(f"person {request.person_id} is no longer in the options")
        return person

    def admonition(self, request: Request) -> letters.Letter:
        return letters.admonition_letter(
            self.templates,
            self._broker_for(request),
            self.person_of(request),
            kind=request.kind,
            reference=request.reference,
            sent=request.sent_date,
            replied=request.reply_at is not None,
            today=self._today(),
        )

    def complaint(self, request: Request) -> letters.Letter:
        deadline = request.admonition_deadline_date
        sent_admonition = (
            deadline - timedelta(days=ADMONITION_DAYS)  # the local day it went out
            if request.admonition_sent_at and deadline
            else None
        )
        return letters.complaint_draft(
            self.templates,
            self._broker_for(request),
            self.person_of(request),
            kind=request.kind,
            reference=request.reference,
            sent=request.sent_date,
            admonished=sent_admonition,
            admonition_deadline=request.admonition_deadline_date,
            today=self._today(),
        )

    # deadlines --------------------------------------------------------------------

    def close_removed(self) -> list[Request]:
        """Close the open requests the company no longer gets: all to a company taken
        out of the list for good (``directory.REMOVED``), and those of another kind
        than access to a company that gets access requests only
        (``directory.ACCESS_ONLY``), and those to a company whose profile check found
        no profile of the person (``profiles.CHECKS``). No reminder, admonition, to-do
        item or re-send.

        It runs with every deadline check, so one set back to open by hand is
        closed again. No ``_done`` event: the company confirmed nothing.
        """
        closed = []
        with self.lock:
            now = self._clock()
            for request in self.store.open():
                note = self._closed_note(request)
                if note is None:
                    continue
                self.store.update(
                    request.id,
                    now,
                    status="done",
                    closed_at=now.isoformat(timespec="seconds"),
                    status_note=note,
                )
                closed.append(request)
        if closed:
            _LOGGER.info(
                "Closed %d requests their companies no longer get: %s",
                len(closed),
                self._names(closed),
            )
            self._reporter.changed()
        return closed

    def _closed_note(self, request: Request) -> str | None:
        """The note to close an open request with, or None to keep it."""
        slug = request.broker_slug
        if request.kind == "erasure" and self.is_blocked(
            request.person_id, slug, request.recipient
        ):
            return BLOCKED_NOTE.format(company=request.broker_name)
        broker = self.brokers.get(slug)
        if broker is not None and broker.source == "custom":
            return None  # a broker of yours under that slug: your own kinds
        removed = REMOVED.get(slug)
        if removed is not None and broker is None:
            return f"{REMOVED_NOTE} {removed}."
        only = ACCESS_ONLY.get(slug)
        if only is not None and request.kind != "access":
            return f"{CLOSED_PREFIX}{only}"
        check = self.profile_check(slug)
        if check is not None:
            result = self.profile_result(request.person_id, slug)
            if result is not None and not result.found:
                return f"{CLOSED_PREFIX}{profiles.note(check, result)}"
        return None

    def check_deadlines(self) -> None:
        """Reminder on the deadline day, overdue (with admonition draft) the day after."""
        self.close_removed()
        self.adopt_own_answers()
        today = self._today()
        now = self._clock()
        stamp = now.isoformat(timespec="seconds")
        reached: list[Request] = []
        overdue: list[Request] = []
        expired: list[Request] = []
        with self.lock:
            for request in self.store.open():
                if self.cfg.person(request.person_id) is None:
                    continue  # the person was removed from the options
                if request.status in WAITING_STATUSES:
                    if request.deadline_date <= today and not request.reminded_at:
                        self.store.update(request.id, now, reminded_at=stamp)
                        reached.append(request)
                    if request.deadline_date < today:
                        draft = self.admonition(request)
                        self.store.update(
                            request.id,
                            now,
                            status="overdue",
                            overdue_at=stamp,
                            admonition_text=draft.body,
                            status_note="Deadline passed; admonition draft ready.",
                        )
                        overdue.append(request)
                elif (
                    request.status == "overdue"
                    and request.admonition_deadline_date is not None
                    and request.admonition_deadline_date < today
                    and not request.admonition_reminded_at
                ):
                    self.store.update(request.id, now, admonition_reminded_at=stamp)
                    expired.append(request)
        overdue_ids = {r.id for r in overdue}
        reached = [r for r in reached if r.id not in overdue_ids]
        for request in reached:
            self._reporter.event("deadline", self._event_data(request))
        for request in overdue:
            self._reporter.event("overdue", {**self._event_data(request), "status": "overdue"})
        for request in expired:
            self._reporter.event("admonition_expired", self._event_data(request))
        self._notify_deadlines(reached, overdue, expired)
        if reached or overdue or expired:
            self._reporter.changed()

    def _notify_deadlines(
        self, reached: list[Request], overdue: list[Request], expired: list[Request]
    ) -> None:
        if reached:
            self._reporter.notify(
                "deadline",
                "GDPR requests: deadline today",
                "The one-month deadline ends today for: " + self._names(reached) + ".",
            )
        if overdue:
            self._reporter.notify(
                "overdue",
                "GDPR requests: deadline passed",
                "No final answer within one month from: "
                + self._names(overdue)
                + ". Admonition drafts are ready on the app's page.",
            )
        if expired:
            self._reporter.notify(
                "admonition_expired",
                "GDPR requests: admonition unanswered",
                "The two weeks after the admonition passed for: "
                + self._names(expired)
                + ". A complaint draft is on the app's page.",
            )

    # replies ----------------------------------------------------------------------

    def check_inbox(self, reader: Any) -> int:
        """Read new mail and update matching requests, then your answers in the sent
        folder if one is set (``check_sent``). Returns the number of matches."""
        return self._check_folder(reader, sent=False) + self.check_sent(reader)

    def check_sent(self, reader: Any) -> int:
        """Your own answers to the companies in the sent folder (``imap_sent_folder``):
        mails in the thread of a request or with its reference in the subject, kept as
        your answers (``apply_own_mail``). Only their headers are read unless they
        belong to a request. The first read goes back to the oldest open request, once."""
        if self.cfg.imap is None or not self.cfg.imap.sent_folder:
            return 0
        return self._check_folder(reader, sent=True)

    def _check_folder(self, reader: Any, *, sent: bool) -> int:
        uid_key, validity_key = (
            (META_SENT_UID, META_SENT_VALIDITY) if sent else (META_IMAP_UID, META_IMAP_VALIDITY)
        )
        last = self.store.get_meta(uid_key)
        validity = self.store.get_meta(validity_key)
        options: dict[str, Any] = {}
        folder = self.cfg.imap.sent_folder if self.cfg.imap is not None else None
        if sent:
            if not folder:
                return 0

            def wanted(mail: IncomingMail) -> bool:
                return bool(self._own_requests(mail)[0])

            # Answers to closed requests change nothing: from the oldest open one.
            first = min((r.sent_date for r in self.store.open()), default=self._today())
            options = {
                "folder": folder,
                "first_since": first,
                "headers_first": True,
            }
        else:
            domains = {b.domain for b in self.brokers.values() if b.domain}
            # also those of open requests under an entry that is gone since
            domains |= {d for r in self.store.open() if (d := self.request_domain(r))}

            def wanted(mail: IncomingMail) -> bool:
                return (
                    bool(replies.references_in(mail))
                    or any(replies.domain_matches(mail.sender_domain, d) for d in domains)
                    or bool(self.store.by_message_ids(mail.in_reply_to))
                )

        mails: list[IncomingMail] = reader.fetch_new(
            int(last) if last is not None else None, validity, wanted, **options
        )
        position = reader.last_uid
        failures = self._sent_failures if sent else self._apply_failures
        matched = 0
        for mail in mails:
            if not mail.message_id:  # so that reading it again cannot count it twice
                where = "sent-" if sent else ""
                mail.message_id = (
                    f"<imap-{where}{reader.uid_validity or 0}-{mail.uid}@gdpr-requests>"
                )
            try:
                if mail.unreadable is not None:
                    if mail.sender and not wanted(mail):
                        continue  # its headers show it is not for us
                    raise Unreadable(mail.unreadable)
                if sent:
                    # Only the headers of a mail that is not for us were read.
                    matched += self.apply_own_mail(mail) if wanted(mail) else 0
                else:
                    matched += self.apply_mail(mail)
            except Exception as err:
                if self._apply_failed(mail, err, sent=sent):
                    position = mail.uid - 1  # read it again at the next check
                    break
            failures.pop(mail.uid, None)
        # Saved after the mails are applied: a crash in between reads them again.
        self.store.set_meta(uid_key, str(position))
        self.store.set_meta(validity_key, reader.uid_validity or None)
        if matched:
            self._reporter.changed()
        return matched

    def _apply_failed(self, mail: IncomingMail, err: Exception, *, sent: bool = False) -> bool:
        """Count a failure; True: stop and read the mail again, False: skip it."""
        failures = self._sent_failures if sent else self._apply_failures
        tries = failures.get(mail.uid, 0) + 1
        failures[mail.uid] = tries
        kind = type(err).__name__
        _LOGGER.debug("Mail %d failed: %s", mail.uid, self.cfg.redact(traceback.format_exc()))
        if isinstance(err, (sqlite3.Error, OSError)):
            # The store, not the mail: never skip, try again later.
            _LOGGER.warning("Mail %d could not be stored (%s); trying again later", mail.uid, kind)
            if tries == APPLY_ATTEMPTS:
                self._reporter.notify(
                    "store_failed",
                    "GDPR requests: replies cannot be stored",
                    f"The app's database fails ({kind}). It keeps trying; check the free "
                    "space of Home Assistant.",
                )
            return True
        failed = "read" if isinstance(err, Unreadable) else "matched"
        if tries < APPLY_ATTEMPTS:
            _LOGGER.warning(
                "Mail %d could not be %s (%s); trying again at the next check",
                mail.uid,
                failed,
                kind,
            )
            return True
        received = f"{mail.date:%d.%m.%Y}" if mail.date else "date unknown"
        if sent:
            line = (
                f"A mail of yours in the sent folder ({received}) could not be {failed} and "
                'was skipped. If it answers a company, press "I answered" on its request.'
            )
            key, title = f"skipped_sent_{mail.uid}", "GDPR requests: a sent mail was skipped"
        else:
            sender = mail.sender_domain or "an unknown sender"
            line = (
                f"A mail from {sender} ({received}) could not be {failed} and was skipped. "
                "Read it in your mailbox and set the status by hand."
            )
            key, title = f"skipped_{mail.uid}", "GDPR requests: a reply was skipped"
        _LOGGER.warning(
            "%s %d could not be %s %d times (%s); skipped",
            "Sent mail" if sent else "Mail",
            mail.uid,
            failed,
            tries,
            kind,
        )
        self._skipped.append(line)
        self._reporter.notify(key, title, line)
        return False

    def inbox_started(self) -> bool:
        """Whether the mailbox position is set (the first check ran)."""
        return self.store.get_meta(META_IMAP_UID) is not None

    def apply_mail(self, mail: IncomingMail) -> int:
        if self._is_own(mail.sender) and not replies.is_forward(mail.subject, mail.text):
            return self.apply_own_mail(mail)  # yours (a copy to yourself), not the company's
        with self.lock:
            for reference in replies.references_in(mail):
                if self.store.by_reference(reference) is None:
                    self._posted_by_reply(reference)
            requests = replies.match(
                mail,
                by_reference=self.store.by_reference,
                by_message_ids=self.store.by_message_ids,
                open_requests=self.store.open(),
                request_domain=self.request_domain,
            )
            threaded = self._threaded(mail)
            if not threaded and self._names_deleted(mail):
                # It is about a request you deleted: not one of the company's others.
                _LOGGER.info("Mail %d is about a request you deleted; not matched", mail.uid)
                return 0
            if not threaded:
                requests = self._named_person(requests, mail)
            # Found only by the sender's domain, for several requests or with several
            # persons, or from a company whose other requests the app closed itself
            # (it may answer one of those): which one it answers is a guess, so it
            # closes none of them.
            guessed = not threaded and (
                len(requests) > 1 or len(self.cfg.persons) > 1 or self._closed_by_app(requests)
            )
            count = 0
            for request in requests:
                if mail.message_id and (
                    self.store.has_message(request.id, mail.message_id)
                    or mail.message_id == request.message_id  # the app's own mail
                ):
                    continue
                self._apply_reply(request, mail, guessed=guessed, threaded=threaded)
                count += 1
        return count

    def _closed_by_app(self, matched: list[Request]) -> bool:
        """Whether the app closed a request to one of these companies itself (also one
        under another slug of the company: by its address)."""
        slugs = {r.broker_slug for r in matched}
        addresses = {(r.recipient or "").lower() for r in matched} - {""}
        for r in self.store.all() if matched else []:
            note = r.status_note or ""
            if r.broker_slug not in slugs and (r.recipient or "").lower() not in addresses:
                continue
            if note.startswith(CLOSED_PREFIX):
                return True
            # an erasure closed for a Sperrvermerk set by hand, not one the company answered
            if (
                note.startswith(BLOCKED_PREFIX)
                and self.is_blocked(r.person_id, r.broker_slug, r.recipient)
                and not any(m.direction == "in" for m in self.store.messages(r.id))
            ):
                return True
        return False

    def _named_person(self, requests: list[Request], mail: IncomingMail) -> list[Request]:
        """Of requests for several persons, those of the one person the mail names.

        Only picks where a guessed reply is shown. Naming whoever writes for others
        names everyone they write for too: brokers answer whoever signed.
        """
        if len({r.person_id for r in requests}) <= 1:
            return requests
        text = f"{mail.subject}\n{mail.text}"
        named = set()
        for person in self.cfg.persons:
            if _mentions(person.name, text):
                named.add(person.key)
            if person.represented and _mentions(person.representative, text):
                named.add(person.key)
        found = [r for r in requests if r.person_id in named]
        return found if len({r.person_id for r in found}) == 1 else requests

    def _threaded(self, mail: IncomingMail) -> bool:
        """Whether the mail names a reference or answers one of our mails."""
        return any(
            self.store.by_reference(ref) is not None for ref in replies.references_in(mail)
        ) or bool(self.store.by_message_ids(mail.in_reply_to))

    def _apply_reply(
        self,
        request: Request,
        mail: IncomingMail,
        *,
        guessed: bool = False,
        threaded: bool = True,
    ) -> None:
        now = self._clock()
        verdict = replies.classify(mail, request.kind)
        if verdict.note == replies.FORM_NOTE:
            # A company with a known web form: the page shows its link and values.
            form_note = webforms.form_note(request.broker_slug, request.kind)
            if form_note is not None:
                verdict = replace(verdict, note=form_note)
        note = verdict.note
        if guessed and verdict.status == replies.DONE:
            verdict = replies.Verdict(replies.REPLY, GUESSED_NOTE, blocked=verdict.blocked)
            note = GUESSED_NOTE
        blocked = verdict.blocked
        if blocked == "sure" and (guessed or not threaded):
            blocked = "maybe"  # matched by its domain only: which request it answers is a guess
        if blocked == "sure" and request.kind == "erasure":
            note = BLOCKED_NOTE.format(company=request.broker_name)
            verdict = replace(verdict, status=replies.DONE, note=note)
        elif blocked == "maybe" and verdict.status != replies.ACTION:
            # not on an ask: the page and the to-do list read those notes word for word
            note = f"{note} {BLOCK_HINT}"
            verdict = replace(verdict, note=note)
        sets_block = blocked == "sure" and not self.is_blocked(
            request.person_id, request.broker_slug, request.recipient
        )
        with self.store.transaction():  # the reply, the status and the block, or neither
            row = self._store_reply(request, mail, verdict, now)
            if sets_block:
                day = (mail.date or now).astimezone().date()  # the local day
                self._store_block(request, "From the company's reply.", "reply", day)
        status = self._reply_status(request, verdict)
        _LOGGER.info(
            "Reply from %s to %s (%s): %s",
            request.broker_name,
            request.kind,
            request.reference,
            note,
        )
        data = {**self._event_data(request), "status": status, "note": note}
        self._reporter.event("reply", data)
        if status == "action_needed" and request.status != "action_needed":
            self._reporter.event("action_needed", {**data, "reason": "reply"})
            key = f"request_{request.reference}"
            title = f"GDPR request: {self._label(request.broker_name, request.person_id)} needs you"
            message = (
                f"{request.broker_name} answered the {request.kind} request "
                f"({request.reference}): {note} Check the mail and the app's page."
            )
            if self.notice_hold is None or not self.notice_hold(row, key, title, message):
                self._reporter.notify(key, title, message)
        elif status == "done" and request.status != "done":
            self._reporter.event("done", data)
        if sets_block:
            self._after_block(request, "reply")

    @staticmethod
    def _reply_status(request: Request, verdict: replies.Verdict) -> str:
        if request.status == "done":
            return "done"
        if verdict.status == replies.DONE:
            return "done"
        if verdict.status == replies.ACTION:
            return "action_needed"
        if request.status == "sent":
            return "reply_received"
        return request.status

    def _store_reply(
        self, request: Request, mail: IncomingMail, verdict: replies.Verdict, now: datetime
    ) -> int:
        """Store the reply (and the status it brings); returns the mail's row id."""
        row = self.store.add_message(
            request.id,
            direction="in",
            at=mail.date or now,
            subject=mail.subject,
            sender=mail.sender,
            message_id=mail.message_id,
            body=mail.text[:20000],
            classification=verdict.status,
        )
        self._keep_pdfs(row, mail.pdfs)
        if verdict.note == replies.NOTICE_NOTE:
            return row  # a delay report or read receipt is kept, but it is no answer
        values: dict[str, Any] = {"reply_at": (mail.date or now).isoformat(timespec="seconds")}
        if verdict.by_post:
            values["post_asked"] = 1
        if request.status != "done":
            status = self._reply_status(request, verdict)
            if status == "done":
                values["closed_at"] = now.isoformat(timespec="seconds")
            values["status"] = status
            values["status_note"] = verdict.note
        self.store.update(request.id, now, **values)
        return row

    # profile checks (profiles.CHECKS) ---------------------------------------------

    def _profile_records(self) -> dict[str, Any]:
        try:
            raw = json.loads(self.store.get_meta(META_PROFILES) or "{}")
        except ValueError:
            return {}
        return raw if isinstance(raw, dict) else {}

    def profile_check(self, slug: str) -> profiles.ProfileCheck | None:
        """The profile check the company needs, or None (also for a broker of yours
        under its slug)."""
        broker = self.brokers.get(slug)
        if broker is not None and broker.source == "custom":
            return None
        return profiles.CHECKS.get(slug)

    def profile_result(self, person_id: str, slug: str) -> profiles.Result | None:
        """The check that counts now for this person and company, or None.

        A profile link of the person in the options counts as found. A check counts
        for one cycle (``resend_months``), then it is due again.
        """
        check = profiles.CHECKS.get(slug)
        person = self.cfg.person(person_id)
        if check is None or person is None:
            return None
        for url in person.profile_urls:
            if profiles.on_site(check, url):
                return profiles.Result(True, self._today(), "options")
        record = self._profile_records().get(f"{person_id}/{slug}")
        if not isinstance(record, dict):
            return None
        try:
            checked = date.fromisoformat(str(record["checked"]))
        except (KeyError, ValueError):
            return None
        if (
            self.cfg.resend_months > 0
            and add_months(checked, self.cfg.resend_months) <= self._today()
        ):
            return None  # from an earlier cycle: check again
        return profiles.Result(
            bool(record.get("found")),
            checked,
            str(record.get("by") or "you"),
            str(record.get("url") or ""),
        )

    def profile_first(self, request: Request) -> str | None:
        """Why an open request waits for its company's profile check (no admonition,
        web form or to-do item but the check until then), or None."""
        check = self.profile_check(request.broker_slug)
        if check is None or self.profile_result(request.person_id, check.slug) is not None:
            return None
        return PROFILE_FIRST.format(company=check.company)

    def adopted_profiles(self, person_id: str) -> dict[str, str]:
        """The profile links you entered on the page, by site (for the web forms)."""
        out = {}
        records = self._profile_records()
        for slug, check in profiles.CHECKS.items():
            record = records.get(f"{person_id}/{slug}")
            if isinstance(record, dict) and record.get("url"):
                out[check.site] = str(record["url"])
        return out

    def found_link(self, person_id: str, slug: str) -> str | None:
        """The profile link the last search found (until a restart)."""
        return self._found_links.get(f"{person_id}/{slug}")

    def set_profile(self, person_id: str, slug: str, found: bool, url: str = "") -> profiles.Result:
        """Record what you found on the page: whether the company has a profile of the
        person, and its link if you enter one.

        No profile: nothing goes to the company, and its open requests to the person
        are closed. A link is only kept when you enter it.
        """
        result = self._record_profile(person_id, slug, found, url, by="you")
        if result is None:  # only a search keeps a check made meanwhile
            raise RuntimeError("the check was not recorded")
        return result

    def _record_profile(
        self, person_id: str, slug: str, found: bool, url: str = "", *, by: str
    ) -> profiles.Result | None:
        """Record a check; a search (``by="search"``) keeps one made meanwhile and
        returns None then."""
        check = self.profile_check(slug)
        if check is None:
            raise ValueError(f"{slug} needs no profile check")
        person = self.cfg.person(person_id)
        if person is None:
            raise ValueError(f"person {person_id} is not in the options")
        url = url.strip()
        if url and not found:
            raise ValueError("a profile link only goes with a profile found")
        if url and not profiles.on_site(check, url):
            raise ValueError(f"the profile link must be an https link on {check.site}")
        if not found and any(profiles.on_site(check, u) for u in person.profile_urls):
            raise ValueError(
                f"the options have a {check.site} link in profile_urls of {person_id}: "
                "remove it there first"
            )
        today = self._today()
        record: dict[str, Any] = {"found": found, "checked": today.isoformat(), "by": by}
        if url:
            record["url"] = url
        with self.lock:
            if by == "search" and self.profile_result(person_id, slug) is not None:
                return None  # you checked it while the search ran
            records = self._profile_records()
            records[f"{person_id}/{slug}"] = record
            self.store.set_meta(META_PROFILES, json.dumps(records, sort_keys=True))
        if by == "you":
            self._found_links.pop(f"{person_id}/{slug}", None)
        _LOGGER.info(
            "%s profile of %s: %s (checked by %s)",
            check.company,
            person_id,
            "found" if found else "none",
            by,
        )
        if not found:
            self.close_removed()
        self._reporter.changed()
        return profiles.Result(found, today, by, url)

    def _waits_for_profile(self, planned: Planned) -> bool:
        if self.profile_check(planned.broker.slug) is None:
            return False
        result = self.profile_result(planned.person.key, planned.broker.slug)
        return result is None or not result.found

    def profile_needed(self) -> list[tuple[Identity, profiles.ProfileCheck]]:
        """Persons and companies whose check is due: a request waits for it, or one
        that went out is still open, and no check counts for them now."""
        paused = self.paused()
        held = self.held()
        wanted = {
            (p.person.key, p.broker.slug)
            for p in self._planned()
            if (p.by_post or p.hold_key not in held)
            and not self.is_paused(p.person.key, p.broker.slug, paused)
        } | {(r.person_id, r.broker_slug) for r in self.store.open() if not self.request_paused(r)}
        out = []
        for person in self.cfg.persons:
            for slug in profiles.CHECKS:
                check = self.profile_check(slug)
                if (
                    check is not None
                    and (person.key, slug) in wanted
                    and self.profile_result(person.key, slug) is None
                ):
                    out.append((person, check))
        return out

    def profile_persons(self, slug: str) -> list[Identity]:
        """The persons the company gets requests for, or got one for."""
        broker = self.brokers.get(slug)
        asked = {r.person_id for r in self.store.all() if r.broker_slug == slug}
        return [
            p
            for p in self.cfg.persons
            if p.key in asked or (broker is not None and letters.plan(broker, p.packs))
        ]

    def profile_by_search(self, person: Identity) -> bool:
        """Whether the app searches for this person's profiles itself: with a search
        key, in mode send, for a person who writes for themselves (the name of a
        represented person goes to no search service), unless the search failed."""
        return (
            self._search is not None
            and not self.cfg.dry_run
            and not person.represented
            and not any(k.startswith(f"{person.key}/") for k in self._search_next)
        )

    def check_profiles(self) -> int:
        """Search for the profiles whose check is due (brave_search_api_key). Returns
        how many were checked."""
        if self._search is None or self.cfg.dry_run:
            return 0
        now = self._clock()
        done = 0
        for person, check in self.profile_needed():
            key = f"{person.key}/{check.slug}"
            if person.represented or self._search_next.get(key, now) > now:
                continue
            try:
                links = self._search.search(profiles.query(check, person.name))
            except Exception as err:  # any failure is a failed search
                problem = (
                    err.problem
                    if isinstance(err, profiles.SearchError)
                    else f"unexpected answer of the search: {type(err).__name__}"
                )
                self._search_next[key] = now + SEARCH_RETRY
                _LOGGER.warning(
                    "Could not check the %s profile of %s: %s; check it on the page or wait "
                    "for the next try tomorrow",
                    check.company,
                    person.key,
                    self.cfg.redact(problem),
                )
                self._reporter.changed()  # the to-do item for it
                continue
            self._search_next.pop(key, None)
            found = profiles.hit(check, person.name, links)
            if found is None:
                self._found_links.pop(key, None)
            else:
                self._found_links[key] = found
            if self._record_profile(person.key, check.slug, found is not None, by="search"):
                done += 1
            else:
                self._found_links.pop(key, None)  # you decided meanwhile
        return done

    # manual changes ---------------------------------------------------------------

    def deleted(self) -> dict[str, dict[str, str]]:
        """Requests you deleted: "<person>/<slug>/<kind>" -> {"on": day, "company": name}."""
        try:
            raw = json.loads(self.store.get_meta(META_DELETED) or "{}")
        except ValueError:
            return {}
        if not isinstance(raw, dict):
            return {}
        return {
            str(key): {str(k): str(v) for k, v in value.items()}
            for key, value in raw.items()
            if isinstance(value, dict)
        }

    def delete_request(self, reference: str) -> Request:
        """Delete a request and its mails for good (the page's button, after a question).

        The app then does not send this kind of request to the company for this person
        again, whatever the plan says (a new cycle, a list update), until you allow it
        again on the overview (``allow_again``). Older requests of earlier cycles stay.
        """
        with self.lock:
            request = self.store.by_reference(reference)
            if request is None:
                raise KeyError(reference)
            if request.pending:
                raise ValueError("the request is still on its way to the mail server")
            deleted = self.deleted()
            deleted[f"{request.person_id}/{request.broker_slug}/{request.kind}"] = {
                "on": self._today().isoformat(),
                "company": request.broker_name,
                "to": request.recipient or "",
            }
            gone = [
                request.reference,
                request.message_id or "",
                *(m.message_id or "" for m in self.store.messages(request.id)),
            ]
            kept = [*self._deleted_mails(), *(g for g in gone if g)][-MAX_DELETED_MAILS:]
            with self.store.transaction():
                self.store.set_meta(META_DELETED, json.dumps(deleted, sort_keys=True))
                self.store.set_meta(META_DELETED_MAILS, json.dumps(list(dict.fromkeys(kept))))
                self.store.delete_request(request.id)
        _LOGGER.info(
            "Deleted the %s request to %s for %s (%s) on your word; it is not sent again",
            request.kind,
            request.broker_name,
            request.person_id,
            request.reference,
        )
        self._reporter.event("deleted", self._event_data(request))
        self._reporter.dismiss(f"request_{reference}")
        self._reporter.changed()
        return request

    def _deleted_mails(self) -> list[str]:
        try:
            raw = json.loads(self.store.get_meta(META_DELETED_MAILS) or "[]")
        except ValueError:
            return []
        return [str(x) for x in raw] if isinstance(raw, list) else []

    def _names_deleted(self, mail: IncomingMail) -> bool:
        """Whether a mail names a deleted request or answers one of its mails."""
        gone = set(self._deleted_mails())
        return bool(gone) and bool(gone & {*replies.references_in(mail), *mail.in_reply_to})

    def allow_again(self, key: str) -> str:
        """Let the app send a deleted request again (at the next run, if it is due).
        Returns the company's name."""
        with self.lock:
            deleted = self.deleted()
            entry = deleted.pop(key, None)
            if entry is None:
                raise ValueError("this request is not among the deleted ones")
            self.store.set_meta(
                META_DELETED, json.dumps(deleted, sort_keys=True) if deleted else None
            )
        self._reporter.changed()
        return entry.get("company") or key

    # Sperrvermerk (the company blocks instead of deleting) ------------------------------

    def blocked(self) -> dict[str, dict[str, str]]:
        """Sperrvermerke: "<person>/<slug>" -> {"on", "company", "to", "by", "ref", "note"}.
        Nothing stored (an app from before 0.16.0) is no Sperrvermerk."""
        try:
            raw = json.loads(self.store.get_meta(META_BLOCKED) or "{}")
        except ValueError:
            return {}
        if not isinstance(raw, dict):
            return {}
        return {
            str(key): {str(k): str(v) for k, v in value.items()}
            for key, value in raw.items()
            if isinstance(value, dict)
        }

    def blocked_key(
        self,
        person: str,
        slug: str,
        email: str | None,
        blocks: dict[str, dict[str, str]] | None = None,
    ) -> str | None:
        """The Sperrvermerk of this person's data at this company, also one set before
        the company got another slug in a list update (found by its address)."""
        blocks = self.blocked() if blocks is None else blocks
        if f"{person}/{slug}" in blocks:
            return f"{person}/{slug}"
        if not email:
            return None
        for key, entry in sorted(blocks.items()):
            who, old_slug = [*key.split("/", 1), ""][:2]
            if (
                who == person
                and old_slug not in self.brokers
                and entry.get("to", "").lower() == email.lower()
            ):
                return key
        return None

    def is_blocked(
        self,
        person: str,
        slug: str,
        email: str | None,
        blocks: dict[str, dict[str, str]] | None = None,
    ) -> bool:
        """Whether this person's data at this company has a Sperrvermerk."""
        return self.blocked_key(person, slug, email, blocks) is not None

    def block(
        self,
        reference: str,
        note: str | None = None,
        *,
        by: str = "hand",
        on: date | None = None,
    ) -> Request:
        """Set a Sperrvermerk for the person and company of this request: no erasure
        request goes there any more (an open one is closed), objections go on."""
        with self.lock:
            request = self.store.by_reference(reference)
            if request is None:
                raise KeyError(reference)
            self._store_block(request, note, by, on or self._today())
        self._after_block(request, by)
        return request

    def _store_block(self, request: Request, note: str | None, by: str, on: date) -> None:
        """Write the Sperrvermerk of the request's person and company (under the lock)."""
        blocks = self.blocked()
        blocks[f"{request.person_id}/{request.broker_slug}"] = {
            "on": on.isoformat(),
            "company": request.broker_name,
            "to": request.recipient or "",
            "by": by,
            "ref": request.reference,
            "note": (note or "").strip()[:500],
        }
        self.store.set_meta(META_BLOCKED, json.dumps(blocks, sort_keys=True))

    def _after_block(self, request: Request, by: str) -> None:
        """After a Sperrvermerk was stored: log, event, close the open erasure."""
        _LOGGER.info(
            "Sperrvermerk set for %s (%s, %s, %s): no more erasure requests there",
            request.broker_name,
            request.person_id,
            request.reference,
            "from its reply" if by == "reply" else "on your word",
        )
        self._reporter.event("blocked", {**self._event_data(request), "by": by})
        self.close_removed()  # the open erasure request
        self._reporter.changed()

    def unblock(self, key: str) -> str:
        """Remove a Sperrvermerk: the erasure request goes out again when it is due.
        Returns the company's name."""
        with self.lock:
            blocks = self.blocked()
            entry = blocks.pop(key, None)
            if entry is None:
                raise ValueError("this company has no Sperrvermerk")
            self.store.set_meta(
                META_BLOCKED, json.dumps(blocks, sort_keys=True) if blocks else None
            )
        _LOGGER.info("Sperrvermerk removed for %s on your word", entry.get("company") or key)
        self._reporter.changed()
        return entry.get("company") or key

    def resend_blocker(self, request: Request) -> str | None:
        """Why the request cannot be sent again now, or None if it can."""
        if self.cfg.dry_run or self._sender is None or self.cfg.smtp is None:
            return "dry run: nothing is sent"
        if not request.recipient:
            return f"{request.broker_name} takes letters only"
        if request.pending:
            return "the request is still on its way to the mail server"
        person = self.cfg.person(request.person_id)
        if person is None:
            return f"person {request.person_id} is no longer in the options"
        broker = self.request_broker(request)  # also under the slug it got since
        if broker is None or not broker.email:
            return f"{request.broker_name} is no longer on the broker list"
        if request.kind not in letters.plan(broker, person.packs):
            return f"{request.broker_name} no longer gets this request"
        if request.kind == "erasure" and self.is_blocked(person.key, broker.slug, broker.email):
            return (
                f"{request.broker_name} has a Sperrvermerk: an erasure would lift the block "
                "(remove the Sperrvermerk first)"
            )
        check = self.profile_check(broker.slug)
        if check is not None:
            result = self.profile_result(person.key, broker.slug)
            if result is None:
                return PROFILE_FIRST.format(company=check.company)
            if not result.found:
                return profiles.note(check, result)
        if self.request_paused(request):
            return f"{request.broker_name} is paused: resume it on the page first"
        latest = self.store.latest(request.broker_slug, request.kind, request.person_id)
        if latest is not None and latest.id != request.id:
            return f"a newer request ({latest.reference}) replaced this one"
        if broker.slug != request.broker_slug:  # a newer one under the slug it got since
            latest = self.store.latest(broker.slug, request.kind, request.person_id)
            if latest is not None:
                return f"a newer request ({latest.reference}) replaced this one"
        return None

    def resend(self, reference: str) -> Request:
        """Send the request again now as the next cycle and close this one (page button).

        For a broker that found nothing under the data the first letter gave, after
        the options name more (other e-mail addresses, previous addresses).
        """
        with self.lock:
            request = self.store.by_reference(reference)
            if request is None:
                raise KeyError(reference)
            blocker = self.resend_blocker(request)
            if blocker is not None:
                raise ValueError(blocker)
            person = self.cfg.person(request.person_id)
            if person is None:  # checked by resend_blocker
                raise ValueError(f"person {request.person_id} is no longer in the options")
            broker = self.request_broker(request)
            if broker is None:  # checked by resend_blocker
                raise ValueError(f"{request.broker_name} is no longer on the broker list")
            planned = Planned(broker, request.kind, request.cycle + 1, person)
            try:
                new = self._send(planned)
            except NotSent as err:
                raise ValueError(
                    f"the mail server did not take it: {self.cfg.redact(err)}"
                ) from err
            now = self._clock()
            values: dict[str, Any] = {
                "status": "done",
                "status_note": f"Sent again as {new.reference}.",
            }
            if request.status != "done":
                values["closed_at"] = now.isoformat(timespec="seconds")
            self.store.update(request.id, now, **values)
        if request.status != "done":
            self._reporter.event("done", {**self._event_data(request), "status": "done"})
        self._reporter.changed()
        return self._reload(new)

    def set_status(self, reference: str, status: str, note: str | None = None) -> Request:
        if status not in STATUSES:
            raise ValueError(f"unknown status {status}")
        with self.lock:
            request = self.store.by_reference(reference)
            if request is None:
                raise KeyError(reference)
            now = self._clock()
            values: dict[str, Any] = {"status": status, "status_note": note or "Set by hand."}
            if status == "done":
                values["closed_at"] = now.isoformat(timespec="seconds")
            elif request.status == "done":
                values["closed_at"] = None
            if (
                status == "overdue"
                and not request.admonition_text
                and self.cfg.person(request.person_id) is not None  # none for a removed one
            ):
                values["admonition_text"] = self.admonition(request).body
            if status in WAITING_STATUSES and request.status not in WAITING_STATUSES:
                # Back to waiting for the broker: a new month from today. After an
                # action (Art. 12(6): the broker has what it asked for), after an
                # extension, or when a done request is reopened. Otherwise the next
                # run would make it overdue again at once.
                values["deadline"] = add_months(self._today(), 1).isoformat()
                values["reminded_at"] = None
                values["overdue_at"] = None
                # A new round; a sent admonition stays in the request's messages.
                values["admonition_text"] = None
                values["admonition_sent_at"] = None
                values["admonition_deadline"] = None
                values["admonition_reminded_at"] = None
                values["admonition_posted_on"] = None
            self.store.update(request.id, now, **values)
        if status != request.status:
            data = {**self._event_data(request), "status": status}
            if status == "done":
                self._reporter.event("done", data)
            elif status == "action_needed":
                self._reporter.event("action_needed", {**data, "reason": "manual"})
        self._reporter.changed()
        return self._reload(request)

    def _reload(self, request: Request) -> Request:
        updated = self.store.get(request.id)
        if updated is None:
            raise KeyError(request.reference)
        return updated

    # the overview --------------------------------------------------------------------

    def hidden_statuses(self) -> frozenset[str]:
        """The statuses whose requests the overview hides (kept until you change it)."""
        raw = self.store.get_meta(META_HIDDEN_STATUSES) or ""
        return frozenset(s for s in raw.split(",") if s in STATUSES)

    def set_hidden_statuses(self, statuses: Iterable[str]) -> frozenset[str]:
        hidden = frozenset(s for s in statuses if s in STATUSES)
        self.store.set_meta(META_HIDDEN_STATUSES, ",".join(sorted(hidden)) or None)
        return hidden

    # labels -----------------------------------------------------------------------

    def several_persons(self) -> bool:
        """More than one person in the options or among the stored requests."""
        return len({p.key for p in self.cfg.persons} | set(self.store.person_ids())) > 1

    def _label(self, text: str, person_id: str, many: bool | None = None) -> str:
        """``text``, with the person's id when there is more than one person."""
        if many is None:
            many = self.several_persons()
        return f"{text} [{person_id}]" if many else text

    def _names(self, requests: list[Request]) -> str:
        many = self.several_persons()
        return ", ".join(
            sorted(
                (self._label(f"{r.broker_name} ({r.kind})", r.person_id, many) for r in requests),
                key=name_key,
            )
        )

    def _event_data(self, request: Request) -> dict[str, Any]:
        """Event payload: the person's chosen id, never a name."""
        return {
            "person": request.person_id,
            "broker": request.broker_name,
            "broker_slug": request.broker_slug,
            "kind": request.kind,
            "reference": request.reference,
            "deadline": request.deadline,
            "status": request.status,
        }

    # summary ----------------------------------------------------------------------

    def summary(self, person: str | None = None) -> Summary:
        """Counts over the newest request per person, company and kind (one person or
        all). Requests of a person removed from the options are left out: they wait
        for nothing anymore."""
        configured = {p.key for p in self.cfg.persons}
        many = self.several_persons()
        latest: dict[tuple[str, str, str], Request] = {}
        for request in self.store.all():
            if request.person_id not in configured:
                continue
            if person is not None and request.person_id != person:
                continue
            key = (request.person_id, request.broker_slug, request.kind)
            if key not in latest or request.cycle > latest[key].cycle:
                latest[key] = request
        out = Summary(by_status={s: [] for s in STATUSES})
        for request in latest.values():
            label = f"{request.broker_name} ({request.kind})"
            if person is None:
                label = self._label(label, request.person_id, many)
            out.by_status[request.status].append(label)
            if request.status in OPEN_STATUSES:
                out.open += 1
            if request.status == "overdue":
                out.overdue += 1
            if request.status == "action_needed":
                out.action_needed += 1
            if request.status == "done":
                out.done += 1
            if request.status in WAITING_STATUSES and (
                out.next_deadline is None or request.deadline_date < out.next_deadline
            ):
                out.next_deadline = request.deadline_date
                out.next_deadline_broker = label
        for names in out.by_status.values():
            names.sort(key=name_key)
        return out


def _pdf_name(letter: letters.Letter) -> str:
    """The file name: reference and kind only, no name of a person."""
    return f"{letter.reference}-{letter.kind}.pdf"


def _key(planned: Planned) -> tuple[str, str, str]:
    return (planned.person.key, planned.broker.slug, planned.kind)


def _aware(at: datetime) -> datetime:
    """A time with a zone (a Date header without one counts as UTC)."""
    return at if at.tzinfo is not None else at.replace(tzinfo=UTC)


def _when(message: Message) -> datetime:
    """When a stored mail came or went, comparable whatever its zone."""
    return _aware(datetime.fromisoformat(message.at))


def _mentions(name: str, text: str) -> bool:
    """Whether every part of ``name`` appears in ``text`` as a whole word."""
    parts = name.split()
    return bool(parts) and all(
        re.search(rf"(?<!\w){re.escape(part)}(?!\w)", text, re.IGNORECASE) for part in parts
    )
