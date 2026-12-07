"""Letters by post: printing, marking as posted, deadlines. Placeholder people only
(Max Mustermann, the minor Erika Mustermann with the id kind1)."""

from __future__ import annotations

import http.client
import io
import sqlite3
import urllib.parse
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from pypdf import PdfReader

from broker_requests import config, pdf, replies, web
from broker_requests.directory import Snapshot
from broker_requests.mailbox import IncomingMail
from broker_requests.store import Store
from broker_requests.tracker import add_months
from broker_requests.web import App
from conftest import CHILD, CHILD_NAME, ME, NAME, Clock, Rig, broker, options

LETTER_ONLY = "universum-business"  # Ikadis Finance: no e-mail in the database
TODAY = date(2026, 12, 7)


def make_app(rig: Rig, snapshot: Snapshot) -> App:
    return App(tracker=rig.tracker, snapshot=lambda: snapshot, update_directory=list)


def text_of(data: bytes) -> str:
    assert data.startswith(b"%PDF-")
    return "\n".join(page.extract_text() for page in PdfReader(io.BytesIO(data)).pages)


def due_kinds(rig: Rig, slug: str = LETTER_ONLY) -> list[tuple[str, str, int]]:
    return sorted(
        (p.person.key, p.kind, p.cycle) for p in rig.tracker.post_due() if p.broker.slug == slug
    )


def _reply(reference: str, text: str, uid: int = 1) -> IncomingMail:
    return IncomingMail(
        uid=uid,
        subject=f"AW: Ihre Anfrage (Mein Zeichen: {reference})",
        sender="datenschutz@schufa.de",
        message_id=f"<reply-{uid}-{reference}@schufa.example>",
        text=text,
    )


# letters to companies without e-mail ---------------------------------------------------


def test_letter_only_company_is_due_by_post_not_by_mail(rig: Rig) -> None:
    assert due_kinds(rig) == [("max", "erasure", 1), ("max", "objection", 1)]
    assert LETTER_ONLY not in {p.broker.slug for p in rig.tracker.due()}
    rig.tracker.send_due()
    assert LETTER_ONLY not in {r.broker_slug for r in rig.store.all()}


def test_post_pdf_keeps_its_reference_until_posted(rig: Rig) -> None:
    name, data = rig.tracker.post_pdf("max", LETTER_ONLY, "erasure")
    reference = name.removesuffix("-erasure.pdf")
    assert len(reference) == len("2026-ABCDEFGH")
    again, _ = rig.tracker.post_pdf("max", LETTER_ONLY, "erasure")
    assert again == name
    other, _ = rig.tracker.post_pdf("max", LETTER_ONLY, "objection")
    assert other != name.replace("erasure", "objection")  # its own reference
    text = text_of(data)
    for expected in (
        "Ikadis Finance GmbH",
        "Hanauer Landstraße 164",
        "60314 Frankfurt am Main",
        f"Mein Zeichen: {reference}",
        "Musterstadt, 07.12.2026",
        "Antrag auf Löschung personenbezogener Daten gemäß Art. 17 DSGVO",
        f"Name: {NAME}",
        "Mit freundlichen Grüßen",
    ):
        assert expected in text
    assert "Deutschland" not in text
    with pytest.raises(KeyError):
        rig.tracker.post_pdf("max", "schufa", "access")  # goes by e-mail


def test_mark_posted_starts_the_deadline(rig: Rig) -> None:
    name, _ = rig.tracker.post_pdf("max", LETTER_ONLY, "erasure")
    posted = TODAY - timedelta(days=2)
    request = rig.tracker.mark_posted("max", LETTER_ONLY, "erasure", posted)
    assert name == f"{request.reference}-erasure.pdf"  # the reference on the paper
    assert request.status == "sent"
    assert request.recipient == ""
    assert request.posted_date == posted == request.sent_date
    assert request.deadline_date == add_months(posted, 1)
    assert request.status_note == "Sent by post on 05.12.2026."
    assert due_kinds(rig) == [("max", "objection", 1)]
    kind, data = rig.reporter.events[-1]
    assert kind == "sent" and data["by_post"] is True and data["reference"] == request.reference
    messages = rig.store.messages(request.id)
    assert len(messages) == 1 and messages[0].direction == "out"
    assert request.reference in (messages[0].body or "")
    # already posted: nothing due for it any more
    with pytest.raises(KeyError):
        rig.tracker.mark_posted("max", LETTER_ONLY, "erasure", TODAY)


@pytest.mark.parametrize(
    ("day", "message"),
    [
        (TODAY + timedelta(days=1), "future"),
        (TODAY - timedelta(days=61), "more than 60 days"),
    ],
)
def test_mark_posted_checks_the_day(rig: Rig, day: date, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        rig.tracker.mark_posted("max", LETTER_ONLY, "erasure", day)
    assert rig.store.all() == []


def test_dry_run_prints_but_does_not_track(snapshot: Snapshot, clock: Clock) -> None:
    rig = Rig(snapshot, config.from_mapping(options(mode="dry_run")), clock)
    _name, data = rig.tracker.post_pdf("max", LETTER_ONLY, "objection")
    assert "Werbewiderspruch" in text_of(data)
    with pytest.raises(ValueError, match="dry run"):
        rig.tracker.mark_posted("max", LETTER_ONLY, "objection", TODAY)


def test_posted_letter_goes_overdue_and_the_admonition_goes_by_post(rig: Rig) -> None:
    request = rig.tracker.mark_posted("max", LETTER_ONLY, "erasure", TODAY)
    rig.clock.set_day(request.deadline_date + timedelta(days=1))
    rig.tracker.check_deadlines()
    request = rig.tracker._reload(request)
    assert request.status == "overdue" and request.admonition_text
    with pytest.raises(ValueError, match="letters only"):
        rig.tracker.send_admonition(request.reference)
    name, data = rig.tracker.request_pdf(request.reference, admonition=True)
    assert name == f"{request.reference}-admonition.pdf"
    text = text_of(data)
    assert "Mahnung: Anfrage nach Art. 17 DSGVO" in text
    assert "Hanauer Landstraße 164" in text
    posted = rig.clock.today()
    request = rig.tracker.mark_admonition_posted(request.reference, posted)
    assert request.admonition_posted_on == posted.isoformat()
    assert request.admonition_deadline_date == posted + timedelta(days=14)
    assert rig.reporter.events[-1][0] == "admonition_sent"
    assert rig.reporter.events[-1][1]["by_post"] is True
    with pytest.raises(ValueError, match="already sent"):
        rig.tracker.mark_admonition_posted(request.reference, posted)
    # the complaint draft names the posted admonition
    complaint = rig.tracker.complaint(request)
    assert f"Am {posted:%d.%m.%Y} habe ich ihn gemahnt" in complaint.body


def test_letter_by_post_comes_again_in_the_resend_cycle(rig: Rig) -> None:
    first = rig.tracker.mark_posted("max", LETTER_ONLY, "erasure", TODAY)
    rig.tracker.set_status(first.reference, "done")
    assert ("max", "erasure", 2) not in due_kinds(rig)
    rig.clock.set_day(add_months(TODAY, 6))
    assert ("max", "erasure", 2) in due_kinds(rig)
    name, _ = rig.tracker.post_pdf("max", LETTER_ONLY, "erasure")
    assert first.reference not in name


# e-mail requests that have to go by post ------------------------------------------------


def _schufa(rig: Rig):  # type: ignore[no-untyped-def]
    rig.tracker.send_due()
    request = rig.store.latest("schufa", "access", "max")
    assert request is not None
    return request


def test_reply_asking_for_a_letter_offers_one(rig: Rig) -> None:
    request = _schufa(rig)
    assert not rig.tracker.post_offered(request)
    text = (
        "Sehr geehrter Herr Mustermann, bitte senden Sie uns Ihre Anfrage postalisch zu, "
        "zusammen mit einer Kopie Ihres Ausweises."
    )
    assert rig.tracker.apply_mail(_reply(request.reference, text)) == 1
    request = rig.tracker._reload(request)
    assert request.status == "action_needed"
    assert request.status_note == "The broker asks for an ID document."
    assert request.post_asked == 1
    assert rig.tracker.post_offered(request)
    # setting the status by hand keeps the offer
    request = rig.tracker.set_status(request.reference, "action_needed", "Ausweis fehlt")
    assert rig.tracker.post_offered(request)


def test_classify_notes_a_letter_by_post_next_to_other_asks() -> None:
    def verdict(text: str) -> replies.Verdict:
        return replies.classify(IncomingMail(uid=1, subject="AW", text=text), "erasure")

    only = verdict("Bitte senden Sie Ihre Anfrage per Post an unsere Anschrift.")
    assert only.note == replies.POST_NOTE and only.by_post
    both = verdict("Bitte senden Sie uns Ihre Anfrage postalisch mit einer Ausweiskopie zu.")
    assert both.status == replies.ACTION and both.by_post
    assert both.note == "The broker asks for an ID document."
    assert not verdict("Bitte senden Sie uns eine Kopie Ihres Ausweises.").by_post
    assert not verdict("Ihre Daten wurden gelöscht.").by_post


def test_bounced_or_letter_only_requests_are_offered_by_post(rig: Rig) -> None:
    request = _schufa(rig)
    rig.store.update(request.id, rig.clock(), status_note=replies.BOUNCE_NOTE)
    assert rig.tracker.post_offered(rig.tracker._reload(request))
    posted = rig.tracker.mark_posted("max", LETTER_ONLY, "erasure", TODAY)
    rig.tracker.set_status(posted.reference, "action_needed", "Rückfrage")
    assert rig.tracker.post_offered(rig.tracker._reload(posted))


def test_mark_request_posted_restarts_the_month(rig: Rig) -> None:
    request = _schufa(rig)
    rig.tracker.apply_mail(_reply(request.reference, "Bitte richten Sie Ihre Anfrage per Post."))
    rig.clock.set_day(TODAY + timedelta(days=10))
    name, data = rig.tracker.request_pdf(request.reference)
    assert name == f"{request.reference}-access.pdf"
    text = text_of(data)
    assert "SCHUFA Holding AG" in text and "Kormoranweg 5" in text
    assert f"Mein Zeichen: {request.reference}" in text
    assert "Musterstadt, 17.12.2026" in text  # the letter has today's date
    with pytest.raises(ValueError, match=r"before 07\.12\.2026"):
        rig.tracker.mark_request_posted(request.reference, TODAY - timedelta(days=1))
    posted = TODAY + timedelta(days=9)
    request = rig.tracker.mark_request_posted(request.reference, posted)
    assert request.status == "sent"
    assert request.posted_date == posted and request.sent_date == TODAY
    assert request.deadline_date == add_months(posted, 1)
    assert request.reminded_at is None and request.admonition_text is None
    messages = rig.store.messages(request.id)
    assert messages[-1].classification == "access, by post"
    assert rig.reporter.events[-1][1]["by_post"] is True
    rig.tracker.set_status(request.reference, "done")
    with pytest.raises(ValueError, match="only open requests"):
        rig.tracker.mark_request_posted(request.reference, posted)


# writing for someone else -----------------------------------------------------------------


def test_letter_for_a_represented_person(snapshot: Snapshot, clock: Clock) -> None:
    cfg = config.from_mapping(options(persons=[ME, CHILD]))
    rig = Rig(snapshot, cfg, clock)
    assert ("kind1", "erasure", 1) in due_kinds(rig)
    _name, data = rig.tracker.post_pdf("kind1", LETTER_ONLY, "erasure")
    text = text_of(data)
    flat = " ".join(text.split())  # lines wrap anywhere in the body
    assert f"im Namen von {CHILD_NAME}" in flat
    assert f"Name: {CHILD_NAME}" in flat
    lines = text.splitlines()
    signed = lines.index(f"(gesetzliche Vertretung von {CHILD_NAME})")
    assert lines[signed - 1] == NAME  # the guardian signs, the role below
    assert lines[0] == NAME  # the sender block names who writes
    assert f"{NAME} · Musterstraße 1 · 12345 Musterstadt" in text  # return address
    request = rig.tracker.mark_posted("kind1", LETTER_ONLY, "erasure", TODAY)
    assert request.person_id == "kind1"
    assert rig.reporter.events[-1][1]["person"] == "kind1"
    assert NAME not in str(rig.reporter.events[-1][1])  # events carry the id only


def test_from_letter_moves_the_frame_into_the_layout(rig: Rig) -> None:
    planned = next(p for p in rig.tracker.post_due() if p.kind == "erasure")
    letter = rig.tracker.preview(planned, "2026-ABCDEFGH")
    paper = pdf.from_letter(letter, planned.broker, planned.person, TODAY)
    assert paper.info == (("Mein Zeichen", "2026-ABCDEFGH"),)
    assert paper.subject == "Antrag auf Löschung personenbezogener Daten gemäß Art. 17 DSGVO"
    assert paper.body.startswith("Guten Tag,")
    assert "Mein Zeichen" not in paper.body and not paper.body.endswith(NAME)
    assert paper.closing == "Mit freundlichen Grüßen"
    assert paper.signature == (NAME,)
    assert paper.recipient == (
        "Ikadis Finance GmbH",
        "Hanauer Landstraße 164",
        "60314 Frankfurt am Main",
    )
    assert paper.place == "Musterstadt"
    assert paper.return_address == (NAME, "Musterstraße 1", "12345 Musterstadt")
    assert planned.person.email in paper.sender


def test_custom_broker_address_goes_on_the_letter() -> None:
    cfg = config.from_mapping(
        options(
            custom_brokers=[
                {
                    "name": "Muster Daten GmbH",
                    "email": "dsb@muster.example",
                    "address": "Postfach 1, 10115 Berlin",
                },
                {"name": "Ohne Adresse AG", "email": "dsb@ohne.example"},
            ]
        )
    )
    with_address, without = cfg.custom_brokers
    assert with_address.postal_address == "Postfach 1, 10115 Berlin"
    assert pdf.recipient_lines(with_address.name, with_address.postal_address) == (
        "Muster Daten GmbH",
        "Postfach 1",
        "10115 Berlin",
    )
    assert without.postal_address is None


# store ---------------------------------------------------------------------------------------


def test_a_0_3_database_gets_the_post_columns(tmp_path: Path) -> None:
    path = tmp_path / "requests.sqlite3"
    db = sqlite3.connect(path)
    db.executescript(
        """
        CREATE TABLE requests (
            id INTEGER PRIMARY KEY, reference TEXT NOT NULL UNIQUE, broker_slug TEXT NOT NULL,
            broker_name TEXT NOT NULL, kind TEXT NOT NULL, recipient TEXT NOT NULL,
            cycle INTEGER NOT NULL DEFAULT 1, status TEXT NOT NULL, status_note TEXT,
            message_id TEXT, sent_at TEXT NOT NULL, sent_on TEXT NOT NULL, deadline TEXT NOT NULL,
            reply_at TEXT, reminded_at TEXT, overdue_at TEXT, admonition_text TEXT,
            admonition_sent_at TEXT, admonition_deadline TEXT, admonition_reminded_at TEXT,
            closed_at TEXT, updated_at TEXT NOT NULL, pending INTEGER NOT NULL DEFAULT 0,
            person_id TEXT NOT NULL DEFAULT ''
        );
        INSERT INTO requests (reference, broker_slug, broker_name, kind, recipient, status,
            status_note, sent_at, sent_on, deadline, updated_at, person_id)
        VALUES ('2026-AAAAAAAA', 'schufa', 'SCHUFA', 'access', 'a@schufa.example',
            'action_needed', 'The broker asks for a letter by post.',
            '2026-12-07T09:00:00+00:00', '2026-12-07', '2027-01-07',
            '2026-12-07T09:00:00+00:00', 'max');
        """
    )
    db.commit()
    db.close()
    store = Store(path)
    request = store.by_reference("2026-AAAAAAAA")
    assert request is not None
    assert request.posted_on is None and request.post_asked == 0
    assert request.admonition_posted_on is None
    store.update(request.id, datetime(2026, 12, 8, 9, 0, tzinfo=UTC), posted_on="2026-12-08")
    updated = store.get(request.id)
    assert updated is not None and updated.posted_date == date(2026, 12, 8)
    store.close()


def test_a_request_from_0_3_asking_for_post_is_offered(rig: Rig) -> None:
    request = _schufa(rig)
    rig.store.update(request.id, rig.clock(), status="action_needed", status_note=replies.POST_NOTE)
    assert rig.tracker.post_offered(rig.tracker._reload(request))


# status page -----------------------------------------------------------------------------------


def test_overview_lists_letters_by_post(rig: Rig, snapshot: Snapshot) -> None:
    app = make_app(rig, snapshot)
    page = web.render_index(app, "/ingress")
    assert "<h2>By post</h2>" in page
    assert page.count("Letter (PDF)") == 2
    assert page.count("Mark as posted") == 2
    assert f'href="/ingress/letter?token={app.token}&amp;person_id=max&amp;slug=' in page
    assert f'max="{TODAY.isoformat()}"' in page
    assert 'name="slug" value="universum-business"' in page


def test_overview_in_dry_run_prints_only(snapshot: Snapshot, clock: Clock) -> None:
    rig = Rig(snapshot, config.from_mapping(options(mode="dry_run")), clock)
    page = web.render_index(make_app(rig, snapshot), "")
    assert page.count("Letter (PDF)") == 2
    assert "Mark as posted" not in page
    assert "Dry run: print the letters" in page


def test_actions_mark_letters_as_posted(rig: Rig, snapshot: Snapshot) -> None:
    app = make_app(rig, snapshot)
    form = {
        "action": "posted",
        "person_id": "max",
        "slug": LETTER_ONLY,
        "kind": "objection",
        "day": "2026-12-06",
    }
    reference = web.handle_action(app, form)
    request = rig.store.by_reference(reference)
    assert request is not None and request.posted_on == "2026-12-06"
    assert app.pop_flash() == ["Marked as posted on 06.12.2026; the answer is due by 06.01.2027."]
    page = web.render_index(app, "")
    assert "06.12.2026 by post" in page
    detail = web.render_request(app, "", reference)
    assert detail is not None
    assert "by post" in detail and "This company takes letters only." in detail
    assert "Send admonition" not in detail
    with pytest.raises(ValueError, match="enter the day"):
        web.handle_action(app, {**form, "kind": "erasure", "day": "gestern"})


def test_request_page_offers_the_letter_after_a_post_reply(rig: Rig, snapshot: Snapshot) -> None:
    request = _schufa(rig)
    app = make_app(rig, snapshot)
    detail = web.render_request(app, "", request.reference)
    assert detail is not None and "<h2>By post</h2>" not in detail
    rig.tracker.apply_mail(_reply(request.reference, "Bitte senden Sie uns Ihr Anliegen per Post."))
    detail = web.render_request(app, "", request.reference)
    assert detail is not None
    assert "The company asked for a letter by post." in detail
    assert "Letter (PDF)" in detail and "Mark the request as posted" in detail
    web.handle_action(
        app, {"action": "request_posted", "ref": request.reference, "day": TODAY.isoformat()}
    )
    detail = web.render_request(app, "", request.reference)
    assert detail is not None and "Sent by post on 07.12.2026." in detail


def test_overdue_mail_request_offers_both_ways_for_the_admonition(
    rig: Rig, snapshot: Snapshot
) -> None:
    request = _schufa(rig)
    rig.clock.set_day(date(2027, 1, 8))
    rig.tracker.check_deadlines()
    app = make_app(rig, snapshot)
    detail = web.render_request(app, "", request.reference)
    assert detail is not None
    assert "Send admonition" in detail and "Admonition letter (PDF)" in detail
    web.handle_action(
        app, {"action": "admonition_posted", "ref": request.reference, "day": "2027-01-08"}
    )
    detail = web.render_request(app, "", request.reference)
    assert detail is not None
    assert "Sent by post 08.01.2027; answer due by 22.01.2027." in detail
    assert "Beschwerde nach Art. 77 DSGVO" in detail
    assert rig.sender.sent and all("Mahnung" not in str(m["Subject"]) for m in rig.sender.sent)


@pytest.fixture
def server(rig: Rig, snapshot: Snapshot):  # type: ignore[no-untyped-def]
    app = make_app(rig, snapshot)
    srv = web.serve(app, host="127.0.0.1", port=0, allowed=frozenset({"127.0.0.1"}))
    yield app, srv.server_address[1]
    srv.shutdown()


def _request(port: int, method: str, path: str, form: dict[str, str]) -> http.client.HTTPResponse:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    query = urllib.parse.urlencode(form)
    conn.request(
        method,
        f"{path}?{query}" if method == "GET" else path,
        body=None if method == "GET" else query,
        headers={
            "X-Ingress-Path": "/api/hassio_ingress/tok",
            "Content-Type": "application/x-www-form-urlencoded",
        },
    )
    return conn.getresponse()


def _get(port: int, path: str, form: dict[str, str]) -> http.client.HTTPResponse:
    return _request(port, "GET", path, form)


def test_http_letter_download(server, rig: Rig) -> None:  # type: ignore[no-untyped-def]
    app, port = server
    form = {"person_id": "max", "slug": LETTER_ONLY, "kind": "erasure"}
    assert _get(port, "/letter", {**form, "token": "wrong"}).status == 403
    assert _get(port, "/letter", form).status == 403
    assert _request(port, "POST", "/letter", {**form, "token": app.token}).status == 404
    response = _get(port, "/letter", {**form, "token": app.token})
    assert response.status == 200
    assert response.getheader("Content-Type") == "application/pdf"
    disposition = response.getheader("Content-Disposition") or ""
    assert disposition.startswith('attachment; filename="2026-') and "-erasure.pdf" in disposition
    assert NAME not in disposition
    assert "Ikadis Finance GmbH" in text_of(response.read())
    # a letter that cannot be made: back to the page with a message
    response = _get(port, "/letter", {"ref": "2026-NOPE2222", "token": app.token})
    assert response.status == 303
    assert response.getheader("Location") == "/api/hassio_ingress/tok/?ref=2026-NOPE2222"
    assert any(m.startswith("No letter:") for m in app.flash)


def test_letter_for_a_broker_without_postal_address(snapshot: Snapshot, clock: Clock) -> None:
    acme = broker(packs=("address-brokers",))
    rig = Rig(snapshot, config.from_mapping(options()), clock, brokers=[acme])
    rig.tracker.send_due()
    request = rig.store.all()[0]
    _name, data = rig.tracker.request_pdf(request.reference)
    text = text_of(data)
    assert "ACME Adress GmbH" in text
    assert f"Mein Zeichen: {request.reference}" in text
    rig.store.update(request.id, rig.clock(), post_asked=1)
    page = web.render_request(make_app(rig, snapshot), "", request.reference)
    assert page is not None and web._NO_ADDRESS in page


# review fixes --------------------------------------------------------------------------------


def test_reply_to_a_printed_letter_before_marking_records_it(rig: Rig) -> None:
    name, _ = rig.tracker.post_pdf("max", LETTER_ONLY, "erasure")
    reference = name.removesuffix("-erasure.pdf")
    rig.clock.set_day(TODAY + timedelta(days=5))
    mail = IncomingMail(
        uid=7,
        subject=f"Ihre Anfrage (Mein Zeichen: {reference})",
        sender="datenschutz@ikadis.example",
        message_id="<answer-7@ikadis.example>",
        text="Sehr geehrter Herr Mustermann, wir haben Ihre Daten gelöscht.",
    )
    assert rig.tracker.apply_mail(mail) == 1
    request = rig.store.by_reference(reference)
    assert request is not None and request.person_id == "max"
    assert request.posted_date == TODAY == request.sent_date  # the day it was printed
    assert request.status != "sent"  # the reply was matched and classified
    assert [m.direction for m in rig.store.messages(request.id)] == ["out", "in"]
    assert due_kinds(rig) == [("max", "objection", 1)]
    with pytest.raises(KeyError):
        rig.tracker.mark_posted("max", LETTER_ONLY, "erasure", TODAY)
    # an unknown reference changes nothing
    assert rig.tracker.apply_mail(_reply("2026-ZZZZZZZZ", "Hallo", uid=8)) == 0
    assert len(rig.store.all()) == 1


def test_printing_again_keeps_the_reference_and_moves_the_day(rig: Rig) -> None:
    name, _ = rig.tracker.post_pdf("max", LETTER_ONLY, "erasure")
    rig.clock.set_day(TODAY + timedelta(days=3))
    again, data = rig.tracker.post_pdf("max", LETTER_ONLY, "erasure")
    assert again == name and "Musterstadt, 10.12.2026" in text_of(data)
    reference = name.removesuffix("-erasure.pdf")
    rig.tracker.apply_mail(_reply(reference, "Wir prüfen Ihre Anfrage."))
    request = rig.store.by_reference(reference)
    assert request is not None and request.posted_date == TODAY + timedelta(days=3)


def test_posting_again_not_before_the_last_post(rig: Rig) -> None:
    request = _schufa(rig)
    rig.tracker.apply_mail(_reply(request.reference, "Bitte senden Sie es per Post."))
    rig.clock.set_day(TODAY + timedelta(days=20))
    rig.tracker.mark_request_posted(request.reference, TODAY + timedelta(days=10))
    rig.tracker.set_status(request.reference, "action_needed", "Rückfrage")
    with pytest.raises(ValueError, match=r"before 17\.12\.2026"):
        rig.tracker.mark_request_posted(request.reference, TODAY + timedelta(days=9))
    request = rig.tracker.mark_request_posted(request.reference, TODAY + timedelta(days=12))
    assert request.posted_date == TODAY + timedelta(days=12)


def test_admonition_cannot_be_posted_before_the_deadline_passed(rig: Rig) -> None:
    request = rig.tracker.mark_posted("max", LETTER_ONLY, "erasure", TODAY)
    rig.clock.set_day(request.deadline_date + timedelta(days=5))
    rig.tracker.check_deadlines()
    with pytest.raises(ValueError, match=r"before 08\.01\.2027"):
        rig.tracker.mark_admonition_posted(request.reference, request.deadline_date)
    # set overdue by hand before the deadline: from today on
    other = rig.tracker.mark_posted("max", LETTER_ONLY, "objection", rig.clock.today())
    rig.tracker.set_status(other.reference, "overdue")
    with pytest.raises(ValueError, match=r"before 12\.01\.2027"):
        rig.tracker.mark_admonition_posted(other.reference, rig.clock.today() - timedelta(days=1))
    other = rig.tracker.mark_admonition_posted(other.reference, rig.clock.today())
    assert other.admonition_posted_on == rig.clock.today().isoformat()


def test_back_to_waiting_clears_the_posted_admonition(rig: Rig) -> None:
    request = rig.tracker.mark_posted("max", LETTER_ONLY, "erasure", TODAY)
    rig.clock.set_day(request.deadline_date + timedelta(days=1))
    rig.tracker.check_deadlines()
    request = rig.tracker.mark_admonition_posted(request.reference, rig.clock.today())
    assert request.admonition_posted_on is not None
    request = rig.tracker.set_status(request.reference, "sent")
    assert request.admonition_posted_on is None and request.admonition_sent_at is None
    assert request.posted_on == TODAY.isoformat()  # the request itself went by post


def test_no_posting_again_while_the_admonition_runs(rig: Rig, snapshot: Snapshot) -> None:
    request = _schufa(rig)
    rig.store.update(request.id, rig.clock(), post_asked=1)
    rig.clock.set_day(date(2027, 1, 8))
    rig.tracker.check_deadlines()
    request = rig.tracker._reload(request)
    assert rig.tracker.can_post_request(request)
    request = rig.tracker.send_admonition(request.reference)
    assert not rig.tracker.can_post_request(request)
    with pytest.raises(ValueError, match="admonition is running"):
        rig.tracker.mark_request_posted(request.reference, rig.clock.today())
    detail = web.render_request(make_app(rig, snapshot), "", request.reference)
    assert detail is not None
    assert "Letter (PDF)" in detail and "Mark the request as posted" not in detail
    request = rig.tracker.set_status(request.reference, "done")
    assert not rig.tracker.can_post_request(request)


def test_paused_company_gets_no_letters(rig: Rig, snapshot: Snapshot) -> None:
    request = rig.tracker.mark_posted("max", LETTER_ONLY, "erasure", TODAY)
    rig.tracker.set_status(request.reference, "action_needed", "Rückfrage")
    rig.tracker.pause(LETTER_ONLY, "max")
    assert due_kinds(rig) == []
    with pytest.raises(KeyError):
        rig.tracker.post_pdf("max", LETTER_ONLY, "objection")
    with pytest.raises(KeyError):
        rig.tracker.mark_posted("max", LETTER_ONLY, "objection", TODAY)
    assert not rig.tracker.can_post_request(rig.tracker._reload(request))
    with pytest.raises(ValueError, match="paused"):
        rig.tracker.mark_request_posted(request.reference, TODAY)
    app = make_app(rig, snapshot)
    detail = web.render_request(app, "", request.reference)
    assert detail is not None
    assert "Paused: resume the company to mark it as posted." in detail
    assert "Mark the request as posted" not in detail
    rig.tracker.set_status(request.reference, "overdue")
    with pytest.raises(ValueError, match="paused"):
        rig.tracker.mark_admonition_posted(request.reference, TODAY)
    rig.tracker.resume(LETTER_ONLY, "max")
    assert due_kinds(rig) == [("max", "objection", 1)]


def test_a_mail_request_posted_once_comes_again_by_post(rig: Rig) -> None:
    request = _schufa(rig)
    rig.tracker.apply_mail(_reply(request.reference, "Bitte senden Sie es per Post."))
    rig.tracker.mark_request_posted(request.reference, TODAY)
    rig.tracker.set_status(request.reference, "done")
    rig.clock.set_day(add_months(TODAY, 6))
    assert ("max", "access", 2) in due_kinds(rig, "schufa")
    assert ("schufa", "access") not in {(p.broker.slug, p.kind) for p in rig.tracker.due()}
    name, data = rig.tracker.post_pdf("max", "schufa", "access")
    assert request.reference not in name and "SCHUFA Holding AG" in text_of(data)
    again = rig.tracker.mark_posted("max", "schufa", "access", rig.clock.today())
    assert again.cycle == 2 and again.recipient == request.recipient


def test_new_letters_by_post_are_announced_once(snapshot: Snapshot, clock: Clock) -> None:
    rig = Rig(snapshot, config.from_mapping(options(persons=[ME])), clock)
    rig.tracker.send_due()
    notices = [n for n in rig.reporter.notifications if n[0] == "letter_only"]
    assert len(notices) == 1 and "Ikadis Finance GmbH" in notices[0][2]
    events = [d for k, d in rig.reporter.events if d.get("reason") == "letter_only"]
    assert [(d["person"], d["broker_slug"]) for d in events].count(("max", LETTER_ONLY)) == 1
    rig.tracker.send_due()
    assert len([n for n in rig.reporter.notifications if n[0] == "letter_only"]) == 1
    # posted and done: the re-send half a year later is new again
    for kind in ("erasure", "objection"):
        done = rig.tracker.mark_posted("max", LETTER_ONLY, kind, TODAY)
        rig.tracker.set_status(done.reference, "done")
    rig.tracker.send_due()
    assert len([n for n in rig.reporter.notifications if n[0] == "letter_only"]) == 1
    rig.clock.set_day(add_months(TODAY, 6))
    rig.tracker.send_due()
    assert len([n for n in rig.reporter.notifications if n[0] == "letter_only"]) == 2
    # a person added later
    rig.tracker.cfg = config.from_mapping(options(persons=[ME, CHILD]))
    rig.tracker.send_due()
    notices = [n for n in rig.reporter.notifications if n[0] == "letter_only"]
    assert len(notices) == 3
    assert CHILD_NAME not in notices[-1][2] and NAME not in notices[-1][2]


def test_dry_run_still_prints_the_admonition(rig: Rig, snapshot: Snapshot) -> None:
    request = rig.tracker.mark_posted("max", LETTER_ONLY, "erasure", TODAY)
    rig.clock.set_day(request.deadline_date + timedelta(days=1))
    rig.tracker.check_deadlines()
    rig.tracker.cfg = config.from_mapping(options(mode="dry_run"))
    detail = web.render_request(make_app(rig, snapshot), "", request.reference)
    assert detail is not None
    assert "Admonition letter (PDF)" in detail and "letter=admonition" in detail
    assert "Mark the admonition as posted" not in detail
    assert "Mark the request as posted" not in detail
