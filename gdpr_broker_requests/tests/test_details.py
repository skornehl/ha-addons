"""Send details: answer a company's question for details to identify the person,
in its thread, with only what you tick. Invented persons, a fake mail server."""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from email.message import EmailMessage
from typing import Any

import pytest

from broker_requests import config, letters, todo, web
from broker_requests.directory import PACK_ADDRESS_BROKERS, Snapshot
from broker_requests.mailbox import IncomingMail
from broker_requests.store import Request
from broker_requests.web import App
from conftest import BIRTH, CHILD, CHILD_BIRTH, EMAIL, ME, Clock, Rig, broker, options

PHONE = "+49 30 1234567"
OTHER = "max.alt@example.org"
QUESTION = "Bitte teilen Sie uns zur Identifikation Ihr Geburtsdatum mit."
COMPANY = "privacy@acme.example"
FIRST = 4  # the requests: erasure and objection for both persons


def rig_for(snapshot: Snapshot, clock: Clock, **overrides: Any) -> Rig:
    persons = overrides.pop(
        "persons",
        [
            {**ME, "phone": PHONE, "other_emails": [OTHER]},
            {**CHILD, "address_brokers": True},
        ],
    )
    cfg = config.from_mapping(options(persons=persons, **overrides))
    acme = broker("acme", "datenschutz@acme.example", packs=(PACK_ADDRESS_BROKERS,))
    rig = Rig(snapshot, cfg, clock, brokers=[acme])
    rig.tracker.send_due()
    return rig


def ask(
    rig: Rig,
    person: str = "max",
    text: str = QUESTION,
    sender: str = f"ACME <{COMPANY}>",
    *,
    subject: str = "AW: Antrag auf Löschung (Mein Zeichen: {reference})",
    sent: datetime | None = None,
    message_id: str = "<question-{reference}@acme.example>",
) -> Request:
    """The company answers the erasure request with a question."""
    request = rig.store.latest("acme", "erasure", person)
    assert request is not None
    rig.tracker.apply_mail(
        IncomingMail(
            uid=len(rig.store.messages(request.id)) + 1,
            subject=subject.format(reference=request.reference),
            sender=sender,
            message_id=message_id.format(reference=request.reference),
            in_reply_to=(request.message_id,) if request.message_id else (),
            date=sent or rig.clock.now,
            text=text,
        )
    )
    found = rig.store.by_reference(request.reference)
    assert found is not None
    return found


def digest_of(rig: Rig, request: Request, letter: letters.Letter) -> str:
    return rig.tracker.details_digest(request.reference, letter)


def sent_last(rig: Rig) -> EmailMessage:
    return rig.sender.sent[-1]


def body_of(message: EmailMessage) -> str:
    part = message.get_body(("plain",))
    assert part is not None
    return str(part.get_content())


def app_for(rig: Rig, snapshot: Snapshot) -> App:
    return App(tracker=rig.tracker, snapshot=lambda: snapshot, update_directory=list)


# the mail ---------------------------------------------------------------------------


def test_the_answer_has_only_the_ticked_details(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    request = ask(rig)
    letter = rig.tracker.details_letter(request.reference, {"birth_date", "phone"}, "")
    assert letter.to == COMPANY
    assert letter.subject == f"AW: Antrag auf Löschung (Mein Zeichen: {request.reference})"
    born = date.fromisoformat(BIRTH)
    assert f"Geburtsdatum: {born:%d.%m.%Y}" in letter.body
    assert f"Telefonnummer: {PHONE}" in letter.body
    assert letters.DETAILS_INTRO in letter.body
    for other in (OTHER, ME["address"], "Anschrift", "Art. 17", "Antrag"):
        assert other not in letter.body
    assert letter.body.startswith(f"Mein Zeichen: {request.reference}\nDatum: 07.12.2026\n")
    assert letter.body.endswith("Mit freundlichen Grüßen\nMax Mustermann\n")
    with_text = rig.tracker.details_letter(
        request.reference, set(), "Sie haben mich unter max.alt@example.org angeschrieben."
    )
    assert "Sie haben mich unter max.alt@example.org angeschrieben." in with_text.body
    assert "Geburtsdatum" not in with_text.body


def test_sending_it_answers_in_the_thread(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    request = ask(rig)
    assert request.status == "action_needed"
    preview = rig.tracker.details_letter(request.reference, {"birth_date"}, "")
    before = len(rig.sender.sent)
    done = rig.tracker.send_details(
        request.reference, {"birth_date"}, "", digest_of(rig, request, preview)
    )
    assert len(rig.sender.sent) == before + 1
    message = sent_last(rig)
    assert message["To"] == COMPANY
    assert message["Subject"] == preview.subject
    assert body_of(message) == preview.body
    question = f"<question-{request.reference}@acme.example>"
    assert message["In-Reply-To"] == question
    assert str(message["References"]).split() == [request.message_id, question]
    out = rig.store.messages(request.id)[-1]
    assert (out.direction, out.classification, out.body) == ("out", "details", preview.body)
    assert out.message_id == message["Message-ID"]
    assert done.status == "sent"
    assert done.status_note is not None and "Details sent on 07.12.2026 (birth date)" in (
        done.status_note
    )
    assert ("details_sent", "max") in [(k, d.get("person")) for k, d in rig.reporter.events]
    (event,) = [d for k, d in rig.reporter.events if k == "details_sent"]
    assert event["details"] == ["birth_date"]
    asked = [key for key, _title, _text in rig.reporter.notifications]
    assert f"request_{request.reference}" in asked  # "needs you" came with the question
    assert rig.reporter.dismissed == [f"request_{request.reference}"]  # and is taken back
    assert not any(request.reference in s.description for s in todo.tracker_steps(rig.tracker))


def test_the_next_reply_counts_as_usual(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    request = ask(rig)
    preview = rig.tracker.details_letter(request.reference, {"birth_date"}, "")
    rig.tracker.send_details(
        request.reference, {"birth_date"}, "", digest_of(rig, request, preview)
    )
    rig.tracker.apply_mail(
        IncomingMail(
            uid=9,
            subject=f"AW: AW: Antrag (Mein Zeichen: {request.reference})",
            sender=COMPANY,
            message_id="<deleted@acme.example>",
            text="Wir haben Ihre Daten gelöscht.",
        )
    )
    final = rig.store.by_reference(request.reference)
    assert final is not None and final.status == "done"


# the deadline -----------------------------------------------------------------------


def test_the_deadline_rests_while_the_company_waits(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    first = rig.store.latest("acme", "erasure", "max")
    assert first is not None
    deadline = first.deadline_date
    clock.advance(days=3)
    request = ask(rig)  # the question on day 3
    clock.advance(days=5)  # you answer five days later
    preview = rig.tracker.details_letter(request.reference, {"phone"}, "")
    done = rig.tracker.send_details(
        request.reference, {"phone"}, "", digest_of(rig, request, preview)
    )
    assert done.deadline_date == deadline + timedelta(days=5)
    assert done.status_note is not None and "5 days added" in done.status_note


def test_an_answer_the_same_day_keeps_the_deadline(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    request = ask(rig)
    preview = rig.tracker.details_letter(request.reference, {"phone"}, "")
    done = rig.tracker.send_details(
        request.reference, {"phone"}, "", digest_of(rig, request, preview)
    )
    assert done.deadline_date == request.deadline_date
    assert done.status_note is not None and "0 days added" in done.status_note


def test_one_day_is_one_day(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    request = ask(rig)
    clock.advance(days=1)
    preview = rig.tracker.details_letter(request.reference, {"phone"}, "")
    done = rig.tracker.send_details(
        request.reference, {"phone"}, "", digest_of(rig, request, preview)
    )
    assert done.status_note is not None and "1 day added" in done.status_note


def send(rig: Rig, request: Request, chosen: set[str]) -> Request:
    preview = rig.tracker.details_letter(request.reference, chosen, "")
    return rig.tracker.send_details(request.reference, chosen, "", digest_of(rig, request, preview))


def test_a_second_answer_to_the_same_question_adds_no_rest(
    snapshot: Snapshot, clock: Clock
) -> None:
    rig = rig_for(snapshot, clock)
    clock.advance(days=3)
    request = ask(rig)
    clock.advance(days=5)
    first = send(rig, request, {"phone"})
    assert first.deadline_date == request.deadline_date + timedelta(days=5)
    clock.advance(days=4)  # you add the birth date, nobody asked again
    second = send(rig, first, {"birth_date"})
    assert second.deadline_date == first.deadline_date
    assert second.status == "sent"
    assert second.status_note is not None and "did not wait for you" in second.status_note
    assert len(rig.sender.sent) == FIRST + 2


def test_no_rest_when_the_company_asked_nothing(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    clock.advance(days=1)
    request = ask(rig, text="Vielen Dank, wir haben Ihre Nachricht erhalten.")
    assert request.status == "reply_received"
    clock.advance(days=25)
    done = send(rig, request, {"phone"})
    assert done.deadline_date == request.deadline_date
    assert done.status == "reply_received"
    assert rig.reporter.dismissed == []


def test_a_back_dated_question_rests_from_the_request_at_most(
    snapshot: Snapshot, clock: Clock
) -> None:
    rig = rig_for(snapshot, clock)
    request = ask(rig, sent=datetime(2020, 1, 1, 9, 0, tzinfo=clock.now.tzinfo))
    clock.advance(days=5)
    done = send(rig, request, {"phone"})
    assert done.deadline_date == request.deadline_date + timedelta(days=5)  # not 2500 days


def test_a_question_after_the_deadline_does_not_rest(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    first = rig.store.latest("acme", "erasure", "max")
    assert first is not None
    clock.set_day(first.deadline_date + timedelta(days=1))
    rig.tracker.check_deadlines()
    rig.tracker.send_admonition(first.reference)
    admonished = rig.store.by_reference(first.reference)
    assert admonished is not None and admonished.admonition_sent_at
    clock.advance(days=2)
    request = ask(rig)  # only now it asks who you are
    assert request.status == "action_needed"
    clock.advance(days=3)
    done = send(rig, request, {"birth_date"})
    assert done.status == "overdue"
    assert done.deadline_date == first.deadline_date
    assert done.admonition_sent_at == admonished.admonition_sent_at
    assert done.admonition_deadline == admonished.admonition_deadline
    assert done.status_note is not None and "does not rest" in done.status_note
    rig.tracker.check_deadlines()
    kept = rig.store.by_reference(first.reference)
    assert kept is not None and kept.admonition_sent_at == admonished.admonition_sent_at
    assert kept.status == "overdue"
    assert rig.reporter.dismissed == [f"request_{first.reference}"]
    app = app_for(rig, snapshot)
    web.handle_action(
        app, {"action": "details_preview", "ref": request.reference, "give_phone": "1"}
    )
    letter = rig.tracker.details_letter(request.reference, {"phone"}, "")
    web.handle_action(
        app,
        {
            "action": "details_send",
            "ref": request.reference,
            "digest": digest_of(rig, request, letter),
        },
    )
    assert any("the request is overdue" in m for m in app.pop_flash())


def test_a_late_question_before_the_check_makes_it_overdue(
    snapshot: Snapshot, clock: Clock
) -> None:
    rig = rig_for(snapshot, clock)
    first = rig.store.latest("acme", "erasure", "max")
    assert first is not None
    clock.set_day(first.deadline_date + timedelta(days=2))
    request = ask(rig)  # the mailbox check comes before the deadline check
    assert request.status == "action_needed" and request.overdue_at is None
    done = send(rig, request, {"birth_date"})
    assert done.status == "overdue" and done.overdue_at and done.admonition_text
    assert ("overdue", first.reference) in [(k, d.get("reference")) for k, d in rig.reporter.events]
    assert "overdue" in [key for key, _title, _text in rig.reporter.notifications]


def test_an_overdue_request_you_answer_stays_overdue(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    clock.advance(days=20)
    request = ask(rig)
    clock.advance(days=20)  # past the first deadline
    rig.tracker.set_status(request.reference, "overdue")
    done = send(rig, request, {"birth_date"})
    assert done.status == "overdue" and done.admonition_text
    assert done.deadline_date == request.deadline_date


# what goes out ------------------------------------------------------------------------


def test_nothing_goes_out_unticked(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    request = ask(rig)
    with pytest.raises(ValueError, match="choose a detail or write a text"):
        rig.tracker.details_letter(request.reference, set(), "  ")
    with pytest.raises(ValueError, match="unknown details: name"):
        rig.tracker.details_letter(request.reference, {"name"}, "")
    with pytest.raises(ValueError, match="longer than 2000"):
        rig.tracker.details_letter(request.reference, set(), "x" * 2001)
    assert len(rig.sender.sent) == FIRST


def test_a_childs_request_only_gets_the_childs_details(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    request = ask(rig, "kind1")
    values = rig.tracker.detail_values(request)
    assert values["birth_date"] == f"{date.fromisoformat(CHILD_BIRTH):%d.%m.%Y}"
    assert values["phone"] == "" and values["other_emails"] == ""
    with pytest.raises(ValueError, match="not in the options of kind1: phone number"):
        rig.tracker.details_letter(request.reference, {"phone"}, "")
    letter = rig.tracker.details_letter(request.reference, {"birth_date"}, "")
    assert f"Geburtsdatum: {date.fromisoformat(CHILD_BIRTH):%d.%m.%Y}" in letter.body
    assert f"{date.fromisoformat(BIRTH):%d.%m.%Y}" not in letter.body
    assert PHONE not in letter.body and OTHER not in letter.body
    assert "im Namen von Erika Mustermann" in letter.body  # who writes for whom
    assert "(gesetzliche Vertretung von Erika Mustermann)" in letter.body


def test_the_mail_you_saw_is_the_mail_that_goes_out(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    request = ask(rig)
    preview = rig.tracker.details_letter(request.reference, {"phone"}, "")
    with pytest.raises(ValueError, match="changed since you looked at it"):
        rig.tracker.send_details(request.reference, {"phone", "birth_date"}, "", "x")
    with pytest.raises(ValueError, match="changed since you looked at it"):
        rig.tracker.send_details(
            request.reference, {"birth_date"}, "", digest_of(rig, request, preview)
        )
    # the options changed meanwhile
    rig.tracker.cfg = config.from_mapping(
        options(persons=[{**ME, "phone": "+49 30 7654321"}, {**CHILD, "address_brokers": True}])
    )
    with pytest.raises(ValueError, match="changed since you looked at it"):
        rig.tracker.send_details(request.reference, {"phone"}, "", digest_of(rig, request, preview))
    assert len(rig.sender.sent) == FIRST
    assert rig.store.by_reference(request.reference).status == "action_needed"  # type: ignore[union-attr]


@pytest.mark.parametrize(
    ("overrides", "problem"),
    [
        ({"mode": "dry_run"}, "dry run: nothing is sent"),
    ],
)
def test_when_it_cannot_go_out(
    snapshot: Snapshot, clock: Clock, overrides: dict[str, Any], problem: str
) -> None:
    rig = rig_for(snapshot, clock)
    request = ask(rig)
    rig.tracker.cfg = config.from_mapping(
        options(persons=[{**ME, "phone": PHONE}, {**CHILD, "address_brokers": True}], **overrides)
    )
    assert rig.tracker.details_blocker(request) == problem


def test_no_answer_without_a_question_or_for_a_closed_request(
    snapshot: Snapshot, clock: Clock
) -> None:
    rig = rig_for(snapshot, clock)
    request = rig.store.latest("acme", "erasure", "max")
    assert request is not None
    assert rig.tracker.details_blocker(request) == "ACME Adress GmbH has not answered yet"
    asked = ask(rig)
    rig.tracker.pause("acme")
    assert "paused" in (rig.tracker.details_blocker(asked) or "")
    rig.tracker.resume("acme")
    rig.tracker.set_status(asked.reference, "done")
    closed = rig.store.by_reference(asked.reference)
    assert closed is not None
    assert rig.tracker.details_blocker(closed) == "the request is closed"
    with pytest.raises(ValueError, match="closed"):
        rig.tracker.details_letter(asked.reference, {"phone"}, "")


def test_a_bounce_is_no_question(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    request = rig.store.latest("acme", "erasure", "max")
    assert request is not None

    def bounce(uid: int) -> None:
        rig.tracker.apply_mail(
            IncomingMail(
                uid=uid,
                subject="Undelivered Mail Returned to Sender",
                sender="MAILER-DAEMON@mail.example",
                message_id=f"<bounce-{uid}@mail.example>",
                in_reply_to=(request.message_id,) if request.message_id else (),
                date=clock.now,
                text=f"Status: 5.1.1\nThe mail to datenschutz@acme.example ({request.reference})"
                " could not be delivered.",
                bounce=True,
            )
        )

    bounce(20)
    bounced = rig.store.by_reference(request.reference)
    assert bounced is not None and bounced.status == "action_needed"
    assert rig.tracker.details_blocker(bounced) == "ACME Adress GmbH has not answered yet"
    asked = ask(rig)
    assert rig.tracker.company_mail(asked).sender == f"ACME <{COMPANY}>"  # type: ignore[union-attr]
    bounce(21)  # e.g. an admonition bounced after the question
    again = rig.store.by_reference(request.reference)
    assert again is not None
    assert rig.tracker.details_blocker(again) == (
        "the last mail bounced: nobody would read the answer"
    )


def test_a_newer_company_mail_needs_a_new_look(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    request = ask(rig)
    preview = rig.tracker.details_letter(request.reference, {"phone"}, "")
    seen = digest_of(rig, request, preview)
    ask(rig, message_id="<second-{reference}@acme.example>")  # same sender and subject
    assert rig.tracker.details_letter(request.reference, {"phone"}, "") == preview
    with pytest.raises(ValueError, match="changed since you looked at it"):
        rig.tracker.send_details(request.reference, {"phone"}, "", seen)
    assert len(rig.sender.sent) == FIRST


def test_more_reasons_it_cannot_go_out(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    request = ask(rig)
    child = ask(rig, "kind1")
    rig.store.update(request.id, clock.now, pending=1)
    pending = rig.store.by_reference(request.reference)
    assert pending is not None
    assert rig.tracker.details_blocker(pending) == (
        "the request is still on its way to the mail server"
    )
    rig.tracker.cfg = config.from_mapping(options(persons=[{**ME, "phone": PHONE}]))
    assert rig.tracker.details_blocker(child) == "person kind1 is no longer in the options"
    with pytest.raises(ValueError, match="no longer in the options"):
        rig.tracker.details_letter(child.reference, {"birth_date"}, "")


def test_a_refused_mail_changes_nothing(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    request = ask(rig)
    preview = rig.tracker.details_letter(request.reference, {"phone"}, "")
    rig.sender.fail_for = {COMPANY}
    messages = len(rig.store.messages(request.id))
    with pytest.raises(ValueError, match="the mail server did not take it"):
        rig.tracker.send_details(request.reference, {"phone"}, "", digest_of(rig, request, preview))
    after = rig.store.by_reference(request.reference)
    assert after is not None and after.status == "action_needed"
    assert len(rig.store.messages(request.id)) == messages
    assert rig.reporter.dismissed == []


def test_a_lost_confirmation_counts_as_sent(
    snapshot: Snapshot, clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    rig = rig_for(snapshot, clock)
    request = ask(rig)
    preview = rig.tracker.details_letter(request.reference, {"phone"}, "")
    rig.sender.maybe = True
    done = rig.tracker.send_details(
        request.reference, {"phone"}, "", digest_of(rig, request, preview)
    )
    assert done.status == "sent" and done.deadline_date == request.deadline_date
    assert rig.store.messages(request.id)[-1].classification == "details"
    assert "most likely went out" in caplog.text


def test_it_is_stored_before_it_goes_out(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    request = ask(rig)
    preview = rig.tracker.details_letter(request.reference, {"phone"}, "")
    rig.sender.error = RuntimeError("the store broke after the server took it")
    with pytest.raises(RuntimeError):
        rig.tracker.send_details(request.reference, {"phone"}, "", digest_of(rig, request, preview))
    kept = rig.store.by_reference(request.reference)
    assert kept is not None and kept.status == "sent"  # never offered as unsent again
    assert rig.store.messages(request.id)[-1].classification == "details"


@pytest.mark.parametrize(
    "sender",
    [
        "noreply@acme.example",
        "ACME <no-reply@acme.example>",
        "no_reply@acme.example",
        "DoNotReply@acme.example",
        "",
    ],
)
def test_who_the_answer_goes_to(snapshot: Snapshot, clock: Clock, sender: str) -> None:
    rig = rig_for(snapshot, clock)
    request = ask(rig, sender=sender)
    letter = rig.tracker.details_letter(request.reference, {"phone"}, "")
    assert letter.to == "datenschutz@acme.example"  # the request's own address


@pytest.mark.parametrize(
    ("subject", "expected"),
    [
        ("Ihre Anfrage", "Re: Ihre Anfrage (Mein Zeichen: 2026-ABCDEFGH)"),
        ("AW: Antrag (Mein Zeichen: 2026-ABCDEFGH)", "AW: Antrag (Mein Zeichen: 2026-ABCDEFGH)"),
        ("RE:  Ticket  42", "RE: Ticket 42 (Mein Zeichen: 2026-ABCDEFGH)"),
        (None, "Re: (Mein Zeichen: 2026-ABCDEFGH)"),
    ],
)
def test_the_subject(subject: str | None, expected: str) -> None:
    assert letters.reply_subject(subject, "2026-ABCDEFGH") == expected


# privacy ------------------------------------------------------------------------------


def test_the_log_names_no_value(
    snapshot: Snapshot, clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    rig = rig_for(snapshot, clock)
    request = ask(rig)
    chosen = {"birth_date", "phone", "other_emails", "address"}
    preview = rig.tracker.details_letter(request.reference, chosen, "")
    rig.tracker.send_details(request.reference, chosen, "", digest_of(rig, request, preview))
    born = date.fromisoformat(BIRTH)
    for value in (PHONE, OTHER, ME["address"], f"{born:%d.%m.%Y}", BIRTH, "Mustermann"):
        assert value not in caplog.text
    assert "Sent details to ACME Adress GmbH" in caplog.text
    event = next(d for k, d in rig.reporter.events if k == "details_sent")
    assert PHONE not in str(event) and f"{born:%d.%m.%Y}" not in str(event)


def test_the_phone_option() -> None:
    cfg = config.from_mapping(options(persons=[{**ME, "phone": PHONE}]))
    assert cfg.persons[0].phone == PHONE
    assert cfg.redact(f"call {PHONE}") == "call <phone>"
    assert config.from_mapping(options()).persons[0].phone == ""
    with pytest.raises(config.ConfigError) as err:
        config.from_mapping(options(persons=[{**ME, "phone": "call me 0301"}]))
    assert "phone must be a phone number" in str(err.value)
    assert "call me" not in str(err.value)


# the page ---------------------------------------------------------------------------


def test_the_page_ticks_previews_and_sends(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    app = app_for(rig, snapshot)
    first = rig.store.latest("acme", "erasure", "max")
    assert first is not None
    page = web.render_request(app, "/base", first.reference)
    assert page is not None and "Send details" not in page  # no answer yet
    request = ask(rig)
    page = web.render_request(app, "/base", request.reference)
    assert page is not None and "<h2>Send details</h2>" in page
    assert 'name="give_phone" value=1' in page and PHONE in page
    assert "checked" not in page.split("<h2>Send details</h2>")[1].split("</form>")[0]
    assert "Previous addresses: not in the options" not in page  # ME has one
    form = {"action": "details_preview", "ref": request.reference, "give_phone": "1"}
    assert web.handle_action(app, form) == request.reference
    assert len(rig.sender.sent) == FIRST  # nothing sent yet
    page = web.render_request(app, "/base", request.reference)
    assert page is not None
    preview = rig.tracker.details_letter(request.reference, {"phone"}, "")
    assert f"To <code>{COMPANY}</code>" in page
    assert "<button>Send this mail</button>" in page
    assert f'name="digest" value="{digest_of(rig, request, preview)}"' in page
    send = {
        "action": "details_send",
        "ref": request.reference,
        "digest": digest_of(rig, request, preview),
    }
    web.handle_action(app, send)
    assert len(rig.sender.sent) == FIRST + 1
    assert app.details_draft(request.reference) is None
    assert any(m.startswith("Details sent.") for m in app.pop_flash())
    with pytest.raises(ValueError, match="nothing prepared"):
        web.handle_action(app, send)


def test_a_second_click_sends_nothing(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    request = ask(rig)
    app = app_for(rig, snapshot)
    web.handle_action(
        app, {"action": "details_preview", "ref": request.reference, "give_phone": "1"}
    )
    preview = rig.tracker.details_letter(request.reference, {"phone"}, "")
    form = {
        "action": "details_send",
        "ref": request.reference,
        "digest": digest_of(rig, request, preview),
    }
    during: list[object] = []
    send_mail = rig.sender.send

    def slow_server(message: EmailMessage) -> None:
        # a second click while the server still works finds nothing to send
        with pytest.raises(ValueError, match="nothing prepared"):
            web.handle_action(app, form)
        during.append(rig.store.messages(request.id)[-1].classification)
        send_mail(message)

    rig.sender.send = slow_server  # type: ignore[method-assign]
    web.handle_action(app, form)
    assert during == ["details"]  # stored before it went out
    assert len(rig.sender.sent) == FIRST + 1


def test_a_refused_mail_keeps_your_ticks(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    request = ask(rig)
    app = app_for(rig, snapshot)
    web.handle_action(
        app, {"action": "details_preview", "ref": request.reference, "give_phone": "1"}
    )
    preview = rig.tracker.details_letter(request.reference, {"phone"}, "")
    form = {
        "action": "details_send",
        "ref": request.reference,
        "digest": digest_of(rig, request, preview),
    }
    rig.sender.fail_for = {COMPANY}
    with pytest.raises(ValueError, match="did not take it"):
        web.handle_action(app, form)
    assert app.details_draft(request.reference) == (frozenset({"phone"}), "")
    rig.sender.fail_for = set()
    web.handle_action(app, form)
    assert len(rig.sender.sent) == FIRST + 1


def test_the_card_escapes_what_the_company_wrote(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    request = ask(
        rig,
        sender='"<b>ACME</b>" <privacy+<i>@acme.example>',
        subject="<script>alert(1)</script> Anfrage",
    )
    app = app_for(rig, snapshot)
    web.handle_action(
        app, {"action": "details_preview", "ref": request.reference, "give_phone": "1"}
    )
    page = web.render_request(app, "/base", request.reference)
    assert page is not None
    assert "<script>alert(1)" not in page and "<i>@" not in page
    assert "&lt;script&gt;alert(1)&lt;/script&gt; Anfrage" in page


def test_missing_details_are_greyed_out(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    request = ask(rig, "kind1")
    page = web.render_request(app_for(rig, snapshot), "/base", request.reference)
    assert page is not None
    assert "<input type=checkbox disabled> Phone number: not in the options" in page
    assert PHONE not in page and OTHER not in page


def test_discard(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    request = ask(rig)
    app = app_for(rig, snapshot)
    web.handle_action(
        app, {"action": "details_preview", "ref": request.reference, "give_phone": "1"}
    )
    web.handle_action(app, {"action": "details_discard", "ref": request.reference})
    assert app.details_draft(request.reference) is None
    assert len(rig.sender.sent) == FIRST


def test_a_refused_preview_keeps_nothing(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    request = ask(rig)
    app = app_for(rig, snapshot)
    with pytest.raises(ValueError, match="choose a detail"):
        web.handle_action(app, {"action": "details_preview", "ref": request.reference})
    assert app.details_draft(request.reference) is None


def test_a_question_you_forwarded_is_still_the_companys(snapshot: Snapshot, clock: Clock) -> None:
    """A company's reply you forwarded from another mailbox of yours (see reply_to) is
    the company's, not your answer: it needs action, and details go to the company."""
    rig = rig_for(snapshot, clock)
    request = ask(
        rig,
        sender=f"Max Mustermann <{EMAIL}>",
        subject="WG: AW: Antrag auf Löschung (Mein Zeichen: {reference})",
    )
    assert request.status == "action_needed"
    letter = rig.tracker.details_letter(request.reference, {"phone"}, "")
    assert letter.to == "datenschutz@acme.example"  # not back to yourself
