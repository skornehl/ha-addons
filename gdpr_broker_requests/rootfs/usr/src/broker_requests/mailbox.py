"""SMTP for sending, IMAP for reading replies. The mailbox stays unchanged:
messages are read with BODY.PEEK, so nothing is marked as read or moved.
"""

from __future__ import annotations

import base64
import contextlib
import copy
import email
import email.generator
import email.policy
import imaplib
import io
import logging
import re
import selectors
import smtplib
import ssl
import time
import unicodedata
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from email.headerregistry import Address
from email.message import EmailMessage, Message
from email.utils import getaddresses, parsedate_to_datetime
from html import unescape
from typing import Any, Literal, Protocol

from .config import Imap, Smtp

_LOGGER = logging.getLogger(__name__)

TIMEOUT_SECONDS = 30
# How long to wait for the answer to the final dot (RFC 5321 4.5.3.2.6: 10 minutes).
FINAL_DOT_TIMEOUT_SECONDS = 600
MAX_MESSAGES_PER_CHECK = 500
# Larger mails that belong to a request are still read whole (a PDF answer can be
# large); a mail provider takes at most about this much anyway.
MAX_BODY_BYTES = 25_000_000
# PDF attachments kept per mail, and the size of one.
MAX_PDFS = 10
MAX_PDF_BYTES = 20_000_000
MAX_PDF_NAME = 120
# PDF bytes one check holds at most; the mails after that come at the next check.
MAX_PDF_BYTES_PER_CHECK = 100_000_000
# Bodies up to this size are always read; larger ones only when the headers point to a request.
SCAN_BODY_BYTES = 512_000
_MSGID_RE = re.compile(r"<[^<>\s]+>")
# The Message-ID the tracker gives a mail without one (tracker._check_folder).
_OWN_ID_RE = re.compile(r"<imap-(\d+)-(\d+)@gdpr-requests>")
# In-Reply-To plus the newest References; a thread never needs more.
MAX_REFERENCES = 20
_TAG_RE = re.compile(r"<[^>]+>")
_SPACE_RE = re.compile(r"[ \t\r\f\v]+")


@dataclass(frozen=True)
class Pdf:
    """A PDF attached to a mail: its file name (made safe) and its bytes."""

    name: str
    data: bytes = field(repr=False)


@dataclass
class IncomingMail:
    uid: int
    subject: str = ""
    sender: str = ""
    message_id: str | None = None
    in_reply_to: tuple[str, ...] = ()
    date: datetime | None = None
    text: str = ""
    auto_submitted: bool = False
    bounce: bool = False
    attachments: tuple[str, ...] = field(default=())
    # The PDF attachments, kept with the request (at most MAX_PDFS, each MAX_PDF_BYTES).
    pdfs: tuple[Pdf, ...] = field(default=(), repr=False)
    # Why the server did not hand out this mail (IMAP NO or BAD). Then only its
    # headers are known, if any: it must not be matched, but read again later.
    unreadable: str | None = None

    @property
    def sender_domain(self) -> str | None:
        if "@" not in self.sender:
            return None
        return self.sender.rsplit("@", 1)[1].lower()


class Sender(Protocol):
    def send(self, message: EmailMessage) -> None: ...


class NotSent(Exception):
    """The server did not take the message, so trying again cannot send it twice.

    ``server``: the problem is on our side, not with this one recipient: the
    connection, the login, our provider (anything refused before RCPT) or our
    message (refused at DATA or after it: all letters look alike). Stop the batch.
    Otherwise only this recipient was refused, at RCPT. ``permanent``: a 5xx
    answer, trying again later will not help (a full mailbox stays temporary).
    """

    def __init__(self, reason: str, *, server: bool, permanent: bool) -> None:
        super().__init__(reason)
        self.server = server
        self.permanent = permanent


class MaybeSent(Exception):
    """The whole message including the final dot was handed over, then no clear
    answer came (the connection broke or the answer was garbled). It most likely
    went out; sending it again could deliver it twice."""


Stage = Literal["mail", "rcpt", "data", "end"]

# Enhanced status code (RFC 3463) at the start of the text: class.subject.detail.
_STATUS_RE = re.compile(r"[245]\.(\d{1,3})\.(\d{1,3})\b")
# Addresses and host names in a reply: their letters must not count as wording
# ("corporate", "relay-rating.example").
_ADDRESS_RE = re.compile(r"<[^<>]*>|[^\s<>@]*@[^\s<>]+|\b[\w-]+(?:\.[\w-]+)+\b")
# The recipient's mailbox is full: about them, and temporary even as a 5xx.
_MAILBOX_FULL_RE = re.compile(
    r"\b(?:mailbox|postfach)\b[^.;]*\b(?:full|voll|quota|limit|size|speicher\w*)\b"
    r"|\bover ?quota\b",
    re.IGNORECASE,
)
_GREYLIST_RE = re.compile(r"\b(?:grey|gray) ?list", re.IGNORECASE)
# RCPT refusals that concern our sender address, the login, relaying, our sending
# volume or our provider's system, not the recipient: Postfix's "Sender address
# rejected", Microsoft's SendAsDenied, rate limits (also behind Postfix's
# "Recipient address rejected:" prefix), Exim's "Temporary local problem".
_SERVER_SIDE_RE = re.compile(
    r"\b(?:sender|not owned|auth|authenti\w*|not authori[sz]ed|log ?in|relay\w*"
    r"|rate|rate-?limit\w*|limit\w*|quota|too many|local problem|insufficient|storage"
    r"|client host|starttls|try (?:again )?later|temporar\w*"
    r"|anmeld\w*|nicht berechtigt|zu viele|später|vorübergehend|nicht genügend|speicherplatz)\b"
    r"|absender|kontingent|send ?as",  # also inside words: Versandkontingent, SendAsDenied
    re.IGNORECASE,
)
# Reply codes about the session, not the recipient: closing, unknown or out-of-order
# commands, authentication required.
_SERVER_CODES = frozenset({421, 500, 502, 503, 504, 530})


def _refused(code: int, text: bytes | str, stage: Stage = "mail") -> NotSent:
    """Classify an SMTP refusal by the step that got it.

    Before RCPT (MAIL FROM) the server refuses us or our provider is in trouble;
    at DATA and after the final dot it refuses our message, and all our letters
    look alike. Only a RCPT refusal can be about the recipient.
    """
    words = _decode(text)
    reason = f"{code} {words}"
    if stage != "rcpt":
        return NotSent(reason, server=True, permanent=code >= 500)
    status = _STATUS_RE.match(words)
    subject = (status.group(1), status.group(2)) if status else None
    words = _ADDRESS_RE.sub(" ", words)
    full = code == 552 or subject == ("2", "2") or bool(_MAILBOX_FULL_RE.search(words))
    return NotSent(
        reason,
        server=_server_side(code, subject, words, full),
        permanent=code >= 500 and not full,
    )


def _server_side(code: int, subject: tuple[str, str] | None, words: str, full: bool) -> bool:
    """Whether a RCPT refusal is about us rather than the recipient."""
    if code in _SERVER_CODES:
        return True
    if subject is not None:
        # X.3 our provider's system, X.5 the protocol, X.6 the content, X.1.7/X.1.8
        # our sender address, X.2.3 the message size; other X.1 and X.2 name the
        # recipient's address or mailbox. X.0, X.1.0, X.4, X.7: the wording decides.
        if subject[0] in {"3", "5", "6"} or subject in {("1", "7"), ("1", "8"), ("2", "3")}:
            return True
        if subject[0] in {"1", "2"} and subject != ("1", "0"):
            return False
    if full or _GREYLIST_RE.search(words):
        return False
    return bool(_SERVER_SIDE_RE.search(words))


def _reason(err: BaseException) -> str:
    code = int(getattr(err, "smtp_code", 0) or 0)
    message = getattr(err, "smtp_error", None)
    if code and message is not None:
        return f"{code} {_decode(message)}"
    return f"{type(err).__name__}: {err}" if str(err) else type(err).__name__


def _decode(value: bytes | str) -> str:
    text = value.decode("utf-8", errors="replace") if isinstance(value, bytes) else str(value)
    return " ".join(text.split())


class SmtpSender:
    def __init__(self, settings: Smtp) -> None:
        self._settings = settings

    def _connect(self) -> smtplib.SMTP:
        s = self._settings
        context = ssl.create_default_context()
        client: smtplib.SMTP
        if s.security == "ssl":
            client = smtplib.SMTP_SSL(s.host, s.port, timeout=TIMEOUT_SECONDS, context=context)
        else:
            client = smtplib.SMTP(s.host, s.port, timeout=TIMEOUT_SECONDS)
        try:
            if s.security == "starttls":
                client.starttls(context=context)
            client.login(s.username, s.password)
        except Exception:
            client.close()
            raise
        return client

    def test(self) -> None:
        """Log in and out without sending anything."""
        with self._connect() as client:
            client.noop()

    def send(self, message: EmailMessage) -> None:
        """Send one message.

        Raises NotSent when the server did not take it (safe to try again) and
        MaybeSent when it got the final dot but no clear answer came. MAIL, RCPT
        and DATA run as single steps so the two can be told apart. Errors after
        the server's confirmation (QUIT) are ignored.
        """
        try:
            client = self._connect()
        except Exception as err:
            raise NotSent(_reason(err), server=True, permanent=False) from err
        try:
            self._transfer(client, message)
        finally:
            with contextlib.suppress(Exception):
                if client.sock is not None:  # QUIT does not wait the final-dot time
                    client.sock.settimeout(TIMEOUT_SECONDS)
            with contextlib.suppress(Exception):
                client.quit()
            with contextlib.suppress(Exception):
                client.close()

    def _transfer(self, client: smtplib.SMTP, message: EmailMessage) -> None:
        try:
            client.ehlo_or_helo_if_needed()
            message, sender, recipients, utf8 = _envelope(
                client, message, self._settings.from_address
            )
            options = ["SMTPUTF8", "BODY=8BITMIME"] if utf8 else []
            data = _data(message, utf8)
            if not utf8 and not data.isascii():  # a letter with short lines is 8bit
                if client.has_extn("8bitmime"):
                    options = ["BODY=8BITMIME"]
                else:
                    data = _data(_quoted_printable(message), utf8=False)
            code, text = client.mail(sender, options)
            if code != 250:
                raise _refused(code, text, "mail")
            for recipient in recipients:
                code, text = client.rcpt(recipient)
                if code not in (250, 251):
                    raise _refused(code, text, "rcpt")
            code, text = client.docmd("DATA")
            if code != 354:
                raise _refused(code, text, "data")
            # Without the final dot the server cannot deliver anything. A letter fits
            # into the socket buffer, so writing it succeeds even when the server has
            # gone: look for that before the dot makes the outcome uncertain.
            client.send(data)
            early = _early_answer(client)
            if early is not None:
                raise NotSent(
                    f"the server broke off before the end of the message: {early}",
                    server=True,
                    permanent=False,
                )
            if client.sock is not None:
                client.sock.settimeout(FINAL_DOT_TIMEOUT_SECONDS)
            client.send(b".\r\n")  # if this fails, the server did not get it
        except NotSent:
            raise
        except Exception as err:
            raise NotSent(_reason(err), server=True, permanent=False) from err
        try:
            code, text = client.getreply()
        except Exception as err:
            raise MaybeSent(_reason(err)) from err
        if 200 <= code < 300:
            return
        if 400 <= code < 600:
            raise _refused(code, text, "end")
        # Garbled (smtplib gives -1) or not an answer to the dot: it may have gone out.
        raise MaybeSent(f"unclear answer to the end of the message: {code} {_decode(text)}")


def _envelope(
    client: smtplib.SMTP, message: EmailMessage, sender: str
) -> tuple[EmailMessage, str, list[str], bool]:
    """The message, sender, recipients and whether SMTPUTF8 is used.

    Without SMTPUTF8 a non-ASCII domain goes out in its ASCII form (IDNA), in the
    envelope and in From/To; a non-ASCII local part has none and cannot be sent.
    """
    recipients = [a for _name, a in getaddresses([str(v) for v in message.get_all("To", [])])]
    if sender.isascii() and all(a.isascii() for a in recipients):
        return message, sender, recipients, False
    if client.has_extn("smtputf8"):
        return message, sender, recipients, True
    unsupported = "the mail server cannot handle addresses with non-ASCII characters"
    ascii_sender = _ascii_address(sender)
    if ascii_sender is None:
        raise NotSent(unsupported, server=True, permanent=True)
    ascii_recipients = []
    for recipient in recipients:
        converted = _ascii_address(recipient)
        if converted is None:
            raise NotSent(unsupported, server=False, permanent=True)
        ascii_recipients.append(converted)
    return _ascii_headers(message), ascii_sender, ascii_recipients, False


def _ascii_address(address: str) -> str | None:
    """The address with an ASCII domain; None if that is not possible."""
    if address.isascii():
        return address
    local, at, domain = address.rpartition("@")
    if not at or not local.isascii():
        return None
    ascii_domain = _idna(domain)
    return f"{local}@{ascii_domain}" if ascii_domain else None


def _idna(domain: str) -> str | None:
    """The ASCII form of a domain as browsers make it (IDNA 2008): lower case, NFC,
    punycode per label. Python's own codec is IDNA 2003, which turns ß into ss,
    another domain."""
    labels = []
    for label in domain.split("."):
        ascii_label = label
        if not label.isascii():
            try:
                punycode = unicodedata.normalize("NFC", label.lower()).encode("punycode")
            except UnicodeError:
                return None
            ascii_label = "xn--" + punycode.decode("ascii")
        if not 0 < len(ascii_label) <= 63:
            return None
        labels.append(ascii_label)
    return ".".join(labels)


def _ascii_headers(message: EmailMessage) -> EmailMessage:
    """A copy whose From and To carry ASCII domains (the message itself stays as is)."""
    result = copy.deepcopy(message)
    for name in ("From", "To"):
        values = result.get_all(name)
        if not values:
            continue
        pairs = getaddresses([str(v) for v in values])
        if all(a.isascii() for _n, a in pairs):
            continue
        del result[name]
        result[name] = [Address(display_name=n, addr_spec=_ascii_address(a) or a) for n, a in pairs]
    return result


def _quoted_printable(message: EmailMessage) -> EmailMessage:
    """A copy whose 8-bit text parts are quoted-printable, for servers without 8BITMIME."""
    result = copy.deepcopy(message)
    for part in result.walk():
        if part.is_multipart() or part.get_content_maintype() != "text":
            continue
        if str(part.get("Content-Transfer-Encoding", "")).lower() not in {"8bit", "binary"}:
            continue
        params = {k: v for k, v in part.get_params(failobj=[])[1:] if k.lower() != "charset"}
        part.set_content(
            part.get_content(),
            subtype=part.get_content_subtype(),
            charset=part.get_content_charset() or "utf-8",
            cte="quoted-printable",
            disposition=part.get_content_disposition(),
            filename=part.get_filename(),
            cid=part.get("Content-ID"),
            params=params,
        )
    return result


def _data(message: EmailMessage, utf8: bool) -> bytes:
    """The message as DATA wants it: CRLF lines, leading dots doubled. Without the
    final dot, which is sent on its own."""
    buffer = io.BytesIO()
    policy = email.policy.SMTPUTF8 if utf8 else message.policy
    email.generator.BytesGenerator(buffer, policy=policy).flatten(message, linesep="\r\n")
    data = re.sub(rb"(?m)^\.", b"..", buffer.getvalue())
    if not data.endswith(b"\r\n"):
        data += b"\r\n"
    return data


def _early_answer(client: smtplib.SMTP) -> str | None:
    """What came from the server before the final dot, without waiting: None if
    nothing (it waits for the dot), else its answer or why the connection is gone.

    The bytes are read, not peeked: a TLS socket cannot peek and may hold decrypted
    bytes the selector does not see. The transaction is over either way.
    """
    sock = client.sock
    if sock is None:
        return "the connection is closed"
    if not (isinstance(sock, ssl.SSLSocket) and sock.pending()):
        with selectors.DefaultSelector() as selector:
            selector.register(sock, selectors.EVENT_READ)
            if not selector.select(0):
                return None
    timeout = sock.gettimeout()
    sock.setblocking(False)
    try:
        data = sock.recv(1024)
    except (ssl.SSLWantReadError, ssl.SSLWantWriteError, BlockingIOError):
        return None  # TLS housekeeping, no answer
    except OSError as err:
        return _reason(err)
    finally:
        with contextlib.suppress(OSError):
            sock.settimeout(timeout)
    if not data:
        return "the server closed the connection"
    return _decode(data)[:200]


# Reading --------------------------------------------------------------------------


def parse(uid: int, raw: bytes) -> IncomingMail:
    """Turn a raw RFC 822 message into the parts the reply matching needs.

    Never raises: a broken or hostile message (bad charset, deep nesting) falls
    back to its headers, and to an empty mail if even those cannot be read, so
    one bad message cannot stop the mailbox check.
    """
    try:
        return _parse(uid, raw)
    except Exception as err:
        _LOGGER.warning("Mail %d could not be read (%s); using its headers only", uid, _kind(err))
    try:
        return _parse(uid, _headers_only(raw))
    except Exception as err:
        _LOGGER.warning("Headers of mail %d could not be read either (%s)", uid, _kind(err))
    return IncomingMail(uid=uid)


def _kind(err: BaseException) -> str:
    return type(err).__name__


def _headers_only(raw: bytes) -> bytes:
    for separator in (b"\r\n\r\n", b"\n\n"):
        head, found, _body = raw.partition(separator)
        if found:
            return head + separator
    return raw


def _parse(uid: int, raw: bytes) -> IncomingMail:
    message = email.message_from_bytes(raw, policy=email.policy.default)
    sender = ""
    addresses = getaddresses([str(message.get("From", ""))])
    if addresses:
        sender = addresses[0][1].strip().lower()
    replied_to = _MSGID_RE.findall(str(message.get("In-Reply-To", "")))[:1]
    references = _MSGID_RE.findall(str(message.get("References", "")))[-(MAX_REFERENCES - 1) :]
    refs = list(dict.fromkeys([*replied_to, *references]))
    date = None
    with contextlib.suppress(TypeError, ValueError, IndexError):
        date = parsedate_to_datetime(str(message.get("Date")))
    auto = str(message.get("Auto-Submitted", "no")).strip().lower()
    content_type = message.get_content_type()
    bounce = content_type == "multipart/report" or sender.split("@", 1)[0] in {
        "mailer-daemon",
        "postmaster",
    }
    return IncomingMail(
        uid=uid,
        subject=_clean(str(message.get("Subject", ""))),
        sender=sender,
        message_id=(_MSGID_RE.findall(str(message.get("Message-ID", ""))) or [None])[0],
        in_reply_to=tuple(refs),
        date=date,
        text=_text(message),
        auto_submitted=(auto not in {"", "no"}) or bool(message.get("X-Autoreply")),
        bounce=bounce,
        attachments=tuple(_attachments(message)),
        pdfs=tuple(_pdfs(message)),
    )


def _clean(value: str) -> str:
    return " ".join(value.split())


def _text(message: Message) -> str:
    plain: list[str] = []
    html: list[str] = []
    for part in message.walk():
        if part.is_multipart() or part.get_content_disposition() == "attachment":
            continue
        ctype = part.get_content_type()
        if ctype not in {
            "text/plain",
            "text/html",
            "message/delivery-status",
            "text/rfc822-headers",
        }:
            continue
        payload = part.get_payload(decode=True)
        if not isinstance(payload, bytes):
            continue
        try:
            text = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
        except (LookupError, ValueError):
            text = payload.decode("utf-8", errors="replace")
        (html if ctype == "text/html" else plain).append(text)
    if not plain and html:
        plain = [unescape(_TAG_RE.sub(" ", h)) for h in html]
    joined = "\n".join(plain).replace("\xa0", " ")
    return "\n".join(_SPACE_RE.sub(" ", line).strip() for line in joined.splitlines())


def _pdfs(message: Message) -> Iterator[Pdf]:
    """The PDF files of a mail (also of a mail forwarded in it): by their type or
    their name, and only if they start like a PDF."""
    count = 0
    for part in message.walk():
        if part.is_multipart():
            continue
        name = part.get_filename() or ""
        ctype = part.get_content_type()
        if ctype not in {"application/pdf", "application/x-pdf"} and not (
            name.lower().endswith(".pdf")
            and ctype in {"application/octet-stream", "binary/octet-stream"}
        ):
            continue
        data = part.get_payload(decode=True)  # broken base64 gives what it can, no error
        if not isinstance(data, bytes) or not data.startswith(b"%PDF-"):
            continue
        if len(data) > MAX_PDF_BYTES:
            continue
        yield Pdf(pdf_name(name), data)
        count += 1
        if count >= MAX_PDFS:
            return


def pdf_name(raw: str) -> str:
    """A file name safe to keep and to offer as a download: no path, no control
    characters, at most MAX_PDF_NAME characters, ending in .pdf."""
    name = raw.replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(c for c in name if c.isprintable() and c not in '"<>:|?*').strip(" .")
    if not name.lower().endswith(".pdf"):
        name = (name or "attachment") + ".pdf"
    if len(name) > MAX_PDF_NAME:
        name = name[: MAX_PDF_NAME - 4].rstrip(" .") + ".pdf"
    return name


def _attachments(message: Message) -> Iterator[str]:
    for part in message.walk():
        if part.get_content_disposition() == "attachment":
            yield part.get_filename() or part.get_content_type()


ImapFactory = Callable[[Imap], Any]


def connect(settings: Imap) -> Any:
    context = ssl.create_default_context()
    if settings.security == "ssl":
        client: Any = imaplib.IMAP4_SSL(
            settings.host, settings.port, ssl_context=context, timeout=TIMEOUT_SECONDS
        )
    else:
        client = imaplib.IMAP4(settings.host, settings.port, timeout=TIMEOUT_SECONDS)
        client.starttls(ssl_context=context)
    client.login(settings.username, settings.password)
    return client


class ImapReader:
    """Reads new messages from one folder. Keeps no connection between checks."""

    def __init__(self, settings: Imap, factory: ImapFactory = connect) -> None:
        self._settings = settings
        self._factory = factory
        self._last_uid = 0
        self._uid_validity = ""

    @property
    def last_uid(self) -> int:
        return self._last_uid

    @property
    def uid_validity(self) -> str:
        return self._uid_validity

    def fetch_new(
        self,
        since_uid: int | None,
        uid_validity: str | None = None,
        interesting: Callable[[IncomingMail], bool] = lambda _mail: True,
        *,
        folder: str | None = None,
        first_since: date | None = None,
        headers_first: bool = False,
    ) -> list[IncomingMail]:
        """Messages after ``since_uid`` (None: none yet, start from now), oldest first.

        ``interesting`` sees the headers of a large message (with ``headers_first``:
        of every message) and decides whether its body is read too; a message it does
        not want comes with its headers only.

        ``folder``: another folder than the settings' (the sent folder). ``first_since``:
        the first read starts with the messages of that day and later instead of from
        now (after the folder was rebuilt it starts from now, as without it).
        """
        client = self._factory(self._settings)
        try:
            return self._fetch(
                client,
                since_uid,
                uid_validity,
                interesting,
                folder=folder or self._settings.folder,
                first_since=first_since,
                headers_first=headers_first,
            )
        finally:
            with contextlib.suppress(Exception):
                client.logout()

    def test(self) -> None:
        """Log in and open the folder without reading anything. A folder that does not
        open is reported with the folders the server has."""
        client = self._factory(self._settings)
        try:
            for folder in (self._settings.folder, self._settings.sent_folder):
                if not folder:
                    continue
                data: Any
                try:
                    typ, data = client.select(_quote(folder), readonly=True)
                except imaplib.IMAP4.abort:
                    raise
                except imaplib.IMAP4.error as err:  # a BAD answer
                    typ, data = "NO", str(err)
                except UnicodeEncodeError:  # imaplib sends commands as ASCII
                    typ, data = "NO", "the name has letters beyond ASCII"
                if typ != "OK":
                    message = f"cannot open folder {folder}: {data}"
                    listing = _folder_listing(client)
                    raise OSError(f"{message}; {listing}" if listing else message)
        finally:
            with contextlib.suppress(Exception):
                client.logout()

    def append_sent(self, message: EmailMessage) -> None:
        """Put a copy of a sent message into the sent folder, if one is set, unless the
        provider filed it there itself (a mail with its Message-ID is there already)."""
        folder = self._settings.sent_folder
        if not folder:
            return
        client = self._factory(self._settings)
        try:
            if self._has_copy(client, folder, str(message.get("Message-ID") or "")):
                return
            client.append(
                _quote(folder), "(\\Seen)", imaplib.Time2Internaldate(time.time()), bytes(message)
            )
        finally:
            with contextlib.suppress(Exception):
                client.logout()

    def find(self, message_ids: list[str]) -> Iterator[tuple[str, IncomingMail | None]]:
        """Each Message-ID with its mail in the folder, or None if it is not there any
        more (or the server does not hand it out, or it is too large), in this order
        and one at a time (one connection, read only). A Message-ID the app gave a mail
        without one, ``<imap-VALIDITY-UID@gdpr-requests>``, is found by its uid while
        the folder keeps that validity. Connecting and opening the folder happen here
        and raise here; a connection lost later raises while iterating."""
        client = self._factory(self._settings)
        try:
            typ, data = client.select(_quote(self._settings.folder), readonly=True)
            if typ != "OK":
                raise OSError(f"cannot open folder {self._settings.folder}: {data}")
            validity = _response_code(client, "UIDVALIDITY")
        except BaseException:
            with contextlib.suppress(Exception):
                client.logout()
            raise
        return _found(client, message_ids, validity)

    @staticmethod
    def _has_copy(client: Any, folder: str, message_id: str) -> bool:
        """Whether the folder holds a mail with this Message-ID. When in doubt: no (a
        second copy is better than none)."""
        found = _MSGID_RE.findall(message_id)
        if not found:
            return False
        try:
            typ, _data = client.select(_quote(folder), readonly=True)
            if typ != "OK":
                return False
            return bool(_search(client, f"HEADER Message-ID {_quote(found[0])}"))
        except (imaplib.IMAP4.abort, OSError):
            raise
        except Exception:
            return False

    def _fetch(
        self,
        client: Any,
        since_uid: int | None,
        uid_validity: str | None,
        interesting: Callable[[IncomingMail], bool],
        *,
        folder: str,
        first_since: date | None = None,
        headers_first: bool = False,
    ) -> list[IncomingMail]:
        typ, data = client.select(_quote(folder), readonly=True)
        if typ != "OK":
            raise OSError(f"cannot open folder {folder}: {data}")
        validity = _response_code(client, "UIDVALIDITY")
        uidnext = int(_response_code(client, "UIDNEXT") or 0)
        self._uid_validity = validity
        rebuilt = bool(uid_validity and validity and validity != uid_validity)
        if since_uid is None and first_since is not None:
            # First read: the messages of that day and later, in parts if there are many.
            found = _search(client, f"SINCE {_imap_date(first_since)}")
            if not found:
                if not uidnext:
                    uids = _search(client, "ALL")
                    uidnext = (max(uids) + 1) if uids else 1
                self._last_uid = uidnext - 1
                return []
            since_uid = min(found) - 1
        elif since_uid is None or rebuilt:
            # First check or the folder was rebuilt: start from here, old mail stays unread.
            if not uidnext:
                uids = _search(client, "ALL")
                uidnext = (max(uids) + 1) if uids else 1
            self._last_uid = uidnext - 1
            if since_uid is None:
                return []
            since_uid = self._last_uid
        uids = [u for u in _search(client, f"UID {since_uid + 1}:*") if u > since_uid]
        uids = sorted(uids)[:MAX_MESSAGES_PER_CHECK]
        self._last_uid = max([since_uid, *uids])
        mails = []
        held = 0
        for uid in uids:
            try:
                mail = _read(client, uid, interesting, headers_first=headers_first)
            except (imaplib.IMAP4.abort, OSError):
                raise  # the connection is gone: the whole check runs again later
            except Exception as err:  # NO or BAD for this mail, or a bug: this mail only
                reason = str(err) if isinstance(err, Unreadable) else _kind(err)
                mail = _unreadable(client, uid, reason)
            if mail is None:
                continue
            mails.append(mail)
            if mail.unreadable is not None:
                _LOGGER.warning("Mail %d could not be fetched: %s", uid, mail.unreadable)
                # It is read again (the caller sets the position back), and the mails
                # after it with it; their fetches would most likely fail as well.
                self._last_uid = uid
                break
            held += sum(len(f.data) for f in mail.pdfs)
            if held > MAX_PDF_BYTES_PER_CHECK:
                self._last_uid = uid  # the mails after it come at the next check
                break
        return mails


class Unreadable(Exception):
    """The server did not hand out a mail (IMAP NO or BAD). Concerns this one mail,
    unlike IMAP4.abort or OSError (the connection) and the store's errors."""


def _unreadable(client: Any, uid: int, reason: str) -> IncomingMail:
    """A mail the server did not hand out, with its headers if they can be read
    (who sent it and when, for a notice), marked ``unreadable``."""
    try:
        headers = _fetch_part(client, uid, "BODY.PEEK[HEADER]")
    except (imaplib.IMAP4.abort, OSError):
        raise
    except Exception:
        headers = None
    mail = parse(uid, headers) if headers else IncomingMail(uid=uid)
    mail.unreadable = reason[:300]
    return mail


def _read(
    client: Any,
    uid: int,
    interesting: Callable[[IncomingMail], bool],
    *,
    headers_first: bool = False,
) -> IncomingMail | None:
    """The mail, or None if it is gone (deleted since the search). A large one (with
    ``headers_first`` any one) only with its headers unless ``interesting`` wants it.

    Raises Unreadable when the server refuses a fetch.
    """
    size = _fetch_size(client, uid)
    if headers_first or size > SCAN_BODY_BYTES:
        headers = _fetch_part(client, uid, "BODY.PEEK[HEADER]")
        if headers is None:
            return None
        mail = parse(uid, headers)
        try:
            wanted = interesting(mail)
        except Exception as err:
            _LOGGER.warning("Mail %d: header check failed (%s)", uid, _kind(err))
            wanted = False
        if not wanted or size > MAX_BODY_BYTES:
            return mail
    raw = _fetch_part(client, uid, "BODY.PEEK[]")
    return parse(uid, raw) if raw is not None else None


_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def _imap_date(day: date) -> str:
    """A day as IMAP SEARCH wants it (RFC 3501 date: 7-Dec-2026), whatever the locale."""
    return f"{day.day}-{_MONTHS[day.month - 1]}-{day.year}"


def _quote(folder: str) -> str:
    return '"' + folder.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _response_code(client: Any, name: str) -> str:
    with contextlib.suppress(Exception):
        _typ, data = client.response(name)
        if data and data[0] is not None:
            value = data[0]
            return value.decode() if isinstance(value, bytes) else str(value)
    return ""


def _found(
    client: Any, message_ids: list[str], validity: str | None
) -> Iterator[tuple[str, IncomingMail | None]]:
    try:
        for message_id in message_ids:
            yield message_id, _find_one(client, message_id, validity)
    finally:
        with contextlib.suppress(Exception):
            client.logout()


def _find_one(client: Any, message_id: str, validity: str | None) -> IncomingMail | None:
    own = _OWN_ID_RE.fullmatch(message_id)
    if own is not None:
        uids = [int(own.group(2))] if own.group(1) == validity else []
    elif message_id.isascii() and _MSGID_RE.fullmatch(message_id):
        try:
            uids = _search(client, f"HEADER Message-ID {_quote(message_id)}")
        except imaplib.IMAP4.abort:
            raise
        except imaplib.IMAP4.error:  # a NO or BAD answer: this one is skipped
            return None
    else:
        return None  # IMAP commands are ASCII: such an id cannot be searched for
    for uid in uids[:1]:
        try:
            if _fetch_size(client, uid) > MAX_BODY_BYTES:
                return None
            raw = _fetch_part(client, uid, "BODY.PEEK[]")
        except Unreadable:
            return None
        return parse(uid, raw) if raw is not None else None
    return None


# LIST answer: (flags) "separator" name, the name quoted, an atom or a literal.
_LIST_RE = re.compile(rb'\((?P<flags>[^)]*)\)\s+(?P<sep>NIL|"(?:[^"\\]|\\.)*")\s+(?P<name>.*)')
_SPECIAL_USE = ("\\sent", "\\drafts", "\\trash", "\\junk", "\\archive")
MAX_LISTED_FOLDERS = 40


def _folder_listing(client: Any) -> str | None:
    """'folders on the server (separator "."): INBOX, INBOX.Sent (sent), ...' from an
    IMAP LIST, or None if LIST does not work. Folders that cannot be opened
    (\\Noselect) are left out; a name with other than ASCII letters also shows how
    to write it in the options (modified UTF-7, RFC 3501 5.1.3)."""
    try:
        typ, data = client.list()
        if typ != "OK" or not data:
            return None
        entries = [e for e in (_list_entry(item) for item in data) if e is not None]
    except Exception:
        return None
    if not entries:
        return None
    separators = {sep for sep, _name, _flags in entries if sep}
    # The folders with a role (sent, trash, ...) first: they must not be cut off.
    entries.sort(key=lambda e: not any(f in e[2] for f in _SPECIAL_USE))
    names = []
    for _sep, raw, flags in entries:
        if "\\noselect" in flags or "\\nonexistent" in flags:
            continue
        shown = decode_folder(raw)
        if shown != raw:
            shown += f" (option: {raw})"
        roles = [f[1:] for f in _SPECIAL_USE if f in flags]
        names.append(f"{shown} ({', '.join(roles)})" if roles else shown)
    if not names:
        return None
    more = len(names) - MAX_LISTED_FOLDERS
    listed = ", ".join(names[:MAX_LISTED_FOLDERS]) + (f", … ({more} more)" if more > 0 else "")
    where = f' (separator "{separators.pop()}")' if len(separators) == 1 else ""
    return f"folders on the server{where}: {listed}"


def _list_entry(item: Any) -> tuple[str, str, set[str]] | None:
    """(separator, raw name, lower-case flags) of one LIST line; None for anything else."""
    literal = None
    if isinstance(item, tuple):  # the name came as a literal
        item, literal = item[0], item[1]
    if not isinstance(item, bytes):
        return None
    found = _LIST_RE.fullmatch(item.strip())
    if found is None:
        return None
    flags = {f.lower() for f in found["flags"].decode("ascii", "replace").split()}
    sep = "" if found["sep"] == b"NIL" else _unquote(found["sep"])
    name = found["name"]
    if literal is not None and re.fullmatch(rb"\{\d+\}", name):
        raw = bytes(literal).decode("utf-8", "replace")
    elif name.startswith(b'"'):
        raw = _unquote(name)
    else:
        raw = name.decode("utf-8", "replace")
    return (sep, raw, flags) if raw else None


def _unquote(quoted: bytes) -> str:
    text = quoted.decode("utf-8", "replace")
    if len(text) >= 2 and text[0] == text[-1] == '"':
        text = re.sub(r"\\(.)", r"\1", text[1:-1])
    return text


def decode_folder(raw: str) -> str:
    """A folder name as the server sends it (modified UTF-7) as readable text; the raw
    name if it is not valid modified UTF-7."""

    def piece(found: re.Match[str]) -> str:
        if not found[1]:
            return "&"
        b64 = found[1].replace(",", "/")
        return base64.b64decode(b64 + "=" * (-len(b64) % 4), validate=True).decode("utf-16-be")

    try:
        return re.sub(r"&([A-Za-z0-9+,]*)-", piece, raw)
    except ValueError:  # bad base64 or UTF-16
        return raw


def _search(client: Any, criteria: str) -> list[int]:
    typ, data = client.uid("SEARCH", None, criteria)
    if typ != "OK" or not data or not data[0]:
        return []
    return [int(x) for x in data[0].split()]


def _uid_fetch(client: Any, uid: int, items: str) -> list[Any]:
    """UID FETCH; a NO or BAD answer raises Unreadable."""
    try:
        typ, data = client.uid("FETCH", str(uid), items)
    except imaplib.IMAP4.abort:
        raise
    except imaplib.IMAP4.error as err:  # imaplib raises a BAD answer
        raise Unreadable(str(err)) from err
    if typ != "OK":
        raise Unreadable(f"{typ} {_imap_text(data)}")
    return list(data or [])


def _imap_text(data: Any) -> str:
    items = data if isinstance(data, list | tuple) else [data]
    return " ".join(_decode(i if isinstance(i, bytes) else str(i)) for i in items if i is not None)


def _fetch_size(client: Any, uid: int) -> int:
    data = _uid_fetch(client, uid, "(RFC822.SIZE)")
    if data and isinstance(data[0], bytes):
        match = re.search(rb"RFC822\.SIZE (\d+)", data[0])
        if match:
            return int(match.group(1))
    return 0


def _fetch_part(client: Any, uid: int, part: str) -> bytes | None:
    """The part, None when the server has no such mail (any more)."""
    for item in _uid_fetch(client, uid, f"({part})"):
        if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], bytes):
            return item[1]
    return None


def utc_now() -> datetime:
    return datetime.now(UTC)
