from __future__ import annotations

from email.message import EmailMessage
from typing import Any, ClassVar

import pytest

from broker_requests import mailbox
from broker_requests.config import Imap, Smtp
from broker_requests.mailbox import ImapReader, SmtpSender

PLAIN = (
    b"From: Datenschutz ACME <Datenschutz@ACME.example>\r\n"
    b"To: max.mustermann@example.org\r\n"
    b"Subject: =?utf-8?q?AW=3A_L=C3=B6schung_=28Mein_Zeichen=3A_2026-ABCDEFGH=29?=\r\n"
    b"Message-ID: <answer-1@acme.example>\r\n"
    b"In-Reply-To: <2026-ABCDEFGH.1@example.org>\r\n"
    b"References: <first@example.org> <2026-ABCDEFGH.1@example.org>\r\n"
    b"Date: Tue, 08 Dec 2026 10:00:00 +0100\r\n"
    b"Content-Type: text/plain; charset=utf-8\r\n"
    b"Content-Transfer-Encoding: 8bit\r\n"
    b"\r\n"
    b"Ihre Daten wurden gel\xc3\xb6scht.\r\n"
)


def html_with_attachment() -> bytes:
    message = EmailMessage()
    message["From"] = "service@bonitas.example"
    message["Subject"] = "Ihre Auskunft"
    message["Auto-Submitted"] = "auto-replied"
    message.set_content("<p>Anbei&nbsp;die <b>Auskunft</b>.</p>", subtype="html")
    message.add_attachment(b"%PDF-1.4", maintype="application", subtype="pdf", filename="a.pdf")
    return bytes(message)


def test_parse_plain() -> None:
    mail = mailbox.parse(7, PLAIN)
    assert mail.uid == 7
    assert mail.sender == "datenschutz@acme.example"
    assert mail.sender_domain == "acme.example"
    assert mail.subject == "AW: Löschung (Mein Zeichen: 2026-ABCDEFGH)"
    assert mail.message_id == "<answer-1@acme.example>"
    assert "<2026-ABCDEFGH.1@example.org>" in mail.in_reply_to
    assert "<first@example.org>" in mail.in_reply_to
    assert mail.date is not None and mail.date.year == 2026
    assert mail.text.strip() == "Ihre Daten wurden gelöscht."
    assert not mail.auto_submitted and not mail.bounce and mail.attachments == ()


def test_parse_html_attachment_auto_reply() -> None:
    mail = mailbox.parse(1, html_with_attachment())
    assert "Anbei die Auskunft" in mail.text
    assert mail.attachments == ("a.pdf",)
    assert mail.auto_submitted


def test_parse_bounce() -> None:
    raw = (
        b"From: MAILER-DAEMON@mx.example.org\r\nSubject: Undelivered Mail\r\n"
        b"Content-Type: text/plain\r\n\r\nSubject: Antrag (Mein Zeichen: 2026-ABCDEFGH)\r\n"
    )
    mail = mailbox.parse(1, raw)
    assert mail.bounce
    assert "2026-ABCDEFGH" in mail.text


class FakeImap:
    def __init__(self, messages: dict[int, bytes], validity: str = "42") -> None:
        self.messages = messages
        self.validity = validity
        self.fetched: list[tuple[int, str]] = []
        self.appended: list[tuple[str, bytes]] = []
        self.readonly: list[bool] = []
        self.logged_out = False

    def select(self, folder: str, readonly: bool = False) -> tuple[str, list[bytes]]:
        self.readonly.append(readonly)
        if folder not in {'"INBOX"', '"Sent"'}:
            return "NO", [b"no such folder"]
        return "OK", [str(len(self.messages)).encode()]

    def response(self, name: str) -> tuple[str, list[bytes | None]]:
        if name == "UIDVALIDITY":
            return name, [self.validity.encode()]
        if name == "UIDNEXT":
            return name, [str(max(self.messages, default=0) + 1).encode()]
        return name, [None]

    def uid(self, command: str, *args: Any) -> tuple[str, list[Any]]:
        if command == "SEARCH":
            criteria = args[1]
            assert criteria.startswith("UID ")
            low = int(criteria[4:].split(":")[0])
            found = [u for u in self.messages if u >= low] or [max(self.messages)]
            return "OK", [" ".join(str(u) for u in sorted(found)).encode()]
        uid, part = int(args[0]), args[1]
        self.fetched.append((uid, part))
        raw = self.messages[uid]
        if part == "(RFC822.SIZE)":
            return "OK", [f"1 (UID {uid} RFC822.SIZE {len(raw)})".encode()]
        if part == "(BODY.PEEK[HEADER])":
            raw = raw.split(b"\r\n\r\n", 1)[0] + b"\r\n\r\n"
        return "OK", [(f"1 (UID {uid} BODY[] {{{len(raw)}}}".encode(), raw), b")"]

    def append(self, folder: str, flags: str, date: str, message: bytes) -> tuple[str, list[bytes]]:
        self.appended.append((folder, message))
        return "OK", [b""]

    def logout(self) -> None:
        self.logged_out = True


SETTINGS = Imap("imap.example.org", 993, "ssl", "max", "pw", "INBOX", "Sent")


def test_first_check_starts_from_now() -> None:
    fake = FakeImap({1: PLAIN, 2: PLAIN})
    reader = ImapReader(SETTINGS, factory=lambda _s: fake)
    assert reader.fetch_new(None) == []
    assert reader.last_uid == 2
    assert reader.uid_validity == "42"
    assert fake.readonly == [True]
    assert fake.logged_out


def test_new_messages_after_the_last_uid() -> None:
    fake = FakeImap({1: PLAIN, 2: PLAIN, 3: PLAIN})
    reader = ImapReader(SETTINGS, factory=lambda _s: fake)
    mails = reader.fetch_new(1, "42")
    assert [m.uid for m in mails] == [2, 3]
    assert reader.last_uid == 3
    # "3:*" on a server without new mail returns the highest UID; it is not new.
    assert reader.fetch_new(3, "42") == []
    assert reader.last_uid == 3


def test_changed_uid_validity_restarts_from_now() -> None:
    fake = FakeImap({5: PLAIN, 6: PLAIN}, validity="99")
    reader = ImapReader(SETTINGS, factory=lambda _s: fake)
    assert reader.fetch_new(2, "42") == []
    assert reader.last_uid == 6


def test_large_messages_only_headers_unless_interesting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mailbox, "SCAN_BODY_BYTES", 100)
    newsletter = b"From: news@shop.example\r\nSubject: Sale\r\n\r\n" + b"x" * 500
    fake = FakeImap({1: PLAIN, 2: newsletter})
    reader = ImapReader(SETTINGS, factory=lambda _s: fake)
    mails = reader.fetch_new(0, "42", interesting=lambda m: m.sender_domain == "acme.example")
    assert [m.text.strip()[:10] for m in mails] == ["Ihre Daten", ""]
    assert (1, "(BODY.PEEK[])") in fake.fetched
    assert (2, "(BODY.PEEK[])") not in fake.fetched


def test_append_sent_and_test() -> None:
    fake = FakeImap({1: PLAIN})
    reader = ImapReader(SETTINGS, factory=lambda _s: fake)
    reader.test()
    message = EmailMessage()
    message["Subject"] = "x"
    reader.append_sent(message)
    assert fake.appended[0][0] == '"Sent"'
    broken = ImapReader(
        Imap("imap.example.org", 993, "ssl", "max", "pw", "Archiv"), factory=lambda _s: fake
    )
    with pytest.raises(OSError, match="Archiv"):
        broken.test()


class FakeSmtp:
    instances: ClassVar[list[FakeSmtp]] = []

    def __init__(self, host: str, port: int, timeout: float = 0, **kw: Any) -> None:
        self.host, self.port = host, port
        self.calls: list[str] = []
        self.sent: list[tuple[EmailMessage, str]] = []
        FakeSmtp.instances.append(self)

    def __enter__(self) -> FakeSmtp:
        return self

    def __exit__(self, *args: Any) -> None:
        self.calls.append("quit")

    def starttls(self, context: Any = None) -> None:
        self.calls.append("starttls")

    def login(self, user: str, password: str) -> None:
        self.calls.append(f"login {user}")

    def noop(self) -> None:
        self.calls.append("noop")

    def send_message(self, message: EmailMessage, from_addr: str) -> None:
        self.sent.append((message, from_addr))

    def close(self) -> None:
        self.calls.append("close")


@pytest.mark.parametrize(("security", "expected"), [("starttls", True), ("none", False)])
def test_smtp_send(monkeypatch: pytest.MonkeyPatch, security: str, expected: bool) -> None:
    FakeSmtp.instances = []
    monkeypatch.setattr(mailbox.smtplib, "SMTP", FakeSmtp)
    sender = SmtpSender(Smtp("smtp.example.org", 587, security, "max", "pw", "max@example.org"))
    message = EmailMessage()
    sender.send(message)
    sender.test()
    first, second = FakeSmtp.instances
    assert ("starttls" in first.calls) is expected
    assert "login max" in first.calls
    assert first.sent == [(message, "max@example.org")]
    assert "noop" in second.calls and second.sent == []
