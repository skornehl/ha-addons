"""Companies that get the access request only (directory.ACCESS_ONLY): credit
agencies whatever list they are on; their open requests of other kinds are closed."""

from __future__ import annotations

import dataclasses
from datetime import timedelta

from broker_requests import config, directory, letters, todo, web
from broker_requests.directory import (
    PACK_ADDRESS_BROKERS,
    PACK_CREDIT_AGENCIES,
    PACK_MARKETING_TRADERS,
    PACK_MORE_ADDRESS_BROKERS,
    Snapshot,
)
from broker_requests.mailbox import IncomingMail
from broker_requests.store import Request
from conftest import CHILD, ME, Clock, Rig, broker, options

REGIS24 = "regis24"
NOTE = (
    "Closed: Regis24 is a credit agency, only access requests (no advertising use confirmed "
    "08.12.2026)"
)


def by_slug(brokers: list[directory.Broker]) -> dict[str, directory.Broker]:
    return {b.slug: b for b in brokers}


def test_regis24_gets_the_access_request_only(snapshot: Snapshot) -> None:
    assert REGIS24 in snapshot.packs[PACK_ADDRESS_BROKERS]  # the source still lists it
    regis24 = by_slug(directory.brokers(snapshot, packs=directory.PACKS))[REGIS24]
    assert regis24.packs == (PACK_CREDIT_AGENCIES,)
    assert letters.plan(regis24) == ("access",)
    # a person with the address traders only gets nothing from it, like from any
    # credit agency
    assert REGIS24 not in by_slug(directory.brokers(snapshot, packs=[PACK_ADDRESS_BROKERS]))


def test_a_list_update_does_not_change_it(snapshot: Snapshot) -> None:
    updated = dataclasses.replace(
        snapshot,
        packs={
            **snapshot.packs,
            PACK_MORE_ADDRESS_BROKERS: [*snapshot.packs[PACK_MORE_ADDRESS_BROKERS], REGIS24],
            PACK_MARKETING_TRADERS: [*snapshot.packs[PACK_MARKETING_TRADERS], REGIS24],
        },
    )
    regis24 = by_slug(directory.brokers(updated, packs=directory.PACKS))[REGIS24]
    assert letters.plan(regis24) == ("access",)


def earlier_request(rig: Rig, kind: str, person: str = "max") -> Request:
    """A request sent before Regis24 got access requests only."""
    sent = rig.clock.now - timedelta(days=10)
    request = rig.store.add_request(
        reference=f"2026-REGIS{kind[:3].upper()}{person[:1].upper()}",
        broker_slug=REGIS24,
        broker_name="Regis24 GmbH",
        kind=kind,
        recipient="datenschutz@regis24.de",
        cycle=1,
        message_id=None,
        sent_at=sent,
        sent_on=sent.date(),
        deadline=sent.date() + timedelta(days=31),
        body="Text",
        subject="Antrag",
        person_id=person,
    )
    rig.store.update(request.id, rig.clock.now, status="reply_received")
    found = rig.store.by_reference(request.reference)
    assert found is not None
    return found


def test_open_requests_of_other_kinds_are_closed(snapshot: Snapshot, clock: Clock) -> None:
    rig = Rig(snapshot, config.from_mapping(options(persons=[ME, CHILD])), clock)
    access = earlier_request(rig, "access")
    objection = earlier_request(rig, "objection")
    erasure = earlier_request(rig, "erasure", "kind1")
    events = len(rig.reporter.events)
    rig.tracker.check_deadlines()
    for request in (objection, erasure):
        closed = rig.store.by_reference(request.reference)
        assert closed is not None
        assert closed.status == "done"
        assert closed.status_note == NOTE
        assert closed.admonition_text is None
        assert ">Closed</span>" in web._status_badge(closed)
    kept = rig.store.by_reference(access.reference)
    assert kept is not None and kept.status == "reply_received" and kept.status_note is None
    assert "done" not in rig.reporter.kinds()[events:]  # Regis24 confirmed nothing
    assert all(
        not s.key.startswith((f"max/{REGIS24}/objection", f"kind1/{REGIS24}/"))
        for s in todo.tracker_steps(rig.tracker)
    )
    # set back to open by hand: closed again
    rig.tracker.set_status(objection.reference, "reply_received")
    rig.tracker.check_deadlines()
    again = rig.store.by_reference(objection.reference)
    assert again is not None and again.status == "done"
    # the access request keeps its cycle; nothing else ever goes out to Regis24
    rig.tracker.set_status(access.reference, "done")
    clock.advance(days=400)
    planned = [(p.person.key, p.kind) for p in rig.tracker.due() if p.broker.slug == REGIS24]
    assert planned == [("max", "access")]


def test_a_broker_of_yours_under_the_slug_keeps_its_kinds(snapshot: Snapshot, clock: Clock) -> None:
    own = broker(REGIS24, "privacy@own.example", name="Own Regis", source="custom",
                 requests=("erasure",))  # fmt: skip
    rig = Rig(snapshot, config.from_mapping(options()), clock, brokers=[own])
    rig.tracker.send_due()
    rig.tracker.check_deadlines()
    request = rig.store.latest(REGIS24, "erasure", "max")
    assert request is not None and request.status == "sent"


def test_your_own_broker_under_the_slug_is_kept(snapshot: Snapshot) -> None:
    own = broker(REGIS24, "privacy@own.example", name="Own Regis", source="custom",
                 requests=("erasure",))  # fmt: skip
    found = by_slug(directory.brokers(snapshot, packs=[PACK_ADDRESS_BROKERS], custom=[own]))
    assert found[REGIS24] is own
    # with the credit agencies, Regis24 of the list comes first, as for any slug
    both = by_slug(directory.brokers(snapshot, packs=directory.PACKS, custom=[own]))
    assert both[REGIS24].source == "datenanfragen"


def test_a_reply_without_reference_does_not_close_the_access_request(
    snapshot: Snapshot, clock: Clock
) -> None:
    rig = Rig(snapshot, config.from_mapping(options()), clock)
    access = earlier_request(rig, "access")
    earlier_request(rig, "objection")
    rig.tracker.check_deadlines()  # closes the objection
    rig.tracker.apply_mail(
        IncomingMail(
            uid=5,
            subject="Ihr Schreiben",
            sender="datenschutz@regis24.de",
            message_id="<regis24-1@example>",
            text="Wir bestätigen Ihnen, dass Ihr Widerspruch vermerkt wurde.",
        )
    )
    kept = rig.store.by_reference(access.reference)
    assert kept is not None and kept.status != "done"
