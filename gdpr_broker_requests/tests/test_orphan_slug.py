"""Requests whose company slug is gone from the list (your own entry the list took over,
or one you removed): a reply that names no request is still matched by its sender's
domain, like one to a company on the list. Invented companies and mails."""

from __future__ import annotations

from datetime import date

from broker_requests import config
from broker_requests.directory import CLOSED_PREFIX, PACK_ADDRESS_BROKERS, Snapshot, mail_domain
from broker_requests.mailbox import IncomingMail
from conftest import Clock, Rig, broker, options
from test_tracker import FakeReader

KINDS = ("erasure",)


def rig_for(
    snapshot: Snapshot, clock: Clock, *, orphan: str, kinds: tuple[str, ...] = KINDS, **kw: str
) -> Rig:
    """Requests to your own entry for ACME; then "list" (the list has ACME with the same
    address, your entry gives way), "gone" (your entry removed) or "" (it stays)."""
    own = broker("custom-acme", source="custom", requests=kinds, **kw)
    rig = Rig(snapshot, config.from_mapping(options()), clock, brokers=[own])
    rig.tracker.send_due()
    if orphan == "list":
        rig.tracker.set_brokers([broker("acme", packs=(PACK_ADDRESS_BROKERS,), **kw)])
    elif orphan == "gone":
        rig.tracker.set_brokers([])
    return rig


def unthreaded(rig: Rig, text: str, sender: str = "privacy@acme.example") -> int:
    """A mail from the company's domain that names no request."""
    return rig.tracker.apply_mail(
        IncomingMail(
            uid=1,
            subject="Ihre Anfrage",
            sender=sender,
            message_id="<a1@acme.example>",
            date=rig.clock.now,
            text=text,
        )
    )


def outcome(rig: Rig) -> list[tuple[str, str, str]]:
    return sorted(
        (r.kind, r.status, r.status_note or "")
        for r in rig.store.all()
        if r.broker_slug == "custom-acme"
    )


def test_matched_by_domain_after_the_list_took_the_company_over(
    snapshot: Snapshot, clock: Clock
) -> None:
    for orphan in ("list", "gone"):
        rig = rig_for(snapshot, clock, orphan=orphan)
        assert unthreaded(rig, "Ihre Daten wurden gelöscht.") == 1
        assert outcome(rig) == outcome(_kept(snapshot, clock, "Ihre Daten wurden gelöscht."))
        assert outcome(rig)[0][1] == "done"


def test_several_requests_stay_a_guess(snapshot: Snapshot, clock: Clock) -> None:
    kinds = ("erasure", "objection")
    for orphan in ("list", "gone"):
        rig = rig_for(snapshot, clock, orphan=orphan, kinds=kinds)
        assert unthreaded(rig, "Ihre Daten wurden gelöscht.") == 2
        expected = _kept(snapshot, clock, "Ihre Daten wurden gelöscht.", kinds)
        assert outcome(rig) == outcome(expected)
        assert all(status != "done" for _, status, _ in outcome(rig))


def test_a_company_the_app_closed_a_request_of_stays_a_guess(
    snapshot: Snapshot, clock: Clock
) -> None:
    rig = rig_for(snapshot, clock, orphan="list")
    rig.tracker.send_due()  # the list's ACME gets the objection under its own slug
    objection = rig.store.latest("acme", "objection", "max")
    assert objection is not None
    rig.store.update(
        objection.id, rig.clock.now, status="done", status_note=f"{CLOSED_PREFIX}test."
    )
    assert unthreaded(rig, "Ihre Daten wurden gelöscht.") == 1
    erasure = rig.store.latest("custom-acme", "erasure", "max")
    assert erasure is not None and erasure.status != "done"  # it may answer the closed one


def test_a_shared_mail_provider_matches_nothing(snapshot: Snapshot, clock: Clock) -> None:
    assert mail_domain("acme.privacy@gmail.com") is None
    rig = rig_for(snapshot, clock, orphan="gone", email="acme.privacy@gmail.com")
    assert unthreaded(rig, "Ihre Daten wurden gelöscht.", "someone@gmail.com") == 0


def test_send_again_now_goes_to_the_list_s_entry(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock, orphan="list")
    old = rig.store.latest("custom-acme", "erasure", "max")
    assert old is not None and rig.tracker.resend_blocker(old) is None
    rig.tracker.resend(old.reference)
    new = rig.store.latest("acme", "erasure", "max")
    assert new is not None and new.cycle == 2 and new.recipient == old.recipient
    # the old one now offers nothing more: a second click would send it twice
    old = rig.store.by_reference(old.reference)
    assert old is not None
    assert rig.tracker.resend_blocker(old) == f"a newer request ({new.reference}) replaced this one"
    gone = rig_for(snapshot, clock, orphan="gone")
    request = gone.store.latest("custom-acme", "erasure", "max")
    assert request is not None
    assert (
        gone.tracker.resend_blocker(request) == "ACME Adress GmbH is no longer on the broker list"
    )


def _kept(snapshot: Snapshot, clock: Clock, text: str, kinds: tuple[str, ...] = KINDS) -> Rig:
    """The same with your own entry still there: how it went before."""
    rig = rig_for(snapshot, clock, orphan="", kinds=kinds)
    unthreaded(rig, text)
    return rig


def test_a_new_cycle_under_the_list_s_slug_replaces_the_old_one(
    snapshot: Snapshot, clock: Clock
) -> None:
    rig = rig_for(snapshot, clock, orphan="list")
    old = rig.store.latest("custom-acme", "erasure", "max")
    assert old is not None
    rig.tracker.set_status(old.reference, "done")
    rig.clock.set_day(date(2027, 6, 7))  # resend_months later
    rig.tracker.send_due()
    new = rig.store.latest("acme", "erasure", "max")
    assert new is not None and new.cycle == 2
    old = rig.store.by_reference(old.reference)
    assert old is not None and rig.tracker.resend_blocker(old) is not None


def test_a_large_reply_is_read_whole_when_the_entry_is_gone(
    snapshot: Snapshot, clock: Clock
) -> None:
    rig = rig_for(snapshot, clock, orphan="gone")
    reader = FakeReader([])
    rig.tracker.check_inbox(reader)  # start position
    reader.mails = [
        IncomingMail(
            uid=1,
            subject="Ihre Anfrage",
            sender="privacy@acme.example",
            message_id="<big@acme.example>",
            date=rig.clock.now,
            text="Ihre Daten wurden gelöscht.",
        )
    ]
    assert rig.tracker.check_inbox(reader) == 1
    assert reader.looked_at == [True]  # read whole, not only its headers
