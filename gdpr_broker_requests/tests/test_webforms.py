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
LINKEDIN = "https://www.linkedin.com/in/max-mustermann-0000"
CONFIRM_LINK = (
    "Vielen Dank für Ihre Anfrage über unser Formular. Bitte bestätigen Sie Ihre E-Mail-Adresse "
    "über den folgenden Link."
)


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
    rig.tracker.set_profile("max", "contactout", True)  # its check found a profile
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
            message_id=f"<form-{request.reference}-{len(text)}@example>",
            text=text,
        )
    )
    updated = rig.store.by_reference(request.reference)
    assert updated is not None
    return updated


def app_for(rig: Rig, snapshot: Snapshot) -> App:
    return App(tracker=rig.tracker, snapshot=lambda: snapshot, update_directory=list)


def test_every_form_is_for_a_known_company_and_fills_in(snapshot: Snapshot) -> None:
    person = config.from_mapping(
        options(persons=[{**ME, "profile_urls": [PROFILE, LINKEDIN]}])
    ).persons[0]
    for slug, form in webforms.FORMS.items():
        assert slug in snapshot.companies, slug
        assert form.kinds and set(form.kinds) <= set(KINDS), slug
        assert form.url.startswith("https://"), slug
        assert form.checked.startswith("2026-"), slug
        for kind in form.kinds:
            request = _fake_request(slug, kind)
            values = webforms.values(form, person, request, "Text")
            assert len(values) == len(form.fields)
            # a full person in the options fills in every field
            assert all(v and v != webforms.NOT_IN_OPTIONS for _f, v in values), slug
        # a form that does not take every kind the company gets explains why
        assert form.by_mail or form.slug in ("infoscore",) or set(form.kinds) == set(KINDS), slug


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
    before = rig.store.latest("growbots", "erasure", "max")
    assert before is not None
    page = web.render_request(app_for(rig, snapshot), "", before.reference)
    assert page is not None and "Web form" not in page  # Growbots never mentioned it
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
    assert f"<span class=muted>{webforms.NOT_IN_OPTIONS}</span>" in page2
    assert f'value="{webforms.NOT_IN_OPTIONS}"' not in page2  # nothing to copy


def test_no_form_box_until_the_company_asks(snapshot: Snapshot, clock: Clock) -> None:
    rig = sent_rig(snapshot, clock)
    app = app_for(rig, snapshot)
    for slug, kind in (
        ("zoominfo", "erasure"),
        ("contactout", "objection"),
        ("growbots", "erasure"),
    ):
        request = rig.store.latest(slug, kind, "max")
        assert request is not None
        page = web.render_request(app, "", request.reference)
        assert page is not None and "Web form" not in page, slug
        assert rig.tracker.form_offered(request) is None
        with pytest.raises(ValueError):
            rig.tracker.mark_form_submitted(request.reference, clock.today())
    # overdue: the admonition is the next step, no form box
    request = ask_for_form(rig, "zoominfo", "erasure")
    rig.tracker.set_status(request.reference, "overdue")
    overdue = rig.store.by_reference(request.reference)
    assert overdue is not None and rig.tracker.form_offered(overdue) is None
    with pytest.raises(ValueError, match="overdue"):
        rig.tracker.mark_form_submitted(request.reference, clock.today())


def test_after_submitting_the_box_stays_for_another_submission(
    snapshot: Snapshot, clock: Clock
) -> None:
    rig = sent_rig(snapshot, clock)
    request = ask_for_form(rig, "contactout", "erasure")
    clock.advance(days=2)
    rig.tracker.mark_form_submitted(request.reference, clock.today())
    again = rig.store.by_reference(request.reference)
    assert again is not None and again.status == "sent"
    assert rig.tracker.form_offered(again) is webforms.FORMS["contactout"]
    page = web.render_request(app_for(rig, snapshot), "", request.reference)
    assert page is not None and "Submitted via the web form" in page
    assert f'min="{again.sent_date.isoformat()}"' in page  # not before the request


def test_the_request_text_goes_in_the_description(snapshot: Snapshot, clock: Clock) -> None:
    rig = sent_rig(snapshot, clock)
    request = ask_for_form(rig, "zoominfo", "objection")
    form = webforms.FORMS["zoominfo"]
    person = rig.cfg.persons[0]
    values = dict((f.label, v) for f, v in webforms.values(form, person, request, "Text"))
    assert values["Right"].startswith("Contact the DPO")
    assert values["Request for"] == "Myself"
    text = rig.tracker.request_text(request)
    assert f"Mein Zeichen: {request.reference}" in text
    page = web.render_request(app_for(rig, snapshot), "", request.reference)
    assert page is not None
    description = page.split("<td>Description</td>")[1].split("</td>")[0]
    assert f"<textarea readonly rows=6>Mein Zeichen: {request.reference}" in description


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
    # VeraSafe's "Your ..." fields: who writes; ContactOut's "Full name": whose profile
    rocketreach = dict(
        (f.label, v)
        for f, v in webforms.values(
            webforms.FORMS["rocketreach"], child, _fake_request("rocketreach", "erasure"), "T"
        )
    )
    assert rocketreach["Your First Name / Your Last Name"] == NAME  # the parent
    contactout = dict(
        (f.label, v)
        for f, v in webforms.values(
            webforms.FORMS["contactout"], child, _fake_request("contactout", "erasure"), "T"
        )
    )
    assert contactout["Full name"] == CHILD["full_name"]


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
    clock.advance(days=70)
    with pytest.raises(ValueError, match="60 days ago"):
        rig.tracker.mark_form_submitted(request.reference, clock.today() - timedelta(days=61))
    today = clock.today()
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


def test_not_before_a_letter_by_post(snapshot: Snapshot, clock: Clock) -> None:
    rig = sent_rig(snapshot, clock)
    request = ask_for_form(rig, "contactout", "erasure")
    clock.advance(days=10)
    posted = rig.tracker.mark_request_posted(request.reference, clock.today())
    rig.tracker.set_status(posted.reference, "action_needed", webforms.FORM_NOTE)
    with pytest.raises(ValueError, match="by post"):
        rig.tracker.mark_form_submitted(request.reference, clock.today() - timedelta(days=5))


def test_dry_run_does_not_track_it(snapshot: Snapshot, clock: Clock) -> None:
    rig = sent_rig(snapshot, clock)
    request = ask_for_form(rig, "contactout", "erasure")
    dry = Rig(snapshot, config.from_mapping(options(mode="dry_run")), clock, brokers=traders())
    dry.store = rig.store
    dry.tracker.store = rig.store
    with pytest.raises(ValueError, match="dry run"):
        dry.tracker.mark_form_submitted(request.reference, clock.today())
    page = web.render_request(app_for(dry, snapshot), "", request.reference)
    assert page is not None and "Dry run: set mode to send" in page
    assert "<button>Submitted via the web form</button>" not in page


def test_values_are_escaped(snapshot: Snapshot, clock: Clock) -> None:
    rig = sent_rig(snapshot, clock, full_name='Max "<b>" Mustermann')
    request = ask_for_form(rig, "contactout", "erasure")
    page = web.render_request(app_for(rig, snapshot), "", request.reference)
    assert page is not None
    assert "<b>" not in page.split("<h2>Web form</h2>")[1].split("<h2>")[0]
    assert 'value="Max &quot;&lt;b&gt;&quot; Mustermann"' in page


def test_a_confirmation_link_after_the_form_is_no_new_form_ask(
    snapshot: Snapshot, clock: Clock
) -> None:
    rig = sent_rig(snapshot, clock)
    request = ask_for_form(rig, "growbots", "objection")
    rig.tracker.mark_form_submitted(request.reference, clock.today())
    clock.advance(hours=1)
    after = ask_for_form(rig, "growbots", "objection", CONFIRM_LINK)
    assert after.status == "action_needed"
    assert after.status_note == "The broker asks for a confirmation."
    keys = {s.key for s in todo.tracker_steps(rig.tracker)}
    assert todo.step_key("max", "growbots", "objection", todo.STEP_REPLY) in keys


@pytest.mark.parametrize(
    "text",
    [
        "Please use our opt-out form to submit your request.",
        "Please submit your request through our privacy form.",
        "Please fill out this Google Form.",
        "Bitte nutzen Sie unser Privacy Cockpit.",
        "Please use our Privacy Center for this request.",
    ],
)
def test_more_ways_to_say_form(snapshot: Snapshot, clock: Clock, text: str) -> None:
    rig = sent_rig(snapshot, clock)
    request = ask_for_form(rig, "zoominfo", "erasure", text)
    assert request.status_note == webforms.FORM_NOTE


def test_a_form_without_reasons_keeps_the_plain_note() -> None:
    # infoscore's form takes access only and has no by_mail text: the classifier's note
    assert webforms.form_note("infoscore", "objection") is None
    assert webforms.form_note("growbots", "erasure") == webforms.OTHER_FORM_NOTE
    assert webforms.form_note("zoominfo", "access") == webforms.FORM_NOTE


def test_profile_urls_are_redacted() -> None:
    cfg = config.from_mapping(options(persons=[{**ME, "profile_urls": [PROFILE]}]))
    assert PROFILE not in cfg.redact(f"failed for {PROFILE}")
    with pytest.raises(config.ConfigError):
        config.from_mapping(options(persons=[{**ME, "profile_urls": ["https://[x"]}]))
