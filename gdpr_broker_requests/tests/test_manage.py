"""Managing requests on the page: delete one for good (it is not sent again) and
choose which statuses the overview shows. Invented persons, a fake mail server."""

from __future__ import annotations

import dataclasses

import pytest

from broker_requests import config, web
from broker_requests.directory import PACK_ADDRESS_BROKERS, Snapshot
from broker_requests.mailbox import IncomingMail
from broker_requests.store import Request
from broker_requests.web import App
from conftest import CHILD, ME, Clock, Rig, broker, options


def rig_for(snapshot: Snapshot, clock: Clock) -> Rig:
    cfg = config.from_mapping(
        options(persons=[ME, {**CHILD, "address_brokers": True}], resend_months=6)
    )
    rep = broker("rep", "article27@rep.example", name="Rep Ltd", packs=(PACK_ADDRESS_BROKERS,))
    acme = broker("acme", "datenschutz@acme.example", packs=(PACK_ADDRESS_BROKERS,))
    rig = Rig(snapshot, cfg, clock, brokers=[rep, acme])
    rig.tracker.send_due()
    return rig


def app_for(rig: Rig, snapshot: Snapshot) -> App:
    return App(tracker=rig.tracker, snapshot=lambda: snapshot, update_directory=list)


def latest(rig: Rig, slug: str, kind: str, person: str = "max") -> Request:
    request = rig.store.latest(slug, kind, person)
    assert request is not None
    return request


# delete --------------------------------------------------------------------------------


def test_a_deleted_request_is_gone_and_not_sent_again(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    erasure = latest(rig, "rep", "erasure")
    objection = latest(rig, "rep", "objection")
    sent = len(rig.sender.sent)
    for request in (erasure, objection):
        rig.tracker.delete_request(request.reference)
        assert rig.store.by_reference(request.reference) is None
        assert rig.store.messages(request.id) == []
    assert set(rig.tracker.deleted()) == {"max/rep/erasure", "max/rep/objection"}
    assert rig.tracker.send_due() == 0  # "rep" is still in the plan: nothing new
    clock.advance(days=400)  # long past the re-send cycle
    assert "rep" not in {(p.broker.slug) for p in rig.tracker.due() if p.person.key == "max"}
    assert len(rig.sender.sent) == sent
    # the other person's requests to the same company stay
    assert latest(rig, "rep", "erasure", "kind1").status == "sent"
    kinds = [kind for kind, _data in rig.reporter.events]
    assert kinds.count("deleted") == 2
    assert f"request_{erasure.reference}" in rig.reporter.dismissed


def test_allow_again(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    erasure = latest(rig, "rep", "erasure")
    rig.tracker.delete_request(erasure.reference)
    assert rig.tracker.allow_again("max/rep/erasure") == "Rep Ltd"
    assert rig.tracker.deleted() == {}
    assert rig.tracker.send_due() == 1  # due again at once: it has no request now
    with pytest.raises(ValueError, match="not among the deleted"):
        rig.tracker.allow_again("max/rep/erasure")


def test_a_request_on_its_way_cannot_be_deleted(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    request = latest(rig, "rep", "erasure")
    rig.store.update(request.id, clock.now, pending=1)
    with pytest.raises(ValueError, match="on its way"):
        rig.tracker.delete_request(request.reference)
    with pytest.raises(KeyError):
        rig.tracker.delete_request("2026-NOSUCHRF")


def test_the_page_deletes_after_a_question(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    app = app_for(rig, snapshot)
    request = latest(rig, "rep", "objection")
    page = web.render_request(app, "/base", request.reference)
    assert page is not None
    form = page.split('value="delete_request"')[0].rsplit("<form", 1)[1]
    assert "return confirm(" in form and "cannot be undone" in form
    assert web.handle_action(app, {"action": "delete_request", "ref": request.reference}) == ""
    assert any(m.startswith("Deleted the request") for m in app.pop_flash())
    overview = web.render_index(app, "/base")
    assert "<h2>Deleted requests (1)</h2>" in overview
    assert 'name="key" value="max/rep/objection"' in overview
    web.handle_action(app, {"action": "allow_again", "key": "max/rep/objection"})
    assert "Deleted requests" not in web.render_index(app, "/base")


def test_a_mail_about_a_deleted_request_lands_nowhere(snapshot: Snapshot, clock: Clock) -> None:
    """The company answers the request you deleted: its reference is unknown now, but
    the mail must not go to the company's other request by its domain."""
    rig = rig_for(snapshot, clock)
    erasure = latest(rig, "acme", "erasure")
    objection = latest(rig, "acme", "objection")
    rig.tracker.delete_request(erasure.reference)
    for uid, mail in enumerate(
        [
            {"subject": f"AW: Antrag (Mein Zeichen: {erasure.reference})"},
            {"subject": "AW: Ihr Antrag", "in_reply_to": (erasure.message_id or "",)},
        ],
        start=1,
    ):
        found = rig.tracker.apply_mail(
            IncomingMail(
                uid=uid,
                sender="datenschutz@acme.example",
                message_id=f"<gone{uid}@acme.example>",
                text="Wir haben Ihre Daten gelöscht.",
                **mail,  # type: ignore[arg-type]
            )
        )
        assert found == 0
    assert latest(rig, "acme", "objection").status == "sent"
    assert rig.store.messages(objection.id)[-1].direction == "out"
    # a mail about the other request still counts
    assert (
        rig.tracker.apply_mail(
            IncomingMail(
                uid=9,
                subject=f"AW: Widerspruch (Mein Zeichen: {objection.reference})",
                sender="datenschutz@acme.example",
                message_id="<kept@acme.example>",
                text="Widerspruch vermerkt.",
            )
        )
        == 1
    )


def test_a_renamed_company_stays_deleted(snapshot: Snapshot, clock: Clock) -> None:
    """A list update gives the company a new slug with the same address: the request
    you deleted under the old one is not sent again."""
    rig = rig_for(snapshot, clock)
    rig.tracker.delete_request(latest(rig, "rep", "erasure").reference)
    renamed = broker(
        "rep-new", "article27@rep.example", name="Rep Ltd", packs=(PACK_ADDRESS_BROKERS,)
    )
    acme = broker("acme", "datenschutz@acme.example", packs=(PACK_ADDRESS_BROKERS,))
    rig.tracker.set_brokers([renamed, acme])
    due = {(p.person.key, p.broker.slug, p.kind) for p in rig.tracker.due()}
    assert ("max", "rep-new", "erasure") not in due
    assert ("kind1", "rep-new", "erasure") not in due  # still has its own request


def test_a_deleted_letter_is_not_due_by_post(snapshot: Snapshot, clock: Clock) -> None:
    cfg = config.from_mapping(options())
    paper = broker("paper", "", name="Paper AG", packs=(PACK_ADDRESS_BROKERS,))
    paper = dataclasses.replace(paper, postal_address="Postfach 1\n12345 Musterstadt")
    rig = Rig(snapshot, cfg, clock, brokers=[paper])
    letter = next(p for p in rig.tracker.post_due() if p.kind == "erasure")
    reference = rig.tracker.post_reference(letter, printing=True)
    rig.tracker.mark_posted("max", "paper", "erasure", clock.today())
    request = rig.store.by_reference(reference)
    assert request is not None
    rig.tracker.delete_request(reference)
    clock.advance(days=400)
    assert ("paper", "erasure") not in {(p.broker.slug, p.kind) for p in rig.tracker.post_due()}


# the status filter ---------------------------------------------------------------------


def test_the_overview_hides_the_statuses_you_untick(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    done = latest(rig, "acme", "erasure")
    rig.tracker.set_status(done.reference, "done")
    app = app_for(rig, snapshot)
    total = len(rig.store.all())
    page = web.render_index(app, "/base")
    assert f"<h2>Requests ({total})</h2>" in page
    assert 'name="show_done" value=1 checked' in page
    assert done.reference in page
    # untick "Done"; every other box stays ticked
    form = {"action": "status_filter", **{f"show_{s}": "1" for s in ("sent", "reply_received")}}
    form |= {"show_action_needed": "1", "show_overdue": "1"}
    web.handle_action(app, form)
    assert app.pop_flash() == ["Hidden in the overview: Done."]
    page = web.render_index(app, "/base")
    assert f"<h2>Requests ({total - 1} of {total})</h2>" in page
    assert f"?ref={done.reference}" not in page
    assert 'name="show_done" value=1>' in page  # unticked
    # kept: a new page (as after a restart) reads it from the store
    again = web.render_index(app_for(rig, snapshot), "/base")
    assert f"?ref={done.reference}" not in again
    # all unticked
    web.handle_action(app, {"action": "status_filter"})
    assert "All requests are hidden" in web.render_index(app, "/base")
    web.handle_action(app, {"action": "status_filter", **{f"show_{s}": "1" for s in web.STATUSES}})
    assert app.pop_flash()[-1] == "All requests shown."
    assert rig.tracker.hidden_statuses() == frozenset()
