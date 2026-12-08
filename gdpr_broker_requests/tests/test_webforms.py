"""Companies that want their web form: link and values on the page, a to-do, and the
submission kept as proof. Only invented persons."""

from __future__ import annotations

import logging
from datetime import date, timedelta
from typing import Any

import pytest

from broker_requests import config, replies, todo, web, webforms
from broker_requests.config import KINDS
from broker_requests.directory import PACK_ADDRESS_BROKERS, PACK_CREDIT_AGENCIES, Snapshot
from broker_requests.mailbox import IncomingMail
from broker_requests.store import Request
from broker_requests.web import App
from conftest import CHILD, EMAIL, ME, NAME, Clock, Rig, broker, options

FORM_ASK = "Bitte nutzen Sie für Ihr Anliegen unser Web-Formular."
PROFILE = "https://contactout.com/Max-Mustermann-0000"


def traders() -> list[Any]:
    return [
        broker("growbots", "privacy@growbots.example", name="Growbots Inc.",
               packs=(PACK_ADDRESS_BROKERS,)),
        broker("contactout", "support@contactout.example", name="Contactout Limited",
               packs=(PACK_ADDRESS_BROKERS,)),
        broker("zoominfo", "privacy@zoominfo.example", name="Zoom Information, Inc.",
               packs=(PACK_ADDRESS_BROKERS,)),
        broker("infoscore", "datenschutz@infoscore.example", name="infoscore Consumer Data GmbH",
               packs=(PACK_CREDIT_AGENCIES,)),
    ]  # fmt: skip


def sent_rig(snapshot: Snapshot, clock: Clock, **person: Any) -> Rig:
    cfg = config.from_mapping(options(persons=[{**ME, **person}]))
    rig = Rig(snapshot, cfg, clock, brokers=traders())
    rig.tracker.send_due()
    return rig


def ask_for_form(rig: Rig, slug: str, kind: str, text: str = FORM_ASK) -> Request:
    request = rig.store.latest(slug, kind, "max")
    assert request is not None
    rig.tracker.apply_mail(
        IncomingMail(
            uid=1,
            subject=f"AW: Antrag (Mein Zeichen: {request.reference})",
            sender="noreply@elsewhere.example",
            message_id=f"<form-{request.reference}@example>",
            text=text,
        )
    )
    updated = rig.store.by_reference(request.reference)
    assert updated is not None
    return updated


def app_for(rig: Rig, snapshot: Snapshot) -> App:
    return App(tracker=rig.tracker, snapshot=lambda: snapshot, update_directory=list)


def test_every_form_is_for_a_known_company_and_fills_in(snapshot: Snapshot) -> None:
    person = config.from_mapping(options()).persons[0]
    for slug, form in webforms.FORMS.items():
        assert slug in snapshot.companies, slug
        assert form.kinds and set(form.kinds) <= set(KINDS), slug
        assert form.url.startswith("https://"), slug
        assert form.checked.startswith("2026-"), slug
        for kind in form.kinds:
            request = _fake_request(slug, kind)
            values = webforms.values(form, person, request, "Text")
            assert len(values) == len(form.fields)
            assert all(value for _field, value in values), slug


def _fake_request(slug: str, kind: str) -> Request:
    return Request(
        id=1, reference="2026-AAAAAAAA", broker_slug=slug, broker_name=slug, kind=kind,
        recipient="x@example.org", cycle=1, status="action_needed", status_note=None,
        message_id=None, sent_at="2026-12-01T10:00:00+00:00", sent_on="2026-12-01",
        deadline="2027-01-01", reply_at=None, reminded_at=None, overdue_at=None,
        admonition_text=None, admonition_sent_at=None, admonition_deadline=None,
        admonition_reminded_at=None, closed_at=None, updated_at="2026-12-01T10:00:00+00:00",
        pending=0, person_id="max", posted_on=None, post_asked=0, admonition_posted_on=None,
    )  # fmt: skip


def test_a_reply_asking_for_a_known_form_points_to_it(snapshot: Snapshot, clock: Clock) -> None:
    rig = sent_rig(snapshot, clock)
    request = ask_for_form(rig, "growbots", "objection")
    assert request.status == "action_needed"
    assert request.status_note == webforms.FORM_NOTE
    assert webforms.asks_for_form(request) is webforms.FORMS["growbots"]
    steps = {s.key: s for s in todo.tracker_steps(rig.tracker)}
    step = steps[todo.step_key("max", "growbots", "objection", todo.STEP_FORM)]
    assert step.summary == todo.summary("max", "Growbots Inc.", "fill in the web form (objection)")
    assert webforms.FORMS["growbots"].url in step.description
    # the to-do never carries personal data
    for text in (step.summary, step.description):
        assert NAME not in text and EMAIL not in text


def test_a_form_that_does_not_take_the_kind(snapshot: Snapshot, clock: Clock) -> None:
    rig = sent_rig(snapshot, clock)
    request = ask_for_form(rig, "growbots", "erasure")  # Growbots' form takes objections only
    assert request.status == "action_needed"
    assert request.status_note == webforms.OTHER_FORM_NOTE
    assert webforms.asks_for_form(request) is None
    keys = {s.key for s in todo.tracker_steps(rig.tracker)}
    assert todo.step_key("max", "growbots", "erasure", todo.STEP_REPLY) in keys
    page = web.render_request(app_for(rig, snapshot), "", request.reference)
    assert page is not None
    assert webforms.FORMS["growbots"].by_mail in page.replace("&#x27;", "'")
    assert "Open the form" not in page


def test_an_unknown_company_keeps_the_plain_note(snapshot: Snapshot, clock: Clock) -> None:
    cfg = config.from_mapping(options())
    rig = Rig(snapshot, cfg, clock, brokers=[broker(packs=(PACK_ADDRESS_BROKERS,))])
    rig.tracker.send_due()
    request = ask_for_form(rig, "acme", "erasure")
    assert request.status_note == replies.FORM_NOTE
    assert webforms.asks_for_form(request) is None


def test_requests_from_before_keep_working(snapshot: Snapshot, clock: Clock) -> None:
    rig = sent_rig(snapshot, clock)
    request = rig.store.latest("contactout", "erasure", "max")
    assert request is not None
    # 0.9.x stored the classifier's note
    rig.tracker.set_status(request.reference, "action_needed", replies.FORM_NOTE)
    keys = {s.key for s in todo.tracker_steps(rig.tracker)}
    assert todo.step_key("max", "contactout", "erasure", todo.STEP_FORM) in keys


def test_the_page_shows_the_link_and_the_values(snapshot: Snapshot, clock: Clock) -> None:
    rig = sent_rig(snapshot, clock, profile_urls=[PROFILE])
    request = ask_for_form(rig, "contactout", "erasure")
    page = web.render_request(app_for(rig, snapshot), "", request.reference)
    assert page is not None
    assert 'href="https://contactout.com/optout"' in page
    assert 'rel="noopener noreferrer"' in page
    for value in (EMAIL, NAME, PROFILE):
        assert f'value="{value}"' in page
    assert "Submitted via the web form" in page
    # without a profile URL in the options
    rig2 = sent_rig(snapshot, Clock())
    request2 = ask_for_form(rig2, "contactout", "erasure")
    page2 = web.render_request(app_for(rig2, snapshot), "", request2.reference)
    assert page2 is not None
    assert f'value="{webforms.NOT_IN_OPTIONS}"' in page2


def test_the_request_text_goes_in_the_description(snapshot: Snapshot, clock: Clock) -> None:
    rig = sent_rig(snapshot, clock)
    request = ask_for_form(rig, "zoominfo", "objection")
    form = webforms.FORMS["zoominfo"]
    person = rig.cfg.persons[0]
    values = dict((f.label, v) for f, v in webforms.values(form, person, request, "Text"))
    assert values["Right"].startswith("Contact the DPO")
    assert values["Request for"] == "Myself"
    text = rig.tracker.request_text(request)
    assert request.reference in text
    page = web.render_request(app_for(rig, snapshot), "", request.reference)
    assert page is not None and "<textarea readonly" in page


def test_someone_else_and_missing_values(snapshot: Snapshot) -> None:
    cfg = config.from_mapping(options(persons=[ME, {**CHILD, "birth_date": ""}]))
    child = cfg.person("kind1")
    assert child is not None
    zoominfo = dict(
        (f.label, v)
        for f, v in webforms.values(
            webforms.FORMS["zoominfo"], child, _fake_request("zoominfo", "erasure"), "T"
        )
    )
    assert zoominfo["Request for"].startswith("Someone else")
    assert zoominfo["Right"] == "Removal / deletion"
    infoscore = dict(
        (f.label, v)
        for f, v in webforms.values(
            webforms.FORMS["infoscore"], child, _fake_request("infoscore", "access"), "T"
        )
    )
    assert infoscore["Geburtsdatum"] == webforms.NOT_IN_OPTIONS
    assert infoscore["Frühere Anschriften"] == webforms.NOT_IN_OPTIONS


def test_marking_it_submitted_keeps_proof_and_restarts_the_month(
    snapshot: Snapshot, clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    rig = sent_rig(snapshot, clock)
    request = ask_for_form(rig, "contactout", "erasure")
    clock.advance(days=3)
    day = clock.today() - timedelta(days=1)
    caplog.set_level(logging.DEBUG)
    done = rig.tracker.mark_form_submitted(
        request.reference, day, "  Your request was received. ID 4711  "
    )
    assert done.status == "sent"
    assert done.status_note == f"Submitted via the web form on {day:%d.%m.%Y}."
    assert done.deadline_date == date(day.year + (day.month == 12), day.month % 12 + 1, day.day)
    proof = rig.store.messages(request.id)[-1]
    assert proof.direction == "out"
    assert proof.classification == "erasure, web form"
    assert proof.body is not None and "https://contactout.com/optout" in proof.body
    assert proof.body.endswith("Your request was received. ID 4711")
    assert rig.reporter.events[-1][0] == "sent"
    assert rig.reporter.events[-1][1]["web_form"] is True
    assert NAME not in caplog.text and EMAIL not in caplog.text
    # no to-do any more: the company has to act
    keys = {s.key for s in todo.tracker_steps(rig.tracker)}
    assert not any(k.startswith("max/contactout/erasure/") for k in keys)


def test_marking_it_submitted_is_refused_when_it_makes_no_sense(
    snapshot: Snapshot, clock: Clock
) -> None:
    rig = sent_rig(snapshot, clock)
    request = ask_for_form(rig, "contactout", "erasure")
    today = clock.today()
    with pytest.raises(ValueError, match="future"):
        rig.tracker.mark_form_submitted(request.reference, today + timedelta(days=1))
    with pytest.raises(ValueError, match="before the request"):
        rig.tracker.mark_form_submitted(request.reference, today - timedelta(days=1))
    objection = rig.store.latest("contactout", "objection", "max")
    assert objection is not None
    with pytest.raises(ValueError, match="no web form"):
        rig.tracker.mark_form_submitted(objection.reference, today)
    rig.tracker.pause("contactout")
    with pytest.raises(ValueError, match="paused"):
        rig.tracker.mark_form_submitted(request.reference, today)
    rig.tracker.resume("contactout")
    rig.tracker.set_status(request.reference, "done")
    with pytest.raises(ValueError, match="open"):
        rig.tracker.mark_form_submitted(request.reference, today)


def test_the_page_action_marks_it(snapshot: Snapshot, clock: Clock) -> None:
    rig = sent_rig(snapshot, clock)
    request = ask_for_form(rig, "growbots", "objection")
    app = app_for(rig, snapshot)
    form = {
        "action": "form_submitted",
        "ref": request.reference,
        "day": clock.today().isoformat(),
        "confirmation": "Thanks",
    }
    assert web.handle_action(app, form) == request.reference
    assert any("submitted via the web form" in f for f in app.pop_flash())
    with pytest.raises(ValueError, match="enter the day"):
        web.handle_action(app, {**form, "day": ""})


def test_profile_urls_option() -> None:
    cfg = config.from_mapping(
        options(
            persons=[{**ME, "profile_urls": f"{PROFILE} {PROFILE} https://www.linkedin.com/in/x"}]
        )
    )
    assert cfg.persons[0].profile_urls == (PROFILE, "https://www.linkedin.com/in/x")
    assert webforms.profile_url(cfg.persons[0], "linkedin.com") == "https://www.linkedin.com/in/x"
    assert webforms.profile_url(cfg.persons[0], "zoominfo.com") is None
    with pytest.raises(config.ConfigError) as err:
        config.from_mapping(
            options(persons=[{**ME, "profile_urls": ["http://contactout.com/Max"]}])
        )
    assert "profile_urls" in str(err.value) and "contactout.com/Max" not in str(err.value)
    assert PROFILE not in repr(cfg.persons[0])
