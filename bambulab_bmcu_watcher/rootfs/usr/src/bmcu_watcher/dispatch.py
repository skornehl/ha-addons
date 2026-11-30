"""A print job (project_file command) and how to send it again.

The app sees a job in one of two ways: on the request topic, if the printer
allows reading it, or in the printer's answer on the report topic. On the P1S
(firmware 01.10.00.00) only the answer is readable, and it echoes the whole
command plus result and reason.

A job the slicer uploaded over FTP (``ftp://`` URL) is resent from the SD card
(``file:///sdcard/...``), the way ha-bambulab starts files on P1 printers. On
the P1S (AP 01.16.38.70) a second project_file with the upload's ``ftp://`` URL
restarted the printer's network module, while the same file from the SD card
started right away.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from .redact import redact_url, url_scheme

RESENDABLE_SCHEMES = frozenset({"ftp", "file"})
SD_CARD_PREFIX = "file:///sdcard/"
# Fields that tie the slicer's command to its FTP upload. ha-bambulab starts
# files from the SD card without them.
_UPLOAD_FIELDS = ("file", "md5")
# Fields the printer adds to its answer; they are not part of the command.
_ANSWER_ONLY_FIELDS = ("result", "reason")
# What makes two sightings the same command rather than a new job that happens
# to reuse a sequence id (slicers restart their counters).
_IDENTITY_FIELDS = ("url", "param", "subtask_name", "md5")
DUPLICATE_WINDOW_SECONDS = 30.0

SOURCE_REQUEST = "request"
SOURCE_ANSWER = "answer"


def sd_card_url(url: object) -> str | None:
    """Where a job's file lives on the SD card, as a ``file://`` URL."""
    if not isinstance(url, str):
        return None
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    if scheme == "file":
        return url
    if scheme != "ftp":
        return None
    # Bambu Studio writes ftp:///<file> or ftp://<file>; the file is on the SD card.
    path = parts.path.lstrip("/") or parts.netloc
    return SD_CARD_PREFIX + path if path else None


@dataclass(frozen=True)
class Dispatch:
    """A project_file command, as seen on the request topic or in the answer."""

    body: dict[str, Any]
    seen_at: float
    source: str = SOURCE_REQUEST

    @property
    def name(self) -> str:
        return str(self.body.get("subtask_name") or "?")

    @property
    def sequence_id(self) -> str | None:
        value = self.body.get("sequence_id")
        return None if value is None else str(value)

    @property
    def scheme(self) -> str | None:
        return url_scheme(self.body.get("url"))

    @property
    def ams_mapping(self) -> Any:
        return self.body.get("ams_mapping")

    @property
    def resendable(self) -> bool:
        """Only local transfers: cloud prints carry signed links that expire."""
        return (
            self.scheme in RESENDABLE_SCHEMES
            and self.body.get("param") is not None
            and sd_card_url(self.body.get("url")) is not None
        )

    def is_same_command(self, other: Dispatch) -> bool:
        """The same command seen twice (request topic and answer), not a new job."""
        return (
            self.sequence_id is not None
            and self.sequence_id == other.sequence_id
            and all(self.body.get(key) == other.body.get(key) for key in _IDENTITY_FIELDS)
            and abs(self.seen_at - other.seen_at) <= DUPLICATE_WINDOW_SECONDS
        )

    def summary(self) -> str:
        url = self.body.get("url")
        return (
            f"'{self.name}' (plate {self.body.get('param', '?')}, "
            f"url {redact_url(url) if isinstance(url, str) else '-'}, "
            f"use_ams={self.body.get('use_ams', '-')}, ams_mapping={self.ams_mapping})"
        )

    def resend_payload(self, sequence_id: str) -> dict[str, Any]:
        """The same job again from the SD card, with a new sequence id."""
        body = copy.deepcopy(self.body)
        for key in _ANSWER_ONLY_FIELDS:
            body.pop(key, None)
        url = sd_card_url(body.get("url"))
        if url is not None and url != body.get("url"):
            body["url"] = url
            for key in _UPLOAD_FIELDS:
                body.pop(key, None)
        body["command"] = "project_file"
        body["sequence_id"] = sequence_id
        return {"print": body}
