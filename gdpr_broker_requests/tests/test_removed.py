"""Companies removed for good (directory.REMOVED): out of every pack, open requests closed."""

from __future__ import annotations

import dataclasses

from broker_requests import __main__ as app_main
from broker_requests import config, directory, todo, web
from broker_requests.directory import PACK_ADDRESS_BROKERS, PACK_MARKETING_TRADERS, Snapshot
from conftest import Clock, Rig, broker, options

BLUELEADS = "4wave"


def blueleads() -> directory.Broker:
    return broker(
        BLUELEADS,
        "datenschutz@blueleads.example",
        name="blueleads GmbH",
        packs=(PACK_ADDRESS_BROKERS,),
    )


def other() -> directory.Broker:
    return broker(
        "listco", "datenschutz@listco.example", name="Listco", packs=(PACK_ADDRESS_BROKERS,)
    )


def test_blueleads_is_in_no_pack(snapshot: Snapshot) -> None:
    assert BLUELEADS in directory.REMOVED
    assert all(BLUELEADS not in members for members in snapshot.packs.values())
    assert BLUELEADS not in snapshot.checked
    assert len(snapshot.packs[PACK_MARKETING_TRADERS]) == 22


def test_a_list_update_does_not_bring_it_back(snapshot: Snapshot) -> None:
    record = {"slug": BLUELEADS, "name": "blueleads GmbH", "email": "datenschutz@blueleads.example"}
    updated = dataclasses.replace(
        snapshot,
        packs={
            **snapshot.packs,
            PACK_ADDRESS_BROKERS: [*snapshot.packs[PACK_ADDRESS_BROKERS], BLUELEADS],
        },
        companies={**snapshot.companies, BLUELEADS: record},
    )
    assert BLUELEADS not in {b.slug for b in directory.brokers(updated, packs=directory.PACKS)}


def test_open_requests_to_a_removed_company_are_closed(
    snapshot: Snapshot,
    cfg,  # type: ignore[no-untyped-def]
    clock: Clock,
) -> None:
    rig = Rig(snapshot, cfg, clock, brokers=[blueleads(), other()])
    rig.tracker.send_due()
    erasure = rig.store.latest(BLUELEADS, "erasure", "max")
    objection = rig.store.latest(BLUELEADS, "objection", "max")
    assert erasure is not None and objection is not None
    rig.tracker.set_status(erasure.reference, "action_needed", "The mail bounced.")
    rig.tracker.close_removed()  # still on the list: nothing happens
    assert {r.broker_slug for r in rig.store.open()} == {BLUELEADS, "listco"}

    rig.tracker.set_brokers([other()])  # the update without it
    clock.advance(days=40)  # past every deadline
    rig.tracker.check_deadlines()
    assert {r.broker_slug for r in rig.store.open()} == {"listco"}
    for reference in (erasure.reference, objection.reference):
        closed = rig.store.by_reference(reference)
        assert closed is not None
        assert closed.status == "done"
        assert closed.status_note is not None
        assert closed.status_note.startswith("Closed: company removed from the list.")
        assert "blueleads-service.com does not exist" in closed.status_note
        assert closed.admonition_text is None  # no admonition
        assert ">Closed</span>" in web._status_badge(closed)  # not "Deletion confirmed"
    assert all(not s.key.startswith(f"max/{BLUELEADS}/") for s in todo.tracker_steps(rig.tracker))
    clock.advance(days=400)  # long past the re-send cycle: nothing new for it
    assert BLUELEADS not in {p.broker.slug for p in rig.tracker.due()}
    assert BLUELEADS not in {p.broker.slug for p in rig.tracker.post_due()}


def test_exclude_brokers_may_name_a_removed_slug(snapshot: Snapshot) -> None:
    cfg = config.from_mapping(options(exclude_brokers=[BLUELEADS, "nope"]))
    warnings = app_main.option_warnings(snapshot, cfg)
    assert warnings and "nope" in warnings[0] and BLUELEADS not in warnings[0]


def test_a_custom_broker_on_the_list_gets_a_hint(snapshot: Snapshot) -> None:
    own = {"name": "Rohner", "email": "office@rohner.biz", "requests": "erasure"}
    cfg = config.from_mapping(options(custom_brokers=[own]))
    warnings = app_main.option_warnings(snapshot, cfg)
    assert len(warnings) == 1
    assert "Rohner Direktpartner (Hans Rohner)" in warnings[0]
    assert "you can remove yours" in warnings[0]


def test_only_requests_the_app_closed_show_as_closed(
    snapshot: Snapshot,
    cfg,  # type: ignore[no-untyped-def]
    clock: Clock,
) -> None:
    rig = Rig(snapshot, cfg, clock, brokers=[blueleads()])
    rig.tracker.send_due()
    erasure = rig.store.latest(BLUELEADS, "erasure", "max")
    assert erasure is not None
    done = rig.tracker.set_status(erasure.reference, "done", "Sent again as 2026-XXXXXXXX.")
    assert ">Deletion confirmed</span>" in web._status_badge(done)


def test_other_companies_off_the_list_stay_open(
    snapshot: Snapshot,
    cfg,  # type: ignore[no-untyped-def]
    clock: Clock,
) -> None:
    rig = Rig(snapshot, cfg, clock, brokers=[blueleads(), other()])
    rig.tracker.send_due()
    # listco dropped by an update, not removed for good; a broker of yours under the
    # removed slug is on the list, so its requests stay too
    rig.tracker.set_brokers([blueleads()])
    assert rig.tracker.close_removed() == []
    assert {r.broker_slug for r in rig.store.open()} == {BLUELEADS, "listco"}


def test_growbots_is_removed_for_good(snapshot: Snapshot, clock: Clock) -> None:
    """Growbots keeps business contact data only (2026-12-09): no request, and its open
    ones close without admonition or re-send."""
    assert "growbots" in directory.REMOVED
    assert "growbots" not in {b.slug for b in directory.brokers(snapshot, packs=directory.PACKS)}
    growbots = broker(
        "growbots", "privacy@growbots.example", name="Growbots Inc.", packs=(PACK_ADDRESS_BROKERS,)
    )
    cfg = config.from_mapping(options())
    rig = Rig(snapshot, cfg, clock, brokers=[growbots, other()])
    rig.tracker.send_due()
    objection = rig.store.latest("growbots", "objection", "max")
    assert objection is not None and objection.status == "sent"
    rig.tracker.set_brokers([other()])  # the list as the app now has it
    rig.tracker.check_deadlines()
    closed = rig.store.by_reference(objection.reference)
    assert closed is not None and closed.status == "done"
    assert closed.status_note is not None
    assert closed.status_note.startswith(directory.REMOVED_NOTE)
    assert "business contact data" in closed.status_note
    clock.advance(days=400)
    assert "growbots" not in {p.broker.slug for p in rig.tracker.due()}
