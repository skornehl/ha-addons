from __future__ import annotations

import logging
from datetime import UTC, date, datetime

import pytest

from broker_requests import config, replies
from broker_requests.directory import Snapshot
from broker_requests.mailbox import IncomingMail
from broker_requests.tracker import APPLY_ATTEMPTS, REFUSED_IN_A_ROW, add_months
from conftest import ADDRESS, EMAIL, NAME, OLD_ADDRESS, Clock, Rig, broker, options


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
    assert len(due) == 27
    changes_before = rig.reporter.changes
    assert rig.tracker.send_due() == 27
    assert len(rig.sender.sent) == 27
    # the counts reach Home Assistant after every mail, not only at the end
    assert rig.reporter.changes - changes_before == 27
    assert rig.slept == [20] * 26
    requests = rig.store.all()
    assert {r.status for r in requests} == {"sent"}
    assert {r.deadline for r in requests} == {"2027-01-07"}
    assert all(r.message_id for r in requests)
    assert rig.tracker.due() == []
    assert rig.reporter.kinds().count("sent") == 27
    # the letter-only broker is announced once
    assert [n[0] for n in rig.reporter.notifications] == ["letter_only"]
    assert rig.reporter.events[0] == (
        "action_needed",
        {
            "person": "max",
            "broker": "Ikadis Finance GmbH",
            "broker_slug": "universum-business",
            "reason": "letter_only",
        },
    )
    rig.tracker.send_due()
    assert [n[0] for n in rig.reporter.notifications] == ["letter_only"]


def test_dry_run_sends_nothing(snapshot: Snapshot, clock) -> None:  # type: ignore[no-untyped-def]
    dry = Rig(snapshot, config.from_mapping(options(mode="dry_run")), clock)
    assert len(dry.tracker.due()) == 27
    assert dry.tracker.send_due() == 0
    assert dry.sender.sent == []
    assert dry.store.all() == []


def test_temporary_refusal_is_retried_after_a_pause(snapshot: Snapshot, cfg, clock) -> None:  # type: ignore[no-untyped-def]
    rig = Rig(snapshot, cfg, clock)
    rig.sender.fail_for = {"datenschutz@schufa.de"}
    rig.sender.temporary = True
    assert rig.tracker.send_due() == 26
    assert [p.broker.slug for p in rig.tracker.due()] == ["schufa"]
    assert rig.store.latest("schufa", "access") is None  # nothing recorded
    rig.sender.fail_for = set()
    assert rig.tracker.send_due() == 0  # still pausing
    assert any("SCHUFA" in p for p in rig.tracker.send_problems())
    rig.clock.advance(minutes=31)
    assert rig.tracker.send_due() == 1
    assert rig.tracker.send_problems() == []


def test_permanent_refusal_waits_for_a_list_update(snapshot: Snapshot, cfg, clock) -> None:  # type: ignore[no-untyped-def]
    rig = Rig(snapshot, cfg, clock)
    rig.sender.fail_for = {"datenschutz@schufa.de"}
    assert rig.tracker.send_due() == 26
    rig.sender.fail_for = set()
    rig.clock.advance(days=3)
    assert rig.tracker.send_due() == 0
    assert ("refused_max_schufa", "GDPR request: SCHUFA Holding AG refused the mail") in [
        n[:2] for n in rig.reporter.notifications
    ]
    assert ("action_needed", "refused") in [(k, d.get("reason")) for k, d in rig.reporter.events]
    rig.tracker.set_brokers(list(rig.tracker.brokers.values()))
    assert rig.tracker.send_due() == 1


def test_server_failure_stops_the_batch_and_backs_off(snapshot: Snapshot, cfg, clock) -> None:  # type: ignore[no-untyped-def]
    rig = Rig(snapshot, cfg, clock)
    rig.sender.down = "SMTPAuthenticationError: 535 authentication failed"
    assert rig.tracker.send_due() == 0
    assert rig.sender.attempts == 1  # not 28 logins in a row
    assert rig.tracker.send_due() == 0
    assert rig.sender.attempts == 1  # paused for 5 minutes
    rig.clock.advance(minutes=5)
    rig.tracker.send_due()
    assert rig.sender.attempts == 2
    rig.clock.advance(minutes=9)
    rig.tracker.send_due()
    assert rig.sender.attempts == 2  # now 10 minutes
    assert [n[0] for n in rig.reporter.notifications].count("send_failed") == 1
    assert rig.store.all() == []
    rig.sender.down = None
    rig.clock.advance(minutes=1)
    assert rig.tracker.send_due() == 27
    assert rig.tracker.send_problems() == []
    assert rig.slept == [20] * 26  # the pause sits between mails


def test_a_lost_confirmation_is_never_sent_again(snapshot, cfg, clock) -> None:  # type: ignore[no-untyped-def]
    rig = _one_broker_rig(snapshot, cfg, clock)
    rig.sender.maybe = True
    assert rig.tracker.send_due() == 2  # most likely out: counted as sent
    rig.sender.maybe = False
    for _ in range(3):
        rig.clock.advance(minutes=10)
        rig.tracker.send_due()
    assert len(rig.sender.sent) == 2
    requests = rig.store.all()
    assert len(requests) == 2
    assert all(r.status == "sent" and r.pending == 0 for r in requests)
    assert all("most likely went out" in (r.status_note or "") for r in requests)


def test_an_unexpected_error_after_handing_over_never_resends(snapshot, cfg, clock) -> None:  # type: ignore[no-untyped-def]
    rig = _one_broker_rig(snapshot, cfg, clock)
    rig.sender.error = RuntimeError("database or disk is full")
    assert rig.tracker.send_due() == 0
    rig.sender.error = None
    for _ in range(3):
        rig.clock.advance(minutes=1)
        rig.tracker.send_due()
    assert len(rig.sender.sent) == 2  # each request once
    first = next(r for r in rig.store.all() if r.status_note)
    assert "may have gone out" in (first.status_note or "")


def test_an_interrupted_send_is_kept_with_a_note(snapshot, cfg, clock) -> None:  # type: ignore[no-untyped-def]
    rig = _one_broker_rig(snapshot, cfg, clock)

    class Killed(BaseException):
        pass

    def kill(_message):  # type: ignore[no-untyped-def]
        raise Killed  # the process dies while the mail is on its way

    rig.sender.send = kill  # type: ignore[method-assign]
    with pytest.raises(Killed):
        rig.tracker.send_due()
    assert [r.pending for r in rig.store.all()] == [1]
    stuck = rig.tracker.recover_pending()  # the next start
    assert len(stuck) == 1
    request = rig.store.all()[0]
    assert request.pending == 0 and "stopped while sending" in (request.status_note or "")
    assert "interrupted" in [n[0] for n in rig.reporter.notifications]
    assert [p.kind for p in rig.tracker.due()] == ["objection"]  # not the interrupted one


def test_server_wide_refusal_at_rcpt_pauses_sending(snapshot, cfg, clock) -> None:  # type: ignore[no-untyped-def]
    rig = Rig(snapshot, cfg, clock)
    rig.sender.fail_for = {str(b.email) for b in rig.tracker.email_brokers()}
    assert rig.tracker.send_due() == 0
    tried = {str(m) for m in rig.sender.tried}
    assert len(tried) == REFUSED_IN_A_ROW  # different addresses, not requests
    assert rig.tracker._blocked == {}  # nobody blamed
    assert not any(n[0].startswith("refused_") for n in rig.reporter.notifications)
    assert any("in a row" in p for p in rig.tracker.send_problems())


def test_the_request_behind_a_server_failure_goes_last(snapshot, cfg, clock) -> None:  # type: ignore[no-untyped-def]
    rig = Rig(snapshot, cfg, clock)
    first = rig.tracker.due()[0]
    rig.sender.down = "SMTPNotSupportedError"
    rig.tracker.send_due()
    rig.sender.down = None
    rig.clock.advance(minutes=5)
    rig.tracker.send_due(limit=1)
    assert rig.store.latest(first.broker.slug, first.kind) is None  # another one went first


def test_a_store_failure_before_sending_sends_nothing(snapshot, cfg, clock, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    rig = _one_broker_rig(snapshot, cfg, clock)

    def broken(**_kw):  # type: ignore[no-untyped-def]
        raise OSError("database or disk is full")

    monkeypatch.setattr(rig.store, "add_request", broken)
    for _ in range(3):
        rig.clock.advance(minutes=1)
        assert rig.tracker.send_due() == 0
    assert rig.sender.attempts == 0


def test_stop_ends_the_batch(snapshot, cfg, clock) -> None:  # type: ignore[no-untyped-def]
    rig = Rig(snapshot, cfg, clock)
    stop: list[bool] = []
    rig.tracker._stopping = lambda: bool(stop)
    rig.tracker._sleep = lambda _s: stop.append(True)
    assert rig.tracker.send_due() == 1


def test_errors_in_the_log_hide_your_address(snapshot, cfg, clock, caplog) -> None:  # type: ignore[no-untyped-def]
    caplog.set_level(logging.DEBUG)
    rig = _one_broker_rig(snapshot, cfg, clock)
    rig.sender.down = f"553 <{EMAIL}>: Sender address rejected: not owned by user max"
    rig.tracker.send_due()
    assert EMAIL not in caplog.text
    assert "<you>" in caplog.text
    assert all(EMAIL not in n[2] for n in rig.reporter.notifications)
    assert all(EMAIL not in p for p in rig.tracker.send_problems())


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


def test_a_blocklist_entry_closes_the_objection_not_the_erasure(snapshot, cfg, clock) -> None:  # type: ignore[no-untyped-def]
    rig = _one_broker_rig(snapshot, cfg, clock)
    rig.tracker.send_due()
    erasure, objection = sorted(rig.store.all(), key=lambda r: r.kind)
    both = _reply(
        erasure.reference,
        "Ihre Daten wurden in unsere Werbesperrliste aufgenommen.",
        subject=f"AW: Ihre Anträge {erasure.reference} und {objection.reference}",
    )
    assert rig.tracker.apply_mail(both) == 2
    erased = rig.store.by_reference(erasure.reference)
    assert erased is not None and erased.status == "reply_received"
    assert erased.status_note == replies.NO_DELETION_NOTE.format("advertising block")
    assert rig.store.by_reference(objection.reference).status == "done"  # type: ignore[union-attr]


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


def test_a_done_reply_matched_only_by_domain_closes_none_of_several(snapshot, cfg, clock) -> None:  # type: ignore[no-untyped-def]
    rig = _one_broker_rig(snapshot, cfg, clock)
    rig.tracker.send_due()
    mail = IncomingMail(
        uid=5,
        subject="Ihre Werbesperre",
        sender="service@acme.example",
        message_id="<y@acme.example>",
        text="Ihre Daten wurden gelöscht und für Werbung gesperrt.",  # done for both kinds
    )
    assert rig.tracker.apply_mail(mail) == 2
    requests = rig.store.all()
    assert {r.status for r in requests} == {"reply_received"}
    assert all("matched by the sender's domain" in (r.status_note or "") for r in requests)
    assert "done" not in rig.reporter.kinds()


def test_a_done_reply_matched_by_domain_to_one_request_counts(snapshot, cfg, clock) -> None:  # type: ignore[no-untyped-def]
    rig = Rig(
        snapshot,
        cfg,
        clock,
        brokers=[broker(requests=("erasure",), source="custom")],
    )
    rig.tracker.send_due()
    mail = IncomingMail(
        uid=5,
        subject="Löschung",
        sender="service@acme.example",
        message_id="<z@acme.example>",
        text="Ihre Daten wurden gelöscht.",
    )
    assert rig.tracker.apply_mail(mail) == 1
    assert [r.status for r in rig.store.all()] == ["done"]


def test_a_reply_from_a_shared_mail_provider_needs_the_reference(snapshot, cfg, clock) -> None:  # type: ignore[no-untyped-def]
    rig = Rig(
        snapshot,
        cfg,
        clock,
        brokers=[broker(email="info-acme@email.de", requests=("erasure",), source="custom")],
    )
    rig.tracker.send_due()
    (request,) = rig.store.all()
    stranger = IncomingMail(
        uid=5,
        subject="Hallo",
        sender="someone@email.de",
        message_id="<s@email.de>",
        text="Ihre Daten wurden gelöscht.",
    )
    assert rig.tracker.apply_mail(stranger) == 0
    assert rig.store.all()[0].status == "sent"
    answer = _reply(
        request.reference, "Ihre Daten wurden gelöscht.", uid=6, sender="info-acme@email.de"
    )
    assert rig.tracker.apply_mail(answer) == 1
    assert rig.store.all()[0].status == "done"


def test_a_reply_and_its_status_are_stored_together(snapshot, cfg, clock, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    import sqlite3

    rig = _one_broker_rig(snapshot, cfg, clock)
    rig.tracker.send_due()
    erasure = next(r for r in rig.store.all() if r.kind == "erasure")
    mail = _reply(erasure.reference, "Bitte senden Sie uns eine Kopie Ihres Ausweises.")
    real_update = rig.store.update
    calls = {"n": 0}

    def flaky(*args, **kw):  # type: ignore[no-untyped-def]
        calls["n"] += 1
        if calls["n"] == 1:
            raise sqlite3.OperationalError("disk I/O error")
        return real_update(*args, **kw)

    monkeypatch.setattr(rig.store, "update", flaky)
    with pytest.raises(sqlite3.OperationalError):
        rig.tracker.apply_mail(mail)
    assert len(rig.store.messages(erasure.id)) == 1  # only our request, the reply rolled back
    assert rig.tracker.apply_mail(mail) == 1  # read again at the next check
    request = rig.store.by_reference(erasure.reference)
    assert request is not None and request.status == "action_needed"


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


def test_the_inbox_check_skips_strangers_at_shared_mail_providers(snapshot, cfg, clock) -> None:  # type: ignore[no-untyped-def]
    rig = Rig(
        snapshot,
        cfg,
        clock,
        brokers=[broker(email="info-acme@email.de", requests=("erasure",), source="custom")],
    )
    rig.tracker.send_due()
    (request,) = rig.store.all()
    reader = FakeReader([])
    rig.tracker.check_inbox(reader)  # the first check only takes the position
    stranger = IncomingMail(uid=1, subject="Hallo", sender="someone@email.de", text="Gelöscht.")
    answer = IncomingMail(
        uid=2,
        subject="Re: Ihr Antrag",
        sender="info-acme@email.de",
        message_id="<a@email.de>",
        in_reply_to=(request.message_id or "",),
        text="Ihre Daten wurden gelöscht.",
    )
    reader.mails = [stranger, answer]
    assert rig.tracker.check_inbox(reader) == 1
    assert reader.looked_at == [False, True]
    assert rig.store.all()[0].status == "done"


def test_check_inbox_keeps_the_position(snapshot, cfg, clock) -> None:  # type: ignore[no-untyped-def]
    rig = _one_broker_rig(snapshot, cfg, clock)
    rig.tracker.send_due()
    rig.store.set_meta("imap_last_uid", None)  # the first check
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


def test_back_to_waiting_by_hand_starts_a_new_month(snapshot, cfg, clock) -> None:  # type: ignore[no-untyped-def]
    rig = _one_broker_rig(snapshot, cfg, clock)
    rig.tracker.send_due()
    erasure = next(r for r in rig.store.all() if r.kind == "erasure")
    rig.clock.set_day(date(2027, 1, 8))
    rig.tracker.check_deadlines()
    assert rig.reporter.kinds().count("overdue") == 2
    # the broker asked for an extension
    updated = rig.tracker.set_status(erasure.reference, "reply_received", "Extension to March")
    assert updated.deadline == "2027-02-08"
    rig.clock.set_day(date(2027, 1, 9))
    rig.tracker.check_deadlines()
    request = rig.store.by_reference(erasure.reference)
    assert request is not None and request.status == "reply_received"
    assert request.status_note == "Extension to March"
    assert rig.reporter.kinds().count("overdue") == 2  # no second overdue
    # a done request reopened waits a month too
    rig.tracker.set_status(erasure.reference, "done")
    reopened = rig.tracker.set_status(erasure.reference, "sent")
    assert reopened.deadline == "2027-02-09"
    # sent <-> reply received keeps the deadline
    assert rig.tracker.set_status(erasure.reference, "reply_received").deadline == "2027-02-09"


def test_dates_follow_the_local_day(snapshot, cfg) -> None:  # type: ignore[no-untyped-def]
    # 00:30 in Berlin on 1 December is still 30 November in UTC.
    late = Clock(datetime(2026, 11, 30, 23, 30, tzinfo=UTC))
    rig = Rig(snapshot, cfg, late, brokers=[broker(packs=("address-brokers",))])
    rig.tracker._today = lambda: date(2026, 12, 1)
    rig.tracker.send_due()
    erasure = next(r for r in rig.store.all() if r.kind == "erasure")
    assert erasure.sent_date == date(2026, 12, 1)
    assert erasure.deadline == "2027-01-01"
    assert "Datum: 01.12.2026" in rig.sender.sent[0].get_content()
    assert "01.12.2026" in rig.tracker.admonition(erasure).body


def test_new_brokers_after_an_update_are_held(snapshot, cfg, clock) -> None:  # type: ignore[no-untyped-def]
    rig = _one_broker_rig(snapshot, cfg, clock)
    rig.tracker.send_due()
    newcomer = broker("newco", "privacy@newco.example", name="NewCo", packs=("address-brokers",))
    held = rig.tracker.set_brokers([*rig.tracker.brokers.values(), newcomer], hold_new=True)
    assert [b.slug for _, b in held] == ["newco"]
    assert rig.tracker.due() == []
    assert [p.broker.slug for p in rig.tracker.held_due()] == ["newco", "newco"]
    assert rig.tracker.send_due() == 0
    assert rig.tracker.release() == ["NewCo"]
    assert rig.tracker.held_due() == []
    assert rig.tracker.send_due() == 2


def test_a_renamed_broker_gets_no_second_request(snapshot, cfg, clock) -> None:  # type: ignore[no-untyped-def]
    rig = _one_broker_rig(snapshot, cfg, clock)
    rig.tracker.send_due()
    renamed = broker("acme-adress", packs=("address-brokers",))  # same address, new slug
    rig.tracker.set_brokers([renamed])
    assert rig.tracker.due() == []


def test_a_custom_broker_taken_over_by_the_list_carries_on(snapshot, cfg, clock) -> None:  # type: ignore[no-untyped-def]
    own = broker("custom-acme", source="custom", requests=("erasure", "objection"))
    rig = Rig(snapshot, cfg, clock, brokers=[own])
    rig.tracker.send_due()
    listed = broker("acme", packs=("marketing-traders",))  # same address, on the list now
    held = rig.tracker.set_brokers([listed], hold_new=True)
    assert held == []
    assert rig.tracker.due() == []


def test_admonition_refused_by_the_server_can_be_sent_again(snapshot, cfg, clock) -> None:  # type: ignore[no-untyped-def]
    rig = _one_broker_rig(snapshot, cfg, clock)
    rig.tracker.send_due()
    erasure = next(r for r in rig.store.all() if r.kind == "erasure")
    rig.clock.set_day(date(2027, 1, 8))
    rig.tracker.check_deadlines()
    rig.sender.down = "SMTPServerDisconnected"
    with pytest.raises(ValueError, match="did not take it"):
        rig.tracker.send_admonition(erasure.reference)
    request = rig.store.by_reference(erasure.reference)
    assert request is not None and request.admonition_sent_at is None
    rig.sender.down = None
    assert rig.tracker.send_admonition(erasure.reference).admonition_sent_at


def test_mailbox_position_is_saved_after_the_mails_are_applied(
    snapshot, cfg, clock, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    rig = _one_broker_rig(snapshot, cfg, clock)
    rig.tracker.send_due()
    reference = rig.store.all()[0].reference
    reader = FakeReader([])
    rig.tracker.check_inbox(reader)  # start position 0
    reader.mails = [
        _reply(reference, "Eingangsbestätigung", uid=1, message_id=None),
        _reply(reference, "Ihre Daten wurden gelöscht.", uid=2, message_id="<b@acme.example>"),
    ]
    real = rig.tracker.apply_mail
    calls: list[int] = []

    def flaky(mail: IncomingMail) -> int:
        calls.append(mail.uid)
        if mail.uid == 2 and calls.count(2) == 1:
            raise OSError("disk I/O error")
        return real(mail)

    monkeypatch.setattr(rig.tracker, "apply_mail", flaky)
    assert rig.tracker.check_inbox(reader) == 1
    assert rig.store.get_meta("imap_last_uid") == "1"  # uid 2 is read again
    assert rig.tracker.check_inbox(reader) == 1
    assert rig.store.by_reference(reference).status == "done"  # type: ignore[union-attr]
    assert rig.store.get_meta("imap_last_uid") == "2"
    # uid 1 had no Message-ID; reading it again does not count it twice
    rig.store.set_meta("imap_last_uid", "0")
    assert rig.tracker.check_inbox(reader) == 0


def test_a_mail_that_always_fails_is_skipped(snapshot, cfg, clock, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    rig = _one_broker_rig(snapshot, cfg, clock)
    rig.tracker.send_due()
    reference = rig.store.all()[0].reference
    reader = FakeReader([])
    rig.tracker.check_inbox(reader)
    reader.mails = [
        IncomingMail(uid=1, subject="poison", sender="x@acme.example", message_id="<p@x>"),
        _reply(reference, "Ihre Daten wurden gelöscht.", uid=2),
    ]
    real = rig.tracker.apply_mail

    def poison(mail: IncomingMail) -> int:
        if mail.uid == 1:
            raise ValueError("cannot handle this one")
        return real(mail)

    monkeypatch.setattr(rig.tracker, "apply_mail", poison)
    for _ in range(APPLY_ATTEMPTS - 1):
        assert rig.tracker.check_inbox(reader) == 0
    assert rig.tracker.check_inbox(reader) == 1
    assert rig.store.by_reference(reference).status == "done"  # type: ignore[union-attr]
    # the skipped mail is on the page and in a notification
    assert any("from acme.example" in p for p in rig.tracker.send_problems())
    assert "skipped_1" in [n[0] for n in rig.reporter.notifications]


def test_an_unreadable_reply_is_read_again_then_reported(snapshot, cfg, clock) -> None:  # type: ignore[no-untyped-def]
    rig = _one_broker_rig(snapshot, cfg, clock)
    rig.tracker.send_due()
    reference = rig.store.all()[0].reference
    reader = FakeReader([])
    rig.tracker.check_inbox(reader)
    unreadable = _reply(reference, "", uid=1)
    unreadable.unreadable = "NO [UNAVAILABLE] try later"
    done = _reply(reference, "Ihre Daten wurden gelöscht.", uid=2, message_id="<r2@acme.example>")
    reader.mails = [unreadable, done]
    for _ in range(APPLY_ATTEMPTS - 1):
        assert rig.tracker.check_inbox(reader) == 0
        assert rig.store.get_meta("imap_last_uid") == "0"  # read again, with the one after it
    # never applied with its empty text: the request is still open
    assert rig.store.by_reference(reference).status == "sent"  # type: ignore[union-attr]
    assert rig.tracker.check_inbox(reader) == 1  # skipped; the next one is applied
    assert any("could not be read" in p for p in rig.tracker.send_problems())
    assert "skipped_1" in [n[0] for n in rig.reporter.notifications]


def test_an_unreadable_mail_not_for_us_is_passed_quietly(snapshot, cfg, clock) -> None:  # type: ignore[no-untyped-def]
    rig = _one_broker_rig(snapshot, cfg, clock)
    rig.tracker.send_due()
    reader = FakeReader([])
    rig.tracker.check_inbox(reader)
    newsletter = IncomingMail(uid=1, subject="Newsletter", sender="news@shop.example")
    newsletter.unreadable = "BAD"
    reader.mails = [newsletter]
    assert rig.tracker.check_inbox(reader) == 0
    assert rig.store.get_meta("imap_last_uid") == "1"
    assert rig.reporter.notifications == []


def test_nothing_goes_out_before_the_first_mailbox_check(snapshot, cfg, clock) -> None:  # type: ignore[no-untyped-def]
    rig = _one_broker_rig(snapshot, cfg, clock)
    rig.store.set_meta("imap_last_uid", None)
    assert rig.tracker.send_due() == 0
    assert any("first mailbox check" in p for p in rig.tracker.send_problems())
    reader = FakeReader([IncomingMail(uid=7, subject="old")])
    rig.tracker.check_inbox(reader)
    assert rig.tracker.send_due() == 2
    # a bounce to the first batch comes after the start position and is read
    erasure = next(r for r in rig.store.all() if r.kind == "erasure")
    reader.mails.append(
        IncomingMail(
            uid=8,
            subject="Undelivered Mail Returned to Sender",
            sender="mailer-daemon@mx.example.org",
            text=f"Subject: Antrag (Mein Zeichen: {erasure.reference})",
            bounce=True,
        )
    )
    assert rig.tracker.check_inbox(reader) == 1
    assert rig.store.by_reference(erasure.reference).status == "action_needed"  # type: ignore[union-attr]


def test_a_delay_report_is_kept_but_changes_nothing(snapshot, cfg, clock) -> None:  # type: ignore[no-untyped-def]
    rig = _one_broker_rig(snapshot, cfg, clock)
    rig.tracker.send_due()
    erasure = next(r for r in rig.store.all() if r.kind == "erasure")
    delay = IncomingMail(
        uid=5,
        subject="Delayed Mail (still being retried)",
        sender="mailer-daemon@mx.example.org",
        text="Action: delayed\nStatus: 4.4.1\n\n"
        f"Subject: Antrag (Mein Zeichen: {erasure.reference})",
        bounce=True,
    )
    assert rig.tracker.check_inbox(FakeReader([delay])) == 1
    request = rig.store.by_reference(erasure.reference)
    assert request is not None
    assert (request.status, request.reply_at) == ("sent", None)
    assert [m.subject for m in rig.store.messages(request.id) if m.direction == "in"] == [
        "Delayed Mail (still being retried)"
    ]


def test_no_mailbox_no_wait(snapshot, clock) -> None:  # type: ignore[no-untyped-def]
    rig = _one_broker_rig(snapshot, config.from_mapping(options(imap_host="")), clock)
    rig.store.set_meta("imap_last_uid", None)
    assert rig.tracker.send_due() == 2


def test_companies_sharing_a_privacy_mailbox_each_get_their_mail(snapshot, cfg, clock) -> None:  # type: ignore[no-untyped-def]
    one = broker("one", "dsb@group.example", name="One GmbH", packs=("address-brokers",))
    two = broker("two", "dsb@group.example", name="Two GmbH", packs=("address-brokers",))
    rig = Rig(snapshot, cfg, clock, brokers=[one, two])
    assert rig.tracker.send_due() == 4
    assert rig.tracker.due() == []


def test_a_renamed_broker_with_a_new_kind_is_held(snapshot, cfg, clock) -> None:  # type: ignore[no-untyped-def]
    rig = _one_broker_rig(snapshot, cfg, clock)
    rig.tracker.send_due()
    # same address under a new slug, now also a credit agency: access was never sent
    renamed = broker("acme-adress", packs=("address-brokers", "credit-agencies"))
    assert [b.slug for _, b in rig.tracker.set_brokers([renamed], hold_new=True)] == ["acme-adress"]
    assert rig.tracker.due() == []
    assert [p.kind for p in rig.tracker.held_due()] == ["access"]


def test_release_frees_only_what_the_page_showed(snapshot, cfg, clock) -> None:  # type: ignore[no-untyped-def]
    rig = _one_broker_rig(snapshot, cfg, clock)
    rig.tracker.send_due()
    first = broker("newco", "privacy@newco.example", name="NewCo", packs=("address-brokers",))
    rig.tracker.set_brokers([*rig.tracker.brokers.values(), first], hold_new=True)
    shown = {p.hold_key for p in rig.tracker.held_due()}
    later = broker("late", "privacy@late.example", name="Late", packs=("address-brokers",))
    rig.tracker.set_brokers([*rig.tracker.brokers.values(), later], hold_new=True)
    assert rig.tracker.release(shown) == ["NewCo"]
    assert rig.tracker.held() == {"max/late"}


def test_a_renamed_broker_is_not_held_and_not_mailed_again(snapshot, cfg, clock) -> None:  # type: ignore[no-untyped-def]
    rig = _one_broker_rig(snapshot, cfg, clock)
    rig.tracker.send_due()
    renamed = broker("acme-adress", packs=("address-brokers",))
    assert rig.tracker.set_brokers([renamed], hold_new=True) == []
    assert rig.tracker.held() == set()
    assert rig.tracker.due() == [] and rig.tracker.held_due() == []


def test_a_letter_only_broker_that_gets_an_address_is_held(snapshot, cfg, clock) -> None:  # type: ignore[no-untyped-def]
    letter = broker("ikadis", "", name="Ikadis", packs=("address-brokers",))
    rig = Rig(snapshot, cfg, clock, brokers=[letter])
    assert rig.tracker.due() == []
    mailable = broker(
        "ikadis", "datenschutz@ikadis.example", name="Ikadis", packs=("address-brokers",)
    )
    assert [b.slug for _, b in rig.tracker.set_brokers([mailable], hold_new=True)] == ["ikadis"]
    assert rig.tracker.send_due() == 0
    assert rig.tracker.release() == ["Ikadis"]
    assert rig.tracker.send_due() == 2


def test_new_brokers_from_an_app_update_are_held_at_start(snapshot, cfg, clock) -> None:  # type: ignore[no-untyped-def]
    rig = _one_broker_rig(snapshot, cfg, clock)
    newcomer = broker("newco", "privacy@newco.example", name="NewCo", packs=("address-brokers",))
    own = broker(
        "mine", "privacy@mine.example", name="Mine", source="custom", requests=("erasure",)
    )
    rig.tracker.brokers.update({"newco": newcomer, "mine": own})  # as built at the next start
    assert [b.slug for _, b in rig.tracker.sync_brokers(hold_new=True)] == ["newco"]
    assert {p.broker.slug for p in rig.tracker.due()} == {"acme", "mine"}


def test_reopening_an_overdue_request_starts_a_new_round(snapshot, cfg, clock) -> None:  # type: ignore[no-untyped-def]
    rig = _one_broker_rig(snapshot, cfg, clock)
    rig.tracker.send_due()
    erasure = next(r for r in rig.store.all() if r.kind == "erasure")
    rig.clock.set_day(date(2027, 1, 8))
    rig.tracker.check_deadlines()
    rig.tracker.send_admonition(erasure.reference)
    reopened = rig.tracker.set_status(erasure.reference, "reply_received", "Extension")
    assert reopened.admonition_sent_at is None and reopened.admonition_deadline is None
    rig.clock.set_day(date(2027, 2, 9))
    rig.tracker.check_deadlines()
    again = rig.store.by_reference(erasure.reference)
    assert again is not None and again.status == "overdue" and again.admonition_text
    assert rig.tracker.send_admonition(erasure.reference).admonition_sent_at  # offered again
    assert [m.classification for m in rig.store.messages(erasure.id)].count("admonition") == 2


def test_store_errors_never_skip_a_reply(snapshot, cfg, clock, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    import sqlite3

    rig = _one_broker_rig(snapshot, cfg, clock)
    rig.tracker.send_due()
    reference = rig.store.all()[0].reference
    reader = FakeReader([])
    rig.tracker.check_inbox(reader)
    reader.mails = [_reply(reference, "Bitte Ausweiskopie senden.", uid=1)]
    real = rig.tracker.apply_mail
    outage = [True]

    def flaky(mail: IncomingMail) -> int:
        if outage[0]:
            raise sqlite3.OperationalError("database or disk is full")
        return real(mail)

    monkeypatch.setattr(rig.tracker, "apply_mail", flaky)
    for _ in range(APPLY_ATTEMPTS + 2):
        assert rig.tracker.check_inbox(reader) == 0
    assert "store_failed" in [n[0] for n in rig.reporter.notifications]
    outage[0] = False
    assert rig.tracker.check_inbox(reader) == 1  # not lost


def _dead_first_rig(snapshot, cfg, clock, dead: int) -> Rig:  # type: ignore[no-untyped-def]
    """``dead`` address brokers whose addresses are refused, then three good ones."""
    brokers = [
        broker(f"dead{i}", f"dsb@dead{i}.example", name=f"Dead {i}", packs=("address-brokers",))
        for i in range(dead)
    ] + [
        broker(f"good{i}", f"dsb@good{i}.example", name=f"Good {i}", packs=("address-brokers",))
        for i in range(3)
    ]
    rig = Rig(snapshot, cfg, clock, brokers=brokers)
    rig.sender.fail_for = {f"dsb@dead{i}.example" for i in range(dead)}
    return rig


def test_two_dead_addresses_first_do_not_look_like_a_server_failure(snapshot, cfg, clock) -> None:  # type: ignore[no-untyped-def]
    rig = _dead_first_rig(snapshot, cfg, clock, dead=2)
    assert rig.tracker.send_due() == 6  # 4 refusals, but only 2 addresses
    assert rig.tracker._server_block is None
    assert len(rig.tracker._blocked) == 4  # the dead ones are blamed


def test_dead_addresses_first_do_not_stop_sending_for_good(snapshot, cfg, clock) -> None:  # type: ignore[no-untyped-def]
    rig = _dead_first_rig(snapshot, cfg, clock, dead=3)
    assert rig.tracker.send_due() == 0  # 3 addresses refused, nothing went out yet
    assert rig.tracker._server_block is not None
    assert rig.tracker._blocked == {}  # nobody blamed yet
    rig.clock.advance(minutes=5)
    assert rig.tracker.send_due() == 6  # the others go first now
    assert rig.tracker._server_block is None
    blocked = {slug for _, slug, _ in rig.tracker._blocked}
    assert blocked == {"dead0", "dead1", "dead2"}
    assert rig.tracker._suspects == set()
    rig.clock.advance(minutes=5)
    assert rig.tracker.send_due() == 0
    assert rig.tracker._server_block is None  # no endless server pause


def test_refusals_after_a_recent_mail_are_the_recipients(snapshot, cfg, clock) -> None:  # type: ignore[no-untyped-def]
    rig = _dead_first_rig(snapshot, cfg, clock, dead=0)
    assert rig.tracker.send_due() == 6
    dead = [
        broker(f"dead{i}", f"dsb@dead{i}.example", name=f"Dead {i}", packs=("address-brokers",))
        for i in range(3)
    ]
    rig.tracker.set_brokers([*rig.tracker.brokers.values(), *dead])
    rig.sender.fail_for = {f"dsb@dead{i}.example" for i in range(3)}
    rig.clock.advance(hours=1)
    assert rig.tracker.send_due() == 0
    assert rig.tracker._server_block is None  # the server took mail an hour ago
    assert {slug for _, slug, _ in rig.tracker._blocked} == {"dead0", "dead1", "dead2"}


def test_refusals_before_a_server_failure_are_not_blamed(snapshot, cfg, clock) -> None:  # type: ignore[no-untyped-def]
    rig = _dead_first_rig(snapshot, cfg, clock, dead=1)
    sender = rig.sender
    real_send = sender.send

    def then_down(message):  # type: ignore[no-untyped-def]
        if str(message["To"]).startswith("dsb@good"):
            sender.down = "SMTPServerDisconnected"
        return real_send(message)

    sender.send = then_down  # type: ignore[method-assign]
    assert rig.tracker.send_due() == 0
    assert rig.tracker._blocked == {}  # dead0 was refused just before: not blamed
    assert rig.tracker._suspects == {"dsb@dead0.example"}
    assert not any(n[0].startswith("refused_") for n in rig.reporter.notifications)
    sender.down = None
    sender.send = real_send  # type: ignore[method-assign]
    rig.clock.advance(minutes=5)
    assert rig.tracker.send_due(limit=1) == 1
    assert str(sender.sent[-1]["To"]).startswith("dsb@good")  # the unclear one goes last


def test_unsent_requests_left_by_the_store_go_later(snapshot, cfg, clock, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    import sqlite3

    rig = Rig(snapshot, cfg, clock, brokers=[broker(requests=("erasure",), source="custom")])
    rig.sender.fail_for = {"datenschutz@acme.example"}
    rig.sender.temporary = True
    real_delete = rig.store.delete_request

    def broken(_request_id: int) -> None:
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr(rig.store, "delete_request", broken)
    rig.tracker.send_due()
    assert [r.pending for r in rig.store.all()] == [1]
    assert rig.tracker.recover_pending() == []  # known to be unsent: no "interrupted" note
    monkeypatch.setattr(rig.store, "delete_request", real_delete)
    rig.clock.advance(hours=1)
    rig.tracker.send_due()
    assert rig.store.all() == []


# send again now -----------------------------------------------------------------


def test_resend_sends_the_next_cycle_and_closes_the_old_one(snapshot, cfg, clock) -> None:  # type: ignore[no-untyped-def]
    rig = _one_broker_rig(snapshot, cfg, clock)
    rig.tracker.send_due()
    erasure = next(r for r in rig.store.all() if r.kind == "erasure")
    sent_before = len(rig.sender.sent)
    new = rig.tracker.resend(erasure.reference)
    assert len(rig.sender.sent) == sent_before + 1
    assert new.cycle == 2 and new.kind == "erasure" and new.reference != erasure.reference
    assert new.status == "sent"
    old = rig.store.by_reference(erasure.reference)
    assert old is not None and old.status == "done"
    assert old.status_note == f"Sent again as {new.reference}."
    assert "done" in rig.reporter.kinds()
    # the old one is replaced, the new one is the latest
    assert rig.tracker.resend_blocker(old) == f"a newer request ({new.reference}) replaced this one"
    assert rig.tracker.resend_blocker(new) is None
    assert rig.tracker.due() == []  # the regular run does not send it a third time


def test_resend_refused_where_it_cannot_go(snapshot, cfg, clock) -> None:  # type: ignore[no-untyped-def]
    rig = _one_broker_rig(snapshot, cfg, clock)
    rig.tracker.send_due()
    erasure = next(r for r in rig.store.all() if r.kind == "erasure")
    rig.tracker.pause("acme")
    with pytest.raises(ValueError, match="paused"):
        rig.tracker.resend(erasure.reference)
    with pytest.raises(KeyError):
        rig.tracker.resend("2026-AAAAAAAA")
    dry = _one_broker_rig(snapshot, config.from_mapping(options(mode="dry_run")), clock)
    assert dry.tracker.resend_blocker(erasure) == "dry run: nothing is sent"
