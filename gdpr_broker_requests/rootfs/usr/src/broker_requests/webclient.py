"""A small HTTPS client for the few web forms and confirmation links the app may
use by itself (see webforms). It follows no redirect on its own: the caller
decides where a ``Location`` may lead. Answers are cut at MAX_BYTES."""

from __future__ import annotations

import http.cookiejar
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol

from . import __version__

TIMEOUT_SECONDS = 20
MAX_BYTES = 1_000_000
# No name, no address: only what the app is.
USER_AGENT = f"Mozilla/5.0 (compatible; gdpr-broker-requests/{__version__})"


@dataclass(frozen=True)
class Page:
    status: int
    url: str
    text: str
    location: str | None = None  # where a redirect points (not followed)


class Http(Protocol):
    def get(self, url: str) -> Page: ...

    def post(self, url: str, data: Mapping[str, str]) -> Page: ...


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None  # the 3xx comes back as an HTTPError with its Location


class UrllibHttp:
    """Plain urllib with its own cookies (one client per form or link)."""

    def __init__(self, timeout: float = TIMEOUT_SECONDS) -> None:
        self._timeout = timeout
        self._opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()), _NoRedirect()
        )

    def get(self, url: str) -> Page:
        _https(url)
        return self._open(urllib.request.Request(url, headers=self._headers()))  # noqa: S310

    def post(self, url: str, data: Mapping[str, str]) -> Page:
        _https(url)
        body = urllib.parse.urlencode(data).encode()
        headers = {**self._headers(), "Content-Type": "application/x-www-form-urlencoded"}
        return self._open(urllib.request.Request(url, data=body, headers=headers))  # noqa: S310

    def _headers(self) -> dict[str, str]:
        return {"User-Agent": USER_AGENT, "Accept": "text/html,*/*;q=0.5"}

    def _open(self, request: urllib.request.Request) -> Page:
        try:
            with self._opener.open(request, timeout=self._timeout) as response:
                return Page(
                    response.status, response.url, _read(response), response.headers.get("Location")
                )
        except urllib.error.HTTPError as err:  # 3xx (not followed), 4xx, 5xx
            text = _read(err) if err.fp is not None else ""
            return Page(err.code, request.full_url, text, err.headers.get("Location"))


def _https(url: str) -> None:
    """Only https: never file:, ftp: or plain http."""
    if urllib.parse.urlsplit(url).scheme != "https":
        raise ValueError("only https links are opened")


def _read(response: Any) -> str:
    raw = response.read(MAX_BYTES)
    charset = response.headers.get_content_charset() or "utf-8"
    try:
        return str(raw.decode(charset, errors="replace"))
    except LookupError:
        return str(raw.decode("utf-8", errors="replace"))
