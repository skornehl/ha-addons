"""Broker list from the Datenanfragen.de database (CC0) plus your own brokers.

The app ships a pinned snapshot of the records it needs (company packs
``address-brokers`` and ``credit-agencies``, their company records and the
German request templates). "Update broker list" fetches newer records into
``/data/datenanfragen.json``; the templates always come from the snapshot in
the image, so the legal text only changes with an app update.

``more-address-brokers``, ``more-credit-agencies`` and ``marketing-traders``
are the app's own packs, not ones of Datenanfragen.de:
``scripts/update_datenanfragen.py`` picks the first from the records in
category ``addresses`` and leaves out what is no address trader; the other two
are hand-picked lists of credit agencies and of lead and marketing data
traders. Which companies belong to them always comes from the image; an update
refreshes their records.

Where a company's own privacy policy gives a different privacy address than
its Datenanfragen.de record, the snapshot carries a checked correction
(``checked``: the fields, the source URL and the day it was read). Corrections
come from the image and win over the records of an update.
"""

from __future__ import annotations

import json
import logging
import os
import unicodedata
import urllib.request
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.error import HTTPError

_LOGGER = logging.getLogger(__name__)

SOURCE_REPO = "datenanfragen/data"
SOURCE_URL = f"https://github.com/{SOURCE_REPO}"
RAW_URL = "https://raw.githubusercontent.com/" + SOURCE_REPO + "/{ref}/{path}"
API_COMMIT_URL = "https://api.github.com/repos/" + SOURCE_REPO + "/commits/{ref}"
PACKS_PATH = "company-packs/de.json"

PACK_ADDRESS_BROKERS = "address-brokers"
PACK_CREDIT_AGENCIES = "credit-agencies"
PACK_MORE_ADDRESS_BROKERS = "more-address-brokers"
PACK_MORE_CREDIT_AGENCIES = "more-credit-agencies"
PACK_MARKETING_TRADERS = "marketing-traders"
# Packs of the Datenanfragen.de company pack list.
SOURCE_PACKS = (PACK_ADDRESS_BROKERS, PACK_CREDIT_AGENCIES)
# The app's own packs, picked by scripts/update_datenanfragen.py.
DERIVED_PACKS = (PACK_MORE_ADDRESS_BROKERS, PACK_MORE_CREDIT_AGENCIES, PACK_MARKETING_TRADERS)
PACKS = SOURCE_PACKS + DERIVED_PACKS
DEFAULT_PACKS = SOURCE_PACKS
# Packs whose companies get an erasure request and the marketing objection.
# The erasure request lets them keep a blocklist entry, so that they do not
# take the person into their lists again.
TRADER_PACKS = (PACK_ADDRESS_BROKERS, PACK_MORE_ADDRESS_BROKERS, PACK_MARKETING_TRADERS)
# Packs whose companies get an access request only: valid credit entries
# cannot be erased.
ACCESS_PACKS = (PACK_CREDIT_AGENCIES, PACK_MORE_CREDIT_AGENCIES)
TEMPLATES = ("erasure-default", "objection-default", "access-default", "admonition", "complaint")
# Fields of a company record the app keeps; the rest of the record is not needed.
RECORD_FIELDS = (
    "slug",
    "name",
    "email",
    "address",
    "web",
    "runs",
    "required-elements",
    "needs-id-document",
    "suggested-transport-medium",
    "comments",
    "quality",
)

# Companies taken out of every pack for good, with the reason: a list update
# never brings them back, and the tracker closes their open requests.
REMOVED: Mapping[str, str] = {
    "4wave": (
        "blueleads GmbH cannot be reached: the domain blueleads-service.com does not exist "
        "and datenschutz@blueleads.online is unknown, both addresses bounce (2026-12-08)"
    ),
    "growbots": "Growbots Inc. only keeps business contact data (2026-12-09)",
    "rocketreach": (
        "RocketReach is off the list (2026-12-09); its EU representative VeraSafe, the "
        "address of its Datenanfragen.de record, is no data broker"
    ),
}
# Companies of the app's own packs that Datenanfragen.de has no record of. Their
# record comes from the image only: a list update does not look them up, and
# the snapshot carries a checked source for each (scripts/update_datenanfragen.py).
OWN_RECORDS: Mapping[str, Mapping[str, Any]] = {
    # Named by GEMINI DIRECT (answer of 2026-12-09) as the source of the address
    # data it keeps; a Swiss sole trader (UID CHE-104.377.467) renting out addresses.
    "rohner-direktpartner": {
        "slug": "rohner-direktpartner",
        "name": "Rohner Direktpartner (Hans Rohner)",
        "email": "office@rohner.biz",
        "address": "In der Hinterzelg 2\n8700 Küsnacht ZH\nSchweiz",
        "web": "https://www.rohner.biz",
        "quality": "verified",
        "suggested-transport-medium": "email",
    },
}
# The start of the note on a request the app closed for that reason.
REMOVED_NOTE = "Closed: company removed from the list."
# Companies that get the access request (Art. 15) only, for good, whatever pack
# they are in, with the reason: they count as credit agencies only. A list update
# never changes it, and the tracker closes their open requests of other kinds
# (no admonition, no re-send).
ACCESS_ONLY: Mapping[str, str] = {
    # Regis24's answer of 2026-12-08 to an objection: no use for advertising, no
    # transfer to address traders or advertisers; erasure refused under Art. 6(1)(f)
    # GDPR. A credit agency (credit checks, identity checks).
    "regis24": (
        "Regis24 is a credit agency, only access requests (no advertising use confirmed 08.12.2026)"
    ),
}
# How the note on every request the app closed itself starts (REMOVED, ACCESS_ONLY).
CLOSED_PREFIX = "Closed: "
# Mail providers anybody can use: a reply from there is no sign that it comes
# from the company, so it only counts with our reference or as an answer to
# our mail.
SHARED_MAIL_DOMAINS = frozenset(
    {
        "aol.com",
        "aol.de",
        "arcor.de",
        "email.de",
        "freenet.de",
        "gmail.com",
        "gmx.at",
        "gmx.ch",
        "gmx.com",
        "gmx.de",
        "gmx.net",
        "googlemail.com",
        "hotmail.com",
        "hotmail.de",
        "icloud.com",
        "live.com",
        "live.de",
        "magenta.de",
        "mail.de",
        "mailbox.org",
        "me.com",
        "msn.com",
        "online.de",
        "outlook.com",
        "outlook.de",
        "posteo.de",
        "proton.me",
        "protonmail.com",
        "t-online.de",
        "vodafonemail.de",
        "web.de",
        "yahoo.com",
        "yahoo.de",
        "ymail.com",
    }
)

# Record fields a checked correction may replace.
CHECKED_FIELDS = ("name", "email", "address", "web", "required-elements")

BUNDLED_PATH = Path(__file__).with_name("data") / "datenanfragen.json"
UPDATED_PATH = Path("/data/datenanfragen.json")
TIMEOUT_SECONDS = 20

Fetcher = Callable[[str], bytes]


@dataclass(frozen=True)
class Element:
    """One piece of identification data a company asks for."""

    type: str
    desc: str
    optional: bool = False


def name_key(name: str) -> tuple[str, str]:
    """Sort key for company names (and labels that start with one): case does not
    matter, umlauts sort like their base letter (Ä as A) and ß as ss."""
    plain = "".join(c for c in unicodedata.normalize("NFKD", name) if not unicodedata.combining(c))
    return plain.casefold(), name


def mail_domain(email: str | None) -> str | None:
    """The mail domain of an address that replies are matched by; None for shared mail
    providers (anyone may write from there)."""
    if not email or "@" not in email:
        return None
    domain = email.rsplit("@", 1)[1].lower()
    return None if domain in SHARED_MAIL_DOMAINS else domain


@dataclass(frozen=True)
class Broker:
    slug: str
    name: str
    email: str | None
    packs: tuple[str, ...] = ()
    elements: tuple[Element, ...] = ()
    runs: tuple[str, ...] = ()
    needs_id_document: bool = False
    transport: str | None = None
    comments: tuple[str, ...] = ()
    postal_address: str | None = None
    web: str | None = None
    source: str = "datenanfragen"
    requests: tuple[str, ...] = field(default=())  # only for your own brokers

    @property
    def domain(self) -> str | None:
        """The mail domain replies are matched by; None for shared mail providers."""
        return mail_domain(self.email)

    @property
    def by_email(self) -> bool:
        return bool(self.email)


@dataclass(frozen=True)
class Snapshot:
    ref: str
    ref_date: str
    fetched: str
    packs: dict[str, list[str]]
    companies: dict[str, dict[str, Any]]
    templates: dict[str, str]
    # slug -> corrected record fields plus "source" (URL) and "checked" (day)
    checked: dict[str, dict[str, Any]] = field(default_factory=dict)

    def to_json(self) -> dict[str, Any]:
        return {
            "source": SOURCE_URL,
            "license": "CC0-1.0",
            "ref": self.ref,
            "ref_date": self.ref_date,
            "fetched": self.fetched,
            "packs": self.packs,
            "companies": self.companies,
            "templates": self.templates,
            "checked": self.checked,
        }

    def record(self, slug: str) -> dict[str, Any]:
        """A company record with its checked correction applied."""
        fix = self.checked.get(slug, {})
        return {**self.companies[slug], **{k: v for k, v in fix.items() if k in CHECKED_FIELDS}}


class SnapshotError(ValueError):
    """The snapshot file or the download is unusable."""


class NotFound(OSError):
    """The source has no such file (HTTP 404)."""


def parse(raw: Mapping[str, Any]) -> Snapshot:
    try:
        packs = {str(k): [str(s) for s in v] for k, v in dict(raw["packs"]).items()}
        companies = {str(k): dict(v) for k, v in dict(raw["companies"]).items()}
        templates = {str(k): str(v) for k, v in dict(raw.get("templates") or {}).items()}
        checked = {str(k): dict(v) for k, v in dict(raw.get("checked") or {}).items()}
        snapshot = Snapshot(
            ref=str(raw["ref"]),
            ref_date=str(raw.get("ref_date") or ""),
            fetched=str(raw.get("fetched") or ""),
            packs=packs,
            companies=companies,
            templates=templates,
            checked=checked,
        )
    except (KeyError, TypeError, ValueError) as err:
        raise SnapshotError(f"broken snapshot: {err}") from err
    unsourced = [slug for slug, fix in checked.items() if not str(fix.get("source") or "")]
    if unsourced:
        raise SnapshotError(f"checked corrections without a source: {', '.join(sorted(unsourced))}")
    missing = [slug for pack in packs.values() for slug in pack if slug not in companies]
    if missing:
        raise SnapshotError(f"snapshot lacks records for {', '.join(sorted(set(missing)))}")
    return snapshot


def load_bundled(path: Path = BUNDLED_PATH) -> Snapshot:
    return parse(json.loads(path.read_text(encoding="utf-8")))


def load(bundled_path: Path = BUNDLED_PATH, updated_path: Path = UPDATED_PATH) -> Snapshot:
    """The snapshot in the image, with company records from an update if there is one.

    The members of the app's own packs come from the image (an update made by
    an older version does not know them); their records come from the update
    where it has them. Checked corrections always come from the image.
    """
    bundled = load_bundled(bundled_path)
    try:
        updated = parse(json.loads(updated_path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return bundled
    except (OSError, ValueError) as err:
        _LOGGER.warning("Ignoring the updated broker list %s: %s", updated_path, err)
        return bundled
    packs = {k: v for k, v in updated.packs.items() if k not in DERIVED_PACKS}
    companies = dict(updated.companies)
    for pack in DERIVED_PACKS:
        if pack not in bundled.packs:
            continue
        packs[pack] = list(bundled.packs[pack])
        for slug in packs[pack]:
            companies.setdefault(slug, bundled.companies[slug])
    return Snapshot(
        ref=updated.ref,
        ref_date=updated.ref_date,
        fetched=updated.fetched,
        packs=packs,
        companies=companies,
        templates=bundled.templates,
        checked=bundled.checked,
    )


def derived_members(path: Path = BUNDLED_PATH) -> dict[str, list[str]]:
    """Members of the app's own packs in the image (empty if it cannot be read)."""
    try:
        bundled = load_bundled(path)
    except (OSError, ValueError) as err:
        _LOGGER.warning("Cannot read the bundled broker list %s: %s", path, err)
        return {}
    return {p: list(bundled.packs[p]) for p in DERIVED_PACKS if p in bundled.packs}


def save_update(snapshot: Snapshot, path: Path = UPDATED_PATH) -> None:
    data = snapshot.to_json()
    data["templates"] = {}  # templates always come from the image
    data["checked"] = {}  # and so do the checked corrections
    tmp = path.with_suffix(".tmp")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp.write_text(json.dumps(data, indent=1, ensure_ascii=False, sort_keys=True), "utf-8")
    os.replace(tmp, path)


def http_get(url: str) -> bytes:
    request = urllib.request.Request(  # noqa: S310 - fixed https URLs of GitHub
        url, headers={"User-Agent": "ha-gdpr-broker-requests"}
    )
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:  # noqa: S310
            return bytes(response.read())
    except HTTPError as err:
        if err.code == 404:
            raise NotFound(f"404 {url}") from err
        raise


def keep_fields(record: Mapping[str, Any]) -> dict[str, Any]:
    return {k: record[k] for k in RECORD_FIELDS if k in record}


def fetch(
    ref: str = "master",
    *,
    with_templates: bool = False,
    derived: Mapping[str, Sequence[str]] | None = None,
    get: Fetcher = http_get,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> Snapshot:
    """Download the packs and their company records at ``ref`` (a branch or commit).

    ``derived`` names the members of the app's own packs (default: as in the
    image). Their records are fetched too; one that is gone upstream is left
    out of the download, so ``load`` keeps the record from the image.
    """
    if derived is None:
        derived = derived_members()
    try:
        commit = json.loads(get(API_COMMIT_URL.format(ref=ref)))
        sha = str(commit["sha"])
        date = str(commit["commit"]["committer"]["date"])
        all_packs = json.loads(get(RAW_URL.format(ref=sha, path=PACKS_PATH)))
        packs: dict[str, list[str]] = {}
        for pack in all_packs:
            if pack.get("slug") in SOURCE_PACKS:
                packs[str(pack["slug"])] = [str(s) for s in pack["companies"]]
        if set(packs) != set(SOURCE_PACKS):
            raise SnapshotError(f"company packs {', '.join(SOURCE_PACKS)} not found")
        companies = {}
        for slug in sorted({s for pack in packs.values() for s in pack}):
            record = json.loads(get(RAW_URL.format(ref=sha, path=f"companies/{slug}.json")))
            companies[slug] = keep_fields(record)
        for name in DERIVED_PACKS:
            if name not in derived:
                continue
            members = []
            for slug in derived[name]:
                if slug in OWN_RECORDS:
                    continue  # no record upstream: ``load`` keeps the one from the image
                if slug not in companies:
                    url = RAW_URL.format(ref=sha, path=f"companies/{slug}.json")
                    try:
                        companies[slug] = keep_fields(json.loads(get(url)))
                    except NotFound:
                        _LOGGER.warning("%s is gone from the broker list at %s", slug, sha[:10])
                        continue
                members.append(slug)
            packs[name] = members
        templates = {}
        if with_templates:
            for name in TEMPLATES:
                text = get(RAW_URL.format(ref=sha, path=f"templates/de/{name}.txt"))
                templates[name] = text.decode("utf-8")
    except (OSError, ValueError, KeyError, TypeError) as err:
        raise SnapshotError(f"cannot fetch the broker list: {err}") from err
    return Snapshot(
        ref=sha,
        ref_date=date,
        fetched=now().isoformat(timespec="seconds"),
        packs=packs,
        companies=companies,
        templates=templates,
    )


def email_changes(old: Snapshot, new: Snapshot) -> list[str]:
    """Human-readable list of brokers whose e-mail changed, appeared or vanished.

    Compares the addresses the app writes to, with checked corrections applied.
    """
    lines = []
    for slug in sorted(set(old.companies) | set(new.companies)):
        before = old.record(slug).get("email") if slug in old.companies else None
        after = new.record(slug).get("email") if slug in new.companies else None
        if before != after:
            lines.append(f"{slug}: {before or '-'} -> {after or '-'}")
    return lines


def _elements(record: Mapping[str, Any]) -> tuple[Element, ...]:
    out = []
    for item in record.get("required-elements") or []:
        out.append(
            Element(
                type=str(item.get("type") or "input"),
                desc=str(item.get("desc") or ""),
                optional=bool(item.get("optional")),
            )
        )
    if not out:  # Datenanfragen.de asks for name and address by default
        out = [Element("name", "Name"), Element("address", "Adresse")]
    return tuple(out)


def brokers(
    snapshot: Snapshot,
    *,
    packs: Iterable[str] = DEFAULT_PACKS,
    exclude: Iterable[str] = (),
    custom: Iterable[Broker] = (),
) -> list[Broker]:
    """Brokers of the chosen packs (each once), minus excluded slugs, plus your own."""
    wanted = [p for p in PACKS if p in set(packs)]
    excluded = {s.strip().lower() for s in exclude}
    in_packs: dict[str, list[str]] = {}
    for pack in wanted:
        for slug in snapshot.packs.get(pack, []):
            in_packs.setdefault(slug, []).append(pack)
    out = []
    for slug, listed in in_packs.items():
        if slug in excluded or slug in REMOVED:
            continue
        member_of = listed
        if slug in ACCESS_ONLY:  # a credit agency only, whatever list it is on
            member_of = [p for p in listed if p not in TRADER_PACKS]
            if not member_of:
                continue
        record = snapshot.record(slug)
        out.append(
            Broker(
                slug=slug,
                name=str(record.get("name") or slug),
                email=(str(record["email"]).strip() or None) if record.get("email") else None,
                packs=tuple(member_of),
                elements=_elements(record),
                runs=tuple(str(r) for r in record.get("runs") or []),
                needs_id_document=bool(record.get("needs-id-document")),
                transport=record.get("suggested-transport-medium"),
                comments=tuple(str(c) for c in record.get("comments") or []),
                postal_address=record.get("address"),
                web=record.get("web"),
            )
        )
    taken = {b.slug for b in out}
    on_list = {b.email.lower() for b in out if b.email}
    for broker in custom:
        # A company of your own that is on the list now: the list's entry takes
        # over, and its requests carry on under the new slug (same address).
        if broker.email and broker.email.lower() in on_list:
            continue
        if broker.slug not in excluded and broker.slug not in taken:
            out.append(broker)
    return sorted(out, key=lambda b: name_key(b.name))
