"""PDF attachments of the companies' mails: kept in /data with the mail, shown with the
request, downloaded and deleted one by one; the mails stored before 0.14.0 get theirs
from the mailbox once. Invented persons and files."""

from __future__ import annotations

import email
import email.policy
import http.client
import logging
import urllib.parse
from collections.abc import Iterator
from datetime import UTC, datetime
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import pytest

from broker_requests import config, mailbox, web
from broker_requests.directory import PACK_ADDRESS_BROKERS, Snapshot
from broker_requests.mailbox import IncomingMail, Pdf
from broker_requests.store import Request, Store
from broker_requests.web import App
from conftest import Clock, Rig, broker, options

COMPANY = "privacy@acme.example"
PDF = b"%PDF-1.4\n1 0 obj << >> endobj\ntrailer << >>\n%%EOF\n"
OTHER = b"%PDF-1.7\n% another file\n%%EOF\n"


def raw_mail(*files: tuple[str, str, bytes], forwarded: bytes | None = None) -> bytes:
    message = EmailMessage()
    message["From"] = f"ACME <{COMPANY}>"
    message["To"] = "max.mustermann@example.org"
    message["Subject"] = "AW: Auskunft"
    message["Message-ID"] = "<answer@acme.example>"
    message.set_content("Anbei die Auskunft.")
    for name, ctype, data in files:
        maintype, subtype = ctype.split("/")
        message.add_attachment(data, maintype=maintype, subtype=subtype, filename=name)
    if forwarded is not None:
        message.add_attachment(email.message_from_bytes(forwarded, policy=email.policy.default))
    return bytes(message)


# reading them from a mail -----------------------------------------------------------------


def test_the_pdfs_of_a_mail() -> None:
    mail = mailbox.parse(
        1,
        raw_mail(
            ("Auskunft.pdf", "application/pdf", PDF),
            ("scan.PDF", "application/octet-stream", OTHER),
            ("photo.jpg", "image/jpeg", b"\xff\xd8\xff"),
            ("fake.pdf", "application/pdf", b"<html>not a pdf</html>"),
        ),
    )
    assert [(p.name, p.data) for p in mail.pdfs] == [("Auskunft.pdf", PDF), ("scan.PDF", OTHER)]
    assert "photo.jpg" in mail.attachments  # still counts as an attachment for the status


def test_a_pdf_in_a_forwarded_mail_counts() -> None:
    inner = raw_mail(("Daten.pdf", "application/pdf", PDF))
    mail = mailbox.parse(1, raw_mail(forwarded=inner))
    assert [p.name for p in mail.pdfs] == ["Daten.pdf"]


@pytest.mark.parametrize(
    ("raw", "safe"),
    [
        ("../../etc/passwd.pdf", "passwd.pdf"),
        ("C:\\Users\\x\\Bericht.pdf", "Bericht.pdf"),
        ('a"b<c>|d.pdf', "abcd.pdf"),
        ("Auskunft\r\nX-Evil: 1.pdf", "AuskunftX-Evil 1.pdf"),
        ("", "attachment.pdf"),
        ("bericht", "bericht.pdf"),
        ("Ä" * 200 + ".pdf", "Ä" * 116 + ".pdf"),
    ],
)
def test_file_names_are_made_safe(raw: str, safe: str) -> None:
    assert mailbox.pdf_name(raw) == safe


def test_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mailbox, "MAX_PDFS", 2)
    monkeypatch.setattr(mailbox, "MAX_PDF_BYTES", len(PDF))
    big = PDF + b"x" * 10
    files = [(f"{n}.pdf", "application/pdf", PDF) for n in range(3)]
    mail = mailbox.parse(1, raw_mail(("big.pdf", "application/pdf", big), *files))
    assert [p.name for p in mail.pdfs] == ["0.pdf", "1.pdf"]


# kept with the request ---------------------------------------------------------------------


def rig_for(snapshot: Snapshot, clock: Clock) -> Rig:
    cfg = config.from_mapping(options())
    acme = broker("acme", "datenschutz@acme.example", packs=(PACK_ADDRESS_BROKERS,))
    rig = Rig(snapshot, cfg, clock, brokers=[acme])
    rig.tracker.send_due()
    return rig


def access_answer(rig: Rig, *files: Pdf, uid: int = 1) -> Request:
    request = rig.store.latest("acme", "erasure", "max")
    assert request is not None
    rig.tracker.apply_mail(
        IncomingMail(
            uid=uid,
            subject=f"AW: Antrag (Mein Zeichen: {request.reference})",
            sender=COMPANY,
            message_id=f"<a{uid}@acme.example>",
            date=rig.clock.now,
            text="Anbei unsere Antwort.",
            attachments=tuple(f.name for f in files),
            pdfs=files,
        )
    )
    return request


def app_for(rig: Rig, snapshot: Snapshot) -> App:
    return App(tracker=rig.tracker, snapshot=lambda: snapshot, update_directory=list)


def test_kept_shown_and_deleted(
    snapshot: Snapshot, clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    rig = rig_for(snapshot, clock)
    request = access_answer(rig, Pdf("Auskunft Max.pdf", PDF), Pdf("Anlage.pdf", OTHER))
    files = rig.store.attachments_of(request.id)
    assert [(f.name, f.size) for f in files] == [
        ("Auskunft Max.pdf", len(PDF)),
        ("Anlage.pdf", len(OTHER)),
    ]
    app = app_for(rig, snapshot)
    page = web.render_request(app, "/base", request.reference)
    assert page is not None
    assert "<h2>PDF attachments (2)</h2>" in page
    assert f"/base/attachment?id={files[0].id}&amp;token=" in page
    assert "· 2 PDF" in page  # marked at its mail
    web.handle_action(
        app,
        {"action": "delete_attachment", "ref": request.reference, "attachment": str(files[0].id)},
    )
    assert app.pop_flash() == ["Attachment deleted."]
    assert [f.name for f in rig.store.attachments_of(request.id)] == ["Anlage.pdf"]
    assert rig.store.attachment(files[0].id) is None
    with pytest.raises(KeyError):
        rig.tracker.delete_attachment(files[0].id)
    assert "Auskunft Max" not in caplog.text  # file names stay out of the log


def test_the_same_file_twice_is_kept_once(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    request = access_answer(rig, Pdf("a.pdf", PDF), Pdf("b.pdf", PDF))
    assert len(rig.store.attachments_of(request.id)) == 1


def test_deleting_the_request_deletes_its_pdfs(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    request = access_answer(rig, Pdf("a.pdf", PDF))
    attachment = rig.store.attachments_of(request.id)[0]
    rig.tracker.delete_request(request.reference)
    assert rig.store.attachment(attachment.id) is None
    secure = rig.store._db.execute("PRAGMA secure_delete").fetchone()[0]
    assert secure == 1  # overwritten in the file, not just marked free


def test_download(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    request = access_answer(rig, Pdf("Auskunft Ä.pdf", PDF))
    attachment = rig.store.attachments_of(request.id)[0]
    app = app_for(rig, snapshot)
    srv = web.serve(app, host="127.0.0.1", port=0, allowed=frozenset({"127.0.0.1"}))
    try:
        port = srv.server_address[1]

        def get(**query: str) -> http.client.HTTPResponse:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("GET", "/attachment?" + urllib.parse.urlencode(query))
            return conn.getresponse()

        ok = get(id=str(attachment.id), token=app.token)
        assert ok.status == 200
        assert ok.read() == PDF
        assert ok.getheader("Content-Type") == "application/pdf"
        assert ok.getheader("X-Content-Type-Options") == "nosniff"
        disposition = ok.getheader("Content-Disposition") or ""
        assert disposition.startswith('attachment; filename="Auskunft _.pdf"')
        assert "filename*=UTF-8''Auskunft%20%C3%84.pdf" in disposition
        assert get(id=str(attachment.id), token="wrong").status == 403
        assert get(id="999", token=app.token).status == 404
        assert get(id="x", token=app.token).status == 404
    finally:
        srv.shutdown()


# mails stored before 0.14.0 ----------------------------------------------------------------


class Finder:
    """The mailbox as ImapReader.find sees it: Message-ID -> mail, one at a time."""

    def __init__(self, mails: dict[str, IncomingMail], *, fail_at: str | None = None) -> None:
        self.mails = mails
        self.fail_at = fail_at
        self.asked: list[list[str]] = []

    def find(self, message_ids: list[str]) -> Iterator[tuple[str, IncomingMail | None]]:
        self.asked.append(message_ids)
        for message_id in message_ids:
            if message_id == self.fail_at:
                raise OSError("IMAP server unreachable")
            yield message_id, self.mails.get(message_id)


def stored(rig: Rig, n: int, *, request: Request | None = None) -> list[tuple[int, str]]:
    """Company mails as 0.13.0 stored them (text only), queued by the update."""
    request = request or rig.store.latest("acme", "erasure", "max")
    assert request is not None
    out = []
    for i in range(n):
        message_id = f"<old{request.id}-{i}@acme.example>"
        row = rig.store.add_message(
            request.id,
            direction="in",
            at=rig.clock.now,
            subject="AW: Auskunft",
            sender=COMPANY,
            message_id=message_id,
            body="Anbei.",
            classification="done",
        )
        out.append((row, message_id))
    rig.store.queue_pdf_lookups()  # what the migration does
    return out


def with_pdf(message_id: str, data: bytes = PDF) -> IncomingMail:
    return IncomingMail(uid=1, message_id=message_id, pdfs=(Pdf("Auskunft.pdf", data),))


def names(rig: Rig, row: int) -> list[str]:
    message = rig.store.message(row)
    assert message is not None
    return [a.name for a in rig.store.attachments_of(message.request_id) if a.message_id == row]


def test_the_update_queues_the_mails_stored_before(tmp_path: Path) -> None:
    from test_store import _add

    path = tmp_path / "requests.sqlite3"
    store = Store(path)
    _add(store)
    request = store.by_reference("2026-AAAAAAAA")
    assert request is not None
    at = datetime(2026, 12, 1, tzinfo=UTC)
    company = store.add_message(
        request.id,
        direction="in",
        at=at,
        subject="AW",
        sender=COMPANY,
        message_id="<a@acme.example>",
        body="",
        classification="done",
    )
    for direction, message_id in (("out", "<o@example.org>"), ("in", None)):
        store.add_message(
            request.id,
            direction=direction,
            at=at,
            subject="x",
            sender=None,
            message_id=message_id,
            body="",
            classification=None,
        )
    assert store.pdf_lookups(10) == []  # a new database has nothing to look up
    store._db.executescript(  # as 0.13.0 left it
        "DROP TRIGGER attachments_unused; DROP TABLE pdf_lookups; DROP TABLE attachments;"
        " DROP TABLE pdf_files;"
    )
    store.close()
    store = Store(path)
    assert store.pdf_lookups(10) == [(company, "<a@acme.example>")]
    store.pdf_lookup_done(company)
    store.close()
    assert Store(path).pdf_lookups(10) == []  # queued once only


def test_earlier_mails_get_their_pdfs_once(
    snapshot: Snapshot, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("broker_requests.tracker.PDF_BACKFILL_BATCH", 2)
    rig = rig_for(snapshot, clock)
    old = stored(rig, 3)
    finder = Finder({old[0][1]: with_pdf(old[0][1]), old[2][1]: with_pdf(old[2][1], OTHER)})
    # old[1] is gone from the mailbox: nothing to fetch
    new = access_answer(rig, Pdf("neu.pdf", PDF), uid=9)  # 0.14.0 keeps its own
    assert rig.tracker.pdf_backfill_pending()
    assert rig.tracker.backfill_pdfs(finder) == 1
    assert rig.tracker.backfill_pdfs(finder) == 1
    assert not rig.tracker.pdf_backfill_pending()
    assert rig.tracker.backfill_pdfs(finder) == 0
    assert finder.asked == [[old[0][1], old[1][1]], [old[2][1]]]  # the new mail is not
    assert names(rig, old[0][0]) == ["Auskunft.pdf"]
    assert names(rig, old[1][0]) == []
    assert "neu.pdf" in [a.name for a in rig.store.attachments_of(new.id)]


def test_a_deleted_pdf_does_not_come_back(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    old = stored(rig, 2)
    # Before the first lookup: a new mail keeps its PDF, and the user deletes it.
    new = access_answer(rig, Pdf("neu.pdf", OTHER), uid=9)
    rig.tracker.delete_attachment(rig.store.attachments_of(new.id)[0].id)
    finder = Finder({m: with_pdf(m) for _r, m in old})
    assert rig.tracker.backfill_pdfs(finder) == 2
    first = rig.store.attachments_of(new.id)[0]
    rig.tracker.delete_attachment(first.id)
    assert rig.tracker.backfill_pdfs(finder) == 0
    assert [a.name for a in rig.store.attachments_of(new.id)] == ["Auskunft.pdf"]
    assert finder.asked == [[old[0][1], old[1][1]]]


def test_a_mail_deleted_meanwhile_is_not_filled(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    request = rig.store.latest("acme", "erasure", "max")
    other = rig.store.latest("acme", "objection", "max")
    assert request is not None and other is not None
    ((row, message_id),) = stored(rig, 1)

    class Meanwhile(Finder):
        def find(self, message_ids: list[str]) -> Iterator[tuple[str, IncomingMail | None]]:
            # while the mailbox is read: the request goes, a new mail takes its row id
            rig.tracker.delete_request(request.reference)
            reused = rig.store.add_message(
                other.id,
                direction="in",
                at=rig.clock.now,
                subject="AW",
                sender=COMPANY,
                message_id=message_id,
                body="",
                classification="done",
            )
            assert reused == row
            yield from super().find(message_ids)

    assert rig.tracker.backfill_pdfs(Meanwhile({message_id: with_pdf(message_id)})) == 0
    assert rig.store.attachments_of(other.id) == []
    assert not rig.tracker.pdf_backfill_pending()


def test_a_failed_lookup_is_tried_again_then_given_up(
    snapshot: Snapshot, clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    rig = rig_for(snapshot, clock)
    old = stored(rig, 3)
    finder = Finder({m: with_pdf(m) for _r, m in old}, fail_at=old[1][1])
    for _ in range(3):
        with pytest.raises(OSError):
            rig.tracker.backfill_pdfs(finder)
    assert names(rig, old[0][0]) == ["Auskunft.pdf"]  # done before the failure, kept
    assert "could not be looked up in the mailbox 3 times" in caplog.text
    finder.fail_at = None
    assert rig.tracker.backfill_pdfs(finder) == 1  # the third; the second was given up
    assert names(rig, old[1][0]) == []
    assert not rig.tracker.pdf_backfill_pending()


def test_a_mailbox_that_cannot_be_reached_counts_against_no_mail(
    snapshot: Snapshot, clock: Clock
) -> None:
    rig = rig_for(snapshot, clock)
    ((row, message_id),) = stored(rig, 1)

    class Down:
        def find(self, _ids: list[str]) -> Any:
            raise OSError("login refused")

    for _ in range(5):
        with pytest.raises(OSError):
            rig.tracker.backfill_pdfs(Down())
    assert rig.store.pdf_lookups(5) == [(row, message_id)]
    assert rig.tracker.backfill_pdfs(Finder({message_id: with_pdf(message_id)})) == 1


def test_one_file_is_kept_once(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    first = access_answer(rig, Pdf("a.pdf", PDF), uid=1)
    rows = stored(rig, 2, request=first)
    assert rig.tracker.backfill_pdfs(Finder({m: with_pdf(m) for _r, m in rows})) == 2

    def files() -> int:
        return int(rig.store._db.execute("SELECT count(*) FROM pdf_files").fetchone()[0])

    assert files() == 1 and len(rig.store.attachments_of(first.id)) == 3
    for attachment in rig.store.attachments_of(first.id)[:2]:
        rig.tracker.delete_attachment(attachment.id)
    assert files() == 1
    rig.tracker.delete_request(first.reference)  # the last one goes with its request
    assert files() == 0


def test_the_total_is_capped(
    snapshot: Snapshot,
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr("broker_requests.tracker.MAX_PDF_TOTAL_BYTES", len(PDF) + 5)
    rig = rig_for(snapshot, clock)
    request = access_answer(rig, Pdf("a.pdf", PDF), Pdf("b.pdf", OTHER), Pdf("c.pdf", PDF))
    assert [a.name for a in rig.store.attachments_of(request.id)] == ["a.pdf"]  # c: same file
    access_answer(rig, Pdf("d.pdf", OTHER), uid=2)
    assert caplog.text.count("the most the app keeps") == 1


def test_one_check_holds_a_limited_amount_of_pdfs(monkeypatch: pytest.MonkeyPatch) -> None:
    from test_mailbox import SETTINGS, FakeImap

    monkeypatch.setattr(mailbox, "MAX_PDF_BYTES_PER_CHECK", len(PDF) + 1)
    mails = {uid: raw_mail((f"{uid}.pdf", "application/pdf", PDF)) for uid in (1, 2, 3)}
    fake = FakeImap(mails, validity="42")
    reader = mailbox.ImapReader(SETTINGS, factory=lambda _s: fake)
    assert [m.uid for m in reader.fetch_new(0, "42")] == [1, 2]
    assert reader.last_uid == 2  # the third comes at the next check


# ImapReader.find ---------------------------------------------------------------------------


def test_find_by_message_id_and_by_uid(monkeypatch: pytest.MonkeyPatch) -> None:
    from test_mailbox import SETTINGS, FakeImap

    with_file = raw_mail(("Auskunft.pdf", "application/pdf", PDF))
    no_id = with_file.replace(b"Message-ID: <answer@acme.example>\r\n", b"").replace(
        b"Message-ID: <answer@acme.example>\n", b""
    )
    fake = FakeImap({1: with_file, 2: no_id}, validity="42")
    reader = mailbox.ImapReader(SETTINGS, factory=lambda _s: fake)
    asked = [
        "<answer@acme.example>",
        "<imap-42-2@gdpr-requests>",  # an id the app gave a mail without one
        "<imap-41-2@gdpr-requests>",  # the folder was rebuilt since: unknown
        "<gone@acme.example>",
        "<äbc@acme.example>",  # IMAP commands are ASCII
        "no id",
    ]
    found = list(reader.find(asked))
    assert [m for m, _mail in found] == asked
    hits = {m: mail for m, mail in found if mail is not None}
    assert set(hits) == {"<answer@acme.example>", "<imap-42-2@gdpr-requests>"}
    assert [p.name for p in hits["<imap-42-2@gdpr-requests>"].pdfs] == ["Auskunft.pdf"]
    assert fake.readonly == [True]
    monkeypatch.setattr(mailbox, "MAX_BODY_BYTES", 10)
    assert list(reader.find(["<answer@acme.example>"])) == [("<answer@acme.example>", None)]


def test_a_refused_lookup_skips_only_that_mail() -> None:
    import imaplib

    from test_mailbox import SETTINGS, FakeImap

    class Picky(FakeImap):
        def uid(self, command: str, *args: Any) -> tuple[str, list[Any]]:
            if command == "SEARCH" and "refused" in args[1]:
                raise imaplib.IMAP4.error("BAD search")
            return super().uid(command, *args)

    fake = Picky({1: raw_mail(("Auskunft.pdf", "application/pdf", PDF))}, validity="42")
    reader = mailbox.ImapReader(SETTINGS, factory=lambda _s: fake)
    found = dict(reader.find(["<refused@acme.example>", "<answer@acme.example>"]))
    assert found["<refused@acme.example>"] is None
    assert found["<answer@acme.example>"] is not None
