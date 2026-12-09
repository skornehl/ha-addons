"""Your answers in the sent folder (imap_sent_folder) and the page's "I answered".
Invented persons, a fake mailbox."""

from __future__ import annotations

import dataclasses
from datetime import date, timedelta
from typing import Any

import pytest

from broker_requests import config, web
from broker_requests.directory import PACK_ADDRESS_BROKERS, Snapshot
from broker_requests.mailbox import IncomingMail
from broker_requests.store import Request
from broker_requests.tracker import META_SENT_UID, OWN_ANSWER
from broker_requests.web import App
from conftest import CHILD, EMAIL, ME, Clock, Rig, broker, options

COMPANY = "privacy@acme.example"
QUESTION = "Bitte teilen Sie uns zur Identifikation Ihr Geburtsdatum mit."


class Folders:
    """A fake mailbox reader with an inbox and a sent folder."""

    def __init__(self, sent: list[IncomingMail], inbox: list[IncomingMail] | None = None) -> None:
        self.folders = {"INBOX": inbox or [], "Gesendet": sent}
        self.last_uid = 0
        self.uid_validity = "7"
        self.calls: list[tuple[str, int | None, date | None, bool]] = []
        self.bodies: list[int] = []  # the sent mails whose text was read

    def fetch_new(  # type: ignore[no-untyped-def]
        self,
        since_uid,
        uid_validity,
        interesting,
        *,
        folder=None,
        first_since=None,
        headers_first=False,
    ):
        name = folder or "INBOX"
        self.calls.append((name, since_uid, first_since, headers_first))
        mails = self.folders[name]
        if since_uid is None and first_since is None:
            out = []
        elif since_uid is None:
            out = [m for m in mails if m.date is None or m.date.date() >= first_since]
        else:
            out = [m for m in mails if m.uid > since_uid]
        if headers_first:
            headers = [dataclasses.replace(m, text="") for m in out]
            out = [full if interesting(h) else h for full, h in zip(out, headers, strict=True)]
            self.bodies += [m.uid for m in out if m.text]
        self.last_uid = max([since_uid or 0, *(m.uid for m in mails)])
        return out


def rig_for(snapshot: Snapshot, clock: Clock, *, sent_folder: str = "Gesendet") -> Rig:
    cfg = config.from_mapping(options(imap_sent_folder=sent_folder))
    acme = broker("acme", "datenschutz@acme.example", packs=(PACK_ADDRESS_BROKERS,))
    rig = Rig(snapshot, cfg, clock, brokers=[acme])
    rig.tracker.send_due()
    return rig


def erasure(rig: Rig) -> Request:
    request = rig.store.latest("acme", "erasure", "max")
    assert request is not None
    return request


def question(rig: Rig, uid: int = 1, text: str = QUESTION) -> Request:
    request = erasure(rig)
    rig.tracker.apply_mail(
        IncomingMail(
            uid=uid,
            subject=f"AW: Antrag auf Löschung (Mein Zeichen: {request.reference})",
            sender=f"ACME <{COMPANY}>",
            message_id=f"<q{uid}@acme.example>",
            in_reply_to=(request.message_id or "",),
            date=rig.clock.now,
            text=text,
        )
    )
    asked = rig.store.by_reference(request.reference)
    assert asked is not None
    return asked


def mine(uid: int, rig: Rig, *, replying_to: str = "<q1@acme.example>", **kw: Any) -> IncomingMail:
    """Your answer as the sent folder has it: a reply to the company's mail, which
    keeps no reference in its subject (its ticket system dropped it)."""
    values: dict[str, Any] = {
        "uid": uid,
        "subject": "Re: Ihre Anfrage #4711",
        "sender": "max@elsewhere.example",  # whatever address you wrote from
        "message_id": f"<mine{uid}@example.org>",
        "in_reply_to": (replying_to,),
        "date": rig.clock.now,
        "text": f"Mein Geburtsdatum steht im Anhang.\n\n> {QUESTION}",
    }
    return IncomingMail(**{**values, **kw})


def test_your_answer_in_the_sent_folder_counts(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    first = erasure(rig).sent_date
    clock.advance(days=2)
    request = question(rig)
    clock.advance(days=3)
    private = IncomingMail(
        uid=2,
        subject="Grillen am Samstag",
        sender=EMAIL,
        message_id="<bbq@example.org>",
        date=clock.now,
        text="Bringst du Salat mit?",
    )
    earlier = IncomingMail(uid=1, subject="Alt", date=clock.now - timedelta(days=30), text="x")
    reader = Folders([earlier, private, mine(3, rig)])
    assert rig.tracker.check_inbox(reader) == 1
    assert reader.calls[-1] == ("Gesendet", None, first, True)
    assert reader.bodies == [3]  # only the headers of the other mails
    after = rig.store.by_reference(request.reference)
    assert after is not None and after.status == "sent"
    assert after.deadline_date == request.deadline_date + timedelta(days=3)
    assert after.status_note is not None
    assert after.status_note.startswith(f"Your answer of {clock.today():%d.%m.%Y} from your")
    kept = rig.store.messages(request.id)[-1]
    assert (kept.direction, kept.classification) == ("out", OWN_ANSWER)
    assert rig.store.get_meta(META_SENT_UID) == "3"
    assert rig.tracker.check_inbox(reader) == 0  # read once
    assert reader.calls[-1][:2] == ("Gesendet", 3)
    # the company's next mail answers yours: matched by the thread
    rig.tracker.apply_mail(
        IncomingMail(
            uid=9,
            subject="Re: Ihre Anfrage #4711",
            sender=COMPANY,
            message_id="<done@acme.example>",
            in_reply_to=("<mine3@example.org>",),
            text="Wir haben Ihre Daten gelöscht.",
        )
    )
    done = rig.store.by_reference(request.reference)
    assert done is not None and done.status == "done"


def test_without_a_sent_folder_it_is_not_read(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock, sent_folder="")
    question(rig)
    reader = Folders([mine(3, rig)])
    rig.tracker.check_inbox(reader)
    assert [c[0] for c in reader.calls] == ["INBOX"]


def test_the_apps_own_mails_in_the_sent_folder_are_skipped(
    snapshot: Snapshot, clock: Clock
) -> None:
    rig = rig_for(snapshot, clock)
    request = question(rig)
    copy = rig.sender.sent[0]
    stored = rig.store.messages(request.id)
    own = IncomingMail(
        uid=4,
        subject=str(copy["Subject"]),
        sender=str(copy["From"]),
        message_id=request.message_id,
        date=clock.now,
        text="copy",
    )
    assert rig.tracker.check_inbox(Folders([own])) == 0
    assert rig.store.messages(request.id) == stored


def test_an_old_answer_read_late_leaves_a_newer_question(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    clock.advance(days=1)
    question(rig, uid=1)
    clock.advance(days=2)
    answered = mine(3, rig)  # your answer to the first question ...
    clock.advance(days=2)
    request = question(rig, uid=2, text="Bitte senden Sie uns noch Ihre Anschrift.")
    assert request.status == "action_needed"  # ... and the second came before it was read
    rig.tracker.check_inbox(Folders([answered]))
    after = rig.store.by_reference(request.reference)
    assert after is not None and after.status == "action_needed"
    assert after.deadline_date == request.deadline_date
    assert OWN_ANSWER in [m.classification for m in rig.store.messages(request.id)]


def test_a_reference_in_the_subject_is_enough(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    request = question(rig)
    by_subject = mine(5, rig, replying_to="", in_reply_to=())
    by_subject = dataclasses.replace(
        by_subject, subject=f"Antrag auf Löschung (Mein Zeichen: {request.reference})"
    )
    assert rig.tracker.check_inbox(Folders([by_subject])) == 1


def test_an_auto_reply_after_your_answer_changes_nothing(snapshot: Snapshot, clock: Clock) -> None:
    """A ticket system acknowledges your answer a minute later; both are read in the same
    check, the acknowledgement first: your answer still answers the question."""
    rig = rig_for(snapshot, clock)
    reader = Folders([])
    rig.tracker.check_inbox(reader)  # the first check: the inbox starts from now
    clock.advance(days=1)
    request = question(rig)
    clock.advance(days=2)
    answered = mine(3, rig)
    ack = IncomingMail(
        uid=4,
        subject=f"[Ticket 4711] Eingangsbestätigung (Mein Zeichen: {request.reference})",
        sender=f"ACME <{COMPANY}>",
        message_id="<ack@acme.example>",
        date=clock.now + timedelta(minutes=1),
        auto_submitted=True,
        text="Vielen Dank für Ihre Nachricht. Wir melden uns.",
    )
    reader.folders = {"INBOX": [ack], "Gesendet": [answered]}
    rig.tracker.check_inbox(reader)
    after = rig.store.by_reference(request.reference)
    assert after is not None and after.status == "sent"
    assert after.deadline_date == request.deadline_date + timedelta(days=2)


def test_a_thread_of_several_persons_needs_the_reference(snapshot: Snapshot, clock: Clock) -> None:
    """One company mail without a reference, matched by its domain to both persons'
    requests: your answer in its thread changes only the request its subject names."""
    cfg = config.from_mapping(
        options(persons=[ME, {**CHILD, "credit_agencies": False}], imap_sent_folder="Gesendet")
    )
    acme = broker("acme", "datenschutz@acme.example", packs=(PACK_ADDRESS_BROKERS,))
    rig = Rig(snapshot, cfg, clock, brokers=[acme])
    rig.tracker.send_due()
    rig.tracker.apply_mail(
        IncomingMail(
            uid=1,
            subject="Ihre Anfragen",
            sender=COMPANY,
            message_id="<both@acme.example>",
            date=clock.now,
            text=QUESTION,
        )
    )
    asked = [r for r in rig.store.open() if r.status == "action_needed"]
    assert {r.person_id for r in asked} == {"max", "kind1"}
    clock.advance(days=1)
    rig.tracker.apply_own_mail(mine(3, rig, replying_to="<both@acme.example>"))
    assert all(r.status == "action_needed" for r in rig.store.open())  # whose? kept only
    max_erasure = rig.store.latest("acme", "erasure", "max")
    assert max_erasure is not None
    named = mine(
        4,
        rig,
        replying_to="<both@acme.example>",
        subject=f"Re: Ihre Anfragen (Mein Zeichen: {max_erasure.reference})",
    )
    rig.tracker.apply_own_mail(named)
    changed = {(r.person_id, r.kind) for r in rig.store.all() if r.status == "sent"}
    assert changed == {("max", "erasure")}


def test_a_read_receipt_of_yours_is_no_answer(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    request = question(rig)
    receipt = mine(5, rig, bounce=True, subject="Gelesen: AW: Antrag")
    assert rig.tracker.apply_own_mail(receipt) == 0
    after = rig.store.by_reference(request.reference)
    assert after is not None and after.status == "action_needed"


def test_an_unreadable_sent_mail_is_tried_three_times(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    question(rig)
    broken = dataclasses.replace(mine(3, rig), unreadable="NO [UNAVAILABLE]")
    reader = Folders([broken])
    for _ in range(3):
        rig.tracker.check_inbox(reader)
    keys = [key for key, _title, _text in rig.reporter.notifications]
    assert keys[-1] == "skipped_sent_3" and keys.count("skipped_sent_3") == 1
    assert rig.store.get_meta(META_SENT_UID) == "3"  # skipped after the third try


def test_the_backfill_starts_with_the_oldest_open_request(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    old = erasure(rig)
    rig.tracker.set_status(old.reference, "done", "Deleted")
    objection = rig.store.latest("acme", "objection", "max")
    assert objection is not None
    reader = Folders([])
    rig.tracker.check_inbox(reader)
    assert reader.calls[-1][2] == objection.sent_date
    rig2 = rig_for(snapshot, clock)
    for r in rig2.store.all():
        rig2.tracker.set_status(r.reference, "done", "x")
    reader2 = Folders([])
    rig2.tracker.check_inbox(reader2)
    assert reader2.calls[-1][2] == clock.today()  # nothing open: from today


# "I answered" ----------------------------------------------------------------------------


def page(rig: Rig, snapshot: Snapshot, reference: str) -> str:
    app = App(tracker=rig.tracker, snapshot=lambda: snapshot, update_directory=list)
    found = web.render_request(app, "/base", reference)
    assert found is not None
    return found


def test_i_answered(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock, sent_folder="")
    sent = erasure(rig)
    assert "I answered" not in page(rig, snapshot, sent.reference)  # nobody asked yet
    clock.advance(days=2)
    request = question(rig)
    html = page(rig, snapshot, request.reference)
    assert "<button>I answered</button>" in html
    assert f'min="{clock.today().isoformat()}"' in html
    app = App(tracker=rig.tracker, snapshot=lambda: snapshot, update_directory=list)
    clock.advance(days=4)
    day = clock.today() - timedelta(days=1)
    web.handle_action(app, {"action": "answered", "ref": request.reference, "day": str(day)})
    after = rig.store.by_reference(request.reference)
    assert after is not None and after.status == "sent"
    assert after.deadline_date == request.deadline_date + timedelta(days=3)
    assert after.status_note is not None
    assert after.status_note.startswith(f"Your answer of {day:%d.%m.%Y} (marked on the page).")
    assert app.pop_flash()[0].startswith(f"Marked as answered on {day:%d.%m.%Y}")
    assert rig.reporter.dismissed == [f"request_{request.reference}"]
    assert "I answered" not in page(rig, snapshot, request.reference)
    with pytest.raises(ValueError, match="does not wait"):
        rig.tracker.mark_answered(request.reference, clock.today())


def test_i_answered_takes_no_wrong_day(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock, sent_folder="")
    clock.advance(days=2)
    request = question(rig)
    with pytest.raises(ValueError, match="lies ahead"):
        rig.tracker.mark_answered(request.reference, clock.today() + timedelta(days=1))
    with pytest.raises(ValueError, match="came only on"):
        rig.tracker.mark_answered(request.reference, clock.today() - timedelta(days=1))
    with pytest.raises(KeyError):
        rig.tracker.mark_answered("2026-NOSUCHRF", clock.today())
