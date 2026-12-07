"""Several persons: options, letters in someone's name, per-person tracking, privacy.

Only invented placeholder people: Max Mustermann and the minor Erika Mustermann.
"""

from __future__ import annotations

import json
import logging
from datetime import date
from typing import Any

import pytest

from broker_requests import config, letters, web
from broker_requests.directory import Element, Snapshot
from broker_requests.ha import HaBridge
from broker_requests.mailbox import IncomingMail
from broker_requests.store import Store
from broker_requests.web import App
from conftest import (
    ADDRESS,
    CHILD,
    CHILD_BIRTH,
    CHILD_NAME,
    EMAIL,
    ME,
    NAME,
    OLD_ADDRESS,
    Clock,
    Rig,
    broker,
    options,
)

ADULT = {
    "id": "oma",
    "full_name": "Gisela Mustermann",
    "address": "Lindenweg 3, 12345 Musterstadt",
    "representation": "attorney",
    "reply_to": "gisela@example.net",
    "address_brokers": True,
    "credit_agencies": True,
}
SECRETS = (NAME, CHILD_NAME, ADULT["full_name"], ADDRESS, OLD_ADDRESS, CHILD_BIRTH, "05.05.2015")


def family(**overrides: Any) -> config.Config:
    return config.from_mapping(options(persons=[ME, CHILD], **overrides))


@pytest.fixture
def two(snapshot: Snapshot, clock: Clock) -> Rig:
    return Rig(snapshot, family(), clock)


# options ------------------------------------------------------------------------


def test_two_persons_with_their_own_packs() -> None:
    cfg = family()
    me, child = cfg.persons
    assert (me.key, child.key) == ("max", "kind1")
    assert child.representation == "guardian" and child.represented
    assert child.packs == ("address-brokers",)
    assert child.representative == NAME  # the first person who writes for themself
    assert child.sender == NAME and me.sender == NAME
    assert child.email == EMAIL  # replies go to the shared mailbox
    assert child.birth_date == date(2015, 5, 5)
    assert cfg.packs == ("address-brokers", "credit-agencies")
    assert cfg.person("kind1") is child and cfg.person("nobody") is None


def test_sender_name_signs_for_represented_persons() -> None:
    cfg = config.from_mapping(options(persons=[CHILD], sender_name="Max Mustermann"))
    assert cfg.persons[0].representative == "Max Mustermann"


def test_represented_persons_need_someone_who_writes() -> None:
    with pytest.raises(config.ConfigError, match="sender_name"):
        config.from_mapping(options(persons=[CHILD]))
    preview = config.from_mapping(options(persons=[CHILD], mode="dry_run"))
    assert preview.persons[0].representative == config.PLACEHOLDER_NAME


@pytest.mark.parametrize(
    ("person", "fragment"),
    [
        ({"id": "Erika"}, "persons entry 1: id must be"),
        ({"id": "erika mustermann"}, "persons entry 1: id must be"),
        ({"id": "a" * 25}, "persons entry 1: id must be"),
        ({"representation": "parent"}, "persons kind1: representation must be"),
        ({"reply_to": "nope"}, "persons kind1: reply_to"),
        ({"birth_date": "5.5.15"}, "persons kind1: birth_date"),
        ({"address": ""}, "persons kind1: mode send needs address"),
        ({"credit_agencies": "yes"}, "persons kind1: credit_agencies"),
    ],
)
def test_problems_name_the_entry_never_the_person(person: dict[str, Any], fragment: str) -> None:
    with pytest.raises(config.ConfigError) as err:
        config.from_mapping(options(persons=[{**CHILD, **person}], sender_name=NAME))
    assert fragment in str(err.value)
    assert CHILD_NAME not in str(err.value)


def test_ids_are_unique() -> None:
    with pytest.raises(config.ConfigError, match="id max is used twice"):
        config.from_mapping(options(persons=[ME, {**CHILD, "id": "max"}]))


def test_send_needs_a_person() -> None:
    with pytest.raises(config.ConfigError, match="at least one entry in persons"):
        config.from_mapping(options(persons=[]))


def test_previous_addresses_also_as_one_line() -> None:
    cfg = config.from_mapping(
        options(persons=[{**ME, "previous_addresses": "Altweg 2, 54321 Altstadt; Am Hang 9"}])
    )
    assert cfg.identity.previous_addresses == ("Altweg 2, 54321 Altstadt", "Am Hang 9")


def test_redact_hides_everybody_and_names_the_id() -> None:
    cfg = config.from_mapping(options(persons=[ME, CHILD, ADULT]))
    text = cfg.redact(
        f"550 <{EMAIL}> rejected for {CHILD_NAME}, {ADULT['full_name']} "
        f"({ADULT['reply_to']}), {ADDRESS}, {OLD_ADDRESS}"
    )
    for secret in (EMAIL, CHILD_NAME, ADULT["full_name"], ADULT["reply_to"], ADDRESS, OLD_ADDRESS):
        assert secret not in text
    assert "<kind1>" in text and "<oma>" in text


def test_redact_hides_a_shared_address_and_birth_dates() -> None:
    cfg = config.from_mapping(options(persons=[ME, {**CHILD, "address": ADDRESS}]))
    text = cfg.redact(f"Bounce for {ADDRESS}, born {CHILD_BIRTH} / 05.05.2015")
    assert ADDRESS not in text and CHILD_BIRTH not in text and "05.05.2015" not in text
    assert "<address>" in text and "<birth date>" in text
    assert "<max>" not in text and "<kind1>" not in text  # a shared address names nobody


# letters --------------------------------------------------------------------------


def test_plan_follows_the_persons_packs() -> None:
    both = broker(packs=("address-brokers", "credit-agencies"))
    assert letters.plan(both) == ("access", "objection")
    assert letters.plan(both, ("address-brokers",)) == ("erasure", "objection")
    assert letters.plan(both, ("credit-agencies",)) == ("access",)
    assert letters.plan(both, ()) == ()


def test_a_letter_for_a_minor_says_who_writes(snapshot: Snapshot) -> None:
    child = family().person("kind1")
    assert child is not None
    target = broker(packs=("address-brokers",), elements=(Element("name", "Name"),))
    letter = letters.request_letter(
        snapshot.templates, target, child, kind="erasure", reference="2026-ABCDEFGH",
        today=date(2026, 12, 7),
    )  # fmt: skip
    body = letter.body
    assert (
        "Guten Tag,\n\ndieses Schreiben richte ich als Elternteil und gesetzliche Vertretung "
        "im Namen von Erika Mustermann an Sie." in body
    )
    assert "\n\nIch stelle hiermit Antrag auf unverzügliche Löschung" in body  # capitalized
    assert body.endswith(
        "Mit freundlichen Grüßen\nMax Mustermann\n(gesetzliche Vertretung von Erika Mustermann)\n"
    )
    assert "Name: Erika Mustermann" in body
    message = letters.to_message(letter, child, EMAIL, letters_now())
    assert str(message["From"]) == f"Max Mustermann <{EMAIL}>"
    assert message["Reply-To"] is None


def test_a_letter_with_a_power_of_attorney(snapshot: Snapshot) -> None:
    adult = config.from_mapping(options(persons=[ME, ADULT])).person("oma")
    assert adult is not None
    letter = letters.admonition_letter(
        snapshot.templates, broker(), adult, kind="access", reference="2026-ABCDEFGH",
        sent=date(2026, 11, 1), replied=False, today=date(2026, 12, 7),
    )  # fmt: skip
    assert (
        "dieses Schreiben richte ich mit Vollmacht im Namen von Gisela Mustermann an Sie."
        in letter.body
    )
    assert "Die Vollmacht reiche ich auf Anfrage nach." in letter.body
    assert "\n\nAm 01.11.2026 hatte ich" in letter.body
    assert letter.body.endswith("Max Mustermann\n(mit Vollmacht für Gisela Mustermann)\n")
    message = letters.to_message(letter, adult, EMAIL, letters_now())
    assert message["Reply-To"] == "gisela@example.net"
    complaint = letters.complaint_draft(
        snapshot.templates, broker(), adult, kind="access", reference="2026-ABCDEFGH",
        sent=date(2026, 11, 1), admonished=None, admonition_deadline=None,
        today=date(2026, 12, 7),
    )  # fmt: skip
    assert "mit Vollmacht im Namen von Gisela Mustermann" in complaint.body
    assert "per E-Mail unter gisela@example.net" in complaint.body


def test_own_letters_are_unchanged(snapshot: Snapshot) -> None:
    me = family().identity
    letter = letters.request_letter(
        snapshot.templates, broker(), me, kind="erasure", reference="2026-ABCDEFGH",
        today=date(2026, 12, 7),
    )  # fmt: skip
    assert "Vertreter" not in letter.body and "Vollmacht" not in letter.body
    assert letter.body.endswith("Mit freundlichen Grüßen\nMax Mustermann\n")


def test_power_of_attorney_text() -> None:
    adult = config.from_mapping(options(persons=[ME, ADULT])).person("oma")
    assert adult is not None
    text = letters.power_of_attorney(adult)
    assert text.startswith("Vollmacht\n\nIch, Gisela Mustermann,\n")
    assert (
        "bevollmächtige hiermit\n\nMax Mustermann,\nwohnhaft ______________________________,\n"
        in text
    )
    assert "Art. 15 DSGVO" in text and "Art. 77 DSGVO" in text


def letters_now():  # type: ignore[no-untyped-def]
    from datetime import UTC, datetime

    return datetime(2026, 12, 7, 9, 0, tzinfo=UTC)


# tracking per person --------------------------------------------------------------


def test_requests_run_per_person_and_company(two: Rig) -> None:
    due = two.tracker.due()
    mine = [p for p in due if p.person.key == "max"]
    childs = [p for p in due if p.person.key == "kind1"]
    assert len(mine) == 28
    assert {p.kind for p in childs} == {"erasure", "objection"}  # no credit agencies
    assert len(childs) == 2 * len(
        [b for b in two.tracker.email_brokers() if "address-brokers" in b.packs]
    )
    sent = two.tracker.send_due()
    assert sent == len(due)
    requests = two.store.all()
    assert len({r.reference for r in requests}) == len(requests)  # each leads to one person
    assert {r.person_id for r in requests} == {"max", "kind1"}
    to_child = [m for m in two.sender.sent if "Erika Mustermann" in m.get_content()]
    assert len(to_child) == len(childs)
    assert all(str(m["From"]).startswith("Max Mustermann") for m in two.sender.sent)
    assert two.tracker.due() == []


def test_a_reply_with_the_reference_updates_only_that_person(two: Rig) -> None:
    two.tracker.send_due()
    child_req = next(r for r in two.store.all() if r.person_id == "kind1")
    mine_same_broker = two.store.latest(child_req.broker_slug, child_req.kind, "max")
    assert mine_same_broker is not None
    mail = IncomingMail(
        uid=7,
        subject=f"AW: Antrag (Mein Zeichen: {child_req.reference})",
        sender=child_req.recipient,
        message_id="<r1@broker.example>",
        text="Ihre Daten wurden gelöscht.",
    )
    assert two.tracker.apply_mail(mail) == 1
    assert two.store.by_reference(child_req.reference).status == "done"  # type: ignore[union-attr]
    assert two.store.by_reference(mine_same_broker.reference).status == "sent"  # type: ignore[union-attr]


def _without_reference(two: Rig, text: str) -> int:
    two.tracker.send_due()
    target = next(r for r in two.store.all() if r.person_id == "kind1")
    mail = IncomingMail(
        uid=8,
        subject="Ihre Anfrage",
        sender=target.recipient,
        message_id="<r2@broker.example>",
        text=text,
    )
    return two.tracker.apply_mail(mail)


def test_a_reply_without_reference_goes_to_the_person_it_names(two: Rig) -> None:
    count = _without_reference(
        two,
        "Zu Erika Mustermann haben wir nichts gespeichert. Bitte senden Sie uns eine Ausweiskopie.",
    )
    assert count == 2  # the child's erasure and objection at that broker
    touched = [r for r in two.store.all() if r.status != "sent"]
    assert {r.person_id for r in touched} == {"kind1"}


def test_a_reply_without_reference_naming_nobody_closes_nothing(two: Rig) -> None:
    count = _without_reference(two, "Ihre Daten wurden gelöscht.")
    assert count == 4  # both persons' requests at that broker
    touched = [r for r in two.store.all() if r.status != "sent"]
    assert {r.person_id for r in touched} == {"max", "kind1"}
    assert {r.status for r in touched} == {"reply_received"}


def test_a_reply_naming_the_writer_closes_nobody(two: Rig) -> None:
    # brokers write to whoever signed: the writer's name points at both persons
    count = _without_reference(
        two,
        "Sehr geehrter Herr Max Mustermann, anbei die Auskunft zu Ihrer Tochter. "
        "Ihre Daten wurden gelöscht.",
    )
    assert count == 4
    touched = [r for r in two.store.all() if r.status != "sent"]
    assert {r.person_id for r in touched} == {"max", "kind1"}
    assert {r.status for r in touched} == {"reply_received"}


def test_a_reply_by_domain_never_closes_with_several_persons(two: Rig) -> None:
    two.tracker.send_due()
    target = next(r for r in two.store.all() if r.person_id == "kind1")
    for request in two.store.all():
        if request.person_id == "kind1" and request.broker_slug == target.broker_slug:
            two.tracker.set_status(request.reference, "done")
    mail = IncomingMail(
        uid=9,
        subject="Ihre Anfrage",
        sender=target.recipient,
        message_id="<late@broker.example>",
        text="Anbei die Datenkopie zu Erika Mustermann. Ihre Daten wurden gelöscht.",
    )
    assert two.tracker.apply_mail(mail) == 2  # only the adult's requests are open
    mine = [
        r for r in two.store.all() if r.person_id == "max" and r.broker_slug == target.broker_slug
    ]
    assert {r.status for r in mine} == {"reply_received"}  # a guess closes nothing


def test_a_new_person_is_held_until_released(snapshot: Snapshot, clock: Clock) -> None:
    rig = Rig(snapshot, config.from_mapping(options()), clock)
    assert rig.tracker.send_due() == 28
    rig.tracker.cfg = family()  # the child is added and the app restarts
    rig.tracker.sync_brokers(hold_new=True)
    assert rig.tracker.due() == []
    held = rig.tracker.held_due()
    assert {p.person.key for p in held} == {"kind1"}
    names = rig.tracker.release({p.hold_key for p in held})
    assert names and all(n.endswith("[kind1]") for n in names)
    assert rig.tracker.send_due() == len(held)


def test_your_own_brokers_are_held_for_a_new_person(snapshot: Snapshot, clock: Clock) -> None:
    own = broker("lokal", "datenschutz@lokal.example", source="custom", requests=("erasure",))
    rig = Rig(snapshot, config.from_mapping(options()), clock, brokers=[own])
    assert rig.tracker.send_due() == 1
    rig.tracker.set_brokers([own], hold_new=True)
    assert rig.tracker.due() == []  # known for max: not held, already sent
    rig.tracker.cfg = family()
    assert rig.tracker.sync_brokers(hold_new=True) == [("kind1", own)]
    assert rig.tracker.due() == []
    assert [p.hold_key for p in rig.tracker.held_due()] == ["kind1/lokal"]


def test_the_dry_run_placeholder_keeps_the_known_brokers(snapshot: Snapshot, clock: Clock) -> None:
    rig = Rig(snapshot, family(), clock)
    known = rig.store.get_meta("known_brokers")
    rig.tracker.cfg = config.from_mapping(options(persons=[], mode="dry_run"))
    assert rig.tracker.cfg.persons[0].placeholder
    assert rig.tracker.sync_brokers(hold_new=False) == []
    assert rig.store.get_meta("known_brokers") == known


def test_old_held_slugs_belong_to_the_first_person(snapshot: Snapshot, clock: Clock) -> None:
    rig = Rig(snapshot, family(), clock)
    rig.store.set_meta("held_brokers", "acxiom")
    assert rig.tracker.held() == {"max/acxiom"}


def test_summary_per_person_and_in_total(two: Rig) -> None:
    two.tracker.send_due()
    total = two.tracker.summary()
    child = two.tracker.summary("kind1")
    mine = two.tracker.summary("max")
    assert total.open == child.open + mine.open
    assert child.open == len([r for r in two.store.all() if r.person_id == "kind1"])
    assert all(
        label.endswith("[kind1]") or label.endswith("[max]") for label in total.by_status["sent"]
    )
    assert not any("[" in label for label in child.by_status["sent"])


def test_requests_of_a_removed_person_stay_but_get_no_letters(
    snapshot: Snapshot, clock: Clock
) -> None:
    rig = Rig(snapshot, family(), clock)
    rig.tracker.send_due()
    rig.tracker.cfg = config.from_mapping(options())  # the child is removed from the options
    clock.set_day(date(2027, 2, 1))
    rig.tracker.check_deadlines()
    child = [r for r in rig.store.all() if r.person_id == "kind1"]
    assert child and {r.status for r in child} == {"sent"}  # no overdue, no drafts
    rig.store.update(child[0].id, clock(), status="overdue", admonition_text="draft")
    with pytest.raises(ValueError, match="kind1 is no longer in the options"):
        rig.tracker.send_admonition(child[0].reference)
    with pytest.raises(KeyError):
        rig.tracker.admonition(child[0])
    page = web.render_request(
        App(tracker=rig.tracker, snapshot=lambda: snapshot, update_directory=list),
        "",
        child[0].reference,
    )
    assert page is not None and "no longer in the app options" in page


def test_a_removed_persons_requests_leave_the_totals(snapshot: Snapshot, clock: Clock) -> None:
    rig = Rig(snapshot, family(), clock)
    rig.tracker.send_due()
    rig.tracker.cfg = config.from_mapping(options())  # the child is removed from the options
    total = rig.tracker.summary()
    assert total.open == len([r for r in rig.store.all() if r.person_id == "max"])
    assert not any("kind1" in label for labels in total.by_status.values() for label in labels)
    clock.set_day(date(2027, 6, 1))
    rig.tracker.check_deadlines()
    assert rig.tracker.summary().next_deadline is None  # the adult's are overdue now
    # still two persons among the requests: the page keeps the person column
    assert rig.tracker.several_persons()
    child = next(r for r in rig.store.all() if r.person_id == "kind1")
    page = web.render_index(
        App(tracker=rig.tracker, snapshot=lambda: snapshot, update_directory=list), ""
    )
    assert "<th>Person</th>" in page
    # setting it overdue by hand works, without an admonition draft
    updated = rig.tracker.set_status(child.reference, "overdue")
    assert (updated.status, updated.admonition_text) == ("overdue", None)


def test_requests_from_before_persons_go_to_the_first_person() -> None:
    from datetime import UTC, datetime

    store = Store(":memory:")
    store.add_request(
        reference="2026-AAAAAAAA", broker_slug="acme", broker_name="ACME", kind="erasure",
        recipient="a@acme.example", cycle=1, message_id="<a@x>",
        sent_at=datetime(2026, 12, 7, 9, tzinfo=UTC), sent_on=date(2026, 12, 7),
        deadline=date(2027, 1, 7), body="text", subject="subject",
    )  # fmt: skip
    assert store.adopt("max") == 1
    assert store.all()[0].person_id == "max"
    assert store.adopt("max") == 0


# Home Assistant ---------------------------------------------------------------------


class Publisher:
    def __init__(self) -> None:
        self.published: dict[str, str] = {}

    def publish(self, topic: str, payload: str, retain: bool = False) -> None:
        self.published[topic] = payload


def test_sensors_per_person_by_id(two: Rig) -> None:
    two.tracker.send_due()
    bridge = HaBridge(
        two.tracker.summary, "send", core=None, caller=None,
        persons=["max", "kind1"], retired=["old"],
    )  # fmt: skip
    publisher = Publisher()
    bridge.attach(publisher)
    bridge.publish_discovery()
    bridge.publish_states()
    topics = publisher.published
    config_topic = "homeassistant/sensor/gdpr_broker_requests/kind1_open/config"
    discovery = json.loads(topics[config_topic])
    assert discovery["unique_id"] == "gdpr_broker_requests_kind1_open"
    assert discovery["default_entity_id"] == "sensor.gdpr_broker_requests_kind1_open"
    assert discovery["state_topic"] == "gdpr_broker_requests/kind1/open"
    for key in ("open", "overdue", "action_needed", "done"):
        assert f"gdpr_broker_requests/kind1/{key}" in topics
        assert f"gdpr_broker_requests/max/{key}" in topics
        assert topics[f"homeassistant/sensor/gdpr_broker_requests/old_{key}/config"] == ""
    child_open = int(topics["gdpr_broker_requests/kind1/open"])
    mine_open = int(topics["gdpr_broker_requests/max/open"])
    assert int(topics["gdpr_broker_requests/open"]) == child_open + mine_open


def test_a_removed_persons_sensors_and_states_are_deleted(two: Rig) -> None:
    gone: list[bool] = []
    bridge = HaBridge(
        two.tracker.summary, "send", core=None, caller=None,
        persons=["max"], retired=["old"], retired_gone=lambda: gone.append(True),
    )  # fmt: skip
    bridge.publish_discovery()  # no MQTT yet: nothing deleted, nothing forgotten
    assert gone == []
    publisher = Publisher()
    bridge.attach(publisher)
    bridge.publish_discovery()
    for key in ("open", "overdue", "action_needed", "done"):
        assert publisher.published[f"gdpr_broker_requests/old/{key}"] == ""
        assert publisher.published[f"gdpr_broker_requests/old/{key}/attributes"] == ""
    assert gone == [True]


def test_letter_only_brokers_are_announced_per_person(two: Rig) -> None:
    two.tracker.send_due()
    letter_only = [e for k, e in two.reporter.events if e.get("reason") == "letter_only"]
    assert letter_only and all("person" in e for e in letter_only)
    for event in letter_only:
        person = two.tracker.cfg.person(event["person"])
        target = two.tracker.brokers[event["broker_slug"]]
        assert person is not None and letters.plan(target, person.packs)


# status page --------------------------------------------------------------------------


def test_page_filters_by_person_and_offers_the_power_of_attorney(
    snapshot: Snapshot, clock: Clock
) -> None:
    rig = Rig(snapshot, config.from_mapping(options(persons=[ME, CHILD, ADULT])), clock)
    rig.tracker.send_due()
    app = App(tracker=rig.tracker, snapshot=lambda: snapshot, update_directory=list)
    everybody = web.render_index(app, "")
    assert 'href="/?person=kind1"' in everybody
    assert "<th>Person</th>" in everybody
    assert "Power of attorney · oma" in everybody
    child_page = web.render_index(app, "", "kind1")
    assert "<b>kind1</b>" in child_page
    child_refs = {r.reference for r in rig.store.all() if r.person_id == "kind1"}
    other_refs = {r.reference for r in rig.store.all() if r.person_id != "kind1"}
    assert all(ref in child_page for ref in child_refs)
    assert not any(ref in child_page for ref in other_refs)
    assert "Power of attorney" not in child_page
    assert web.render_index(app, "", "unknown") == web.render_index(app, "")


# privacy ------------------------------------------------------------------------------


def test_names_and_data_never_reach_logs_events_or_mqtt(
    snapshot: Snapshot, clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    rig = Rig(snapshot, config.from_mapping(options(persons=[ME, CHILD, ADULT])), clock)
    rig.sender.fail_for = {"datenschutz@schufa.de"}
    rig.tracker.send_due()
    child_req = next(r for r in rig.store.all() if r.person_id == "kind1")
    rig.tracker.apply_mail(
        IncomingMail(
            uid=9,
            subject=f"AW: (Mein Zeichen: {child_req.reference})",
            sender=child_req.recipient,
            message_id="<p@x>",
            text=f"Bitte senden Sie uns eine Ausweiskopie von {CHILD_NAME}.",
        )
    )
    clock.set_day(date(2027, 2, 1))
    rig.tracker.check_deadlines()
    publisher = Publisher()
    bridge = HaBridge(
        rig.tracker.summary, "send", core=None, caller=None, persons=["max", "kind1", "oma"]
    )
    bridge.attach(publisher)
    bridge.publish_discovery()
    bridge.publish_states()
    seen = [
        caplog.text,
        json.dumps(rig.reporter.events),
        json.dumps(rig.reporter.notifications),
        json.dumps(publisher.published),
        " ".join(publisher.published),
    ]
    for text in seen:
        for secret in SECRETS:
            assert secret not in text
    assert any(data.get("person") == "kind1" for _, data in rig.reporter.events)


def test_posting_from_a_filtered_page_keeps_the_filter(two: Rig, snapshot: Snapshot) -> None:
    import http.client
    import urllib.parse

    app = App(tracker=two.tracker, snapshot=lambda: snapshot, update_directory=list)
    srv = web.serve(app, host="127.0.0.1", port=0, allowed=frozenset({"127.0.0.1"}))
    try:
        assert 'name="person" value="kind1"' in web.render_index(app, "", "kind1")
        form = {"token": app.token, "action": "update", "person": "kind1"}
        conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=5)
        conn.request(
            "POST",
            "/action",
            body=urllib.parse.urlencode(form),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        assert conn.getresponse().getheader("Location") == "/?person=kind1"
    finally:
        srv.shutdown()


def test_held_brokers_are_named_once_with_their_persons() -> None:
    from broker_requests.__main__ import _held_names

    acme, other = broker(), broker("other", "dsb@other.example", name="Other GmbH")
    held = [("max", acme), ("kind1", acme), ("kind1", other)]
    assert _held_names(held, family()) == "ACME Adress GmbH (max, kind1), Other GmbH (kind1)"
    assert _held_names([("max", acme)], config.from_mapping(options())) == "ACME Adress GmbH"
