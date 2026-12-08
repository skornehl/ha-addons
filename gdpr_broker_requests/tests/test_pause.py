"""Pausing companies, unknown exclude_brokers slugs and the more-address-brokers pack.

Only invented placeholder people: Max Mustermann and the minor Erika Mustermann.
"""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest

from broker_requests import config, directory, letters, web
from broker_requests.__main__ import build_brokers, option_warnings
from broker_requests.directory import PACK_MORE_ADDRESS_BROKERS, Snapshot
from broker_requests.tracker import META_HELD, META_PAUSED, Tracker
from broker_requests.web import App
from conftest import CHILD, ME, Clock, Rig, broker, options

ACXIOM = "Acxiom Deutschland GmbH"


def make_app(rig: Rig, snapshot: Snapshot) -> App:
    return App(tracker=rig.tracker, snapshot=lambda: snapshot, update_directory=list)


def keys(planned: list[Any]) -> set[tuple[str, str]]:
    return {(p.person.key, p.broker.slug) for p in planned}


@pytest.fixture
def two(snapshot: Snapshot, clock: Clock) -> Rig:
    return Rig(snapshot, config.from_mapping(options(persons=[ME, CHILD])), clock)


# tracker ------------------------------------------------------------------------


def test_a_paused_company_gets_nothing_new(rig: Rig) -> None:
    assert ("max", "acxiom") in keys(rig.tracker.due())
    assert rig.tracker.pause("acxiom") == ACXIOM
    assert "acxiom" not in {p.broker.slug for p in rig.tracker.due()}
    assert keys(rig.tracker.paused_due()) == {("max", "acxiom")}
    assert rig.tracker.send_due() == 25
    assert all("acxiom" not in str(m["To"]) for m in rig.sender.sent)
    # kept in the store in /data: a restart still knows it
    again = Tracker(rig.cfg, rig.store, list(rig.tracker.brokers.values()), {})
    assert again.paused() == {"acxiom"}
    assert rig.tracker.resume("acxiom") == ACXIOM
    assert rig.store.get_meta(META_PAUSED) is None
    assert {p.broker.slug for p in rig.tracker.due()} == {"acxiom"}


def test_a_pause_also_stops_the_re_send(rig: Rig) -> None:
    rig.tracker.send_due()
    for request in rig.store.all():
        rig.tracker.set_status(request.reference, "done")
    rig.clock.set_day(date(2027, 7, 8))
    assert ("max", "schufa") in keys(rig.tracker.due())
    rig.tracker.pause("schufa")
    assert ("max", "schufa") not in keys(rig.tracker.due())
    assert {p.cycle for p in rig.tracker.paused_due()} == {2}


def test_a_pause_during_a_running_batch_counts(rig: Rig) -> None:
    def pause_while_waiting(seconds: float) -> None:
        rig.slept.append(seconds)
        rig.tracker.pause("schufa")  # clicked on the page between two mails

    rig.tracker._sleep = pause_while_waiting
    assert rig.tracker.send_due() == 26
    assert all("schufa" not in str(m["To"]) for m in rig.sender.sent)
    assert keys(rig.tracker.paused_due()) == {("max", "schufa")}


def test_pause_for_one_person(two: Rig) -> None:
    two.tracker.pause("acxiom", "kind1")
    due = keys(two.tracker.due())
    assert ("max", "acxiom") in due
    assert ("kind1", "acxiom") not in due
    assert keys(two.tracker.paused_due()) == {("kind1", "acxiom")}
    two.tracker.resume("acxiom", "kind1")
    assert ("kind1", "acxiom") in keys(two.tracker.due())
    # resuming for everybody also ends the pauses of single persons
    two.tracker.pause("acxiom", "kind1")
    two.tracker.pause("acxiom", "max")
    two.tracker.pause("schufa", "max")
    two.tracker.pause("acxiom")
    two.tracker.resume("acxiom")
    assert two.tracker.paused() == {"max/schufa"}


def test_pause_checks_company_and_person(rig: Rig) -> None:
    with pytest.raises(KeyError):
        rig.tracker.pause("no-such-company")
    with pytest.raises(KeyError):
        rig.tracker.pause("acxiom", "nobody")
    assert rig.tracker.resume("gone-company") == "gone-company"  # old keys can be cleared
    assert rig.tracker.paused() == set()


def test_a_paused_held_company_stays_held(rig: Rig) -> None:
    rig.store.set_meta(META_HELD, "max/acxiom")
    assert {p.broker.slug for p in rig.tracker.held_due()} == {"acxiom"}
    rig.tracker.pause("acxiom")
    assert rig.tracker.held_due() == []
    rig.tracker.resume("acxiom")
    assert {p.broker.slug for p in rig.tracker.held_due()} == {"acxiom"}


def _overdue_acxiom(rig: Rig) -> str:
    rig.tracker.send_due()
    rig.clock.set_day(date(2027, 1, 8))
    rig.tracker.check_deadlines()
    return next(
        r.reference
        for r in rig.store.all()
        if r.broker_slug == "acxiom" and r.status == "overdue" and r.admonition_text
    )


def test_no_admonition_to_a_paused_company(rig: Rig, snapshot: Snapshot) -> None:
    reference = _overdue_acxiom(rig)
    rig.tracker.pause("acxiom")
    sent = len(rig.sender.sent)
    with pytest.raises(ValueError, match="paused"):
        rig.tracker.send_admonition(reference)
    assert len(rig.sender.sent) == sent
    detail = web.render_request(make_app(rig, snapshot), "", reference)
    assert detail is not None
    assert "This company is paused" in detail
    assert "Send admonition</button>" not in detail
    rig.tracker.resume("acxiom")
    rig.tracker.send_admonition(reference)
    assert len(rig.sender.sent) == sent + 1


def _overdue(rig: Rig) -> str:
    rig.tracker.send_due()
    rig.clock.set_day(date(2027, 1, 8))
    rig.tracker.check_deadlines()
    return next(r.reference for r in rig.store.all() if r.admonition_text)


def test_the_pause_follows_a_new_slug(snapshot: Snapshot, cfg: config.Config, clock: Clock) -> None:
    rig = Rig(snapshot, cfg, clock, brokers=[broker(packs=("address-brokers",))])
    reference = _overdue(rig)
    # upstream renamed the company; the page now lists and pauses the new slug
    rig.tracker.set_brokers([broker("acme-adress", packs=("address-brokers",))])
    rig.tracker.pause("acme-adress")
    request = rig.store.by_reference(reference)
    assert request is not None
    assert rig.tracker.request_paused(request)
    with pytest.raises(ValueError, match="paused"):
        rig.tracker.send_admonition(reference)
    detail = web.render_request(make_app(rig, snapshot), "", reference)
    assert detail is not None
    assert "This company is paused" in detail


def test_a_shared_mailbox_does_not_share_the_pause(
    snapshot: Snapshot, cfg: config.Config, clock: Clock
) -> None:
    one = broker("one", "dsb@group.example", name="One GmbH", packs=("address-brokers",))
    two = broker("two", "dsb@group.example", name="Two GmbH", packs=("address-brokers",))
    rig = Rig(snapshot, cfg, clock, brokers=[one, two])
    rig.tracker.send_due()
    rig.tracker.pause("two")
    first = next(r for r in rig.store.all() if r.broker_slug == "one")
    assert not rig.tracker.request_paused(first)


# page ---------------------------------------------------------------------------


def test_companies_section_pauses_and_resumes(rig: Rig, snapshot: Snapshot) -> None:
    app = make_app(rig, snapshot)
    page = web.render_index(app, "")
    assert "Companies (16)" in page  # every company with an e-mail address
    assert "<code>acxiom</code>" in page
    assert "0 paused" in page
    assert web.handle_action(app, {"action": "pause", "slug": "acxiom"}) == ""
    assert app.pop_flash() == [f"Paused {ACXIOM}: the app sends it nothing new."]
    page = web.render_index(app, "")
    assert "1 paused" in page
    assert "Due, sent at the next run (25)" in page
    assert f"2 more mails wait for paused companies ({ACXIOM})" in page
    web.handle_action(app, {"action": "resume", "slug": "acxiom"})
    assert app.pop_flash() == [f"Resumed {ACXIOM}."]
    assert "Due, sent at the next run (27)" in web.render_index(app, "")


def test_companies_section_per_person(two: Rig, snapshot: Snapshot) -> None:
    app = make_app(two, snapshot)
    page = web.render_index(app, "")
    assert "Companies (16)" in page
    assert "<th>Persons</th>" in page
    child = web.render_index(app, "", "kind1")
    assert "Companies (11)" in child  # address traders only, Ikadis by letter
    assert "<th>Persons</th>" not in child
    web.handle_action(app, {"action": "pause", "slug": "acxiom", "person": "kind1"})
    assert app.pop_flash() == [f"Paused {ACXIOM} for kind1: the app sends it nothing new."]
    assert two.tracker.paused() == {"kind1/acxiom"}
    assert "Paused for kind1" in web.render_index(app, "")
    assert "<td>Paused</td>" in web.render_index(app, "", "kind1")
    web.handle_action(app, {"action": "pause", "slug": "acxiom"})
    assert "Paused for everybody" in web.render_index(app, "", "kind1")


def test_pause_of_an_unknown_company_is_refused(rig: Rig, snapshot: Snapshot) -> None:
    with pytest.raises(KeyError):
        web.handle_action(make_app(rig, snapshot), {"action": "pause", "slug": "<x>"})


# options ------------------------------------------------------------------------


def test_unknown_exclude_brokers_give_a_warning(snapshot: Snapshot) -> None:
    cfg = config.from_mapping(
        options(
            exclude_brokers=["schufa", "nope", "custom-own", "panadress"],
            custom_brokers=[{"name": "Own", "email": "datenschutz@own.example"}],
        )
    )
    assert option_warnings(snapshot, cfg) == [
        "exclude_brokers: no company with the slug nope. The page lists the slugs under Companies."
    ]
    assert option_warnings(snapshot, config.from_mapping(options())) == []


def test_more_address_brokers_only_for_who_wants_them(snapshot: Snapshot, clock: Clock) -> None:
    cfg = config.from_mapping(options(persons=[ME, {**CHILD, "more_address_brokers": True}]))
    rig = Rig(snapshot, cfg, clock, brokers=build_brokers(snapshot, cfg))
    due = rig.tracker.due()
    more = [p for p in due if PACK_MORE_ADDRESS_BROKERS in p.broker.packs]
    assert {p.person.key for p in more} == {"kind1"}
    assert len(more) == 2 * 27  # ContactOut waits for its profile check
    waiting = rig.tracker.profile_waiting()
    assert {(p.person.key, p.broker.slug) for p in waiting} == {("kind1", "contactout")}
    assert len([p for p in due if p.person.key == "max"]) == 27


def test_switching_the_pack_on_holds_its_companies(snapshot: Snapshot, clock: Clock) -> None:
    cfg = config.from_mapping(options())
    rig = Rig(snapshot, cfg, clock, brokers=build_brokers(snapshot, cfg))
    assert rig.tracker.send_due() == 27
    on = config.from_mapping(options(persons=[{**ME, "more_address_brokers": True}]))
    rig.tracker.cfg = on  # the option is switched on and the app restarts
    held = rig.tracker.set_brokers(build_brokers(snapshot, on), hold_new=True)
    assert len(held) == 28
    assert rig.tracker.due() == []
    assert len(rig.tracker.held_due()) == 2 * 28
    assert directory.PACK_MORE_ADDRESS_BROKERS in on.packs


def test_switching_more_credit_agencies_on_holds_them(snapshot: Snapshot, clock: Clock) -> None:
    cfg = config.from_mapping(options())
    rig = Rig(snapshot, cfg, clock, brokers=build_brokers(snapshot, cfg))
    assert rig.tracker.send_due() == 27
    on = config.from_mapping(options(persons=[{**ME, "more_credit_agencies": True}]))
    rig.tracker.cfg = on
    held = rig.tracker.set_brokers(build_brokers(snapshot, on), hold_new=True)
    assert len(held) == 4
    assert rig.tracker.due() == []
    held_due = rig.tracker.held_due()
    assert len(held_due) == 4
    assert {p.kind for p in held_due} == {"access"}


def test_switching_marketing_traders_on_holds_them(snapshot: Snapshot, clock: Clock) -> None:
    cfg = config.from_mapping(options())
    rig = Rig(snapshot, cfg, clock, brokers=build_brokers(snapshot, cfg))
    assert rig.tracker.send_due() == 27
    on = config.from_mapping(options(persons=[{**ME, "marketing_traders": True}]))
    rig.tracker.cfg = on
    held = rig.tracker.set_brokers(build_brokers(snapshot, on), hold_new=True)
    assert len(held) == 21
    assert rig.tracker.due() == []
    held_due = rig.tracker.held_due()
    assert len(held_due) == 2 * 21
    assert {p.kind for p in held_due} == {"erasure", "objection"}


def test_the_paper_copy_of_a_marketing_erasure_keeps_the_blocklist_sentence(
    snapshot: Snapshot, clock: Clock
) -> None:
    cfg = config.from_mapping(options(persons=[{**ME, "marketing_traders": True}]))
    rig = Rig(snapshot, cfg, clock, brokers=build_brokers(snapshot, cfg))
    rig.tracker.send_due()
    request = next(
        r for r in rig.store.all() if r.broker_slug == "geminidirect" and r.kind == "erasure"
    )
    body = rig.tracker.request_letter(request).body
    assert letters.KEEP_BLOCKLIST in body
    assert "Adresse: " in body  # GEMINI DIRECT works with postal data


def test_the_letter_by_post_to_an_address_trader_keeps_the_blocklist_sentence(rig: Rig) -> None:
    by_post = [p for p in rig.tracker.post_due() if p.broker.slug == "universum-business"]
    assert {p.kind for p in by_post} == {"erasure", "objection"}
    for planned in by_post:
        body = rig.tracker.preview(planned, "2026-ABCDEFGH").body
        assert (letters.KEEP_BLOCKLIST in body) == (planned.kind == "erasure"), planned.kind
