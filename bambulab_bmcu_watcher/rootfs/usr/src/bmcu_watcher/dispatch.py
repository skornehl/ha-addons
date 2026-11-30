"""A print job (project_file command) and how to send it again.

The app sees a job in one of two ways: on the request topic, if the printer
allows reading it, or in the printer's answer on the report topic. On the P1S
(firmware 01.10.00.00) only the answer is readable, and it echoes the whole
command plus result and reason.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import Any

from .redact import redact_url, url_scheme

RESENDABLE_SCHEMES = frozenset({"ftp", "file"})
# Fields the printer adds to its answer; they are not part of the command.
_ANSWER_ONLY_FIELDS = ("result", "reason")
# What makes two sightings the same command rather than a new job that happens
# to reuse a sequence id (slicers restart their counters).
_IDENTITY_FIELDS = ("url", "param", "subtask_name", "md5")
DUPLICATE_WINDOW_SECONDS = 30.0

SOURCE_REQUEST = "request"
SOURCE_ANSWER = "answer"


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
        return self.scheme in RESENDABLE_SCHEMES and self.body.get("param") is not None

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
        """The same command again, with a new sequence id."""
        body = copy.deepcopy(self.body)
        for key in _ANSWER_ONLY_FIELDS:
            body.pop(key, None)
        body["command"] = "project_file"
        body["sequence_id"] = sequence_id
        return {"print": body}
