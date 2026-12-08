"""The request life cycle: send, match replies, deadlines, admonitions, re-sends.

Nothing here sends in dry-run mode. Admonitions are drafts until you press
"Send admonition" on the status page; complaints to a supervisory authority
are only ever drafts.
"""

from __future__ import annotations

import calendar
import hashlib
import json
import logging
import re
import sqlite3
import threading
import time
import traceback
import urllib.parse
from collections import deque
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from email.utils import parseaddr
from typing import Any, Protocol

from . import letters, pdf, profiles, replies, webforms
from .config import Config, Identity
from .directory import ACCESS_ONLY, CLOSED_PREFIX, REMOVED, REMOVED_NOTE, Broker, Element, name_key
from .mailbox import IncomingMail, MaybeSent, NotSent, Sender, Unreadable
from .store import OPEN_STATUSES, STATUSES, WAITING_STATUSES, Message, Request, Store
from .webclient import Http, UrllibHttp

_LOGGER = logging.getLogger(__name__)

ADMONITION_DAYS = 14
META_IMAP_UID = "imap_last_uid"
META_IMAP_VALIDITY = "imap_uid_validity"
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
# Confirmation links waiting to be opened once: {"<reference>": "<url>"}.
META_CONFIRM_LINKS = "confirmation_links"
DETAILS_CLASSIFICATION = "details"  # an answer with details the company asked for


# Delivery reports: no answer of the company
class DetailsNotSent(ValueError):
    """The mail server refused the details: nothing went out, nothing changed."""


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
META_PROFILES = "profile_checks"  # "<person>/<slug>" -> found, checked, by (profiles)
SEARCH_RETRY = timedelta(days=1)  # a profile search that got no answer is tried again
PROFILE_FIRST = "first check whether {company} has a profile (see the overview)"
META_OPENED_LINKS = "confirmation_links_opened"  # hashes: a link is never opened twice
MAX_OPENED_LINKS = 200
# What a form or link the app handled resets, as a letter by post does.
_RESTART = {
    "reminded_at": None,
    "overdue_at": None,
    "admonition_text": None,
    "admonition_sent_at": None,
    "admonition_deadline": None,
    "admonition_reminded_at": None,
    "admonition_posted_on": None,
}
# A web form the network kept from sending: tried again after this, at most FORM_TRIES times.
FORM_RETRY = timedelta(hours=1)
FORM_TRIES = 3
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
        web: Callable[[], Http] = UrllibHttp,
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
        self._skipped: deque[str] = deque(maxlen=MAX_SKIPPED)
        self._web = web
        self._form_tries: dict[str, tuple[int, datetime]] = {}
        self._forms_tried: set[str] = set()  # sent or about to be, in this process
        self._search = search
        # "<person>/<slug>" -> the profile link a search found: shown until a restart,
        # never stored (the search's terms allow only transient storage)
        self._found_links: dict[str, str] = {}
        self._search_next: dict[str, datetime] = {}  # searches that failed: not before
        self._unfinished_told: set[str] = set()  # forms begun without an answer, told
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
        """Every request due now, by e-mail or by post."""
        today = self._today()
        out = []
        for person in self.cfg.persons:
            for broker in self.brokers.values():
                for kind in letters.plan(broker, person.packs):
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
        or its company's profile check found no profile meanwhile."""
        return (
            planned.hold_key in self.held()
            or self.is_paused(planned.person.key, planned.broker.slug)
            or self._waits_for_profile(planned)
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

    def details_rest(self, request: Request, mail: Message, today: date) -> int:
        """The days the deadline rests for an answer sent today (Art. 12(6) GDPR; EDPB
        Guidelines 01/2022 para. 159): from the company's question to the answer.

        None unless the request waits for you ("Needs ID/action"): a second answer to
        the same question, or one nobody asked for, does not move it. None if the
        company asked only after the deadline: it did not ask "without undue delay".
        The question's day comes from its Date header, so it counts no earlier than the
        request or the last mail you sent, and no later than today.
        """
        if request.status != "action_needed":
            return 0
        sent = [self._day_of(m.at) for m in self.store.messages(request.id) if m.direction == "out"]
        asked = min(max([self._day_of(mail.at), request.sent_date, *sent]), today)
        if asked > request.deadline_date:
            return 0
        return (today - asked).days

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
            values = self._details_values(request, mail, today, now)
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
        if request.status == "action_needed" and done.status != "action_needed":
            self._reporter.dismiss(f"request_{reference}")  # "needs you"
        if done.status == "overdue" and request.overdue_at is None:
            # It asked after the deadline, before the deadline check came: overdue
            # now, told as the check would have.
            self._reporter.event("overdue", {**self._event_data(done), "status": "overdue"})
            self._notify_deadlines([], [done], [])
        self._reporter.changed()
        return done

    def _details_values(
        self, request: Request, mail: Message, today: date, now: datetime
    ) -> dict[str, Any]:
        """What changes on the request when its details go out (note: the reason)."""
        if request.status != "action_needed":
            return {
                "status_note": 'The request did not wait for you ("Needs ID/action"), so '
                f"the deadline stays {request.deadline_date:%d.%m.%Y}."
            }
        rested = self.details_rest(request, mail, today)
        deadline = request.deadline_date + timedelta(days=rested)
        if deadline < today:
            # It asked after the deadline: it stays overdue, a sent admonition with it.
            values: dict[str, Any] = {
                "status": "overdue",
                "status_note": "The company asked only after the deadline "
                f"{request.deadline_date:%d.%m.%Y}, so it does not rest: overdue, "
                "admonition draft ready.",
                "overdue_at": request.overdue_at or now.isoformat(timespec="seconds"),
            }
            if not request.admonition_text:
                values["admonition_text"] = self.admonition(request).body
            return values
        days = "1 day" if rested == 1 else f"{rested} days"
        return {
            # Back to waiting for the company, as after set_status; a sent admonition
            # stays in the messages.
            "status": "sent",
            "status_note": "The deadline rested while the company waited for them "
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
        """Read new mail and update matching requests. Returns the number of matches."""
        last = self.store.get_meta(META_IMAP_UID)
        validity = self.store.get_meta(META_IMAP_VALIDITY)
        domains = {b.domain for b in self.brokers.values() if b.domain}

        def wanted(mail: IncomingMail) -> bool:
            return (
                bool(replies.references_in(mail))
                or any(replies.domain_matches(mail.sender_domain, d) for d in domains)
                or bool(self.store.by_message_ids(mail.in_reply_to))
            )

        mails: list[IncomingMail] = reader.fetch_new(
            int(last) if last is not None else None, validity, wanted
        )
        position = reader.last_uid
        matched = 0
        for mail in mails:
            if not mail.message_id:  # so that reading it again cannot count it twice
                mail.message_id = f"<imap-{reader.uid_validity or 0}-{mail.uid}@gdpr-requests>"
            try:
                if mail.unreadable is not None:
                    if mail.sender and not wanted(mail):
                        continue  # its headers show it is not for us
                    raise Unreadable(mail.unreadable)
                matched += self.apply_mail(mail)
            except Exception as err:
                if self._apply_failed(mail, err):
                    position = mail.uid - 1  # read it again at the next check
                    break
            self._apply_failures.pop(mail.uid, None)
        # Saved after the mails are applied: a crash in between reads them again.
        self.store.set_meta(META_IMAP_UID, str(position))
        self.store.set_meta(META_IMAP_VALIDITY, reader.uid_validity or None)
        if matched:
            self._reporter.changed()
        return matched

    def _apply_failed(self, mail: IncomingMail, err: Exception) -> bool:
        """Count a failure; True: stop and read the mail again, False: skip it."""
        tries = self._apply_failures.get(mail.uid, 0) + 1
        self._apply_failures[mail.uid] = tries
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
        sender = mail.sender_domain or "an unknown sender"
        line = (
            f"A mail from {sender} ({received}) could not be {failed} and was skipped. "
            "Read it in your mailbox and set the status by hand."
        )
        _LOGGER.warning(
            "Mail %d could not be %s %d times (%s); skipped", mail.uid, failed, tries, kind
        )
        self._skipped.append(line)
        self._reporter.notify(f"skipped_{mail.uid}", "GDPR requests: a reply was skipped", line)
        return False

    def inbox_started(self) -> bool:
        """Whether the mailbox position is set (the first check ran)."""
        return self.store.get_meta(META_IMAP_UID) is not None

    def apply_mail(self, mail: IncomingMail) -> int:
        with self.lock:
            for reference in replies.references_in(mail):
                if self.store.by_reference(reference) is None:
                    self._posted_by_reply(reference)
            requests = replies.match(
                mail,
                by_reference=self.store.by_reference,
                by_message_ids=self.store.by_message_ids,
                open_requests=self.store.open(),
                broker_domain=lambda slug: (
                    self.brokers[slug].domain if slug in self.brokers else None
                ),
            )
            threaded = self._threaded(mail)
            if not threaded:
                requests = self._named_person(requests, mail)
            # Found only by the sender's domain, for several requests or with several
            # persons, or from a company whose other requests the app closed itself
            # (it may answer one of those): which one it answers is a guess, so it
            # closes none of them.
            guessed = not threaded and (
                len(requests) > 1
                or len(self.cfg.persons) > 1
                or self._closed_by_app({r.broker_slug for r in requests})
            )
            count = 0
            for request in requests:
                if mail.message_id and self.store.has_message(request.id, mail.message_id):
                    continue
                self._apply_reply(request, mail, guessed=guessed)
                count += 1
        return count

    def _closed_by_app(self, slugs: set[str]) -> bool:
        """Whether the app closed a request to one of these companies itself."""
        return bool(slugs) and any(
            r.broker_slug in slugs and (r.status_note or "").startswith(CLOSED_PREFIX)
            for r in self.store.all()
        )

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

    def _apply_reply(self, request: Request, mail: IncomingMail, *, guessed: bool = False) -> None:
        now = self._clock()
        verdict = replies.classify(mail, request.kind)
        if verdict.note == replies.FORM_NOTE:
            # A company with a known web form: the page shows its link and values.
            form_note = webforms.form_note(request.broker_slug, request.kind)
            if form_note is not None:
                verdict = replace(verdict, note=form_note)
        note = verdict.note
        if guessed and verdict.status == replies.DONE:
            verdict = replies.Verdict(replies.REPLY, GUESSED_NOTE)
            note = GUESSED_NOTE
        with self.store.transaction():  # the reply and the status together, or neither
            row = self._store_reply(request, mail, verdict, now)
        status = self._reply_status(request, verdict)
        if status == "action_needed" and verdict.note == replies.CONFIRM_NOTE:
            self._remember_link(request, mail, now)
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
            if self.form_by_app(self._reload(request)) is not None:
                return  # the app sends the form itself; you hear if it cannot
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

    # web forms the app sends itself ----------------------------------------------

    def web_forms(self) -> None:
        """One run: send the forms companies asked for (submit_web_forms), then open
        the confirmation links waiting (open_confirmation_links). Mode send only."""
        if self.cfg.dry_run:
            return
        self._unfinished_forms()
        if self.cfg.submit_web_forms:
            self.submit_forms()
        self.open_confirmation_links()

    def _unfinished_forms(self) -> None:
        """Tell you once about a form the app began to send without keeping the
        answer (it stopped, or the database failed): it may have gone out."""
        for request in self.store.open():
            if (
                request.reference in self._unfinished_told
                or request.status != "action_needed"
                or request.status_note != webforms.UNSURE_NOTE
                or not self._app_messages(request, webforms.SENDING)
                or self._app_messages(request, webforms.SUBMITTED)
            ):
                continue
            self._unfinished_told.add(request.reference)
            _LOGGER.warning(
                "The web form of %s (%s) may have gone out, the app kept no answer; check it",
                request.broker_name,
                request.reference,
            )
            self._reporter.notify(
                f"request_{request.reference}",
                f"GDPR request: {self._label(request.broker_name, request.person_id)} needs you",
                f"The app began to send the web form of {request.broker_name} "
                f"({request.reference}) but kept no answer. Check it on the app's page; the "
                "app does not send it again.",
            )

    def form_by_app(self, request: Request) -> webforms.WebForm | None:
        """The form the app sends itself for this request (submit_web_forms): the
        company just asked for it, and neither the app nor you sent it yet."""
        if not self.cfg.submit_web_forms or self.cfg.dry_run:
            return None
        form = webforms.waits_for_app(request)
        if (
            form is None
            or request.reference in self._forms_tried
            or self.cfg.person(request.person_id) is None
            or self.request_paused(request)
        ):
            return None
        if any(
            self._app_messages(request, suffix)
            for suffix in (webforms.SUBMITTED, webforms.NOT_SENT, webforms.SENDING)
        ):
            return None  # tried before, or submitted by hand
        return form

    def _app_messages(self, request: Request, suffix: str) -> list[Any]:
        return [
            m
            for m in self.store.messages(request.id)
            if m.direction == "out" and (m.classification or "").endswith(suffix)
        ]

    def submit_forms(self) -> list[Request]:
        """Send each form the app may send itself (``auto``) that a company asked for.

        Once per request: a form that went out, or that could not be sent for a
        reason other than the network, is never tried again; you get the box on
        the page instead.
        """
        done = []
        now = self._clock()
        for request in self.store.open():
            form = self.form_by_app(request)
            person = self.cfg.person(request.person_id)
            if form is None or person is None:
                continue
            tries, after = self._form_tries.get(request.reference, (0, now))
            if after > now:
                continue
            http = self._web()
            try:
                prepared = webforms.prepare(form, http, person.email)
            except webforms.NotSent as err:
                if err.retry and tries + 1 < FORM_TRIES:
                    self._form_tries[request.reference] = (tries + 1, now + FORM_RETRY)
                    _LOGGER.warning(
                        "Could not send the web form of %s (%s): %s; trying again later",
                        request.broker_name,
                        request.reference,
                        err.problem,
                    )
                    continue
                self._form_tries.pop(request.reference, None)
                done.append(self._form_not_sent(request, form, err.problem))
                continue
            self._form_tries.pop(request.reference, None)
            # Never twice: noted (and committed) before anything goes out. If that
            # fails, nothing is sent; if the app stops while sending, the note
            # says to check it.
            self._forms_tried.add(request.reference)
            self._form_sending(request, form)
            answer = webforms.send(form, http, prepared)
            done.append(self._form_sent(request, form, answer))
        if done:
            self._reporter.changed()
        return done

    def _form_not_sent(self, request: Request, form: webforms.WebForm, problem: str) -> Request:
        now = self._clock()
        note = webforms.FAILED_NOTE.format(problem=problem)
        with self.lock, self.store.transaction():
            self.store.add_message(
                request.id,
                direction="out",
                at=now,
                subject=f"Web form {form.url}",
                sender=None,
                message_id=None,
                body=f"The app did not send the web form {form.url}: {problem}.",
                classification=f"{request.kind}{webforms.NOT_SENT}",
            )
            self.store.update(request.id, now, status_note=note)
        _LOGGER.warning(
            "Did not send the web form of %s (%s): %s; it is left to you",
            request.broker_name,
            request.reference,
            problem,
        )
        self._reporter.notify(
            f"request_{request.reference}",
            f"GDPR request: {self._label(request.broker_name, request.person_id)} needs you",
            f"The app could not send the web form of {request.broker_name} "
            f"({request.reference}): {problem}. The link and the values are on the app's page.",
        )
        return self._reload(request)

    def _form_sending(self, request: Request, form: webforms.WebForm) -> None:
        now = self._clock()
        with self.lock, self.store.transaction():
            self.store.add_message(
                request.id,
                direction="out",
                at=now,
                subject=f"Web form {form.url}",
                sender=None,
                message_id=None,
                body=f"The app sends the web form {form.url} at "
                f"{now.isoformat(timespec='seconds')}; what it answered follows.",
                classification=f"{request.kind}{webforms.SENDING}",
            )
            self.store.update(request.id, now, status_note=webforms.UNSURE_NOTE)

    def _form_sent(
        self, request: Request, form: webforms.WebForm, answer: webforms.Answer
    ) -> Request:
        now = self._clock()
        today = self._today()
        body = (
            f"{webforms.APP_SENT} {answer.url} at {now.isoformat(timespec='seconds')}, "
            f"HTTP {answer.status}. Sent: the e-mail address only."
        )
        if answer.text:
            body += f"\n\nWhat the form answered:\n{answer.text}"
        values: dict[str, Any]
        if answer.ok:
            values = {
                "status": "sent",
                "status_note": webforms.APP_SENT_NOTE.format(day=f"{today:%d.%m.%Y}"),
                "deadline": add_months(today, 1).isoformat(),
                **_RESTART,
            }
        else:
            values = {"status_note": webforms.UNSURE_NOTE}
        with self.lock, self.store.transaction():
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
            self.store.update(request.id, now, **values)
        request = self._reload(request)
        if answer.ok:
            _LOGGER.info(
                "Sent the %s request to %s via its web form (%s), deadline %s",
                request.kind,
                request.broker_name,
                request.reference,
                request.deadline,
            )
            data = {**self._event_data(request), "web_form": True, "by_app": True}
            self._reporter.event("sent", data)
        else:
            _LOGGER.warning(
                "Sent the web form of %s (%s), but %s; check it",
                request.broker_name,
                request.reference,
                answer.problem,
            )
            self._reporter.notify(
                f"request_{request.reference}",
                f"GDPR request: {self._label(request.broker_name, request.person_id)} needs you",
                f"The app sent the web form of {request.broker_name} ({request.reference}), but "
                "its answer page did not confirm it. Check it on the app's page.",
            )
        return request

    def _remember_link(self, request: Request, mail: IncomingMail, now: datetime) -> None:
        """Note the confirmation link of a mail answering the app's own form, to open it
        once in the next run (open_confirmation_links)."""
        if not self.cfg.open_confirmation_links or self.cfg.dry_run:
            return
        form = webforms.form_for(request.broker_slug, request.kind)
        if (
            form is None
            or not form.link_domains
            or self._app_messages(request, webforms.LINK_OPENED)
        ):
            return
        # now: when the app read it, not the mail's own Date (it may lack a time zone)
        if not self._sent_by_app_lately(request, now):
            return
        # Which submission does it confirm? With another one of the same form, the
        # app's or yours (two persons), the link is left to you.
        others = [
            r
            for r in self.store.open()
            if r.id != request.id
            and webforms.form_for(r.broker_slug, r.kind) is form
            and self._last_submission(r, now) is not None
        ]
        if others:
            _LOGGER.info(
                "%s sent a confirmation mail for %s; it is left to you (more than one form "
                "the app sent)",
                request.broker_name,
                request.reference,
            )
            return
        link = webforms.confirmation_link(form, mail.sender, mail.links)
        if link is None:
            _LOGGER.info(
                "%s sent a confirmation mail for %s; it is left to you (no single link on its "
                "own site)",
                request.broker_name,
                request.reference,
            )
            return
        links = self._pending_links()
        links[request.reference] = link
        self.store.set_meta(META_CONFIRM_LINKS, json.dumps(links, sort_keys=True))

    def _last_submission(self, request: Request, now: datetime) -> Any | None:
        """The request's last web form submission (the app's or yours), if it is at
        most LINK_DAYS old."""
        sent = self._app_messages(request, webforms.SUBMITTED)
        if not sent:
            return None
        last = max(sent, key=lambda m: m.at)
        age = now - datetime.fromisoformat(last.at)
        return last if timedelta(0) <= age <= timedelta(days=webforms.LINK_DAYS) else None

    def _sent_by_app_lately(self, request: Request, now: datetime) -> bool:
        """The request's last web form submission is the app's own, within LINK_DAYS."""
        last = self._last_submission(request, now)
        return last is not None and (last.body or "").startswith(webforms.APP_SENT)

    def _opened_links(self) -> list[str]:
        try:
            raw = json.loads(self.store.get_meta(META_OPENED_LINKS) or "[]")
        except ValueError:
            return []
        return [str(h) for h in raw] if isinstance(raw, list) else []

    def _pending_links(self) -> dict[str, str]:
        try:
            raw = json.loads(self.store.get_meta(META_CONFIRM_LINKS) or "{}")
        except ValueError:
            return {}
        return {str(k): str(v) for k, v in raw.items()} if isinstance(raw, dict) else {}

    def open_confirmation_links(self) -> list[Request]:
        """Open each waiting confirmation link once (GET) and keep the page as proof."""
        links = self._pending_links()
        if not links:
            return []
        self.store.set_meta(META_CONFIRM_LINKS, None)  # once, whatever happens
        done = []
        for reference, url in sorted(links.items()):
            request = self.store.by_reference(reference)
            if (
                not self.cfg.open_confirmation_links
                or request is None
                or request.status != "action_needed"
                or request.status_note != replies.CONFIRM_NOTE
                or self.request_paused(request)
                or self._app_messages(request, webforms.LINK_OPENED)
            ):
                continue
            form = webforms.form_for(request.broker_slug, request.kind)
            key = hashlib.sha256(url.encode()).hexdigest()
            opened = self._opened_links()
            if form is None or key in opened:
                continue
            self.store.set_meta(META_OPENED_LINKS, json.dumps([*opened, key][-MAX_OPENED_LINKS:]))
            answer = webforms.open_link(form, self._web(), url)
            done.append(self._link_opened(request, answer))
        if done:
            self._reporter.changed()
        return done

    def _link_opened(self, request: Request, answer: webforms.Answer) -> Request:
        now = self._clock()
        today = self._today()
        # Only the site: path and query may carry the token.
        host = urllib.parse.urlsplit(answer.url).hostname or "?"
        body = (
            f"Opened by the app: the confirmation link of the company's mail on {host} at "
            f"{now.isoformat(timespec='seconds')}, HTTP {answer.status}."
        )
        if answer.text:
            body += f"\n\nWhat the page showed:\n{answer.text}"
        if answer.ok:
            values: dict[str, Any] = {
                "status": "sent",
                "status_note": webforms.LINK_OPENED_NOTE.format(day=f"{today:%d.%m.%Y}"),
                "deadline": add_months(today, 1).isoformat(),
                **_RESTART,
            }
        else:
            values = {"status_note": webforms.LINK_MORE_NOTE.format(problem=answer.problem)}
        with self.lock, self.store.transaction():
            self.store.add_message(
                request.id,
                direction="out",
                at=now,
                subject="Confirmation link",
                sender=None,
                message_id=None,
                body=body,
                classification=f"{request.kind}{webforms.LINK_OPENED}",
            )
            self.store.update(request.id, now, **values)
        _LOGGER.info(
            "Opened the confirmation link of %s (%s): %s",
            request.broker_name,
            request.reference,
            "confirmed" if answer.ok else answer.problem,
        )
        return self._reload(request)

    # manual changes ---------------------------------------------------------------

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
        broker = self.brokers.get(request.broker_slug)
        if broker is None or not broker.email:
            return f"{request.broker_name} is no longer on the broker list"
        if request.kind not in letters.plan(broker, person.packs):
            return f"{request.broker_name} no longer gets this request"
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
            broker = self.brokers[request.broker_slug]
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


def _mentions(name: str, text: str) -> bool:
    """Whether every part of ``name`` appears in ``text`` as a whole word."""
    parts = name.split()
    return bool(parts) and all(
        re.search(rf"(?<!\w){re.escape(part)}(?!\w)", text, re.IGNORECASE) for part in parts
    )
