"""The request life cycle: send, match replies, deadlines, admonitions, re-sends.

Nothing here sends in dry-run mode. Admonitions are drafts until you press
"Send admonition" on the status page; complaints to a supervisory authority
are only ever drafts.
"""

from __future__ import annotations

import calendar
import logging
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any, Protocol

from . import letters, replies
from .config import Config
from .directory import Broker
from .mailbox import IncomingMail, NotSent, Sender
from .store import OPEN_STATUSES, STATUSES, WAITING_STATUSES, Request, Store

_LOGGER = logging.getLogger(__name__)

ADMONITION_DAYS = 14
META_IMAP_UID = "imap_last_uid"
META_IMAP_VALIDITY = "imap_uid_validity"
META_LETTER_NOTICE = "letter_only_notice"
META_HELD = "held_brokers"
# After a failed login or connection, sending pauses 5 min, then 10, 20, ... up to 6 h.
SERVER_BACKOFF = (timedelta(minutes=5), timedelta(hours=6))
# A recipient the server refused for now (4xx): 30 min, then 1 h, 2 h, ... up to 12 h.
RECIPIENT_BACKOFF = (timedelta(minutes=30), timedelta(hours=12))
# A mail that fails to apply is read again this often, then skipped.
APPLY_ATTEMPTS = 3


class Reporter(Protocol):
    def event(self, kind: str, data: Mapping[str, Any]) -> None: ...

    def notify(self, key: str, title: str, message: str) -> None: ...

    def changed(self) -> None: ...


class NullReporter:
    def event(self, kind: str, data: Mapping[str, Any]) -> None:
        pass

    def notify(self, key: str, title: str, message: str) -> None:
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
        self._blocked: dict[tuple[str, str], Blocked] = {}
        self._apply_failures: dict[int, int] = {}

    # planning ---------------------------------------------------------------------

    def set_brokers(self, brokers: list[Broker], *, hold_new: bool = False) -> list[Broker]:
        """Replace the broker list (after an update). Returns the newly held brokers.

        With ``hold_new`` (send mode), brokers that were not in the list before
        are held: nothing goes to them until you release them on the page, after
        reading their mails there.
        """
        with self.lock:
            old = set(self.brokers)
            self.brokers = {b.slug: b for b in brokers}
            # The address may have changed: try refused recipients again.
            self._blocked = {k: v for k, v in self._blocked.items() if v.retry_at is not None}
            new = [b for b in brokers if b.slug not in old and b.by_email]
            if hold_new and new:
                self._set_held(self.held() | {b.slug for b in new})
                return new
        return []

    def held(self) -> set[str]:
        return {s for s in (self.store.get_meta(META_HELD) or "").split(",") if s}

    def _set_held(self, slugs: set[str]) -> None:
        self.store.set_meta(META_HELD, ",".join(sorted(slugs)) or None)

    def release(self) -> list[str]:
        """Let the held brokers be sent to at the next run. Returns their names."""
        with self.lock:
            names = sorted(self.brokers[s].name for s in self.held() if s in self.brokers)
            self._set_held(set())
        self._reporter.changed()
        return names

    def email_brokers(self) -> list[Broker]:
        return [b for b in self.brokers.values() if b.by_email]

    def letter_only(self) -> list[Broker]:
        return [b for b in self.brokers.values() if not b.by_email]

    def due(self) -> list[Planned]:
        """Requests to send now: never sent, or done and older than the re-send cycle."""
        held = self.held()
        return [p for p in self._due() if p.broker.slug not in held]

    def held_due(self) -> list[Planned]:
        """Due requests to brokers held after a broker list update."""
        held = self.held()
        return [p for p in self._due() if p.broker.slug in held]

    def _due(self) -> list[Planned]:
        today = self._today()
        out = []
        for broker in self.email_brokers():
            for kind in letters.plan(broker):
                latest = self.store.latest(broker.slug, kind, broker.email)
                if latest is None:
                    out.append(Planned(broker, kind, 1))
                elif (
                    latest.status == "done"
                    and self.cfg.resend_months > 0
                    and add_months(latest.sent_date, self.cfg.resend_months) <= today
                ):
                    out.append(Planned(broker, kind, latest.cycle + 1))
        return out

    def preview(self, planned: Planned, reference: str | None = None) -> letters.Letter:
        today = self._today()
        return letters.request_letter(
            self.templates,
            planned.broker,
            self.cfg.identity,
            kind=planned.kind,
            reference=reference or f"{today.year}-XXXXXXXX",
            today=today,
        )

    # sending ----------------------------------------------------------------------

    def send_due(self, limit: int | None = None) -> int:
        """Send what is due. Returns the number of mails sent.

        A failed login or connection stops the batch and pauses sending (5 min,
        doubling up to 6 h); a refused recipient pauses only that request. With
        a mailbox set, nothing goes out before its first check.
        """
        if self.cfg.dry_run or self._sender is None or self.cfg.smtp is None:
            return 0
        if self.cfg.imap is not None and not self.inbox_started():
            # The mailbox position is set before the first mail goes out, so bounces
            # and auto-replies to the first batch are read too.
            return 0
        self._letter_only_notice()
        sent = attempted = 0
        for planned in self.due()[:limit]:
            now = self._clock()
            if (
                self._server_block
                and self._server_block.retry_at
                and now < self._server_block.retry_at
            ):
                break
            block = self._blocked.get((planned.broker.slug, planned.kind))
            if block is not None and (block.retry_at is None or now < block.retry_at):
                continue
            if attempted:
                self._sleep(self.cfg.send_pause_seconds)
            if self._stopping():
                break
            attempted += 1
            try:
                self._send(planned)
            except NotSent as err:
                if err.server:
                    self._server_failed(err)
                    break
                self._recipient_failed(planned, err)
                continue
            except Exception as err:  # the store or something unexpected: stop for now
                _LOGGER.warning(
                    "Sending the %s request to %s stopped: %s",
                    planned.kind,
                    planned.broker.name,
                    self.cfg.redact(err),
                )
                break
            self._blocked.pop((planned.broker.slug, planned.kind), None)
            self._server_ok()
            sent += 1
        if sent:
            self._reporter.changed()
        return sent

    def send_problems(self) -> list[str]:
        """Why sending is paused, for the status page."""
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
        for (slug, kind), block in sorted(self._blocked.items()):
            name = self.brokers[slug].name if slug in self.brokers else slug
            later = (
                f"next try {block.retry_at.astimezone():%d.%m. %H:%M}"
                if block.retry_at
                else "not tried again before a restart or a broker list update"
            )
            out.append(f"{name} ({kind}) refused: {block.reason} ({later})")
        return out

    def _server_failed(self, err: NotSent) -> None:
        failures = (self._server_block.failures if self._server_block else 0) + 1
        wait = _backoff(failures, SERVER_BACKOFF)
        reason = self.cfg.redact(err)
        self._server_block = Blocked(failures, reason, self._clock() + wait)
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
        key = (planned.broker.slug, planned.kind)
        failures = (self._blocked[key].failures if key in self._blocked else 0) + 1
        reason = self.cfg.redact(err)
        retry_at = None if err.permanent else self._clock() + _backoff(failures, RECIPIENT_BACKOFF)
        self._blocked[key] = Blocked(failures, reason, retry_at)
        _LOGGER.warning(
            "%s refused the %s request: %s (%s)",
            planned.broker.name,
            planned.kind,
            reason,
            "not tried again before a restart or a broker list update"
            if retry_at is None
            else f"trying again at {retry_at.astimezone():%H:%M}",
        )
        if err.permanent:
            self._reporter.notify(
                f"refused_{planned.broker.slug}",
                f"GDPR request: {planned.broker.name} refused the mail",
                f"The mail server refused the {planned.kind} request to {planned.broker.name} "
                f"({reason}). The address may be outdated: update the broker list or write "
                "to them another way.",
            )
            self._reporter.event(
                "action_needed",
                {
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
        reference = letters.new_reference(today)
        while self.store.by_reference(reference) is not None:
            reference = letters.new_reference(today)
        letter = self.preview(planned, reference)
        message = letters.to_message(letter, self.cfg.identity, self.cfg.smtp.from_address, now)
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
            )
            try:
                self._sender.send(message)
            except NotSent:
                self.store.delete_request(request.id)
                raise
            except Exception:
                self.store.update(
                    request.id,
                    now,
                    status_note="Sending stopped with an error; it may not have gone out. "
                    "Check the sent folder and set the status by hand.",
                )
                raise
        self._copy_to_sent(message)
        _LOGGER.info(
            "Sent the %s request to %s (%s), deadline %s",
            planned.kind,
            planned.broker.name,
            reference,
            request.deadline,
        )
        self._reporter.event("sent", _event_data(request))
        return request

    def _copy_to_sent(self, message: Any) -> None:
        if self._sent_copy is None:
            return
        try:
            self._sent_copy.append_sent(message)
        except Exception as err:
            _LOGGER.warning("Could not put a copy into the sent folder: %s", self.cfg.redact(err))

    def _letter_only_notice(self) -> None:
        names = sorted(b.name for b in self.letter_only())
        if not names or self.store.get_meta(META_LETTER_NOTICE) == ",".join(names):
            return
        self.store.set_meta(META_LETTER_NOTICE, ",".join(names))
        self._reporter.notify(
            "letter_only",
            "GDPR requests: send by letter",
            "These brokers take requests only by letter, the app does not write to them: "
            + ", ".join(names)
            + ". Their postal addresses are on the app's page.",
        )
        for broker in self.letter_only():
            self._reporter.event(
                "action_needed",
                {
                    "broker": broker.name,
                    "broker_slug": broker.slug,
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
            letter = self.admonition(request)
            now = self._clock()
            message = letters.to_message(letter, self.cfg.identity, self.cfg.smtp.from_address, now)
            today = self._today()
            # Marked as sent first, like requests: a failure after the server took it
            # must not offer the button again.
            self.store.update(
                request.id,
                now,
                admonition_text=letter.body,
                admonition_sent_at=now.isoformat(timespec="seconds"),
                admonition_deadline=(today + timedelta(days=ADMONITION_DAYS)).isoformat(),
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
        self._reporter.event("admonition_sent", _event_data(request))
        self._reporter.changed()
        return self._reload(request)

    # drafts -----------------------------------------------------------------------

    def _broker_for(self, request: Request) -> Broker:
        return self.brokers.get(request.broker_slug) or Broker(
            slug=request.broker_slug, name=request.broker_name, email=request.recipient
        )

    def admonition(self, request: Request) -> letters.Letter:
        return letters.admonition_letter(
            self.templates,
            self._broker_for(request),
            self.cfg.identity,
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
            self.cfg.identity,
            kind=request.kind,
            reference=request.reference,
            sent=request.sent_date,
            admonished=sent_admonition,
            admonition_deadline=request.admonition_deadline_date,
            today=self._today(),
        )

    # deadlines --------------------------------------------------------------------

    def check_deadlines(self) -> None:
        """Reminder on the deadline day, overdue (with admonition draft) the day after."""
        today = self._today()
        now = self._clock()
        stamp = now.isoformat(timespec="seconds")
        reached: list[Request] = []
        overdue: list[Request] = []
        expired: list[Request] = []
        with self.lock:
            for request in self.store.open():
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
            self._reporter.event("deadline", _event_data(request))
        for request in overdue:
            self._reporter.event("overdue", {**_event_data(request), "status": "overdue"})
        for request in expired:
            self._reporter.event("admonition_expired", _event_data(request))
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
                "The one-month deadline ends today for: " + _names(reached) + ".",
            )
        if overdue:
            self._reporter.notify(
                "overdue",
                "GDPR requests: deadline passed",
                "No final answer within one month from: "
                + _names(overdue)
                + ". Admonition drafts are ready on the app's page.",
            )
        if expired:
            self._reporter.notify(
                "admonition_expired",
                "GDPR requests: admonition unanswered",
                "The two weeks after the admonition passed for: "
                + _names(expired)
                + ". A complaint draft is on the app's page.",
            )

    # replies ----------------------------------------------------------------------

    def check_inbox(self, reader: Any) -> int:
        """Read new mail and update matching requests. Returns the number of matches."""
        last = self.store.get_meta(META_IMAP_UID)
        validity = self.store.get_meta(META_IMAP_VALIDITY)
        domains = {b.domain for b in self.brokers.values() if b.domain}
        mails: list[IncomingMail] = reader.fetch_new(
            int(last) if last is not None else None,
            validity,
            lambda mail: (
                bool(replies.references_in(mail))
                or any(replies.domain_matches(mail.sender_domain, d) for d in domains)
                or bool(self.store.by_message_ids(mail.in_reply_to))
            ),
        )
        position = reader.last_uid
        matched = 0
        for mail in mails:
            if not mail.message_id:  # so that reading it again cannot count it twice
                mail.message_id = f"<imap-{reader.uid_validity or 0}-{mail.uid}@gdpr-requests>"
            try:
                matched += self.apply_mail(mail)
            except Exception as err:
                tries = self._apply_failures.get(mail.uid, 0) + 1
                self._apply_failures[mail.uid] = tries
                _LOGGER.debug("Applying mail %d failed", mail.uid, exc_info=True)
                if tries < APPLY_ATTEMPTS:
                    _LOGGER.warning(
                        "Mail %d could not be matched (%s); trying again at the next check",
                        mail.uid,
                        type(err).__name__,
                    )
                    position = mail.uid - 1
                    break
                _LOGGER.warning(
                    "Mail %d could not be matched %d times (%s); skipped",
                    mail.uid,
                    tries,
                    type(err).__name__,
                )
            self._apply_failures.pop(mail.uid, None)
        # Saved after the mails are applied: a crash in between reads them again.
        self.store.set_meta(META_IMAP_UID, str(position))
        self.store.set_meta(META_IMAP_VALIDITY, reader.uid_validity or None)
        if matched:
            self._reporter.changed()
        return matched

    def inbox_started(self) -> bool:
        """Whether the mailbox position is set (the first check ran)."""
        return self.store.get_meta(META_IMAP_UID) is not None

    def apply_mail(self, mail: IncomingMail) -> int:
        with self.lock:
            requests = replies.match(
                mail,
                by_reference=self.store.by_reference,
                by_message_ids=self.store.by_message_ids,
                open_requests=self.store.open(),
                broker_domain=lambda slug: (
                    self.brokers[slug].domain if slug in self.brokers else None
                ),
            )
            count = 0
            for request in requests:
                if mail.message_id and self.store.has_message(request.id, mail.message_id):
                    continue
                self._apply_reply(request, mail)
                count += 1
        return count

    def _apply_reply(self, request: Request, mail: IncomingMail) -> None:
        now = self._clock()
        verdict = replies.classify(mail, request.kind)
        self.store.add_message(
            request.id,
            direction="in",
            at=mail.date or now,
            subject=mail.subject,
            sender=mail.sender,
            message_id=mail.message_id,
            body=mail.text[:20000],
            classification=verdict.status,
        )
        values: dict[str, Any] = {"reply_at": (mail.date or now).isoformat(timespec="seconds")}
        status = request.status
        if request.status != "done":
            if verdict.status == replies.DONE:
                status = "done"
                values["closed_at"] = now.isoformat(timespec="seconds")
            elif verdict.status == replies.ACTION:
                status = "action_needed"
            elif request.status == "sent":
                status = "reply_received"
            values["status"] = status
            values["status_note"] = verdict.note
        self.store.update(request.id, now, **values)
        _LOGGER.info(
            "Reply from %s to %s (%s): %s",
            request.broker_name,
            request.kind,
            request.reference,
            verdict.note,
        )
        data = {**_event_data(request), "status": status, "note": verdict.note}
        self._reporter.event("reply", data)
        if status == "action_needed" and request.status != "action_needed":
            self._reporter.event("action_needed", {**data, "reason": "reply"})
            self._reporter.notify(
                f"request_{request.reference}",
                f"GDPR request: {request.broker_name} needs you",
                f"{request.broker_name} answered the {request.kind} request "
                f"({request.reference}): {verdict.note} Check the mail and the app's page.",
            )
        elif status == "done" and request.status != "done":
            self._reporter.event("done", data)

    # manual changes ---------------------------------------------------------------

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
            if status == "overdue" and not request.admonition_text:
                values["admonition_text"] = self.admonition(request).body
            if status in WAITING_STATUSES and request.status not in WAITING_STATUSES:
                # Back to waiting for the broker: a new month from today. After an
                # action (Art. 12(6): the broker has what it asked for), after an
                # extension, or when a done request is reopened. Otherwise the next
                # run would make it overdue again at once.
                values["deadline"] = add_months(self._today(), 1).isoformat()
                values["reminded_at"] = None
                values["overdue_at"] = None
            self.store.update(request.id, now, **values)
        if status != request.status:
            data = {**_event_data(request), "status": status}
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

    # summary ----------------------------------------------------------------------

    def summary(self) -> Summary:
        latest: dict[tuple[str, str], Request] = {}
        for request in self.store.all():
            key = (request.broker_slug, request.kind)
            if key not in latest or request.cycle > latest[key].cycle:
                latest[key] = request
        out = Summary(by_status={s: [] for s in STATUSES})
        for request in latest.values():
            label = f"{request.broker_name} ({request.kind})"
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
            names.sort()
        return out


def _names(requests: list[Request]) -> str:
    return ", ".join(sorted(f"{r.broker_name} ({r.kind})" for r in requests))


def _event_data(request: Request) -> dict[str, Any]:
    return {
        "broker": request.broker_name,
        "broker_slug": request.broker_slug,
        "kind": request.kind,
        "reference": request.reference,
        "deadline": request.deadline,
        "status": request.status,
    }
