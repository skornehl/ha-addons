"""Refresh the bundled Datenanfragen.de snapshot.

Run from the app folder:

    .venv/bin/python scripts/update_datenanfragen.py [--clone DIR] [REF]

REF is a branch or commit of https://github.com/datenanfragen/data (default
master). With ``--clone`` the files come from a local clone of that
repository instead of GitHub.

Besides the packs address-brokers and credit-agencies the script picks the
app's own packs:

- more-address-brokers: companies in category ``addresses`` that are
  relevant for Germany, take requests by e-mail and are in neither pack,
  minus the MISFITS below and records that are unverified or ask for requests
  in another language;
- more-credit-agencies and marketing-traders: the hand-picked
  MORE_CREDIT_AGENCIES and MARKETING_TRADERS below, as long as their records
  still take requests by e-mail (or have a checked address) and are in no
  other pack.

Companies Datenanfragen.de has no record of are in ``directory.OWN_RECORDS``;
they can be picked like the others and need a CHECKED source.

CHECKED holds corrections from the companies' own privacy policies; they go
into the snapshot next to the records and win over them in the app.
Companies in ``directory.REMOVED`` (unreachable for good) are in no pack.

It prints e-mail changes, the picked and the dropped companies. Review them,
bump the app version and add a CHANGELOG entry.
"""

from __future__ import annotations

import argparse
import io
import json
import subprocess
import sys
import tarfile
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "rootfs" / "usr" / "src"))

from broker_requests import directory

CATEGORY = "addresses"
COUNTRIES = frozenset({"de", "all"})
QUALITIES = frozenset({"tested", "verified"})  # not "imported" or "scraped"
TARBALL_URL = "https://codeload.github.com/" + directory.SOURCE_REPO + "/tar.gz/{ref}"

# Records in category "addresses" that are no address traders, checked by hand
# against the companies' own websites (2026-12-07, snapshot 19bf3b5).
MISFITS = {
    "aspirantic": "the domain no longer resolves",
    "clearview-ai": "face search engine for authorities, no address trading",
    "dastelefonbuch": (
        "phone book publisher: the entry comes from your phone contract and is changed with "
        "your provider; an erasure would only drop the public listing"
    ),
    "evocate-inkasso": "debt collection agency",
    "meinestadt-de": "city portal with a business directory, no address trading",
    "mmf-ug": "market research",
    "mylife": "US people-search site",
    "optilyz": "print-mailing platform working on its customers' data",
    "skyhire": "recruitment agency",
    "trulioo-information-services-inc": "identity verification service",
    "uniserv": "data-quality software",
    "yourdata-de": "customer-data services on its clients' data",
}

# Credit agencies for more-credit-agencies, picked by hand from the records in
# category "credit agency" relevant for Germany and checked against the
# companies' own pages (2026-12-07, snapshot 19bf3b5). Each keeps data on
# consumers; an access request shows what is stored. Left out: CS Connect
# (company and officer data only, sends private persons to SCHUFA), the
# Creditreform association (umbrella body, no consumer database) and
# Creditreform Boniversum (merged into infoscore Consumer Data, which is in
# credit-agencies).
MORE_CREDIT_AGENCIES = {
    "bfs-finance": "BFS finance: factoring, keeps data of the customers who owe its clients",
    "bfs-health-finance": "BFS health finance: buys and collects the bills of doctors and dentists",
    "demda": "DEMDA: tenant database that landlords query",
    "intrum-information-services-deutschland-gmbh": "Intrum Information Services: credit agency",
}

# Lead and marketing data traders for marketing-traders, picked by hand from
# the records in category "ads" relevant for Germany and checked against the
# companies' own pages (2026-12-07, snapshot 19bf3b5). Each keeps data of
# people who are not its customers: lead pools from sweepstakes,
# co-registration and sponsor newsletters, mailing lists or identity graphs.
# Left out: shops, publishers, comparison sites and loyalty programmes (an
# erasure ends your account), ad tech that only knows cookie IDs (a letter
# would give them your name and address), agencies working on their clients'
# data, and companies that are gone or could not be checked.
MARKETING_TRADERS = {
    "arena-direkt": "ARENA Direkt: lead generation, own mailing lists",
    "best-relations-digital": "Best Relations Digital: own pool of interested people",
    "better-mail-media": "Better Mail Media: lead generation",
    "complead": "complead (Skyline Performance): lead generation",
    "digital-dialog-lab": "Digital Dialog Lab: sweepstakes, passes data to sponsors",
    "einsaperformance": "einsAperformance: lead generation, co-registration",
    "geminidirect": "GEMINI DIRECT: consumer database for direct marketing",
    "rohner-direktpartner": "Rohner Direktpartner: address rental, source of GEMINI DIRECT's data",
    "greenheads-onlineperformance": "Green Heads: own recipient database",
    "hcc-gmbh": "HCC: prize draws by post and phone, mailings for partners",
    "inside-lead": "Inside Lead: co-sponsoring, sponsors advertise by post and e-mail",
    "leadspot": "Lead Spot Media: co-sponsoring, co-registration",
    "liveramp-de": "LiveRamp: identity graph from names, postal and e-mail addresses",
    "mygimi": "MyGimi: e-mail contact programme fed by partner sites",
    "aventura": "Aventura Post: e-mail contact programme fed by partner sites",
    "performance-profis-de": "Performance Profis: sponsor newsletters, sweepstakes",
    "performancelead-de": "Performance Lead: sells double opt-in leads",
    "supreme-me": "Supreme Media: leads, direct mail to German households",
    "traffego": "Traffego: own sweepstakes, leads for clients",
    "trusted-traffic": "Trusted Traffic: own pool of interested people",
    "vitalox": "vitalox: newsletter pools, sweepstakes",
    "zarenga": "Zarenga: own mailing lists from its portals",
}

# What the marketing traders get to find the person: they keep leads under
# the e-mail address. The postal address (and previous addresses) only goes
# to those that work with postal data, so that a letter does not hand a
# trader an address it did not have.
NAME_EMAIL = [{"type": "name", "desc": "Name"}, {"type": "email", "desc": "E-Mail"}]
NAME_EMAIL_ADDRESS = [*NAME_EMAIL, {"type": "address", "desc": "Adresse"}]

# Corrections from the companies' own privacy policies, for records of the
# app's packs that are out of date at Datenanfragen.de. Every entry names the
# page ("source") and the day it was read ("checked"); an entry with only
# those two confirms the record as it is.
CHECKED: dict[str, dict[str, Any]] = {
    "bfs-finance": {
        "address": "Gütersloher Straße 123\n33415 Verl\nDeutschland",
        "source": "https://www.bfs-finance.com/datenschutz",
        "checked": "2026-12-07",
    },
    "bfs-health-finance": {
        "source": "https://www.meinebfs.de/datenschutz",
        "checked": "2026-12-07",
    },
    "demda": {
        "email": "koehler@demda.de",
        "address": "Am Wandrahm 2\n28195 Bremen\nDeutschland",
        "required-elements": [
            {"type": "name", "desc": "Name"},
            {"type": "birthdate", "desc": "Geburtsdatum"},
            {"type": "address", "desc": "Adresse"},
            {"type": "address", "desc": "Frühere Adressen (letzte fünf Jahre)", "optional": True},
        ],
        "note": "the privacy officer takes access requests; info@demda.de is for products",
        "source": "https://www.demda.de/datenschutzerklaerung.php",
        "checked": "2026-12-07",
    },
    "intrum-information-services-deutschland-gmbh": {
        "source": "https://www.intrum.de/business-losungen/uber-intrum/datenschutz/",
        "checked": "2026-12-07",
    },
    # more-address-brokers
    "dealfront-group-gmbh": {
        "email": "privacy@leadfeeder.com",
        "note": (
            "Dealfront's Art. 14 notice (Feb 2026, section 8) names privacy@leadfeeder.com for all "
            "rights; its privacy cockpit only deletes"
        ),
        "source": "https://www.leadfeeder.com/privacy/privacy-center/",
        "checked": "2026-12-08",
    },
    # marketing-traders
    "arena-direkt": {
        "address": "Südwestpark 67\n90449 Nürnberg\nDeutschland",
        "required-elements": NAME_EMAIL,
        "source": "https://www.arena-direkt.de/datenschutz",
        "checked": "2026-12-07",
    },
    "aventura": {
        "email": "info@de.aventurapost.com",
        "required-elements": NAME_EMAIL,
        "note": "replies come from Talk2 GmbH, Darmstadt",
        "source": "https://www.aventurapost.com/",
        "checked": "2026-12-07",
    },
    "best-relations-digital": {
        "required-elements": NAME_EMAIL,
        "source": "https://www.best-relations-digital.de/datenschutz/",
        "checked": "2026-12-07",
    },
    "better-mail-media": {
        "email": "service@better-mail-media.de",
        "required-elements": NAME_EMAIL,
        "source": "https://better-mail-media.de/datenschutzerklaerung/",
        "checked": "2026-12-07",
    },
    "complead": {
        "name": "Skyline Performance GmbH (complead)",
        "email": "datenschutz@skyline-performance.de",
        "address": "Schloßplatz 6\n91054 Erlangen\nDeutschland",
        "required-elements": NAME_EMAIL,
        "source": "https://www.complead.de/datenschutz.php",
        "checked": "2026-12-07",
    },
    "digital-dialog-lab": {
        "required-elements": NAME_EMAIL_ADDRESS,
        "source": "https://ddl-datenschutz.s3.eu-central-1.amazonaws.com/Digital_Dialog_Lab_Datenschutz.pdf",
        "checked": "2026-12-07",
    },
    "einsaperformance": {
        "required-elements": NAME_EMAIL,
        "source": "https://einsaperformance.de/datenschutz.php",
        "checked": "2026-12-07",
    },
    "geminidirect": {
        "required-elements": NAME_EMAIL_ADDRESS,
        "source": "https://geminidirect.de/datenschutz",
        "checked": "2026-12-07",
    },
    "rohner-direktpartner": {
        # no record at Datenanfragen.de: directory.OWN_RECORDS
        "required-elements": NAME_EMAIL_ADDRESS,
        "note": (
            "named by GEMINI DIRECT (2026-12-09) as the source of its address data; "
            "e-mail address from that answer, its web page is being rebuilt"
        ),
        "source": "https://onlineinfo.ch/firma/rohner-direktpartner---che-104-377-467",
        "checked": "2026-12-09",
    },
    "greenheads-onlineperformance": {
        "required-elements": NAME_EMAIL,
        "source": "https://greenheads-onlineperformance.de/datenschutz",
        "checked": "2026-12-07",
    },
    "hcc-gmbh": {
        "required-elements": NAME_EMAIL_ADDRESS,
        "note": "a freemail address: replies count with the reference or as an answer",
        "source": "https://www.hcc-gmbh.net/datenschutz",
        "checked": "2026-12-07",
    },
    "inside-lead": {
        "required-elements": NAME_EMAIL_ADDRESS,
        "source": "https://www.inside-lead.com",
        "checked": "2026-12-07",
    },
    "leadspot": {
        "required-elements": NAME_EMAIL,
        "source": "https://www.leadspot.de/datenschutz/",
        "checked": "2026-12-07",
    },
    "liveramp-de": {
        "required-elements": NAME_EMAIL_ADDRESS,
        "source": "https://liveramp.com/service-privacy-policy/",
        "checked": "2026-12-07",
    },
    "mygimi": {
        # privacy@mygimi.com from the Datenanfragen.de record, not confirmed on
        # mygimi.com: info@hh.mygimi.com, the address the site names, did not work.
        "required-elements": NAME_EMAIL,
        "note": (
            "replies come from Talk2 GmbH, Darmstadt; the e-mail address is the "
            "Datenanfragen.de one, unconfirmed: info@hh.mygimi.com from the site "
            "did not work (2026-12-08)"
        ),
        "source": "https://www.mygimi.com",
        "checked": "2026-12-08",
    },
    "performance-profis-de": {
        "required-elements": NAME_EMAIL_ADDRESS,
        "source": "https://www.performance-profis.de/datenschutz.php",
        "checked": "2026-12-07",
    },
    "performancelead-de": {
        "email": "service@performance-lead.com",
        "address": "Otto-Volger-Str. 19\n65843 Sulzbach (Taunus)\nDeutschland",
        "required-elements": NAME_EMAIL,
        "source": "https://www.performancelead.de/datenschutz",
        "checked": "2026-12-07",
    },
    "supreme-me": {
        "required-elements": NAME_EMAIL_ADDRESS,
        "source": "https://supreme.me/datenschutz",
        "checked": "2026-12-07",
    },
    "traffego": {
        "web": "https://traffego.com",
        "required-elements": NAME_EMAIL,
        "source": "https://traffego.com/datenschutz",
        "checked": "2026-12-07",
    },
    "trusted-traffic": {
        "required-elements": NAME_EMAIL,
        "source": "https://www.trusted-traffic.de/datenschutz/",
        "checked": "2026-12-07",
    },
    "vitalox": {
        "address": "Breiter Weg 232A\n39104 Magdeburg\nDeutschland",
        "required-elements": NAME_EMAIL,
        "source": "https://www.vitalox.de/datenschutz",
        "checked": "2026-12-07",
    },
    "zarenga": {
        "required-elements": NAME_EMAIL_ADDRESS,
        "source": "https://www.zarenga.com/datenschutz.php",
        "checked": "2026-12-07",
    },
}

Records = Callable[[str], list[dict[str, Any]]]


@dataclass(frozen=True)
class Pick:
    picked: list[str]
    dropped: dict[str, str]  # slug -> reason
    stale: list[str]  # MISFITS entries that are no candidates any more


def pick_more_address_brokers(
    records: Iterable[Mapping[str, Any]],
    taken: Iterable[str],
    misfits: Mapping[str, str] | None = None,
) -> Pick:
    """The members of more-address-brokers among all company records."""
    misfits = MISFITS if misfits is None else misfits
    taken = set(taken)
    picked: list[str] = []
    dropped: dict[str, str] = {}
    for record in records:
        slug = str(record.get("slug") or "")
        if not slug or slug in taken:
            continue
        if CATEGORY not in (record.get("categories") or []):
            continue
        if not COUNTRIES & set(record.get("relevant-countries") or []):
            continue
        if not str(record.get("email") or "").strip():
            continue
        quality = str(record.get("quality") or "verified")  # the schema default
        language = str(record.get("request-language") or "de")
        if slug in misfits:
            dropped[slug] = misfits[slug]
        elif quality not in QUALITIES:
            dropped[slug] = f"record quality {quality!r} (not checked by a person)"
        elif language != "de":
            dropped[slug] = f"asks for requests in {language!r}; the app writes German letters"
        else:
            picked.append(slug)
    stale = sorted(s for s in misfits if s not in dropped)
    return Pick(sorted(picked), dict(sorted(dropped.items())), stale)


def pick_chosen(
    records: Iterable[Mapping[str, Any]],
    taken: Iterable[str],
    chosen: Mapping[str, str],
    checked: Mapping[str, Mapping[str, Any]] | None = None,
) -> Pick:
    """The hand-picked companies that can be part of a pack of the app.

    A company is dropped when its record is gone, has no e-mail address any
    more (and no checked one) or is in another pack already.
    """
    checked = checked or {}
    taken = set(taken)
    by_slug = {str(r.get("slug") or ""): r for r in records}
    picked: list[str] = []
    dropped: dict[str, str] = {}
    for slug in chosen:
        record = by_slug.get(slug)
        if slug in taken:
            dropped[slug] = "in another pack already"
        elif record is None:
            dropped[slug] = "no record in the data any more"
        elif not str(checked.get(slug, {}).get("email") or record.get("email") or "").strip():
            dropped[slug] = "no e-mail address any more"
        else:
            picked.append(slug)
    return Pick(sorted(picked), dict(sorted(dropped.items())), [])


def records_from_tar(data: bytes) -> list[dict[str, Any]]:
    """Company records from a tar(.gz) of the data repository (read, never extracted)."""
    out = []
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as archive:
        for member in archive:
            path = PurePosixPath(member.name)
            if not member.isfile() or path.suffix != ".json" or path.parent.name != "companies":
                continue
            handle = archive.extractfile(member)
            if handle is not None:
                out.append(json.loads(handle.read()))
    return sorted(out, key=lambda r: str(r.get("slug") or ""))


def _git(clone: Path, *args: str) -> bytes:
    result = subprocess.run(  # noqa: S603 - fixed git commands on a local clone
        ["git", "-C", str(clone), *args],  # noqa: S607
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        raise directory.NotFound(result.stderr.decode(errors="replace").strip())
    return result.stdout


def clone_getter(clone: Path) -> directory.Fetcher:
    """Serve the GitHub URLs ``directory.fetch`` asks for from a local clone."""
    commit_prefix = directory.API_COMMIT_URL.format(ref="")
    raw_prefix = directory.RAW_URL.format(ref="", path="").rstrip("/")

    def get(url: str) -> bytes:
        if url.startswith(commit_prefix):
            ref = url.removeprefix(commit_prefix)
            sha = _git(clone, "rev-parse", "--verify", f"{ref}^{{commit}}").decode().strip()
            stamp = _git(clone, "show", "-s", "--format=%cI", sha).decode().strip()
            date = datetime.fromisoformat(stamp).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
            return json.dumps({"sha": sha, "commit": {"committer": {"date": date}}}).encode()
        if url.startswith(raw_prefix + "/"):
            ref, _, path = url.removeprefix(raw_prefix + "/").partition("/")
            return _git(clone, "show", f"{ref}:{path}")
        raise directory.NotFound(f"not a data repository URL: {url}")

    return get


def clone_records(clone: Path) -> Records:
    return lambda sha: records_from_tar(_git(clone, "archive", "--format=tar", sha, "companies"))


def github_records(get: directory.Fetcher = directory.http_get) -> Records:
    return lambda sha: records_from_tar(get(TARBALL_URL.format(ref=sha)))


def build(
    ref: str,
    get: directory.Fetcher,
    all_records: Records,
    *,
    misfits: Mapping[str, str] | None = None,
    credit_agencies: Mapping[str, str] | None = None,
    marketing_traders: Mapping[str, str] | None = None,
    checked: Mapping[str, Mapping[str, Any]] | None = None,
) -> tuple[directory.Snapshot, dict[str, Pick]]:
    """The snapshot to bundle: both packs, templates, the app's own packs and
    the checked corrections of their members."""
    base = directory.fetch(ref, with_templates=True, derived={}, get=get)
    # The app's own records (no record at Datenanfragen.de) can be picked too.
    records = [*all_records(base.ref), *(dict(r) for r in directory.OWN_RECORDS.values())]
    # Companies removed for good are never picked, whatever their record says.
    taken = {slug for members in base.packs.values() for slug in members} | set(directory.REMOVED)
    more = pick_more_address_brokers(records, taken, misfits)
    chosen = MORE_CREDIT_AGENCIES if credit_agencies is None else credit_agencies
    fixes = CHECKED if checked is None else checked
    credit = pick_chosen(records, taken | set(more.picked), chosen, fixes)
    traders = MARKETING_TRADERS if marketing_traders is None else marketing_traders
    marketing = pick_chosen(records, taken | set(more.picked) | set(credit.picked), traders, fixes)
    picks = {
        directory.PACK_MORE_ADDRESS_BROKERS: more,
        directory.PACK_MORE_CREDIT_AGENCIES: credit,
        directory.PACK_MARKETING_TRADERS: marketing,
    }
    by_slug = {str(r.get("slug")): r for r in records}
    companies = {s: r for s, r in base.companies.items() if s not in directory.REMOVED}
    packs = {
        pack: [s for s in members if s not in directory.REMOVED]
        for pack, members in base.packs.items()
    }
    for pack, pick in picks.items():
        for slug in pick.picked:
            companies[slug] = directory.keep_fields(by_slug[slug])
        packs[pack] = pick.picked
    members = {slug for pack in packs.values() for slug in pack}
    kept = {slug: dict(fix) for slug, fix in sorted(fixes.items()) if slug in members}
    return replace(base, packs=packs, companies=companies, checked=kept), picks


def checked_lines(snapshot: directory.Snapshot, checked: Mapping[str, Any]) -> list[str]:
    """What the checked corrections change, and which ones are no longer needed."""
    lines = []
    for slug in sorted(checked):
        if slug not in snapshot.checked:
            lines.append(f"CHECKED entry {slug} belongs to no pack")
            continue
        fix = snapshot.checked[slug]
        record = snapshot.companies[slug]
        changed = [k for k in directory.CHECKED_FIELDS if k in fix and fix[k] != record.get(k)]
        same = [k for k in directory.CHECKED_FIELDS if k in fix and fix[k] == record.get(k)]
        where = f"({fix['source']}, {fix['checked']})"
        for key in changed:
            if isinstance(fix[key], str):
                lines.append(f"{slug} {key}: {record.get(key) or '-'} -> {fix[key]} {where}")
            else:
                lines.append(f"{slug} {key}: replaced {where}")
        for key in same:
            lines.append(f"{slug} {key}: Datenanfragen.de has the checked value now; drop it")
        if not changed and not same:
            lines.append(f"{slug}: record confirmed {where}")
    return lines


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("ref", nargs="?", default="master")
    parser.add_argument("--clone", type=Path, help="local clone of datenanfragen/data")
    args = parser.parse_args(argv[1:])
    if args.clone:
        get, all_records = clone_getter(args.clone), clone_records(args.clone)
    else:
        get, all_records = directory.http_get, github_records()
    new, picks = build(args.ref, get, all_records)
    target = directory.BUNDLED_PATH
    try:
        old = directory.load_bundled(target)
    except (OSError, ValueError):
        old = None
    data = new.to_json()
    target.write_text(
        json.dumps(data, indent=1, ensure_ascii=False, sort_keys=True) + "\n", "utf-8"
    )
    print(f"Snapshot {new.ref} ({new.ref_date}) with {len(new.companies)} records written.")
    for pack, pick in picks.items():
        print(f"{pack}: {len(pick.picked)} companies")
        print("  " + ", ".join(pick.picked))
        for slug, reason in pick.dropped.items():
            print(f"  left out {slug}: {reason}")
        for slug in pick.stale:
            print(f"  MISFITS entry {slug} matches no candidate any more")
    for slug, reason in directory.REMOVED.items():
        print(f"removed for good: {slug}: {reason}")
    for slug, reason in directory.ACCESS_ONLY.items():
        print(f"access requests only: {slug}: {reason}")
    for line in checked_lines(new, CHECKED):
        print(line)
    if old is not None:
        for line in directory.email_changes(old, new) or ["no e-mail changes"]:
            print(line)
        changed = [t for t in new.templates if new.templates[t] != old.templates.get(t)]
        print("templates changed: " + (", ".join(changed) or "none"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
