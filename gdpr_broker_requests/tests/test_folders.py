"""A folder that does not open at the start: the log names the folders the server has
(IMAP LIST, modified UTF-7 names, the separator). Invented mailbox."""

from __future__ import annotations

import imaplib
from typing import Any

import pytest

from broker_requests import mailbox
from broker_requests.config import Imap
from broker_requests.mailbox import ImapReader, decode_folder
from test_mailbox import FakeImap

LISTING = [
    b'(\\HasChildren) "." INBOX',
    b'(\\HasNoChildren \\Sent) "." "INBOX.Sent"',
    b'(\\HasNoChildren \\Trash) "." INBOX.Trash',
    b'(\\Noselect \\HasChildren) "." "Public"',
    (b'(\\HasNoChildren \\Drafts) "." {18}', b"INBOX.Entw&APw-rfe"),
    b"",
]


class Folders(FakeImap):
    def __init__(self, listing: Any = LISTING) -> None:
        super().__init__({})
        self.listing = listing

    def select(self, folder: str, readonly: bool = False) -> tuple[str, list[bytes]]:
        folder.encode("ascii")  # imaplib sends commands as ASCII
        return super().select(folder, readonly)

    def list(self) -> tuple[str, list[Any]]:
        if isinstance(self.listing, Exception):
            raise self.listing
        return "OK", self.listing


def reader(folder: str = "INBOX", sent: str = "Sent", fake: Folders | None = None) -> ImapReader:
    settings = Imap("imap.example.org", 993, "ssl", "max", "pw", folder, sent)
    imap = fake or Folders()
    return ImapReader(settings, factory=lambda _s: imap)


def failure(reader: ImapReader) -> str:
    with pytest.raises(OSError) as caught:
        reader.test()
    return str(caught.value)


def test_a_wrong_sent_folder_names_the_folders_there() -> None:
    text = failure(reader(sent="Gesendet"))
    assert text == (
        "cannot open folder Gesendet: [b'no such folder']; folders on the server"
        ' (separator "."): INBOX.Sent (sent), INBOX.Trash (trash),'
        " INBOX.Entwürfe (option: INBOX.Entw&APw-rfe) (drafts), INBOX"
    )


def test_a_wrong_inbox_too() -> None:
    assert "folders on the server" in failure(reader(folder="Posteingang"))


def test_a_folder_name_that_is_not_ascii() -> None:
    text = failure(reader(sent="Entwürfe"))
    assert text.startswith(
        "cannot open folder Entwürfe: the name has letters beyond ASCII; folders"
    )
    assert "INBOX.Entwürfe (option: INBOX.Entw&APw-rfe)" in text


@pytest.mark.parametrize(
    "listing",
    [imaplib.IMAP4.error("BAD unknown command"), OSError("gone"), [], [b"* garbage"]],
)
def test_without_a_listing_the_message_stays(listing: Any) -> None:
    text = failure(reader(sent="Gesendet", fake=Folders(listing)))
    assert text == "cannot open folder Gesendet: [b'no such folder']"


def test_no_listing_when_the_folders_open() -> None:
    fake = Folders(OSError("must not be asked"))
    reader(fake=fake).test()


def test_many_folders_are_cut_short(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mailbox, "MAX_LISTED_FOLDERS", 2)
    text = failure(reader(sent="Gesendet"))
    assert text.endswith(": INBOX.Sent (sent), INBOX.Trash (trash), … (2 more)")


def test_quoted_names_and_no_separator() -> None:
    listing = [b'() NIL "a \\"b\\" c"', b'() "/" Archiv', b'() "." INBOX']
    text = failure(reader(sent="Gesendet", fake=Folders(listing)))
    assert text.endswith('folders on the server: a "b" c, Archiv, INBOX')  # two separators


@pytest.mark.parametrize(
    ("raw", "text"),
    [
        ("INBOX.Entw&APw-rfe", "INBOX.Entwürfe"),
        ("~peter/mail/&U,BTFw-/&ZeVnLIqe-", "~peter/mail/台北/日本語"),  # RFC 3501
        ("&Jjo-!", "☺!"),
        ("Tom &- Jerry", "Tom & Jerry"),
        ("Gesendete Elemente", "Gesendete Elemente"),
        ("&APw", "&APw"),  # not closed: left as it is
        ("&A-", "&A-"),  # not base64
    ],
)
def test_decode_folder(raw: str, text: str) -> None:
    assert decode_folder(raw) == text


class Refusing(Folders):
    """select answers BAD (imaplib raises IMAP4.error) or the connection is gone."""

    def __init__(self, error: Exception) -> None:
        super().__init__()
        self.error = error
        self.listed = False

    def select(self, folder: str, readonly: bool = False) -> tuple[str, list[bytes]]:
        if folder != '"INBOX"':
            raise self.error
        return super().select(folder, readonly)

    def list(self) -> tuple[str, list[Any]]:
        self.listed = True
        return super().list()


def test_a_bad_answer_gets_the_listing_too() -> None:
    fake = Refusing(imaplib.IMAP4.error("EXAMINE command error: BAD [b'bad name']"))
    text = failure(reader(sent="Gesendet", fake=fake))
    assert text.startswith(
        "cannot open folder Gesendet: EXAMINE command error: BAD [b'bad name']; folders"
    )


def test_a_lost_connection_is_not_a_missing_folder() -> None:
    fake = Refusing(imaplib.IMAP4.abort("socket error: EOF"))
    with pytest.raises(imaplib.IMAP4.abort):
        reader(sent="Gesendet", fake=fake).test()
    assert not fake.listed


def test_folders_that_cannot_be_opened_are_left_out() -> None:
    listing = [b'(\\NonExistent) "." Gone', b'(\\NoSelect) "." Public', b'() "." INBOX']
    text = failure(reader(sent="Gesendet", fake=Folders(listing)))
    assert text.endswith('folders on the server (separator "."): INBOX')
