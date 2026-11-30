"""Mask secrets before anything is logged or written to disk.

The access code never leaves the process. The printer serial keeps its last
four characters. URLs keep the scheme and, for local transfers, the file name,
because cloud prints can carry signed download links.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from typing import Any

MASK = "***"

_SECRET_KEYS = frozenset(
    {
        "access_code",
        "auth",
        "authorization",
        "pass",
        "passwd",
        "password",
        "sign",
        "signature",
        "token",
    }
)
_SERIAL_KEYS = frozenset({"sn", "serial", "dev_id", "printer_serial"})
_LOCAL_URL_SCHEMES = frozenset({"file", "ftp", "ftps"})


def mask_serial(serial: str) -> str:
    """Keep only the last four characters of a serial number."""
    if len(serial) <= 4:
        return MASK
    return "*" * (len(serial) - 4) + serial[-4:]


def redact_url(url: str) -> str:
    """Reduce a URL to its scheme (plus the file name for local transfers)."""
    scheme, sep, rest = url.partition("://")
    if not sep:
        return MASK if url else url
    scheme = scheme.lower()
    if scheme in _LOCAL_URL_SCHEMES:
        path = rest.split("?", 1)[0].split("#", 1)[0]
        name = path.rsplit("/", 1)[-1]
        return f"{scheme}://{MASK}/{name}" if name else f"{scheme}://{MASK}"
    return f"{scheme}://{MASK}"


def url_scheme(url: object) -> str | None:
    """Return the lower-case scheme of a URL, or None."""
    if not isinstance(url, str) or "://" not in url:
        return None
    return url.split("://", 1)[0].lower()


class Redactor:
    """Masks the configured secrets and serials in text and JSON payloads."""

    def __init__(self, secrets: Iterable[str] = (), serials: Iterable[str] = ()) -> None:
        # Longest first, so a secret that contains another one is masked whole.
        self._secrets = sorted({s for s in secrets if s}, key=len, reverse=True)
        self._serials = sorted({s for s in serials if s}, key=len, reverse=True)

    def add_secret(self, secret: str | None) -> None:
        """Mask one more secret from now on (e.g. the MQTT broker password)."""
        if secret and secret not in self._secrets:
            self._secrets = sorted([*self._secrets, secret], key=len, reverse=True)

    def text(self, value: str) -> str:
        for secret in self._secrets:
            value = value.replace(secret, MASK)
        for serial in self._serials:
            value = value.replace(serial, mask_serial(serial))
        return value

    def payload(self, obj: Any) -> Any:
        """Return a redacted deep copy of a decoded JSON value."""
        if isinstance(obj, Mapping):
            return {str(key): self._value(str(key), value) for key, value in obj.items()}
        if isinstance(obj, list):
            return [self.payload(item) for item in obj]
        if isinstance(obj, str):
            return self.text(obj)
        return obj

    def _value(self, key: str, value: Any) -> Any:
        lowered = key.lower()
        if lowered in _SECRET_KEYS:
            return MASK
        if isinstance(value, str):
            if lowered == "url" or lowered.endswith("_url"):
                return redact_url(value)
            if lowered in _SERIAL_KEYS:
                return mask_serial(value)
        return self.payload(value)


class RedactingFormatter(logging.Formatter):
    """Formatter that masks secrets in the final log line, tracebacks included."""

    def __init__(self, redactor: Redactor, fmt: str | None = None, datefmt: str | None = None):
        super().__init__(fmt=fmt, datefmt=datefmt)
        self._redactor = redactor

    def format(self, record: logging.LogRecord) -> str:
        return self._redactor.text(super().format(record))
