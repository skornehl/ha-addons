from __future__ import annotations

import contextlib
import email
import email.policy
import imaplib
import smtplib
import socket
from collections.abc import Iterator
from datetime import date
from email.message import EmailMessage
from types import SimpleNamespace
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
        if command == "SEARCH" and args[1].startswith("HEADER Message-ID "):
            wanted = args[1].split(" ", 2)[2].strip('"').encode()
            found = [u for u, raw in self.messages.items() if b"Message-ID: " + wanted in raw]
            return "OK", [" ".join(str(u) for u in found).encode()]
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


class FakeSentFolder(FakeImap):
    """Answers SEARCH SINCE too: the uids from ``since_uid`` on, as if dated so."""

    def __init__(self, messages: dict[int, bytes], first_of_the_day: int) -> None:
        super().__init__(messages)
        self.first_of_the_day = first_of_the_day
        self.searched: list[str] = []
        self.selected: list[str] = []

    def select(self, folder: str, readonly: bool = False) -> tuple[str, list[bytes]]:
        self.selected.append(folder)
        return super().select(folder, readonly)

    def uid(self, command: str, *args: Any) -> tuple[str, list[Any]]:
        if command == "SEARCH" and args[1].startswith("SINCE "):
            self.searched.append(args[1])
            found = [u for u in self.messages if u >= self.first_of_the_day]
            return "OK", [" ".join(str(u) for u in sorted(found)).encode()]
        return super().uid(command, *args)


def test_the_sent_folder_is_read_from_a_day_on_headers_first() -> None:
    fake = FakeSentFolder({1: PLAIN, 2: PLAIN, 3: PLAIN}, first_of_the_day=2)
    reader = ImapReader(SETTINGS, factory=lambda _s: fake)
    mails = reader.fetch_new(
        None,
        None,
        interesting=lambda m: m.uid == 3,
        folder="Sent",
        first_since=date(2026, 12, 7),
        headers_first=True,
    )
    assert fake.selected == ['"Sent"']
    assert fake.searched == ["SINCE 7-Dec-2026"]  # English month names, whatever the locale
    assert [m.uid for m in mails] == [2, 3]
    assert (2, "(BODY.PEEK[])") not in fake.fetched  # only its headers: not wanted
    assert (3, "(BODY.PEEK[])") in fake.fetched
    assert mails[0].text == "" and mails[1].text.strip()
    assert reader.last_uid == 3
    assert reader.fetch_new(3, "42", folder="Sent", first_since=date(2026, 12, 7)) == []
    assert fake.searched == ["SINCE 7-Dec-2026"]  # once only


def test_a_rebuilt_sent_folder_starts_from_now() -> None:
    fake = FakeSentFolder({5: PLAIN, 6: PLAIN}, first_of_the_day=5)
    fake.validity = "99"
    reader = ImapReader(SETTINGS, factory=lambda _s: fake)
    assert reader.fetch_new(2, "42", folder="Sent", first_since=date(2026, 12, 7)) == []
    assert fake.searched == []  # no second backfill: it would store mails twice
    assert reader.last_uid == 6


def test_a_first_read_with_nothing_since_that_day_starts_from_now() -> None:
    fake = FakeSentFolder({1: PLAIN, 2: PLAIN}, first_of_the_day=99)
    reader = ImapReader(SETTINGS, factory=lambda _s: fake)
    assert reader.fetch_new(None, folder="Sent", first_since=date(2026, 12, 7)) == []
    assert reader.last_uid == 2


def test_append_sent_and_test() -> None:
    fake = FakeImap({1: PLAIN})
    reader = ImapReader(SETTINGS, factory=lambda _s: fake)
    reader.test()
    message = EmailMessage()
    message["Subject"] = "x"
    reader.append_sent(message)
    assert fake.appended[0][0] == '"Sent"'
    # the provider filed it itself: no second copy
    message["Message-ID"] = "<filed@example.org>"
    fake.messages[2] = b"Message-ID: <filed@example.org>\r\nSubject: x\r\n\r\nx"
    reader.append_sent(message)
    assert len(fake.appended) == 1
    message.replace_header("Message-ID", "<new@example.org>")
    reader.append_sent(message)
    assert len(fake.appended) == 2
    broken = ImapReader(
        Imap("imap.example.org", 993, "ssl", "max", "pw", "Archiv"), factory=lambda _s: fake
    )
    with pytest.raises(OSError, match="Archiv"):
        broken.test()


class FakeSmtp:
    """smtplib.SMTP as far as SmtpSender uses it. ``fail`` maps a step (connect,
    login, mail, rcpt, data, write, early, dot, reply, quit) to an exception or an
    SMTP answer (code, text). ``early`` is what the server does after the body and
    before the final dot: "close" the connection or send bytes. ``sock`` is our end
    of a real socket pair, ``peer`` the server's."""

    instances: ClassVar[list[FakeSmtp]] = []
    fail: ClassVar[dict[str, Any]] = {}
    extensions: ClassVar[frozenset[str]] = frozenset()

    def __init__(self, host: str, port: int, timeout: float = 0, **kw: Any) -> None:
        self.host, self.port = host, port
        self.calls: list[str] = []
        self.sent: list[tuple[bytes, str, list[str]]] = []
        self.options: list[str] = []
        self.reply_timeout: float | None = None
        self._from = ""
        self._to: list[str] = []
        self._data = b""
        FakeSmtp.instances.append(self)
        self._raise("connect")
        self.sock, self.peer = socket.socketpair()
        self.sock.settimeout(timeout or None)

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
        self.close()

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
        return name.lower() in self.extensions

    def mail(self, sender: str, options: Any = ()) -> tuple[int, bytes]:
        self._from = sender
        self.options = list(options)
        return self._answer("mail", 250)

    def rcpt(self, recipient: str) -> tuple[int, bytes]:
        self._to.append(recipient)
        return self._answer("rcpt", 250)

    def docmd(self, command: str) -> tuple[int, bytes]:
        assert command == "DATA"
        return self._answer("data", 354)

    def send(self, data: bytes) -> None:
        dot = data == b".\r\n"
        self.calls.append("dot" if dot else "body")
        self._raise("dot" if dot else "write")
        self._data += data
        if dot:
            self.sent.append((self._data, self._from, self._to))
            return
        assert not data.endswith(b"\r\n.\r\n")  # the body never ends the message
        early = self.fail.get("early")
        if early == "close":
            self.peer.close()
        elif isinstance(early, bytes):
            self.peer.sendall(early)

    def getreply(self) -> tuple[int, bytes]:
        self.reply_timeout = self.sock.gettimeout()
        return self._answer("reply", 250)

    def quit(self) -> None:
        self.calls.append("quit")
        self._raise("quit")

    def close(self) -> None:
        self.calls.append("close")
        self.sock.close()
        self.peer.close()


@pytest.fixture
def smtp(monkeypatch: pytest.MonkeyPatch) -> Iterator[type[FakeSmtp]]:
    monkeypatch.setattr(FakeSmtp, "instances", [])
    monkeypatch.setattr(FakeSmtp, "fail", {})
    monkeypatch.setattr(FakeSmtp, "extensions", frozenset())
    monkeypatch.setattr(mailbox.smtplib, "SMTP", FakeSmtp)
    yield FakeSmtp
    for instance in FakeSmtp.instances:
        with contextlib.suppress(AttributeError):  # one that failed to connect
            instance.close()


def _sent_message(data: bytes) -> Any:
    """What the server delivers: the final dot removed and leading dots undoubled."""
    assert data.endswith(b"\r\n.\r\n")
    lines = data[: -len(b".\r\n")].split(b"\r\n")
    raw = b"\r\n".join(line[1:] if line.startswith(b".") else line for line in lines)
    return email.message_from_bytes(raw, policy=email.policy.default)


@pytest.mark.parametrize(("security", "expected"), [("starttls", True), ("none", False)])
def test_smtp_send(smtp: type[FakeSmtp], security: str, expected: bool) -> None:
    smtp.extensions = frozenset({"8bitmime"})
    sender = SmtpSender(Smtp("smtp.example.org", 587, security, "max", "pw", "max@example.org"))
    message = EmailMessage()
    message["To"] = "datenschutz@acme.example"
    message["Subject"] = "x"
    message.set_content(".hidden dot\nline")
    sender.send(message)
    sender.test()
    first, second = smtp.instances
    assert ("starttls" in first.calls) is expected
    assert "login max" in first.calls
    assert first.options == []  # plain ASCII needs no BODY=8BITMIME
    data, envelope_from, envelope_to = first.sent[0]
    assert envelope_from == "max@example.org" and envelope_to == ["datenschutz@acme.example"]
    assert b"\r\n..hidden dot\r\n" in data  # leading dots doubled
    assert first.calls.index("body") < first.calls.index("dot")  # the final dot on its own
    assert first.reply_timeout == mailbox.FINAL_DOT_TIMEOUT_SECONDS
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
        # Before RCPT nothing is about one recipient, whatever the wording.
        ("mail", (553, b"5.7.1 sender rejected"), True, True),
        ("mail", (550, b"5.7.1 Access denied"), True, True),
        ("mail", (530, b"5.7.0 Must issue a STARTTLS command first"), True, True),
        ("mail", (554, b"Transaction failed\nReject due to policy restrictions."), True, True),
        ("mail", (452, b"4.3.1 Insufficient system storage"), True, False),
        # RCPT: the recipient, unless the wording points at us
        ("rcpt", (550, b"5.1.1 <a@acme.example>: user unknown"), False, True),
        (
            "rcpt",
            (550, b"<info@corporate-rating.example>: Recipient address rejected: User unknown"),
            False,
            True,
        ),
        ("rcpt", (550, b"Domain relay-sender-limits.example not found"), False, True),
        ("rcpt", (450, b"4.2.0 greylisted, come back later"), False, False),
        (
            "rcpt",
            (450, b"4.7.1 <a@acme.example>: Recipient address rejected: Greylisted, try later"),
            False,
            False,
        ),
        # a full mailbox is the recipient's and temporary, even as a 5xx
        (
            "rcpt",
            (552, b"5.2.2 <dsb@acme.example>: Recipient address rejected: Mailbox quota exceeded"),
            False,
            False,
        ),
        ("rcpt", (550, b"<dsb@acme.example>: Mailbox is full"), False, False),
        # Postfix answers a sender mismatch at RCPT: the server refuses us, not them
        ("rcpt", (553, b"5.7.1 <max@example.org>: Sender address rejected: not owned"), True, True),
        ("rcpt", (554, b"5.7.1 <a@acme.example>: Relay access denied"), True, True),
        (
            "rcpt",
            (450, b"4.7.1 <a@acme.example>: Recipient address rejected: Rate limit exceeded"),
            True,
            False,
        ),
        ("rcpt", (451, b"Temporary local problem - please try later"), True, False),
        ("rcpt", (452, b"4.5.3 Too many recipients"), True, False),
        ("rcpt", (550, b"5.7.1 Absender nicht berechtigt"), True, True),
        (
            "rcpt",
            (450, "Zu viele Verbindungen, bitte später erneut versuchen".encode()),
            True,
            False,
        ),
        ("rcpt", (550, "5.7.0 Versandkontingent erschöpft".encode()), True, True),
        ("rcpt", (421, b"4.7.0 closing connection"), True, False),
        ("rcpt", smtplib.SMTPServerDisconnected("Connection unexpectedly closed"), True, False),
        # at DATA and after the final dot: our message, and all letters look alike
        ("data", (554, b"5.7.1 rejected as spam"), True, True),
        ("reply", (554, b"5.2.0 SendAsDeniedException"), True, True),
        ("reply", (554, b"Transaction failed\nReject due to policy restrictions."), True, True),
        ("reply", (452, b"4.5.3 rate limit exceeded"), True, False),
        # lost before the final dot was written: the server never saw it
        ("write", OSError(104, "Connection reset by peer"), True, False),
        ("dot", BrokenPipeError(32, "Broken pipe"), True, False),
        ("early", "close", True, False),
        ("early", b"421 4.4.2 Timeout, closing connection\r\n", True, False),
    ],
)
def test_smtp_errors_say_whether_it_went_out(
    smtp: type[FakeSmtp], step: str, failure: Any, server: bool, permanent: bool
) -> None:
    smtp.fail = {step: failure}
    with pytest.raises(mailbox.NotSent) as caught:
        SmtpSender(SMTP_SETTINGS).send(_message())
    assert (caught.value.server, caught.value.permanent) == (server, permanent)
    assert str(caught.value)
    if step in {"write", "dot", "early"}:
        assert smtp.instances[0].sent == []
        assert "dot" not in smtp.instances[0].calls or step == "dot"


def test_an_early_answer_is_the_reason(smtp: type[FakeSmtp]) -> None:
    smtp.fail = {"early": b"552 5.3.4 Message size exceeds fixed limit\r\n"}
    with pytest.raises(mailbox.NotSent, match=r"552 5\.3\.4 Message size"):
        SmtpSender(SMTP_SETTINGS).send(_message())
    assert "dot" not in smtp.instances[0].calls


@pytest.mark.parametrize(
    "failure",
    [
        smtplib.SMTPServerDisconnected("Connection unexpectedly closed"),
        TimeoutError("timed out"),
        smtplib.SMTPResponseException(500, "Line too long."),
        (-1, b"\x00garbage"),  # smtplib's code for an unreadable answer
        (354, b"go ahead"),  # not an answer to the end of a message
    ],
)
def test_no_clear_answer_after_the_dot_is_maybe_sent(smtp: type[FakeSmtp], failure: Any) -> None:
    smtp.fail = {"reply": failure}
    with pytest.raises(mailbox.MaybeSent):
        SmtpSender(SMTP_SETTINGS).send(_message())
    client = smtp.instances[0]
    assert len(client.sent) == 1
    assert client.reply_timeout == mailbox.FINAL_DOT_TIMEOUT_SECONDS


def test_an_error_on_quit_after_sending_is_ignored(smtp: type[FakeSmtp]) -> None:
    smtp.fail = {"quit": smtplib.SMTPResponseException(421, b"closing")}
    SmtpSender(SMTP_SETTINGS).send(_message())  # no exception: it went out
    assert len(smtp.instances[0].sent) == 1
    assert smtp.instances[0].calls[-2:] == ["quit", "close"]


TEXT_8BIT = "Löschung bitte bestätigen.\n.Punkt am Anfang\n"


@pytest.mark.parametrize("eightbitmime", [True, False])
def test_8bit_letters(smtp: type[FakeSmtp], eightbitmime: bool) -> None:
    smtp.extensions = frozenset({"8bitmime"} if eightbitmime else ())
    message = _message()
    message.set_content(TEXT_8BIT, charset="utf-8")
    assert message["Content-Transfer-Encoding"] == "8bit"  # short lines
    SmtpSender(SMTP_SETTINGS).send(message)
    client = smtp.instances[0]
    data = client.sent[0][0]
    sent = _sent_message(data)
    if eightbitmime:
        assert client.options == ["BODY=8BITMIME"] and not data.isascii()
    else:  # never 8-bit bytes to a server that did not offer them
        assert client.options == [] and data.isascii()
        assert sent["Content-Transfer-Encoding"] == "quoted-printable"
    assert sent.get_content().replace("\r\n", "\n") == TEXT_8BIT
    assert sent.get_content_charset() == "utf-8"
    assert message["Content-Transfer-Encoding"] == "8bit"  # the caller's message is unchanged


def test_non_ascii_domain_without_smtputf8_goes_out_in_ascii(smtp: type[FakeSmtp]) -> None:
    message = _message()
    message.replace_header("To", "ACME Datenschutz <datenschutz@müller.example>")
    SmtpSender(SMTP_SETTINGS).send(message)
    data, _sender, recipients = smtp.instances[0].sent[0]
    assert recipients == ["datenschutz@xn--mller-kva.example"]
    assert b"To: ACME Datenschutz <datenschutz@xn--mller-kva.example>\r\n" in data
    assert data.isascii() and smtp.instances[0].options == []
    assert str(message["To"]) == "ACME Datenschutz <datenschutz@müller.example>"


def test_non_ascii_sender_domain_without_smtputf8(smtp: type[FakeSmtp]) -> None:
    settings = Smtp("smtp.example.org", 587, "starttls", "max", "pw", "max@exämple.org")
    message = _message()
    message["From"] = "Max Mustermann <max@exämple.org>"
    SmtpSender(settings).send(message)
    data, sender, _recipients = smtp.instances[0].sent[0]
    assert sender == "max@xn--exmple-cua.org"
    assert b"From: Max Mustermann <max@xn--exmple-cua.org>\r\n" in data


def test_idna_keeps_the_sharp_s() -> None:
    # IDNA 2003 (Python's codec) would make it strasse.example, another domain.
    assert mailbox._idna("Straße.example") == "xn--strae-oqa.example"
    assert mailbox._idna("acme.example") == "acme.example"


def test_non_ascii_local_part_without_smtputf8(smtp: type[FakeSmtp]) -> None:
    message = _message()
    message.replace_header("To", "dätenschutz@müller.example")
    with pytest.raises(mailbox.NotSent) as caught:
        SmtpSender(SMTP_SETTINGS).send(message)
    assert not caught.value.server and caught.value.permanent  # only this one, not the queue
    assert smtp.instances[0].sent == []
    smtp.extensions = frozenset({"smtputf8", "8bitmime"})
    SmtpSender(SMTP_SETTINGS).send(message)
    client = smtp.instances[-1]
    assert client.sent[0][2] == ["dätenschutz@müller.example"]
    assert client.options == ["SMTPUTF8", "BODY=8BITMIME"]
    assert "dätenschutz@müller.example".encode() in client.sent[0][0]


def test_early_answer_on_a_quiet_connection() -> None:
    ours, theirs = socket.socketpair()
    with ours, theirs:
        ours.settimeout(30)
        client = SimpleNamespace(sock=ours)
        assert mailbox._early_answer(client) is None  # type: ignore[arg-type]
        assert ours.gettimeout() == 30  # back to blocking with its timeout
        theirs.sendall(b"421 4.4.2 bye\r\n")
        assert mailbox._early_answer(client) == "421 4.4.2 bye"  # type: ignore[arg-type]
        theirs.close()
        assert "closed" in (mailbox._early_answer(client) or "")  # type: ignore[arg-type]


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


class RefusingImap(FakeImap):
    """FakeImap whose fetch for (uid, items) gets the given answer or raises it."""

    def __init__(self, messages: dict[int, bytes], refuse: dict[tuple[int, str], Any]) -> None:
        super().__init__(messages)
        self.refuse = refuse

    def uid(self, command: str, *args: Any) -> tuple[str, list[Any]]:
        if command == "FETCH" and (int(args[0]), args[1]) in self.refuse:
            self.fetched.append((int(args[0]), args[1]))
            failure = self.refuse[(int(args[0]), args[1])]
            if isinstance(failure, Exception):
                raise failure
            return failure
        return super().uid(command, *args)


def test_a_refused_fetch_is_read_again_not_dropped() -> None:
    later = PLAIN.replace(b"answer-1", b"answer-3")
    refused = ("NO", [b"[UNAVAILABLE] Temporary System Error"])
    fake = RefusingImap({1: PLAIN, 2: PLAIN, 3: later}, {(2, "(BODY.PEEK[])"): refused})
    reader = ImapReader(SETTINGS, factory=lambda _s: fake)
    mails = reader.fetch_new(0, "42")
    assert [m.uid for m in mails] == [1, 2]
    assert mails[0].unreadable is None
    unreadable = mails[1]
    assert unreadable.unreadable == "NO [UNAVAILABLE] Temporary System Error"
    # its headers say who sent it and when; there is no text to match
    assert unreadable.sender == "datenschutz@acme.example" and unreadable.date is not None
    assert unreadable.text == ""
    # the mails after it come with it at the next check
    assert reader.last_uid == 2
    assert not any(uid == 3 for uid, _part in fake.fetched)
    fake.refuse = {}
    mails = reader.fetch_new(1, "42")  # the caller set the position back
    assert [m.uid for m in mails] == [2, 3]
    assert all(m.unreadable is None for m in mails)
    assert mails[0].text.strip() == "Ihre Daten wurden gelöscht."


@pytest.mark.parametrize(
    "refuse",
    [
        {(2, "(BODY.PEEK[])"): imaplib.IMAP4.error("UID command error: BAD [b'bad uid']")},
        {
            (2, "(RFC822.SIZE)"): ("NO", [b"Server error"]),
            (2, "(BODY.PEEK[HEADER])"): ("NO", [b"Server error"]),
        },
    ],
)
def test_a_bad_or_failed_fetch_marks_the_mail(refuse: dict[tuple[int, str], Any]) -> None:
    fake = RefusingImap({1: PLAIN, 2: PLAIN}, refuse)
    reader = ImapReader(SETTINGS, factory=lambda _s: fake)
    mails = reader.fetch_new(1, "42")
    assert [m.uid for m in mails] == [2]
    assert mails[0].unreadable
    assert reader.last_uid == 2


def test_a_large_mail_whose_body_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mailbox, "SCAN_BODY_BYTES", 100)
    fake = RefusingImap({1: PLAIN}, {(1, "(BODY.PEEK[])"): ("NO", [b"Server error"])})
    mails = ImapReader(SETTINGS, factory=lambda _s: fake).fetch_new(0, "42")
    assert mails[0].unreadable == "NO Server error"
    assert mails[0].sender == "datenschutz@acme.example"


def test_a_lost_connection_still_stops_the_check() -> None:
    fake = RefusingImap(
        {1: PLAIN, 2: PLAIN}, {(2, "(BODY.PEEK[])"): imaplib.IMAP4.abort("socket error: EOF")}
    )
    with pytest.raises(imaplib.IMAP4.abort):
        ImapReader(SETTINGS, factory=lambda _s: fake).fetch_new(0, "42")
    assert fake.logged_out


def test_a_mail_deleted_since_the_search_is_skipped() -> None:
    fake = RefusingImap({1: PLAIN, 2: PLAIN, 3: PLAIN}, {(2, "(BODY.PEEK[])"): ("OK", [None])})
    reader = ImapReader(SETTINGS, factory=lambda _s: fake)
    assert [m.uid for m in reader.fetch_new(0, "42")] == [1, 3]
    assert reader.last_uid == 3
