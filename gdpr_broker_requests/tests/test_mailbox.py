from __future__ import annotations

import smtplib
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
    """smtplib.SMTP as far as SmtpSender uses it. ``fail`` maps a step (connect,
    login, mail, rcpt, data, write, reply, quit) to an exception or an SMTP
    answer (code, text)."""

    instances: ClassVar[list[FakeSmtp]] = []
    fail: ClassVar[dict[str, Any]] = {}
    utf8 = False

    def __init__(self, host: str, port: int, timeout: float = 0, **kw: Any) -> None:
        self.host, self.port = host, port
        self.calls: list[str] = []
        self.sent: list[tuple[bytes, str, list[str]]] = []
        self._from = ""
        self._to: list[str] = []
        FakeSmtp.instances.append(self)
        self._raise("connect")

    def _raise(self, step: str) -> None:
        failure = self.fail.get(step)
        if isinstance(failure, Exception):
            raise failure

    def _answer(self, step: str, ok: int) -> tuple[int, bytes]:
        self._raise(step)
        failure = self.fail.get(step)
        return failure if isinstance(failure, tuple) else (ok, b"ok")

    def __enter__(self) -> FakeSmtp:
        return self

    def __exit__(self, *args: Any) -> None:
        self.calls.append("quit")

    def starttls(self, context: Any = None) -> None:
        self.calls.append("starttls")

    def login(self, user: str, password: str) -> None:
        self.calls.append(f"login {user}")
        self._raise("login")

    def noop(self) -> None:
        self.calls.append("noop")

    def ehlo_or_helo_if_needed(self) -> None:
        pass

    def has_extn(self, name: str) -> bool:
        return name == "smtputf8" and self.utf8

    def mail(self, sender: str, options: Any = ()) -> tuple[int, bytes]:
        self._from = sender
        return self._answer("mail", 250)

    def rcpt(self, recipient: str) -> tuple[int, bytes]:
        self._to.append(recipient)
        return self._answer("rcpt", 250)

    def docmd(self, command: str) -> tuple[int, bytes]:
        assert command == "DATA"
        return self._answer("data", 354)

    def send(self, data: bytes) -> None:
        self._raise("write")
        assert data.endswith(b"\r\n.\r\n")
        self.sent.append((data, self._from, self._to))

    def getreply(self) -> tuple[int, bytes]:
        return self._answer("reply", 250)

    def quit(self) -> None:
        self.calls.append("quit")
        self._raise("quit")

    def close(self) -> None:
        self.calls.append("close")


@pytest.mark.parametrize(("security", "expected"), [("starttls", True), ("none", False)])
def test_smtp_send(monkeypatch: pytest.MonkeyPatch, security: str, expected: bool) -> None:
    FakeSmtp.instances = []
    FakeSmtp.fail = {}
    monkeypatch.setattr(mailbox.smtplib, "SMTP", FakeSmtp)
    sender = SmtpSender(Smtp("smtp.example.org", 587, security, "max", "pw", "max@example.org"))
    message = EmailMessage()
    message["To"] = "datenschutz@acme.example"
    message["Subject"] = "x"
    message.set_content(".hidden dot\nline")
    sender.send(message)
    sender.test()
    first, second = FakeSmtp.instances
    assert ("starttls" in first.calls) is expected
    assert "login max" in first.calls
    data, envelope_from, envelope_to = first.sent[0]
    assert envelope_from == "max@example.org" and envelope_to == ["datenschutz@acme.example"]
    assert b"\r\n..hidden dot\r\n" in data  # leading dots doubled
    assert "noop" in second.calls and second.sent == []


SMTP_SETTINGS = Smtp("smtp.example.org", 587, "starttls", "max", "pw", "max@example.org")


def _message() -> EmailMessage:
    message = EmailMessage()
    message["To"] = "datenschutz@acme.example"
    message.set_content("Text")
    return message


@pytest.mark.parametrize(
    ("step", "failure", "server", "permanent"),
    [
        ("connect", ConnectionRefusedError(111, "Connection refused"), True, False),
        ("login", smtplib.SMTPAuthenticationError(535, b"5.7.8 bad credentials"), True, False),
        ("rcpt", (550, b"5.1.1 <a@acme.example>: user unknown"), False, True),
        ("rcpt", (450, b"4.2.0 greylisted, come back later"), False, False),
        # Postfix answers a sender mismatch at RCPT: the server refuses us, not them
        ("rcpt", (553, b"5.7.1 <max@example.org>: Sender address rejected: not owned"), True, True),
        ("rcpt", (421, b"4.7.0 closing connection"), True, False),
        ("mail", (553, b"5.7.1 sender rejected"), True, True),
        ("data", (554, b"5.7.1 rejected as spam"), False, True),
        ("reply", (554, b"5.2.0 SendAsDeniedException"), True, True),
        ("reply", (452, b"4.5.3 rate limit exceeded"), True, False),
        ("rcpt", smtplib.SMTPServerDisconnected("Connection unexpectedly closed"), True, False),
        # lost while writing: the server never saw the final dot
        ("write", OSError(104, "Connection reset by peer"), True, False),
    ],
)
def test_smtp_errors_say_whether_it_went_out(
    monkeypatch: pytest.MonkeyPatch,
    step: str,
    failure: Any,
    server: bool,
    permanent: bool,
) -> None:
    FakeSmtp.instances = []
    FakeSmtp.fail = {step: failure}
    monkeypatch.setattr(mailbox.smtplib, "SMTP", FakeSmtp)
    with pytest.raises(mailbox.NotSent) as caught:
        SmtpSender(SMTP_SETTINGS).send(_message())
    assert (caught.value.server, caught.value.permanent) == (server, permanent)
    assert str(caught.value)
    FakeSmtp.fail = {}


def test_a_lost_confirmation_is_maybe_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    FakeSmtp.instances = []
    FakeSmtp.fail = {"reply": smtplib.SMTPServerDisconnected("Connection unexpectedly closed")}
    monkeypatch.setattr(mailbox.smtplib, "SMTP", FakeSmtp)
    with pytest.raises(mailbox.MaybeSent):
        SmtpSender(SMTP_SETTINGS).send(_message())
    assert len(FakeSmtp.instances[0].sent) == 1
    FakeSmtp.fail = {}


def test_an_error_on_quit_after_sending_is_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    FakeSmtp.instances = []
    FakeSmtp.fail = {"quit": smtplib.SMTPResponseException(421, b"closing")}
    monkeypatch.setattr(mailbox.smtplib, "SMTP", FakeSmtp)
    SmtpSender(SMTP_SETTINGS).send(_message())  # no exception: it went out
    assert len(FakeSmtp.instances[0].sent) == 1
    assert FakeSmtp.instances[0].calls[-2:] == ["quit", "close"]
    FakeSmtp.fail = {}


def test_non_ascii_recipient_without_smtputf8(monkeypatch: pytest.MonkeyPatch) -> None:
    FakeSmtp.instances = []
    FakeSmtp.fail = {}
    monkeypatch.setattr(mailbox.smtplib, "SMTP", FakeSmtp)
    message = _message()
    message.replace_header("To", "datenschutz@müller.example")
    with pytest.raises(mailbox.NotSent) as caught:
        SmtpSender(SMTP_SETTINGS).send(message)
    assert not caught.value.server and caught.value.permanent  # only this one, not the queue
    monkeypatch.setattr(FakeSmtp, "utf8", True)
    SmtpSender(SMTP_SETTINGS).send(message)
    assert FakeSmtp.instances[-1].sent[0][2] == ["datenschutz@müller.example"]


def _nested(depth: int) -> bytes:
    head = b"From: x@spam.example\r\nSubject: deep\r\nMIME-Version: 1.0\r\n"
    body = b""
    for level in range(depth):
        body += f'Content-Type: multipart/mixed; boundary="b{level}"\r\n\r\n--b{level}\r\n'.encode()
    return head + body + b"Content-Type: text/plain\r\n\r\nhi\r\n"


HOSTILE = {
    "null charset": (
        b"From: x@spam.example\r\nSubject: Hallo\r\n"
        b"Content-Type: text/plain; charset*=utf-8''a%00b\r\n\r\nText\r\n"
    ),
    "deep nesting": _nested(1500),
    "garbage": b"\x00\xff" * 100,
}


@pytest.mark.parametrize("name", HOSTILE)
def test_hostile_mail_never_raises(name: str) -> None:
    mail = mailbox.parse(9, HOSTILE[name])
    assert mail.uid == 9


def test_a_bad_mail_does_not_block_the_ones_after_it() -> None:
    fake = FakeImap({1: PLAIN, 2: HOSTILE["null charset"], 3: _nested(1500), 4: PLAIN})
    reader = ImapReader(SETTINGS, factory=lambda _s: fake)
    mails = reader.fetch_new(1, "42")
    assert [m.uid for m in mails] == [2, 3, 4]
    assert mails[0].subject == "Hallo"  # the headers survive
    assert mails[-1].text.strip() == "Ihre Daten wurden gelöscht."
    assert reader.last_uid == 4


def test_a_huge_references_header_is_capped() -> None:
    refs = " ".join(f"<r{i}@x>" for i in range(16384))
    raw = f"From: x@spam.example\r\nIn-Reply-To: <first@x>\r\nReferences: {refs}\r\n\r\nhi\r\n"
    mail = mailbox.parse(1, raw.encode())
    assert len(mail.in_reply_to) <= mailbox.MAX_REFERENCES
    assert mail.in_reply_to[0] == "<first@x>" and "<r16383@x>" in mail.in_reply_to


def test_a_failing_header_check_does_not_stop_the_check(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mailbox, "SCAN_BODY_BYTES", 100)
    big = b"From: x@acme.example\r\nSubject: big\r\n\r\n" + b"x" * 500
    fake = FakeImap({1: big, 2: PLAIN})
    reader = ImapReader(SETTINGS, factory=lambda _s: fake)

    def broken(_mail: mailbox.IncomingMail) -> bool:
        raise RuntimeError("too many SQL variables")

    mails = reader.fetch_new(0, "42", interesting=broken)
    assert [m.uid for m in mails] == [1, 2]
