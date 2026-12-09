"""Your own answer to a company, sent from your mail program and seen in the mailbox:
it is yours, not the company's, and a request that waited for you waits again, the
deadline resting as with Send details. Invented persons, a fake mail server."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

from broker_requests import config, todo, web
from broker_requests.directory import PACK_ADDRESS_BROKERS, Snapshot
from broker_requests.mailbox import IncomingMail
from broker_requests.store import Request
from broker_requests.tracker import OWN_ANSWER
from broker_requests.web import App
from conftest import EMAIL, ME, Clock, Rig, broker, options

COMPANY = "privacy@acme.example"
QUESTION = "Bitte teilen Sie uns zur Identifikation Ihr Geburtsdatum mit."
ANSWER = "Guten Tag, mein Geburtsdatum lautet wie folgt. Mit freundlichen Grüßen"


def rig_for(snapshot: Snapshot, clock: Clock) -> Rig:
    cfg = config.from_mapping(options(persons=[{**ME, "other_emails": ["max.alt@example.org"]}]))
    acme = broker("acme", "datenschutz@acme.example", packs=(PACK_ADDRESS_BROKERS,))
    rig = Rig(snapshot, cfg, clock, brokers=[acme])
    rig.tracker.send_due()
    return rig


def erasure(rig: Rig) -> Request:
    request = rig.store.latest("acme", "erasure", "max")
    assert request is not None
    return request


def ask(rig: Rig) -> Request:
    request = erasure(rig)
    rig.tracker.apply_mail(
        IncomingMail(
            uid=1,
            subject=f"AW: Antrag auf Löschung (Mein Zeichen: {request.reference})",
            sender=f"ACME <{COMPANY}>",
            message_id=f"<question-{request.reference}@acme.example>",
            in_reply_to=(request.message_id or "",),
            date=rig.clock.now,
            text=QUESTION,
        )
    )
    asked = rig.store.by_reference(request.reference)
    assert asked is not None and asked.status == "action_needed"
    return asked


def answer(
    rig: Rig,
    request: Request,
    *,
    sender: str = f"Max Mustermann <{EMAIL}>",
    sent: datetime | None = None,
    threaded: bool = True,
    text: str = ANSWER,
) -> int:
    """Your reply from your mail program, as the mailbox shows it (a copy to yourself).
    It quotes the company's question, as replies do."""
    return rig.tracker.apply_mail(
        IncomingMail(
            uid=2,
            subject=(
                f"Re: AW: Antrag auf Löschung (Mein Zeichen: {request.reference})"
                if threaded
                else "Meine Daten"
            ),
            sender=sender,
            message_id=f"<mine-{request.reference}@example.org>",
            in_reply_to=(f"<question-{request.reference}@acme.example>",) if threaded else (),
            date=sent or rig.clock.now,
            text=f"{text}\n\n> {QUESTION}",
        )
    )


def test_your_answer_is_yours_and_the_request_waits_again(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    clock.advance(days=2)
    request = ask(rig)  # the question on day 2
    clock.advance(days=4)
    events = len(rig.reporter.events)
    assert answer(rig, request) == 1
    after = rig.store.by_reference(request.reference)
    assert after is not None and after.status == "sent"
    assert after.deadline_date == request.deadline_date + timedelta(days=4)
    assert after.status_note is not None
    assert after.status_note.startswith(f"Your answer of {clock.today():%d.%m.%Y}")
    assert "4 days added" in after.status_note
    mine = rig.store.messages(request.id)[-1]
    assert (mine.direction, mine.classification) == ("out", OWN_ANSWER)
    assert "reply" not in [kind for kind, _ in rig.reporter.events[events:]]  # not the company's
    assert rig.reporter.dismissed == [f"request_{request.reference}"]
    assert not any(request.reference in s.description for s in todo.tracker_steps(rig.tracker))
    assert len(rig.sender.sent) == 2  # the app sent nothing itself
    page = web.render_request(
        App(tracker=rig.tracker, snapshot=lambda: snapshot, update_directory=list),
        "",
        request.reference,
    )
    assert page is not None and "Your answer (from your mail program)" in page


def test_an_answer_from_another_address_of_yours_counts_too(
    snapshot: Snapshot, clock: Clock
) -> None:
    rig = rig_for(snapshot, clock)
    request = ask(rig)
    answer(rig, request, sender="max.alt@example.org")
    after = rig.store.by_reference(request.reference)
    assert after is not None and after.status == "sent"


def test_the_company_answers_in_your_thread(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    request = ask(rig)
    answer(rig, request)
    rig.tracker.apply_mail(
        IncomingMail(
            uid=3,
            subject="Re: Meine Daten",  # no reference: only the thread tells
            sender=COMPANY,
            message_id="<deleted@acme.example>",
            in_reply_to=(f"<mine-{request.reference}@example.org>",),
            text="Wir haben Ihre Daten gelöscht.",
        )
    )
    done = rig.store.by_reference(request.reference)
    assert done is not None and done.status == "done"


def test_only_an_answer_in_the_thread_counts(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    request = ask(rig)
    assert answer(rig, request, threaded=False) == 0
    after = rig.store.by_reference(request.reference)
    assert after is not None and after.status == "action_needed"


def test_the_apps_own_mail_in_the_mailbox_is_no_answer(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    request = erasure(rig)
    echoed = rig.sender.sent[0]
    assert echoed["Message-ID"] == request.message_id
    stored = rig.store.messages(request.id)
    count = rig.tracker.apply_mail(
        IncomingMail(
            uid=5,
            subject=str(echoed["Subject"]),
            sender=str(echoed["From"]),
            message_id=request.message_id,
            text="copy",
        )
    )
    assert count == 0
    assert rig.store.messages(request.id) == stored


def test_an_answer_to_a_plain_reply_keeps_the_deadline(snapshot: Snapshot, clock: Clock) -> None:
    """The company only replied ("Reply received"): your answer makes the request wait
    for it again, but the deadline does not rest; it asked for nothing (as with Send
    details)."""
    rig = rig_for(snapshot, clock)
    request = erasure(rig)
    clock.advance(days=1)
    rig.tracker.apply_mail(
        IncomingMail(
            uid=1,
            subject=f"AW: Antrag (Mein Zeichen: {request.reference})",
            sender=COMPANY,
            message_id="<reply@acme.example>",
            in_reply_to=(request.message_id or "",),
            date=clock.now,
            text="Wir bearbeiten Ihr Anliegen und melden uns.",
        )
    )
    replied = rig.store.by_reference(request.reference)
    assert replied is not None and replied.status == "reply_received"
    clock.advance(days=12)
    answer(rig, replied, text="Danke.")
    after = rig.store.by_reference(request.reference)
    assert after is not None and after.status == "sent"
    assert after.deadline_date == request.deadline_date
    assert after.status_note is not None
    assert "asked for nothing" in after.status_note


def test_an_answer_to_a_closed_request_changes_nothing(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    request = ask(rig)
    rig.tracker.set_status(request.reference, "done", "Deleted")
    answer(rig, request)
    after = rig.store.by_reference(request.reference)
    assert after is not None
    assert (after.status, after.status_note) == ("done", "Deleted")
    assert after.deadline_date == request.deadline_date
    assert rig.store.messages(request.id)[-1].classification == OWN_ANSWER


def test_forwards_and_away_notices_are_no_answers(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    request = ask(rig)
    stored = rig.store.messages(request.id)
    forward = IncomingMail(
        uid=7,
        subject=f"WG: AW: Antrag auf Löschung (Mein Zeichen: {request.reference})",
        sender=EMAIL,
        message_id="<fwd@example.org>",
        text=f"---------- Weitergeleitete Nachricht ----------\n{QUESTION}",
    )
    assert rig.tracker.apply_own_mail(forward) == 0  # sent on to someone else
    away = IncomingMail(
        uid=8,
        subject=f"Abwesend: AW: Antrag (Mein Zeichen: {request.reference})",
        sender=EMAIL,
        message_id="<away@example.org>",
        in_reply_to=(f"<question-{request.reference}@acme.example>",),
        auto_submitted=True,
        text="Ich bin bis Montag nicht erreichbar.",
    )
    assert rig.tracker.apply_mail(away) == 0
    assert rig.store.messages(request.id) == stored
    after = rig.store.by_reference(request.reference)
    assert after is not None and after.status == "action_needed"


def test_an_answer_seen_late_counts_on_its_own_day(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    clock.advance(days=5)
    request = ask(rig)  # day 5
    written = clock.now + timedelta(days=5)  # you answered on day 10 ...
    clock.advance(days=35)  # ... and the app sees it on day 40, past the deadline
    answer(rig, request, sent=written)
    after = rig.store.by_reference(request.reference)
    assert after is not None
    assert after.deadline_date == request.deadline_date + timedelta(days=5)
    assert after.status == "overdue" and after.admonition_text
    assert after.status_note is not None and "passed on" in after.status_note


def test_answers_kept_as_the_companys_before_become_yours(snapshot: Snapshot, clock: Clock) -> None:
    """Before 0.13.0 your answer was read as the company's reply (it quotes the
    question, so it said "Needs ID/action" again). The next check turns it into yours."""
    rig = rig_for(snapshot, clock)
    clock.advance(days=1)
    request = ask(rig)
    clock.advance(days=3)
    rig.store.add_message(
        request.id,
        direction="in",
        at=clock.now,
        subject="Re: AW: Antrag",
        sender=f"Max Mustermann <{EMAIL}>",
        message_id="<old-answer@example.org>",
        body=ANSWER,
        classification="action_needed",
    )
    rig.tracker.check_deadlines()
    after = rig.store.by_reference(request.reference)
    assert after is not None and after.status == "sent"
    assert after.deadline_date == request.deadline_date + timedelta(days=3)
    last = rig.store.messages(request.id)[-1]
    assert (last.direction, last.classification) == ("out", OWN_ANSWER)
    assert rig.reporter.dismissed == [f"request_{request.reference}"]
    rig.tracker.check_deadlines()  # once only
    assert rig.reporter.dismissed == [f"request_{request.reference}"]


def test_a_company_mail_after_your_old_answer_keeps_its_status(
    snapshot: Snapshot, clock: Clock
) -> None:
    rig = rig_for(snapshot, clock)
    request = erasure(rig)
    rig.store.add_message(
        request.id,
        direction="in",
        at=clock.now,
        subject="Re: Antrag",
        sender=EMAIL,
        message_id="<old-answer@example.org>",
        body=ANSWER,
        classification="reply_received",
    )
    ask(rig)  # the company wrote after it
    rig.tracker.check_deadlines()
    after = rig.store.by_reference(request.reference)
    assert after is not None and after.status == "action_needed"
    kinds = [(m.direction, m.classification) for m in rig.store.messages(request.id)]
    assert ("out", OWN_ANSWER) in kinds


def test_old_forwards_stay_the_companys_and_adopting_runs_once(
    snapshot: Snapshot, clock: Clock
) -> None:
    rig = rig_for(snapshot, clock)
    request = ask(rig)
    forward_row = rig.store.add_message(
        request.id,
        direction="in",
        at=clock.now,
        subject=f"WG: AW: Antrag (Mein Zeichen: {request.reference})",
        sender=f"Max Mustermann <{EMAIL}>",
        message_id="<fwd@example.org>",
        body=QUESTION,
        classification="action_needed",
    )
    calls = []
    scan = rig.store.incoming_senders

    def counted():  # type: ignore[no-untyped-def]
        calls.append(1)
        return scan()

    rig.store.incoming_senders = counted  # type: ignore[method-assign]
    rig.tracker.check_deadlines()
    rig.tracker.check_deadlines()
    assert len(calls) == 1  # once for these addresses
    kept = next(m for m in rig.store.messages(request.id) if m.id == forward_row)
    assert (kept.direction, kept.classification) == ("in", "action_needed")
    after = rig.store.by_reference(request.reference)
    assert after is not None and after.status == "action_needed"


def test_adopting_compares_times_across_zones(snapshot: Snapshot, clock: Clock) -> None:
    """Your old answer at 15:30+01:00 (14:30 UTC) came before the question at 15:00 UTC."""
    rig = rig_for(snapshot, clock)
    request = erasure(rig)
    rig.store.add_message(
        request.id,
        direction="in",
        at=datetime(2026, 12, 8, 15, 30, tzinfo=timezone(timedelta(hours=1))),
        subject="Re: Antrag",
        sender=EMAIL,
        message_id="<early@example.org>",
        body=ANSWER,
        classification="reply_received",
    )
    rig.store.add_message(
        request.id,
        direction="in",
        at=datetime(2026, 12, 8, 15, 0, tzinfo=UTC),
        subject="AW: Antrag",
        sender=COMPANY,
        message_id="<later@acme.example>",
        body=QUESTION,
        classification="action_needed",
    )
    rig.tracker.set_status(request.reference, "action_needed", "asks")
    rig.tracker.check_deadlines()
    after = rig.store.by_reference(request.reference)
    assert after is not None and after.status == "action_needed"


def test_a_request_only_your_mail_set_goes_back_to_sent(snapshot: Snapshot, clock: Clock) -> None:
    """Before 0.13.0 a copy to yourself could set "Needs ID/action" with no company mail
    at all: then it waited for nobody."""
    rig = rig_for(snapshot, clock)
    request = erasure(rig)
    rig.store.add_message(
        request.id,
        direction="in",
        at=clock.now,
        subject="Re: Antrag",
        sender=EMAIL,
        message_id="<cc@example.org>",
        body=QUESTION,
        classification="action_needed",
    )
    rig.tracker.set_status(request.reference, "action_needed", "asks")
    rig.tracker.check_deadlines()
    after = rig.store.by_reference(request.reference)
    assert after is not None and after.status == "sent"
    assert after.deadline_date == request.deadline_date
