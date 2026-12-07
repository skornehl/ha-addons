"""SMTP for sending, IMAP for reading replies. The mailbox stays unchanged:
messages are read with BODY.PEEK, so nothing is marked as read or moved.
"""

from __future__ import annotations

import contextlib
import email
import email.generator
import email.policy
import imaplib
import io
import logging
import re
import smtplib
import ssl
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.message import EmailMessage, Message
from email.utils import getaddresses, parsedate_to_datetime
from html import unescape
from typing import Any, Protocol

from .config import Imap, Smtp

_LOGGER = logging.getLogger(__name__)

TIMEOUT_SECONDS = 30
MAX_MESSAGES_PER_CHECK = 500
MAX_BODY_BYTES = 5_000_000
# Bodies up to this size are always read; larger ones only when the headers point to a request.
SCAN_BODY_BYTES = 512_000
_MSGID_RE = re.compile(r"<[^<>\s]+>")
# In-Reply-To plus the newest References; a thread never needs more.
MAX_REFERENCES = 20
_TAG_RE = re.compile(r"<[^>]+>")
_SPACE_RE = re.compile(r"[ \t\r\f\v]+")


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

    @property
    def sender_domain(self) -> str | None:
        if "@" not in self.sender:
            return None
        return self.sender.rsplit("@", 1)[1].lower()


class Sender(Protocol):
    def send(self, message: EmailMessage) -> None: ...


class NotSent(Exception):
    """The server did not take the message, so trying again cannot send it twice.

    ``server``: the problem is the connection or the login (stop the batch);
    otherwise only this recipient or message was refused. ``permanent``: a 5xx
    answer, trying again later will not help.
    """

    def __init__(self, reason: str, *, server: bool, permanent: bool) -> None:
        super().__init__(reason)
        self.server = server
        self.permanent = permanent


class MaybeSent(Exception):
    """The whole message was handed over, then the connection broke before the
    server confirmed it. It most likely went out; sending it again could
    deliver it twice."""


# Refusals that concern the sender, the login or the server, not one recipient:
# "Sender address rejected", Microsoft's SendAsDenied, relaying, rate limits.
_SERVER_SIDE_RE = re.compile(
    r"sender|send ?as|not owned|authenticat|log ?in|relay|rate|too many|limit|quota"
    r"|try again later|temporarily",
    re.IGNORECASE,
)


def _refused(code: int, text: bytes | str) -> NotSent:
    """Classify an SMTP refusal at MAIL, RCPT or DATA."""
    reason = f"{code} {_decode(text)}"
    server = code == 421 or bool(_SERVER_SIDE_RE.search(reason))
    return NotSent(reason, server=server, permanent=code >= 500)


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
        MaybeSent when the connection broke while the server confirmed it.
        MAIL, RCPT and DATA run as single steps so the two can be told apart.
        Errors after the server's confirmation (QUIT) are ignored.
        """
        try:
            client = self._connect()
        except Exception as err:
            raise NotSent(_reason(err), server=True, permanent=False) from err
        try:
            self._transfer(client, message)
        finally:
            with contextlib.suppress(Exception):
                client.quit()
            with contextlib.suppress(Exception):
                client.close()

    def _transfer(self, client: smtplib.SMTP, message: EmailMessage) -> None:
        sender = self._settings.from_address
        recipients = [a for _name, a in getaddresses([str(v) for v in message.get_all("To", [])])]
        international = not (sender.isascii() and all(a.isascii() for a in recipients))
        try:
            client.ehlo_or_helo_if_needed()
            options: list[str] = []
            if international:
                if not client.has_extn("smtputf8"):
                    raise NotSent(
                        "the mail server cannot handle addresses with non-ASCII characters",
                        server=not sender.isascii(),
                        permanent=True,
                    )
                options = ["SMTPUTF8", "BODY=8BITMIME"]
            code, text = client.mail(sender, options)
            if code != 250:
                raise _refused(code, text)
            for recipient in recipients:
                code, text = client.rcpt(recipient)
                if code not in (250, 251):
                    raise _refused(code, text)
            code, text = client.docmd("DATA")
            if code != 354:
                raise _refused(code, text)
            # A connection lost while writing: the server never saw the final dot.
            client.send(_data(message, international))
        except NotSent:
            raise
        except Exception as err:
            raise NotSent(_reason(err), server=True, permanent=False) from err
        try:
            code, text = client.getreply()
        except Exception as err:
            raise MaybeSent(_reason(err)) from err
        if code != 250:
            raise _refused(code, text)


def _data(message: EmailMessage, international: bool) -> bytes:
    """The message as DATA wants it: CRLF lines, leading dots doubled, final dot."""
    buffer = io.BytesIO()
    policy = email.policy.SMTPUTF8 if international else message.policy
    email.generator.BytesGenerator(buffer, policy=policy).flatten(message, linesep="\r\n")
    data = re.sub(rb"(?m)^\.", b"..", buffer.getvalue())
    if not data.endswith(b"\r\n"):
        data += b"\r\n"
    return data + b".\r\n"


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
    ) -> list[IncomingMail]:
        """Messages after ``since_uid`` (None: none yet, start from now), oldest first.

        ``interesting`` sees the headers of a large message and decides whether its
        body is read too.
        """
        client = self._factory(self._settings)
        try:
            return self._fetch(client, since_uid, uid_validity, interesting)
        finally:
            with contextlib.suppress(Exception):
                client.logout()

    def test(self) -> None:
        """Log in and open the folder without reading anything."""
        client = self._factory(self._settings)
        try:
            typ, data = client.select(_quote(self._settings.folder), readonly=True)
            if typ != "OK":
                raise OSError(f"cannot open folder {self._settings.folder}: {data}")
            if self._settings.sent_folder:
                typ, data = client.select(_quote(self._settings.sent_folder), readonly=True)
                if typ != "OK":
                    raise OSError(f"cannot open folder {self._settings.sent_folder}: {data}")
        finally:
            with contextlib.suppress(Exception):
                client.logout()

    def append_sent(self, message: EmailMessage) -> None:
        """Put a copy of a sent message into the sent folder, if one is set."""
        folder = self._settings.sent_folder
        if not folder:
            return
        client = self._factory(self._settings)
        try:
            client.append(
                _quote(folder), "(\\Seen)", imaplib.Time2Internaldate(time.time()), bytes(message)
            )
        finally:
            with contextlib.suppress(Exception):
                client.logout()

    def _fetch(
        self,
        client: Any,
        since_uid: int | None,
        uid_validity: str | None,
        interesting: Callable[[IncomingMail], bool],
    ) -> list[IncomingMail]:
        typ, data = client.select(_quote(self._settings.folder), readonly=True)
        if typ != "OK":
            raise OSError(f"cannot open folder {self._settings.folder}: {data}")
        validity = _response_code(client, "UIDVALIDITY")
        uidnext = int(_response_code(client, "UIDNEXT") or 0)
        self._uid_validity = validity
        if since_uid is None or (uid_validity and validity and validity != uid_validity):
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
        for uid in uids:
            try:
                mail = _read(client, uid, interesting)
            except (imaplib.IMAP4.abort, OSError):
                raise  # the connection is gone: the whole check runs again later
            except Exception as err:  # one bad message must not stop the others
                _LOGGER.warning("Mail %d could not be read (%s); skipped", uid, _kind(err))
                continue
            if mail is not None:
                mails.append(mail)
        return mails


def _read(
    client: Any, uid: int, interesting: Callable[[IncomingMail], bool]
) -> IncomingMail | None:
    size = _fetch_size(client, uid)
    if size > SCAN_BODY_BYTES:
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


def _quote(folder: str) -> str:
    return '"' + folder.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _response_code(client: Any, name: str) -> str:
    with contextlib.suppress(Exception):
        _typ, data = client.response(name)
        if data and data[0] is not None:
            value = data[0]
            return value.decode() if isinstance(value, bytes) else str(value)
    return ""


def _search(client: Any, criteria: str) -> list[int]:
    typ, data = client.uid("SEARCH", None, criteria)
    if typ != "OK" or not data or not data[0]:
        return []
    return [int(x) for x in data[0].split()]


def _fetch_size(client: Any, uid: int) -> int:
    typ, data = client.uid("FETCH", str(uid), "(RFC822.SIZE)")
    if typ == "OK" and data and isinstance(data[0], bytes):
        match = re.search(rb"RFC822\.SIZE (\d+)", data[0])
        if match:
            return int(match.group(1))
    return 0


def _fetch_part(client: Any, uid: int, part: str) -> bytes | None:
    typ, data = client.uid("FETCH", str(uid), f"({part})")
    if typ != "OK":
        return None
    for item in data or []:
        if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], bytes):
            return item[1]
    return None


def utc_now() -> datetime:
    return datetime.now(UTC)
