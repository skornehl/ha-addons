from __future__ import annotations

import logging
from datetime import date

import pytest

from broker_requests import config
from broker_requests.directory import Snapshot
from broker_requests.mailbox import IncomingMail
from broker_requests.tracker import add_months
from conftest import ADDRESS, EMAIL, NAME, OLD_ADDRESS, Rig, broker, options


@pytest.mark.parametrize(
    ("start", "months", "expected"),
    [
        (date(2026, 12, 7), 1, date(2027, 1, 7)),
        (date(2027, 1, 31), 1, date(2027, 2, 28)),
        (date(2028, 1, 31), 1, date(2028, 2, 29)),
        (date(2026, 8, 31), 6, date(2027, 2, 28)),
        (date(2026, 12, 7), 12, date(2027, 12, 7)),
    ],
)
def test_add_months(start: date, months: int, expected: date) -> None:
    assert add_months(start, months) == expected


def test_first_send(rig: Rig) -> None:
    due = rig.tracker.due()
    # 12 traders by e-mail x 2 (3 of them also credit agencies: access + objection)
    # + 4 pure credit agencies x 1 access
    assert len(due) == 28
    assert rig.tracker.send_due() == 28
    assert len(rig.sender.sent) == 28
    assert rig.slept == [20] * 27
    requests = rig.store.all()
    assert {r.status for r in requests} == {"sent"}
    assert {r.deadline for r in requests} == {"2027-01-07"}
    assert all(r.message_id for r in requests)
    assert rig.tracker.due() == []
    assert rig.reporter.kinds().count("sent") == 28
    # the letter-only broker is announced once
    assert [n[0] for n in rig.reporter.notifications] == ["letter_only"]
    assert rig.reporter.events[0] == (
        "action_needed",
        {
            "broker": "Ikadis Finance GmbH",
            "broker_slug": "universum-business",
            "reason": "letter_only",
        },
    )
    rig.tracker.send_due()
    assert [n[0] for n in rig.reporter.notifications] == ["letter_only"]


def test_dry_run_sends_nothing(snapshot: Snapshot, clock) -> None:  # type: ignore[no-untyped-def]
    dry = Rig(snapshot, config.from_mapping(options(mode="dry_run")), clock)
    assert len(dry.tracker.due()) == 28
    assert dry.tracker.send_due() == 0
    assert dry.sender.sent == []
    assert dry.store.all() == []


def test_failed_send_is_retried_later(snapshot: Snapshot, cfg, clock) -> None:  # type: ignore[no-untyped-def]
    rig = Rig(snapshot, cfg, clock)
    rig.sender.fail_for = {"datenschutz@schufa.de"}
    assert rig.tracker.send_due() == 27
    assert [p.broker.slug for p in rig.tracker.due()] == ["schufa"]
    rig.sender.fail_for = set()
    assert rig.tracker.send_due() == 1


def test_no_personal_data_in_logs(rig: Rig, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    rig.tracker.send_due()
    rig.clock.set_day(date(2027, 1, 9))
    rig.tracker.check_deadlines()
    for secret in (NAME, EMAIL, ADDRESS, OLD_ADDRESS, "01.01.1970", "secret-smtp"):
        assert secret not in caplog.text
    for _kind, data in rig.reporter.events:
        assert not {NAME, EMAIL, ADDRESS} & {str(v) for v in data.values()}


def _one_broker_rig(snapshot: Snapshot, cfg, clock, **kw) -> Rig:  # type: ignore[no-untyped-def]
    return Rig(snapshot, cfg, clock, brokers=[broker(packs=("address-brokers",), **kw)])


def test_deadline_reminder_then_overdue_with_admonition_draft(snapshot, cfg, clock) -> None:  # type: ignore[no-untyped-def]
    rig = _one_broker_rig(snapshot, cfg, clock)
    rig.tracker.send_due()
    rig.clock.set_day(date(2027, 1, 6))
    rig.tracker.check_deadlines()
    assert rig.reporter.kinds().count("deadline") == 0

    rig.clock.set_day(date(2027, 1, 7))
    rig.tracker.check_deadlines()
    assert rig.reporter.kinds().count("deadline") == 2  # erasure + objection
    assert [n[0] for n in rig.reporter.notifications] == ["deadline"]
    assert {r.status for r in rig.store.all()} == {"sent"}
    rig.tracker.check_deadlines()
    assert rig.reporter.kinds().count("deadline") == 2  # only once

    rig.clock.set_day(date(2027, 1, 8))
    rig.tracker.check_deadlines()
    requests = rig.store.all()
    assert {r.status for r in requests} == {"overdue"}
    assert all("am 07.12.2026 hatte ich" in (r.admonition_text or "") for r in requests)
    assert rig.reporter.kinds().count("overdue") == 2
    assert rig.reporter.notifications[-1][0] == "overdue"
    summary = rig.tracker.summary()
    assert summary.overdue == 2
    assert summary.open == 2
    assert summary.next_deadline is None


def test_overdue_on_first_check_skips_the_reminder(snapshot, cfg, clock) -> None:  # type: ignore[no-untyped-def]
    rig = _one_broker_rig(snapshot, cfg, clock)
    rig.tracker.send_due()
    rig.clock.set_day(date(2027, 2, 1))
    rig.tracker.check_deadlines()
    assert "deadline" not in rig.reporter.kinds()
    assert [n[0] for n in rig.reporter.notifications] == ["overdue"]


def test_admonition_send_and_expiry(snapshot, cfg, clock) -> None:  # type: ignore[no-untyped-def]
    rig = _one_broker_rig(snapshot, cfg, clock)
    rig.tracker.send_due()
    erasure = next(r for r in rig.store.all() if r.kind == "erasure")
    with pytest.raises(ValueError, match="overdue"):
        rig.tracker.send_admonition(erasure.reference)
    rig.clock.set_day(date(2027, 1, 8))
    rig.tracker.check_deadlines()
    updated = rig.tracker.send_admonition(erasure.reference)
    assert updated.admonition_deadline == "2027-01-22"
    mail = rig.sender.sent[-1]
    assert mail["Subject"] == (
        f"Mahnung: Anfrage nach Art. 17 DSGVO (Mein Zeichen: {erasure.reference})"
    )
    with pytest.raises(ValueError, match="already"):
        rig.tracker.send_admonition(erasure.reference)
    rig.clock.set_day(date(2027, 1, 23))
    rig.tracker.check_deadlines()
    assert "admonition_expired" in rig.reporter.kinds()
    complaint = rig.tracker.complaint(rig.tracker.store.by_reference(erasure.reference))  # type: ignore[arg-type]
    assert "Am 08.01.2027 habe ich ihn gemahnt" in complaint.body


def test_admonition_not_sent_in_dry_run(snapshot, clock) -> None:  # type: ignore[no-untyped-def]
    rig = _one_broker_rig(snapshot, config.from_mapping(options(mode="dry_run")), clock)
    with pytest.raises(KeyError):
        rig.tracker.send_admonition("2026-AAAAAAAA")


def _reply(reference: str, text: str, **kw) -> IncomingMail:  # type: ignore[no-untyped-def]
    return IncomingMail(
        uid=kw.pop("uid", 1),
        subject=kw.pop("subject", f"AW: Antrag (Mein Zeichen: {reference})"),
        sender=kw.pop("sender", "datenschutz@acme.example"),
        message_id=kw.pop("message_id", f"<reply-{reference}@acme.example>"),
        text=text,
        **kw,
    )


def test_replies_update_status(snapshot, cfg, clock) -> None:  # type: ignore[no-untyped-def]
    rig = _one_broker_rig(snapshot, cfg, clock)
    rig.tracker.send_due()
    erasure, objection = sorted(rig.store.all(), key=lambda r: r.kind)
    assert rig.tracker.apply_mail(_reply(erasure.reference, "Ihre Daten wurden gelöscht.")) == 1
    assert rig.store.by_reference(erasure.reference).status == "done"  # type: ignore[union-attr]
    assert "done" in rig.reporter.kinds()
    # the same mail again is ignored
    assert rig.tracker.apply_mail(_reply(erasure.reference, "Ihre Daten wurden gelöscht.")) == 0

    rig.tracker.apply_mail(
        _reply(objection.reference, "Bitte senden Sie uns eine Kopie Ihres Ausweises.", uid=2)
    )
    request = rig.store.by_reference(objection.reference)
    assert request is not None and request.status == "action_needed"
    assert any(n[0] == f"request_{objection.reference}" for n in rig.reporter.notifications)
    summary = rig.tracker.summary()
    assert (summary.done, summary.action_needed, summary.open) == (1, 1, 1)
    messages = rig.store.messages(request.id)
    assert [m.direction for m in messages] == ["out", "in"]


def test_reply_matched_by_domain_marks_all_open_requests(snapshot, cfg, clock) -> None:  # type: ignore[no-untyped-def]
    rig = _one_broker_rig(snapshot, cfg, clock)
    rig.tracker.send_due()
    mail = IncomingMail(
        uid=5,
        subject="Ihre Anfrage",
        sender="service@mail.acme.example",
        message_id="<x@acme.example>",
        text="Wir haben Ihre Anfrage erhalten und melden uns.",
    )
    assert rig.tracker.apply_mail(mail) == 2
    assert {r.status for r in rig.store.all()} == {"reply_received"}


def test_reply_received_still_goes_overdue(snapshot, cfg, clock) -> None:  # type: ignore[no-untyped-def]
    rig = _one_broker_rig(snapshot, cfg, clock)
    rig.tracker.send_due()
    erasure = next(r for r in rig.store.all() if r.kind == "erasure")
    rig.tracker.apply_mail(_reply(erasure.reference, "Eingangsbestätigung", auto_submitted=True))
    rig.clock.set_day(date(2027, 1, 8))
    rig.tracker.check_deadlines()
    request = rig.store.by_reference(erasure.reference)
    assert request is not None and request.status == "overdue"
    assert "nicht abschließend beantwortet" in (request.admonition_text or "")


def test_action_needed_does_not_go_overdue_and_restarts_deadline(snapshot, cfg, clock) -> None:  # type: ignore[no-untyped-def]
    rig = _one_broker_rig(snapshot, cfg, clock)
    rig.tracker.send_due()
    erasure = next(r for r in rig.store.all() if r.kind == "erasure")
    rig.tracker.apply_mail(_reply(erasure.reference, "Bitte Ausweiskopie senden."))
    rig.clock.set_day(date(2027, 2, 1))
    rig.tracker.check_deadlines()
    assert rig.store.by_reference(erasure.reference).status == "action_needed"  # type: ignore[union-attr]
    updated = rig.tracker.set_status(erasure.reference, "sent", "ID sent by post")
    assert updated.deadline == "2027-03-01"
    assert updated.status_note == "ID sent by post"


def test_manual_status(snapshot, cfg, clock) -> None:  # type: ignore[no-untyped-def]
    rig = _one_broker_rig(snapshot, cfg, clock)
    rig.tracker.send_due()
    reference = rig.store.all()[0].reference
    done = rig.tracker.set_status(reference, "done")
    assert done.closed_at is not None
    reopened = rig.tracker.set_status(reference, "overdue")
    assert reopened.closed_at is None
    assert reopened.admonition_text
    with pytest.raises(ValueError):
        rig.tracker.set_status(reference, "deleted")
    with pytest.raises(KeyError):
        rig.tracker.set_status("2026-ZZZZZZZZ", "done")


def test_resend_cycle(snapshot, cfg, clock) -> None:  # type: ignore[no-untyped-def]
    rig = _one_broker_rig(snapshot, cfg, clock)
    rig.tracker.send_due()
    for request in rig.store.all():
        rig.tracker.set_status(request.reference, "done")
    rig.clock.set_day(date(2027, 6, 6))
    assert rig.tracker.due() == []
    rig.clock.set_day(date(2027, 6, 7))
    due = rig.tracker.due()
    assert [(p.kind, p.cycle) for p in due] == [("erasure", 2), ("objection", 2)]
    rig.tracker.send_due()
    latest = rig.store.latest("acme", "erasure")
    assert latest is not None and latest.cycle == 2 and latest.status == "sent"
    summary = rig.tracker.summary()
    assert summary.open == 2 and summary.done == 0  # counts follow the latest cycle


def test_open_requests_are_not_resent(snapshot, cfg, clock) -> None:  # type: ignore[no-untyped-def]
    rig = _one_broker_rig(snapshot, cfg, clock)
    rig.tracker.send_due()
    rig.clock.set_day(date(2028, 1, 1))
    assert rig.tracker.due() == []


def test_resend_off(snapshot, clock) -> None:  # type: ignore[no-untyped-def]
    rig = _one_broker_rig(snapshot, config.from_mapping(options(resend_months=0)), clock)
    rig.tracker.send_due()
    for request in rig.store.all():
        rig.tracker.set_status(request.reference, "done")
    rig.clock.set_day(date(2030, 1, 1))
    assert rig.tracker.due() == []


class FakeReader:
    def __init__(self, mails: list[IncomingMail]) -> None:
        self.mails = mails
        self.last_uid = 0
        self.uid_validity = "42"
        self.calls: list[tuple[int | None, str | None]] = []
        self.looked_at: list[bool] = []

    def fetch_new(self, since_uid, uid_validity, interesting):  # type: ignore[no-untyped-def]
        self.calls.append((since_uid, uid_validity))
        self.looked_at = [interesting(m) for m in self.mails]
        out = [m for m in self.mails if since_uid is not None and m.uid > since_uid]
        self.last_uid = max([since_uid or 0, *(m.uid for m in self.mails)])
        return out


def test_check_inbox_keeps_the_position(snapshot, cfg, clock) -> None:  # type: ignore[no-untyped-def]
    rig = _one_broker_rig(snapshot, cfg, clock)
    rig.tracker.send_due()
    reference = rig.store.all()[0].reference
    unrelated = IncomingMail(uid=3, subject="Newsletter", sender="news@shop.example")
    reader = FakeReader([unrelated])
    assert rig.tracker.check_inbox(reader) == 0
    assert reader.calls == [(None, None)]
    assert reader.looked_at == [False]
    reader.mails.append(_reply(reference, "Ihre Daten wurden gelöscht.", uid=4))
    assert rig.tracker.check_inbox(reader) == 1
    assert reader.calls[-1] == (3, "42")
    assert reader.looked_at == [False, True]
