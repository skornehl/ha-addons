"""Sperrvermerk: a company keeps a person's data blocked instead of deleting it. The app
then sends it no erasure request any more (an erasure would lift the block); objections
go on. Set and removed by hand, or from a reply that says so plainly. Invented companies,
persons and mails."""

from __future__ import annotations

import contextlib
import sqlite3
from datetime import date

import pytest

from broker_requests import config, replies, web
from broker_requests.directory import PACK_ADDRESS_BROKERS, Snapshot
from broker_requests.mailbox import IncomingMail
from broker_requests.store import Request
from broker_requests.tracker import BLOCK_HINT, BLOCKED_PREFIX, META_BLOCKED
from broker_requests.web import App
from conftest import CHILD, ME, Clock, Rig, broker, options

COMPANY = "privacy@acme.example"


def rig_for(snapshot: Snapshot, clock: Clock, **opts: object) -> Rig:
    rig = Rig(
        snapshot,
        config.from_mapping(options(**opts)),
        clock,
        brokers=[broker(packs=(PACK_ADDRESS_BROKERS,))],
    )
    rig.tracker.send_due()
    return rig


def latest(rig: Rig, kind: str, person: str = "max") -> Request:
    request = rig.store.latest("acme", kind, person)
    assert request is not None
    return request


def app_for(rig: Rig, snapshot: Snapshot) -> App:
    return App(tracker=rig.tracker, snapshot=lambda: snapshot, update_directory=list)


def answer(rig: Rig, request: Request, text: str, uid: int = 1) -> Request:
    rig.tracker.apply_mail(
        IncomingMail(
            uid=uid,
            subject=f"AW: Ihr Antrag (Mein Zeichen: {request.reference})",
            sender=COMPANY,
            message_id=f"<a{uid}@acme.example>",
            date=rig.clock.now,
            text=text,
        )
    )
    return latest(rig, request.kind, request.person_id)


def all_done(rig: Rig) -> None:
    for request in rig.store.all():
        if request.status != "done":
            rig.tracker.set_status(request.reference, "done")


# what it does ------------------------------------------------------------------------------


def test_no_erasure_in_a_new_cycle_the_objection_goes_on(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    all_done(rig)
    rig.tracker.block(latest(rig, "erasure").reference)
    assert "blocked" in rig.reporter.kinds()
    rig.clock.set_day(date(2027, 6, 7))  # resend_months later
    assert [(p.kind, p.cycle) for p in rig.tracker.due()] == [("objection", 2)]
    rig.tracker.send_due()
    assert latest(rig, "erasure").cycle == 1
    assert latest(rig, "objection").cycle == 2


def test_an_open_erasure_is_closed_the_objection_stays_open(
    snapshot: Snapshot, clock: Clock
) -> None:
    rig = rig_for(snapshot, clock)
    objection = latest(rig, "objection")
    app = app_for(rig, snapshot)
    web.handle_action(
        app, {"action": "block", "ref": objection.reference, "note": "Brief vom 01.12."}
    )
    assert app.pop_flash() == [
        "Sperrvermerk set for ACME Adress GmbH: no more erasure requests there."
    ]
    erasure = latest(rig, "erasure")
    assert erasure.status == "done" and (erasure.status_note or "").startswith(BLOCKED_PREFIX)
    assert latest(rig, "objection").status == "sent"
    # set back to open by hand: closed again at the next check, without an admonition
    rig.tracker.set_status(erasure.reference, "sent")
    rig.clock.set_day(date(2027, 2, 1))
    rig.tracker.check_deadlines()
    assert latest(rig, "erasure").status == "done"
    assert latest(rig, "erasure").admonition_text is None

    index = web.render_index(app, "")
    assert '<span class="badge s-done">Sperrvermerk</span>' in index
    assert "<h2>Sperrvermerk (1)</h2>" in index and "Brief vom 01.12." in index
    page = web.render_request(app, "", objection.reference)
    assert page is not None and "Remove Sperrvermerk" in page and "by hand" in page


def test_send_again_now_refuses_the_erasure_only(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    rig.tracker.block(latest(rig, "erasure").reference)
    blocker = rig.tracker.resend_blocker(latest(rig, "erasure"))
    assert blocker is not None and "Sperrvermerk" in blocker
    with pytest.raises(ValueError, match="Sperrvermerk"):
        rig.tracker.resend(latest(rig, "erasure").reference)
    assert rig.tracker.resend_blocker(latest(rig, "objection")) is None


def test_no_other_way_brings_the_erasure_back(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    erasure = latest(rig, "erasure")
    rig.tracker.block(erasure.reference)
    # deleted and allowed again: a first erasure request would be planned anew
    rig.tracker.delete_request(erasure.reference)
    rig.tracker.allow_again("max/acme/erasure")
    assert rig.tracker.due() == []
    # the company under a new slug after a list update (same address), a new cycle
    rig.tracker.set_status(latest(rig, "objection").reference, "done")
    rig.tracker.set_brokers([broker("acme-gmbh", packs=(PACK_ADDRESS_BROKERS,))])
    rig.clock.set_day(date(2027, 6, 7))
    assert [(p.kind, p.cycle) for p in rig.tracker.due()] == [("objection", 2)]


def test_removed_the_erasure_goes_out_when_due(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    all_done(rig)
    rig.tracker.block(latest(rig, "erasure").reference)
    app = app_for(rig, snapshot)
    assert web.handle_action(app, {"action": "unblock", "key": "max/acme"}) == ""
    assert app.pop_flash() == [
        "Sperrvermerk removed for ACME Adress GmbH; the erasure request goes out when it is due."
    ]
    with pytest.raises(ValueError, match="no Sperrvermerk"):
        rig.tracker.unblock("max/acme")
    rig.clock.set_day(date(2027, 6, 7))
    assert sorted(p.kind for p in rig.tracker.due()) == ["erasure", "objection"]


def test_only_for_that_person(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock, persons=[ME, CHILD])
    all_done(rig)
    rig.tracker.block(latest(rig, "erasure").reference)
    rig.clock.set_day(date(2027, 6, 7))
    due = sorted((p.person.key, p.kind) for p in rig.tracker.due())
    assert due == [("kind1", "erasure"), ("kind1", "objection"), ("max", "objection")]


def test_data_from_before_loads(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    assert rig.tracker.blocked() == {}  # nothing stored before 0.16.0
    for broken in ("not json", "[1, 2]", '{"max/acme": "x"}'):
        rig.store.set_meta(META_BLOCKED, broken)
        assert rig.tracker.blocked() == {}
        assert [p.kind for p in rig.tracker._planned()] == []  # both still open
    page = web.render_request(app_for(rig, snapshot), "", latest(rig, "erasure").reference)
    assert page is not None and "Set Sperrvermerk" in page


# from a reply --------------------------------------------------------------------------------

SURE = [
    "Wir haben Ihre Daten nicht gelöscht, sondern mit einem Sperrvermerk versehen, damit "
    "Ihre Adresse nicht erneut angekauft wird.",
    "Anstelle einer Löschung haben wir die Verarbeitung Ihrer Daten eingeschränkt.",
    "Instead of deleting your data, we have restricted the processing so that your "
    "address is not bought again.",
    "Ihre Daten wurden gesperrt statt gelöscht.",
    "Wir haben Ihre Daten gesperrt und nicht gelöscht.",
    "Wir haben keine Löschung vorgenommen, sondern einen Sperrvermerk gesetzt.",
    "We have blocked your data instead of deleting it.",
    # its reason may name advertising; a request named before it is no list of rights
    "Anstelle einer Löschung haben wir einen Sperrvermerk gesetzt, damit Sie keine Werbung "
    "mehr erhalten.",
    "In response to your request for erasure, we have restricted the processing of your "
    "data instead of deleting it.",
]
MAYBE = [
    "Ihre Daten wurden gelöscht. Zusätzlich haben wir einen Sperrvermerk hinterlegt.",
    "Eine Löschung ist wegen gesetzlicher Aufbewahrungsfristen nicht möglich. Wir haben "
    "Ihre Daten stattdessen gesperrt.",
    "Eine Einschränkung der Verarbeitung statt einer Löschung kommt nicht in Betracht.",
    # negated, a condition, an offer: no fact about this person's data
    "Eine Einschränkung der Verarbeitung anstelle der Löschung erfolgt nicht.",
    "Sofern einer Löschung gesetzliche Aufbewahrungspflichten entgegenstehen, wird anstelle "
    "der Löschung die Verarbeitung eingeschränkt.",
    "Sie können statt der Löschung auch die Einschränkung der Verarbeitung verlangen.",
    "Auf Wunsch versehen wir Ihre Daten statt einer Löschung mit einem Sperrvermerk.",
    "Your data has not been blocked instead of deleted.",
    # a deletion confirmed next to it, or in the same sentence
    "Ihre Daten wurden gelöscht. Soweit gesetzliche Aufbewahrungsfristen bestehen, werden "
    "die Daten anstelle einer Löschung gesperrt.",
    "Wir haben Ihre Daten gelöscht und die Verarbeitung der Rechnungsdaten anstelle einer "
    "Löschung eingeschränkt.",
    "Ihre Daten wurden vollständig gelöscht, sodass ein Sperrvermerk statt einer Löschung "
    "nicht mehr nötig ist.",
    "Ihre Daten wurden nicht nur gelöscht, sondern auch gesperrt.",
]
NOTHING = [
    # a plain deletion confirmation with the advertising block in it
    "Wir haben Ihre personenbezogenen Daten gelöscht und Ihre Adresse in unsere "
    "Werbesperrliste aufgenommen. Ihre Daten sind zudem für Werbezwecke gesperrt. Sie "
    "stehen außerdem auf der Robinsonliste.",
    "Wir haben einen Sperrvermerk für Werbung gesetzt.",
    "Ihre Daten wurden vollständig gelöscht.",
    # the list of rights, in many replies
    "Sie haben das Recht auf Auskunft, Berichtigung, Löschung oder Einschränkung der "
    "Verarbeitung statt Löschung.",
    "Für Anträge auf Auskunft, Löschung oder Einschränkung der Verarbeitung nutzen Sie "
    "bitte unser Web-Formular.",
    # a deletion with the advertising block and its reason
    "Wir haben Ihre Daten gelöscht und Ihre Adresse gesperrt, damit Sie keine Werbung mehr "
    "erhalten.",
]


def mail(text: str) -> IncomingMail:
    return IncomingMail(uid=1, subject="AW: Ihr Antrag", sender=COMPANY, text=text)


@pytest.mark.parametrize("text", SURE)
def test_said_plainly(text: str) -> None:
    assert replies.blocked_instead(mail(text)) == "sure"


@pytest.mark.parametrize("text", MAYBE)
def test_worth_a_look(text: str) -> None:
    assert replies.blocked_instead(mail(text)) == "maybe"


@pytest.mark.parametrize("text", NOTHING)
def test_not_a_sperrvermerk(text: str) -> None:
    assert replies.blocked_instead(mail(text)) is None
    assert replies.classify(mail(text), "erasure").blocked is None


def test_only_the_company_s_own_text_counts() -> None:
    quoted = (
        "Vielen Dank, wir prüfen Ihr Anliegen.\n\n"
        "Am 01.12.2026 schrieb Max Mustermann <max.mustermann@example.org>:\n"
        "> Bitte keine Einschränkung der Verarbeitung statt Löschung, sondern löschen.\n"
    )
    assert replies.blocked_instead(mail(quoted)) is None


def test_with_a_deletion_or_a_question_only_a_hint() -> None:
    deleted = "Ihre Daten wurden gelöscht. " + SURE[1]
    assert replies.classify(mail(deleted), "erasure").blocked == "maybe"
    assert replies.classify(mail(SURE[1]), "erasure").blocked == "sure"
    assert replies.classify(mail(SURE[1]), "objection").blocked == "sure"


def test_a_plain_reply_closes_the_erasure_and_sets_it(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    erasure = answer(rig, latest(rig, "erasure"), SURE[0])
    assert erasure.status == "done"
    assert erasure.status_note == (
        "Sperrvermerk: ACME Adress GmbH keeps the data blocked instead of deleting it. "
        "The app sends it no erasure request any more, as one would lift the block."
    )
    entry = rig.tracker.blocked()["max/acme"]
    assert entry["by"] == "reply" and entry["ref"] == erasure.reference
    assert entry["on"] == "2026-12-07"
    assert latest(rig, "objection").status == "sent"
    assert {"reply", "done", "blocked"} <= set(rig.reporter.kinds())


def test_a_plain_reply_to_the_objection_closes_the_open_erasure(
    snapshot: Snapshot, clock: Clock
) -> None:
    rig = rig_for(snapshot, clock)
    objection = answer(rig, latest(rig, "objection"), SURE[2])
    assert "max/acme" in rig.tracker.blocked()
    assert (latest(rig, "erasure").status_note or "").startswith(BLOCKED_PREFIX)
    assert not (objection.status_note or "").startswith(BLOCKED_PREFIX)


def test_an_unclear_reply_only_asks(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    erasure = answer(rig, latest(rig, "erasure"), MAYBE[1])
    assert rig.tracker.blocked() == {}
    assert erasure.status != "done" and BLOCK_HINT in (erasure.status_note or "")


def test_a_reply_matched_by_its_domain_only_sets_nothing(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock, persons=[ME, CHILD])
    rig.tracker.apply_mail(
        IncomingMail(
            uid=1,
            subject="Ihre Anfrage",
            sender=COMPANY,
            message_id="<a1@acme.example>",
            date=rig.clock.now,
            text=SURE[0],
        )
    )
    assert rig.tracker.blocked() == {}
    notes = [r.status_note or "" for r in rig.store.all() if r.kind == "erasure"]
    assert any(BLOCK_HINT in n for n in notes)


def test_said_plainly_it_is_no_deletion(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    erasure = answer(rig, latest(rig, "erasure"), "Ihre Daten wurden gesperrt statt gelöscht.")
    assert (erasure.status_note or "").startswith(BLOCKED_PREFIX)
    assert "max/acme" in rig.tracker.blocked()


def test_a_negated_one_sets_nothing(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    text = (
        "Ihrem Antrag sind wir nachgekommen. Eine Einschränkung der Verarbeitung anstelle "
        "der Löschung erfolgt nicht."
    )
    erasure = answer(rig, latest(rig, "erasure"), text)
    assert rig.tracker.blocked() == {}
    assert not (erasure.status_note or "").startswith(BLOCKED_PREFIX)


def test_one_mail_for_both_with_a_deletion_sets_nothing(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    erasure, objection = latest(rig, "erasure"), latest(rig, "objection")
    rig.tracker.apply_mail(
        IncomingMail(
            uid=1,
            subject=f"AW: {erasure.reference} und {objection.reference}",
            sender=COMPANY,
            message_id="<a1@acme.example>",
            date=rig.clock.now,
            text="Ihre Daten wurden gelöscht. Anstelle einer Löschung haben wir die "
            "Verarbeitung eingeschränkt.",
        )
    )
    assert rig.tracker.blocked() == {}
    assert BLOCK_HINT in (latest(rig, "erasure").status_note or "")


def test_an_ask_keeps_its_note_the_page_asks_to_check(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    text = "Bitte nutzen Sie für Ihren Antrag unser Web-Formular. Ihre Daten sind gesperrt."
    erasure = answer(rig, latest(rig, "erasure"), text)
    assert erasure.status == "action_needed"
    assert erasure.status_note == replies.FORM_NOTE  # the page reads it word for word
    asked = (
        "Wir haben Ihre Daten nicht gelöscht, sondern gesperrt. Bitte senden Sie uns eine "
        "Kopie Ihres Ausweises."
    )
    objection = answer(rig, latest(rig, "objection"), asked, uid=2)
    assert objection.status == "action_needed" and rig.tracker.blocked() == {}
    app = app_for(rig, snapshot)
    for request in (erasure, objection):
        page = web.render_request(app, "", request.reference)
        assert page is not None and "may say the data is blocked instead of deleted" in page


def test_set_while_a_batch_runs(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    all_done(rig)
    rig.clock.set_day(date(2027, 6, 7))
    due = rig.tracker.due()  # the batch's list, made before the pause between mails
    rig.tracker.block(latest(rig, "objection").reference)
    assert [p.kind for p in due if rig.tracker._withheld(p)] == ["erasure"]


def test_a_renamed_company_shows_and_removes_it(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    all_done(rig)
    rig.tracker.block(latest(rig, "erasure").reference)
    rig.tracker.set_brokers([broker("acme-gmbh", packs=(PACK_ADDRESS_BROKERS,))])
    rig.clock.set_day(date(2027, 6, 7))
    rig.tracker.send_due()
    objection = rig.store.latest("acme-gmbh", "objection", "max")
    assert objection is not None and rig.store.latest("acme-gmbh", "erasure", "max") is None
    app = app_for(rig, snapshot)
    page = web.render_request(app, "", objection.reference)
    assert page is not None and "Remove Sperrvermerk" in page and "Set Sperrvermerk" not in page
    assert 'name="key" value="max/acme"' in page
    web.handle_action(app, {"action": "unblock", "key": "max/acme", "ref": objection.reference})
    assert [p.kind for p in rig.tracker.due()] == ["erasure"]


def test_a_reply_by_domain_after_a_block_is_not_taken_for_sure(
    snapshot: Snapshot, clock: Clock
) -> None:
    rig = rig_for(snapshot, clock)
    rig.tracker.block(latest(rig, "erasure").reference)  # closes the erasure
    rig.tracker.apply_mail(
        IncomingMail(
            uid=1,
            subject="Ihre Anfrage",
            sender=COMPANY,
            message_id="<a1@acme.example>",
            date=rig.clock.now,
            text="Ihre Daten wurden gelöscht.",
        )
    )
    assert latest(rig, "objection").status != "done"  # which request it answers is a guess


def test_the_reply_and_its_block_are_stored_together(
    snapshot: Snapshot, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = rig_for(snapshot, clock)
    real = rig.store.set_meta

    def failing(key: str, value: str | None) -> None:
        if key == META_BLOCKED:
            raise sqlite3.OperationalError("disk I/O error")
        real(key, value)

    monkeypatch.setattr(rig.store, "set_meta", failing)
    erasure = latest(rig, "erasure")
    with contextlib.suppress(sqlite3.OperationalError):
        answer(rig, erasure, SURE[0])
    erasure = latest(rig, "erasure")
    assert erasure.status == "sent"
    assert [m.direction for m in rig.store.messages(erasure.id)] == ["out"]


def test_after_a_block_from_a_reply_replies_by_domain_still_count(
    snapshot: Snapshot, clock: Clock
) -> None:
    rig = rig_for(snapshot, clock)
    answer(rig, latest(rig, "erasure"), SURE[0])  # the company answered the erasure
    rig.tracker.apply_mail(
        IncomingMail(
            uid=2,
            subject="Ihre Anfrage",
            sender=COMPANY,
            message_id="<a2@acme.example>",
            date=rig.clock.now,
            text="Ihr Widerspruch wurde vermerkt.",
        )
    )
    assert latest(rig, "objection").status == "done"


# kept on the blocklist for good, in answer to an erasure request (0.16.1) ----------------

KEPT = [
    "Sehr geehrte Damen und Herren,\n\nnach Art. 21 Abs. 3 DSGVO müssen wir Ihren Namen und "
    "Ihre\nAnschrift in unsere interne Werbesperrliste übernehmen. Diese Angaben\nspeichern "
    "wir dauerhaft und nur für diesen Zweck.\n\nMit freundlichen Grüßen\nIhr Datenschutzteam",
    "Ihr Name und Ihre Anschrift werden dauerhaft in unserer Sperrdatei gespeichert, damit "
    "Sie keine Werbung mehr erhalten.",
    "Wir sind verpflichtet, Name und Anschrift in die Werbesperrliste aufzunehmen und "
    "dauerhaft zu sperren.",
    # naming the request is no deletion
    "Bezüglich Ihrer Löschanfrage vom 01.12. teilen wir mit: Nach Art. 21 Abs. 3 DSGVO "
    "nehmen wir Ihren Namen und Ihre Anschrift in unsere Werbesperrliste auf und speichern "
    "sie dort dauerhaft.",
]
KEEP = (
    " Name und Anschrift werden dauerhaft in unserer Werbesperrliste gespeichert, damit "
    "Sie keine Werbung mehr erhalten."
)
NOT_KEPT = [
    # a deletion in the same mail, said in any way
    "Ihre Daten wurden gelöscht; Name und Anschrift bleiben dauerhaft auf unserer "
    "Werbesperrliste gespeichert.",
    "Ihre Daten werden umgehend gelöscht." + KEEP,
    "Ihrem Löschungsersuchen sind wir nachgekommen." + KEEP,
    "Ihr Löschantrag wurde umgesetzt." + KEEP,
    "Wir haben Ihre Daten, soweit keine gesetzlichen Pflichten bestehen, gelöscht." + KEEP,
    "Ihre Daten sind bei uns nicht mehr gespeichert." + KEEP,
    "Wir haben Ihre Daten aus unserem Bestand genommen." + KEEP,
    # the objection confirmed in the same mail
    "Ihren Widerspruch haben wir vermerkt." + KEEP,
    # "dauerhaft" from another sentence
    "Wir haben Ihre Anschrift in unsere Werbesperrliste aufgenommen und gespeichert. Ihre "
    "übrigen Daten werden dauerhaft gelöscht.",
    # a rule in general, a condition, an offer, a question
    "Bei einem Widerspruch speichern wir Name und Anschrift dauerhaft in unserer Werbesperrliste.",
    "Grundsätzlich werden Name und Anschrift dauerhaft in unserer Werbesperrliste gespeichert.",
    "Mit Ihrer Einwilligung speichern wir Ihre Anschrift dauerhaft in unserer Werbesperrliste.",
    "Wir bieten Ihnen an, Ihre Anschrift dauerhaft in unserer Werbesperrliste zu speichern.",
    "Sollen wir Ihre Anschrift dauerhaft in unserer Werbesperrliste speichern?",
    # a part missing
    "Wir haben Ihre Anschrift in unsere Werbesperrliste aufgenommen und gespeichert.",
    "Ihre Anschrift steht dauerhaft auf unserer Werbesperrliste.",
    "Ihre Anschrift wird dauerhaft auf der Robinsonliste gespeichert.",
    # negated, a condition, an offer
    "Ihre Anschrift wird nicht dauerhaft in der Sperrliste gespeichert.",
    "Sofern Sie es wünschen, speichern wir Ihre Anschrift dauerhaft in unserer Werbesperrliste.",
    "Auf Wunsch können wir Ihre Anschrift dauerhaft in unserer Sperrliste speichern.",
    # in two paragraphs
    "Wir führen eine Werbesperrliste.\n\nUnterlagen speichern wir dauerhaft im Archiv.",
]


@pytest.mark.parametrize("text", KEPT)
def test_kept_on_the_blocklist_answers_an_erasure(text: str) -> None:
    assert replies.classify(mail(text), "erasure").blocked == "sure"
    ours = IncomingMail(
        uid=1, subject="AW: Antrag auf Löschung personenbezogener Daten", sender=COMPANY, text=text
    )
    assert replies.classify(ours, "erasure").blocked == "sure"  # our subject is no deletion
    auto = IncomingMail(uid=1, subject="", sender=COMPANY, text=text, auto_submitted=True)
    assert replies.classify(auto, "erasure").blocked != "sure"
    # to an objection or an access request it is the usual confirmation
    assert replies.classify(mail(text), "objection").blocked is None
    assert replies.classify(mail(text), "access").blocked is None


@pytest.mark.parametrize("text", NOT_KEPT)
def test_not_kept_on_the_blocklist(text: str) -> None:
    assert replies.classify(mail(text), "erasure").blocked != "sure"


def test_the_erasure_answer_sets_it(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    erasure = answer(rig, latest(rig, "erasure"), KEPT[0])
    assert erasure.status == "done" and (erasure.status_note or "").startswith(BLOCKED_PREFIX)
    assert rig.tracker.blocked()["max/acme"]["by"] == "reply"
    assert latest(rig, "objection").status == "sent"


def test_the_objection_answer_sets_nothing(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    objection = answer(rig, latest(rig, "objection"), KEPT[0])
    assert rig.tracker.blocked() == {}
    assert not (objection.status_note or "").startswith(BLOCKED_PREFIX)
    assert latest(rig, "erasure").status == "sent"
    page = web.render_request(app_for(rig, snapshot), "", objection.reference)
    assert page is not None and "may say the data is blocked" not in page


def test_kept_on_the_blocklist_by_domain_only_sets_nothing(
    snapshot: Snapshot, clock: Clock
) -> None:
    rig = rig_for(snapshot, clock, persons=[ME, CHILD])
    rig.tracker.apply_mail(
        IncomingMail(
            uid=1,
            subject="Ihre Anfrage",
            sender=COMPANY,
            message_id="<a1@acme.example>",
            date=rig.clock.now,
            text=KEPT[1],
        )
    )
    assert rig.tracker.blocked() == {}


def test_kept_on_the_blocklist_without_a_reference_sets_nothing(
    snapshot: Snapshot, clock: Clock
) -> None:
    rig = rig_for(snapshot, clock)
    rig.tracker.set_status(latest(rig, "objection").reference, "done")
    rig.tracker.apply_mail(  # only the erasure is open: matched by its domain, no reference
        IncomingMail(
            uid=1,
            subject="Ihr Werbewiderspruch",
            sender=COMPANY,
            message_id="<a1@acme.example>",
            date=rig.clock.now,
            text=KEPT[1],
        )
    )
    assert rig.tracker.blocked() == {}


def test_kept_on_the_blocklist_for_both_requests_sets_nothing(
    snapshot: Snapshot, clock: Clock
) -> None:
    rig = rig_for(snapshot, clock)
    erasure, objection = latest(rig, "erasure"), latest(rig, "objection")
    rig.tracker.apply_mail(
        IncomingMail(
            uid=1,
            subject=f"AW: {erasure.reference} und {objection.reference}",
            sender=COMPANY,
            message_id="<a1@acme.example>",
            date=rig.clock.now,
            text="Ihren Widerspruch haben wir vermerkt." + KEEP,
        )
    )
    assert rig.tracker.blocked() == {}
