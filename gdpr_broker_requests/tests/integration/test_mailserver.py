"""End-to-end against a real mail server (GreenMail), skipped unless one is set up.

    scripts/greenmail.sh start /tmp/greenmail
    GDPR_IT_MAIL_HOST=localhost SSL_CERT_FILE=/tmp/greenmail/cert.pem pytest tests/integration
    scripts/greenmail.sh stop

GREENMAIL_API_PORT (default 8080) is the port of GreenMail's REST API, which
empties the mailboxes before each test. Users (GreenMail logs in by e-mail
address): max@example.org and datenschutz@acme.test, both with the password
"secret". Ports: SMTP 3025 (STARTTLS), SMTPS 3465, IMAP 3143 (STARTTLS), IMAPS 3993.
GDPR_IT_REQUIRED=1 (CI) turns the skip into an error.
"""

from __future__ import annotations

import email
import email.policy
import imaplib
import logging
import os
import smtplib
import ssl
import time
import urllib.request
from dataclasses import replace
from datetime import UTC, datetime
from email.message import EmailMessage
from email.utils import format_datetime, make_msgid
from pathlib import Path
from typing import cast

import pytest

from broker_requests import config, directory
from broker_requests.mailbox import SCAN_BODY_BYTES, ImapReader, NotSent, SmtpSender
from broker_requests.store import Store
from broker_requests.tracker import META_IMAP_UID, META_IMAP_VALIDITY, Tracker
from conftest import Clock

HOST = os.environ.get("GDPR_IT_MAIL_HOST", "")
API_PORT = int(os.environ.get("GREENMAIL_API_PORT", "8080"))
ME = "max@example.org"
BROKER = "datenschutz@acme.test"
BROKER_SLUG = "custom-acme-adress-gmbh"
PASSWORD = "secret"
SMTP, SMTPS, IMAP, IMAPS = 3025, 3465, 3143, 3993

if not HOST and os.environ.get("GDPR_IT_REQUIRED") == "1":
    raise RuntimeError("GDPR_IT_REQUIRED=1 but no GDPR_IT_MAIL_HOST: the tests would be skipped")
pytestmark = pytest.mark.skipif(not HOST, reason="no test mail server (GDPR_IT_MAIL_HOST)")


def _purge() -> None:
    request = urllib.request.Request(f"http://{HOST}:{API_PORT}/api/mail/purge", method="POST")
    with urllib.request.urlopen(request, timeout=10):  # noqa: S310
        pass


def _options(**overrides: object) -> dict[str, object]:
    return {
        "mode": "send",
        "email": ME,
        "persons": [
            {
                "id": "max",
                "full_name": "Max Mustermann",
                "address": "Musterstraße 1, 12345 Musterstadt",
                "representation": "self",
                "address_brokers": False,
                "credit_agencies": False,
            }
        ],
        "custom_brokers": [{"name": "ACME Adress GmbH", "email": BROKER}],
        "smtp_host": HOST,
        "smtp_port": SMTP,
        "smtp_security": "starttls",
        "smtp_username": ME,
        "smtp_password": PASSWORD,
        "imap_host": HOST,
        "imap_port": IMAPS,
        "imap_security": "ssl",
        "imap_sent_folder": "Sent",
        **overrides,
    }


def _imap(user: str) -> imaplib.IMAP4_SSL:
    client = imaplib.IMAP4_SSL(HOST, IMAPS, ssl_context=ssl.create_default_context())
    client.login(user, PASSWORD)
    return client


def _messages(user: str, folder: str = "INBOX") -> list[EmailMessage]:
    """Every message in the folder, read without changing its flags."""
    client = _imap(user)
    try:
        client.select(folder, readonly=True)
        _typ, data = client.uid("SEARCH", None, "ALL")
        out = []
        for uid in data[0].split():
            _typ, parts = client.uid("FETCH", uid.decode(), "(BODY.PEEK[])")
            raw = next(p[1] for p in parts if isinstance(p, tuple))
            out.append(
                cast(EmailMessage, email.message_from_bytes(raw, policy=email.policy.default))
            )
        return out
    finally:
        client.logout()


def _flags(user: str) -> list[bytes]:
    client = _imap(user)
    try:
        client.select("INBOX", readonly=True)
        _typ, data = client.uid("FETCH", "1:*", "(FLAGS)")
        return [d for d in data if isinstance(d, bytes)]
    finally:
        client.logout()


def _at_broker(reference: str) -> EmailMessage:
    return next(m for m in _messages(BROKER) if reference in str(m["Subject"]))


def _deliver(raw: bytes, sender: str = BROKER) -> None:
    """Put a raw message into Max's inbox, as the broker's mail server would."""
    with smtplib.SMTP(HOST, SMTP) as client:
        client.starttls(context=ssl.create_default_context())
        client.login(BROKER, PASSWORD)
        client.sendmail(sender, [ME], raw)


def _reply(
    original: EmailMessage,
    text: str,
    *,
    subject: str | None = None,
    quote: bool = True,
    earlier: str = "",
) -> None:
    """Answer ``original`` as the broker; ``earlier``: an older mail of the thread, quoted too."""
    reply = EmailMessage()
    reply["From"] = f"ACME Datenschutz <{BROKER}>"
    reply["To"] = ME
    reply["Subject"] = subject or f"AW: {original['Subject']}"
    reply["Message-ID"] = make_msgid(domain="acme.test")
    reply["In-Reply-To"] = original["Message-ID"]
    reply["References"] = original["Message-ID"]
    if quote:
        thread = [*earlier.splitlines(), *original.get_content().splitlines()]
        quoted = "\n".join("> " + line for line in thread)
        text = f"{text}\n\nAm 07.12.2026 schrieb Max Mustermann:\n{quoted}\n"
    reply.set_content(text)
    _deliver(bytes(reply))


def _deeply_nested(depth: int = 1500) -> bytes:
    """Too deep for Python's e-mail parser: the app falls back to the headers."""
    head = b"From: x@spam.example\r\nTo: max@example.org\r\nSubject: deep\r\nMIME-Version: 1.0\r\n"
    body = b"".join(
        f'Content-Type: multipart/mixed; boundary="b{level}"\r\n\r\n--b{level}\r\n'.encode()
        for level in range(depth)
    )
    return head + body + b"Content-Type: text/plain\r\n\r\nhi\r\n"


def _tracker(cfg: config.Config, store: Store, clock: Clock) -> Tracker:
    assert cfg.smtp is not None and cfg.imap is not None
    return Tracker(
        cfg,
        store,
        list(cfg.custom_brokers),
        directory.load_bundled().templates,
        sender=SmtpSender(cfg.smtp),
        sent_copy=ImapReader(cfg.imap),
        clock=clock,
        sleep=lambda _s: None,
        local_today=clock.today,
    )


class Sent:
    """Both requests sent to the test broker, after the first mailbox check."""

    def __init__(self, cfg: config.Config) -> None:
        assert cfg.imap is not None
        self.cfg = cfg
        self.store = Store(":memory:")
        self.clock = Clock(datetime.now(UTC))
        self.reader = ImapReader(cfg.imap)
        self.tracker = _tracker(cfg, self.store, self.clock)
        assert self.tracker.send_due() == 0  # nothing before the first mailbox check
        assert self.tracker.check_inbox(self.reader) == 0  # the first check starts from now
        assert self.tracker.send_due() == 2
        erasure = self.store.latest(BROKER_SLUG, "erasure")
        objection = self.store.latest(BROKER_SLUG, "objection")
        assert erasure is not None and objection is not None
        self.erasure, self.objection = erasure, objection

    def status(self, reference: str) -> str:
        request = self.store.by_reference(reference)
        assert request is not None
        return request.status

    def replies(self, reference: str) -> int:
        request = self.store.by_reference(reference)
        assert request is not None
        return sum(m.direction == "in" for m in self.store.messages(request.id))


@pytest.fixture
def mailserver() -> None:
    _purge()
    client = _imap(ME)
    try:
        client.create("Sent")  # "NO" when it is already there
    finally:
        client.logout()


def test_logins_and_wrong_password(mailserver: None) -> None:
    cfg = config.from_mapping(_options())
    assert cfg.smtp is not None and cfg.imap is not None
    SmtpSender(cfg.smtp).test()
    ImapReader(cfg.imap).test()
    with pytest.raises(OSError, match="cannot open folder Gesendet") as caught:
        ImapReader(replace(cfg.imap, sent_folder="Gesendet")).test()
    # the folders the server has, from LIST
    assert "; folders on the server" in str(caught.value)
    assert "INBOX" in str(caught.value).split("folders on the server", 1)[1]

    bad = config.from_mapping(_options(smtp_password="wrong", imap_password="wrong"))
    assert bad.smtp is not None and bad.imap is not None
    with pytest.raises(smtplib.SMTPAuthenticationError):
        SmtpSender(bad.smtp).test()
    with pytest.raises(imaplib.IMAP4.error):
        ImapReader(bad.imap).test()
    message = EmailMessage()
    message["To"] = BROKER
    with pytest.raises(NotSent) as caught:  # the tracker pauses on this, it does not loop
        SmtpSender(bad.smtp).send(message)
    assert caught.value.server and not caught.value.permanent
    assert _messages(BROKER) == []


@pytest.mark.parametrize(
    ("protocol", "security", "port"),
    [
        ("smtp", "starttls", SMTP),
        ("smtp", "ssl", SMTPS),
        ("imap", "starttls", IMAP),
        ("imap", "ssl", IMAPS),
    ],
)
def test_tls_is_used_and_the_certificate_checked(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, protocol: str, security: str, port: int
) -> None:
    """Without the test certificate in the trust store the login fails: the
    connection is encrypted before the password goes out, and the server's
    certificate is checked."""
    cfg = config.from_mapping(
        _options(smtp_security=security, smtp_port=port, imap_security=security, imap_port=port)
    )
    assert cfg.smtp is not None and cfg.imap is not None
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "missing.pem"))
    with pytest.raises(ssl.SSLCertVerificationError):
        if protocol == "smtp":
            SmtpSender(cfg.smtp).test()
        else:
            ImapReader(cfg.imap).test()


@pytest.mark.parametrize(
    ("smtp", "imap"),
    [(("starttls", SMTP), ("ssl", IMAPS)), (("ssl", SMTPS), ("starttls", IMAP))],
    ids=["smtp-starttls+imaps", "smtps+imap-starttls"],
)
def test_send_and_match_replies(
    mailserver: None, smtp: tuple[str, int], imap: tuple[str, int]
) -> None:
    cfg = config.from_mapping(
        _options(smtp_security=smtp[0], smtp_port=smtp[1], imap_security=imap[0], imap_port=imap[1])
    )
    assert cfg.smtp is not None and cfg.imap is not None
    assert (cfg.smtp.port, cfg.imap.port) == (smtp[1], imap[1])  # not swapped to 465/993
    sent = Sent(cfg)
    erasure, objection = sent.erasure, sent.objection

    received = _messages(BROKER)
    assert len(received) == 2
    erasure_mail = _at_broker(erasure.reference)
    assert erasure_mail["From"] == f"Max Mustermann <{ME}>"
    assert erasure_mail["Message-ID"] == erasure.message_id
    assert "Art. 17" in erasure_mail["Subject"]
    body = erasure_mail.get_content().splitlines()
    assert body[0] == f"Mein Zeichen: {erasure.reference}"
    assert "Adresse: Musterstraße 1, 12345 Musterstadt" in body
    copies = _messages(ME, "Sent")
    assert sorted(m["Message-ID"] for m in copies) == sorted(m["Message-ID"] for m in received)

    # First, while both requests are open: no reference anywhere, only In-Reply-To.
    # A match by the sender's domain would hit the erasure request as well.
    _reply(
        _at_broker(objection.reference),
        "Bitte senden Sie uns eine Kopie Ihres Personalausweises.",
        subject="Ihre Anfrage",
        quote=False,
    )
    # The quoted thread asks for an ID; only the answer above it counts.
    _reply(
        erasure_mail,
        "Ihre personenbezogenen Daten wurden gelöscht.",
        earlier="Bitte senden Sie uns eine Kopie Ihres Personalausweises.\n",
    )
    assert sent.tracker.check_inbox(sent.reader) == 2
    assert sent.status(objection.reference) == "action_needed"
    assert sent.status(erasure.reference) == "done"
    assert sent.replies(erasure.reference) == 1
    # The app only examines the folder: the replies stay unread in the mailbox.
    flags = _flags(ME)
    assert len(flags) == 2 and not any(b"\\Seen" in f for f in flags)

    # A restart with the same database: the position was saved, nothing is read twice.
    last = sent.store.get_meta(META_IMAP_UID)
    validity = sent.store.get_meta(META_IMAP_VALIDITY)
    assert last is not None and validity
    assert ImapReader(cfg.imap).fetch_new(int(last), validity) == []
    again = _tracker(cfg, sent.store, sent.clock)
    assert again.check_inbox(ImapReader(cfg.imap)) == 0


def test_bounce_broken_and_large_mail(mailserver: None, caplog: pytest.LogCaptureFixture) -> None:
    sent = Sent(config.from_mapping(_options()))
    erasure, objection = sent.erasure, sent.objection

    # A mail the parser fails on first: it must not stop the ones after it.
    _deliver(_deeply_nested(), sender="x@spam.example")
    # Too large to read whole, from nobody we wrote to: only its headers are read.
    _deliver(
        (
            "From: news@shop.example\r\nTo: max@example.org\r\nSubject: Angebote\r\n"
            "Content-Type: text/plain; charset=utf-8\r\n\r\n"
            + f"Mein Zeichen: {erasure.reference}, Ihre Daten wurden gelöscht.\r\n"
            + ("x" * 76 + "\r\n") * (2 * SCAN_BODY_BYTES // 78)
        ).encode(),
        sender="news@shop.example",
    )
    _deliver(
        (
            "From: MAILER-DAEMON@mx.acme.test\r\nTo: max@example.org\r\n"
            "Subject: Undelivered Mail Returned to Sender\r\n"
            "Content-Type: text/plain; charset=utf-8\r\n\r\n"
            "The mail could not be delivered.\r\n\r\n"
            f"Subject: Werbewiderspruch (Mein Zeichen: {objection.reference})\r\n"
        ).encode(),
        sender="",
    )
    # Large too, but the headers point to the request: the body is read.
    padding = "\n".join("Anlage " + "y" * 70 for _ in range(2 * SCAN_BODY_BYTES // 78))
    _reply(_at_broker(erasure.reference), f"Ihre Daten wurden gelöscht.\n\n{padding}")

    with caplog.at_level(logging.WARNING, logger="broker_requests.mailbox"):
        assert sent.tracker.check_inbox(sent.reader) == 2
    assert "using its headers only" in caplog.text  # the parser did fail on the first one
    assert sent.status(objection.reference) == "action_needed"
    assert sent.status(erasure.reference) == "done"
    assert sent.replies(erasure.reference) == 1


def test_your_answers_in_the_sent_folder(mailserver: None) -> None:
    """Your answer from your mail program lands in the sent folder: read from there,
    while other mails there are read as headers only and the app's copies are skipped."""
    cfg = config.from_mapping(_options())
    assert cfg.imap is not None
    sent = Sent(cfg)
    erasure = sent.erasure
    _reply(_at_broker(erasure.reference), "Bitte teilen Sie uns Ihr Geburtsdatum mit.")
    assert sent.tracker.check_inbox(sent.reader) == 1  # the app's two copies in Sent: none
    assert sent.status(erasure.reference) == "action_needed"
    question = next(m for m in _messages(ME) if "Geburtsdatum" in m.get_content())

    answer = EmailMessage()
    answer["From"] = f"Max Mustermann <{ME}>"
    answer["To"] = BROKER
    answer["Subject"] = "Re: Ihre Anfrage"  # no reference: the thread tells
    answer["Message-ID"] = make_msgid(domain="example.org")
    answer["In-Reply-To"] = question["Message-ID"]
    answer["Date"] = format_datetime(datetime.now(UTC))
    answer.set_content("Guten Tag, mein Geburtsdatum steht im Anhang.")
    private = EmailMessage()
    private["From"] = ME
    private["To"] = "freund@example.org"
    private["Subject"] = "Grillen am Samstag"
    private["Message-ID"] = make_msgid(domain="example.org")
    private["Date"] = format_datetime(datetime.now(UTC))
    private.set_content("Bringst du Salat mit?")
    client = _imap(ME)
    try:
        for message in (private, answer):
            client.append(
                "Sent", "(\\Seen)", imaplib.Time2Internaldate(time.time()), bytes(message)
            )
    finally:
        client.logout()

    assert sent.tracker.check_inbox(sent.reader) == 1
    assert sent.status(erasure.reference) == "sent"
    request = sent.store.by_reference(erasure.reference)
    assert request is not None
    kept = sent.store.messages(request.id)[-1]
    assert (kept.direction, kept.classification) == ("out", "own answer")
    assert all(
        "Salat" not in (m.body or "") for r in sent.store.all() for m in sent.store.messages(r.id)
    )
    assert sent.tracker.check_inbox(sent.reader) == 0  # read once

    # The provider filed a mail in Sent itself: the app adds no second copy.
    before = len(_messages(ME, "Sent"))
    sent.reader.append_sent(answer)
    assert len(_messages(ME, "Sent")) == before


def test_pdf_attachments_kept_and_looked_up_again(mailserver: None) -> None:
    """A company's answer with a PDF: kept with the request. Mails stored before 0.14.0
    have only their text: the PDF is read again from the mailbox, once."""
    sent = Sent(config.from_mapping(_options()))
    erasure = sent.erasure
    original = _at_broker(erasure.reference)
    answer = EmailMessage()
    answer["From"] = f"ACME Datenschutz <{BROKER}>"
    answer["To"] = ME
    answer["Subject"] = f"AW: {original['Subject']}"
    answer["Message-ID"] = make_msgid(domain="acme.test")
    answer["In-Reply-To"] = original["Message-ID"]
    answer.set_content("Anbei unsere Antwort.")
    pdf = b"%PDF-1.4\n% Antwort\n%%EOF\n"
    answer.add_attachment(pdf, maintype="application", subtype="pdf", filename="Antwort.pdf")
    _deliver(bytes(answer))
    assert sent.tracker.check_inbox(sent.reader) == 1
    files = sent.store.attachments_of(erasure.id)
    assert [(f.name, f.size) for f in files] == [("Antwort.pdf", len(pdf))]

    # as before 0.14.0: the text only
    sent.store.delete_attachment(files[0].id)
    sent.store.queue_pdf_lookups()
    assert sent.tracker.backfill_pdfs(sent.reader) == 1
    kept = sent.store.attachments_of(erasure.id)
    stored = sent.store.attachment(kept[0].id)
    assert stored is not None and stored[2] == pdf
    assert sent.tracker.backfill_pdfs(sent.reader) == 0
    assert not sent.tracker.pdf_backfill_pending()
