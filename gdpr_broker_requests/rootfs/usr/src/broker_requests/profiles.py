"""Companies the app writes to only once it is known that they have a profile of
the person.

ContactOut (since 0.10.1): before any request to it, by mail or through its form,
someone checks whether ContactOut has a profile of the person. Without one the app
sends nothing; the check is due again in the next cycle (``resend_months``).
Requests that went out before are closed once the check finds no profile.

The check is yours on the app's page: the buttons "Profile found" and "No
profile", and a search link for a person who writes for themselves (none with
the name of a represented person). With ``brave_search_api_key`` the app searches itself,
but only for persons who write for themselves: the name of a represented person
(a child) goes to no search service. Of a search the app keeps only whether it
found a profile and the day (the Brave Search API allows only transient storage
of results); the link it found is shown until a restart, and you take it over
with a button.
"""

from __future__ import annotations

import json
import re
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date
from http.client import HTTPException
from typing import Any, Protocol

from . import __version__

BRAVE_URL = "https://api.search.brave.com/res/v1/web/search"
TIMEOUT_SECONDS = 20
MAX_BYTES = 1_000_000
RESULTS = 20  # result links asked for; a profile is usually among the first


@dataclass(frozen=True)
class ProfileCheck:
    slug: str
    company: str
    site: str  # the host its profiles are on
    profile_re: re.Pattern[str]  # a profile link; group 1 the name part
    decided: str  # who decided it, when


CHECKS: Mapping[str, ProfileCheck] = {
    check.slug: check
    for check in (
        ProfileCheck(
            slug="contactout",
            company="ContactOut",
            site="contactout.com",
            # e.g. https://contactout.com/Max-Mustermann-email-12345 or …/Max-Mustermann-12345
            # (read from its public profile directory, 2026-12-08); matched decoded
            profile_re=re.compile(
                r"^https://(?:www\.)?contactout\.com/([\w-]+?)-(?:email-)?\d{2,10}/?$"
            ),
            decided="2026-12-08: no request to ContactOut without a profile",
        ),
    )
}


# Not part of the name on a profile: titles, and from "geb." on a maiden name.
TITLES = frozenset({"dr", "prof", "dipl", "ing", "med", "rer", "nat", "phil", "jur", "habil"})
MAIDEN = frozenset({"geb", "geborene", "geborener", "nee"})


@dataclass(frozen=True)
class Result:
    """What a check found, and when: by you on the page or by the search."""

    found: bool
    checked: date
    by: str  # "you", "search" or "options"
    url: str = ""  # only one you entered


class SearchError(Exception):
    """The search gave no answer; ``problem`` says why (no names in it)."""

    def __init__(self, problem: str) -> None:
        super().__init__(problem)
        self.problem = problem


class Search(Protocol):
    def search(self, query: str) -> list[str]:
        """The result links of a web search."""
        ...


def note(check: ProfileCheck, result: Result) -> str:
    """The end of the note on a request closed because there is no profile."""
    return f"no {check.company} profile found (checked {result.checked:%d.%m.%Y})"


def search_link(check: ProfileCheck, name: str) -> str:
    """A web search you open yourself (the app never reads search pages)."""
    query = f'"{name}" {check.site}'
    return "https://www.google.com/search?" + urllib.parse.urlencode({"q": query})


def query(check: ProfileCheck, name: str) -> str:
    return f'"{name}" site:{check.site}'


def on_site(check: ProfileCheck, url: str) -> bool:
    """Whether ``url`` is an https link on the company's site."""
    try:
        parts = urllib.parse.urlsplit(url.strip())
    except ValueError:
        return False
    host = (parts.hostname or "").lower()
    return parts.scheme == "https" and (host == check.site or host.endswith(f".{check.site}"))


def hit(check: ProfileCheck, name: str, links: Iterable[str]) -> str | None:
    """The first profile link of the person: its name part starts with the person's
    first name and shares a last name with it.

    It errs towards a profile, as "no profile" closes the person's open requests:
    "Max Mustermann" matches Max-Mustermann-Schmidt, ü matches ue and u, and
    titles and a maiden name ("geb. …") do not count.
    """
    wanted = _tokens(name)
    if not wanted:
        return None
    for link in links:
        match = check.profile_re.match(urllib.parse.unquote(link.strip()))
        if match is None:
            continue
        found = _tokens(match.group(1))
        if not found or found[0] != wanted[0]:
            continue
        if len(wanted) == 1 or len(found) == 1:
            if found == wanted:
                return link.strip()
        elif wanted[-1] in found[1:] or found[-1] in wanted[1:]:
            return link.strip()
    return None


def _tokens(text: str) -> list[str]:
    """The words of a name, lower case, umlauts and accents folded, without titles
    or a maiden name: "Dr. Erika Groß-Müller geb. Muster" -> erika, gross, muller."""
    lowered = text.lower()
    for umlaut, plain in (("ä", "ae"), ("ö", "oe"), ("ü", "ue"), ("ß", "ss")):
        lowered = lowered.replace(umlaut, plain)
    folded = unicodedata.normalize("NFKD", lowered)
    words = re.split(r"[^a-z0-9]+", "".join(c for c in folded if not unicodedata.combining(c)))
    out = []
    for word in words:
        if word in MAIDEN:
            break
        if word and word not in TITLES:
            # Mueller, Müller and Muller are one name
            out.append(word.replace("ae", "a").replace("oe", "o").replace("ue", "u"))
    return out


class BraveSearch:
    """The Brave Search API with your own key (api-dashboard.search.brave.com)."""

    def __init__(self, key: str, timeout: float = TIMEOUT_SECONDS) -> None:
        self._key = key
        self._timeout = timeout

    def search(self, query: str) -> list[str]:
        url = f"{BRAVE_URL}?" + urllib.parse.urlencode({"q": query, "count": RESULTS})
        request = urllib.request.Request(  # noqa: S310 (a fixed https URL)
            url,
            headers={
                "Accept": "application/json",
                "X-Subscription-Token": self._key,
                "User-Agent": f"gdpr-broker-requests/{__version__}",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=self._timeout) as response:  # noqa: S310
                raw = response.read(MAX_BYTES)
        except urllib.error.HTTPError as err:
            if err.code in (401, 403):
                raise SearchError(f"the search key was refused (HTTP {err.code})") from None
            raise SearchError(f"the search answered HTTP {err.code}") from None
        except (OSError, ValueError, HTTPException) as err:
            raise SearchError(f"no answer from the search: {type(err).__name__}") from None
        return links(raw)


def links(raw: bytes) -> list[str]:
    """The result links of a Brave Search API answer."""
    try:
        data: Any = json.loads(raw)
    except ValueError:
        raise SearchError("the search answered something unreadable") from None
    web = data.get("web") if isinstance(data, dict) else None
    results = web.get("results") if isinstance(web, dict) else None
    if not isinstance(results, list):
        return []
    return [str(r["url"]) for r in results if isinstance(r, dict) and r.get("url")]
