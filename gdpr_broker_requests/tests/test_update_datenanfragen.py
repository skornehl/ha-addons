"""scripts/update_datenanfragen.py with invented company records only."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from broker_requests import directory


def _load_script() -> ModuleType:
    path = Path(__file__).resolve().parents[1] / "scripts" / "update_datenanfragen.py"
    spec = importlib.util.spec_from_file_location("update_datenanfragen", path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses look the module up
    spec.loader.exec_module(module)
    return module


update = _load_script()


def record(slug: str, **kw: Any) -> dict[str, Any]:
    out: dict[str, Any] = {
        "slug": slug,
        "name": f"{slug.title()} GmbH",
        "email": f"datenschutz@{slug}.example",
        "address": "Musterweg 1, 12345 Musterstadt",
        "categories": ["addresses"],
        "relevant-countries": ["de"],
        "quality": "verified",
        "sources": [f"https://{slug}.example/datenschutz"],
    }
    out.update(kw)
    return {k: v for k, v in out.items() if v is not None}


RECORDS = [
    record("listco"),
    record("worldlist", **{"relevant-countries": ["all"], "quality": "tested"}),
    record("nodefault", quality=None),  # the schema default is "verified"
    record("austrialist", **{"relevant-countries": ["at"]}),
    record("postonly", email=None),
    record("blankmail", email="  "),
    record("packed"),
    record("shop", categories=["commerce"]),
    record("scrapedlist", quality="scraped"),
    record("englishlist", **{"request-language": "en"}),
    record("germanlist", **{"request-language": "de"}),
    record("phonebook", categories=["addresses", "telecommunication"]),
    record("scoreco", categories=["credit agency"]),
]
MISFITS = {"phonebook": "phone book publisher", "gone-co": "closed"}
CHOSEN = {
    "scoreco": "credit agency",
    "bonitas": "in credit-agencies already",
    "listco": "picked for more-address-brokers already",
    "gone-agency": "record removed upstream",
    "postonly": "no e-mail address",
}


def test_a_checked_address_keeps_a_chosen_company() -> None:
    fixes = {"postonly": {"email": "dsb@postonly.example", "source": "https://x", "checked": "x"}}
    pick = update.pick_chosen(RECORDS, set(), {"postonly": "credit agency"}, fixes)
    assert pick.picked == ["postonly"]


def test_pick_chosen() -> None:
    pick = update.pick_chosen(RECORDS, {"bonitas", "listco"}, CHOSEN)
    assert pick.picked == ["scoreco"]
    assert pick.dropped == {
        "bonitas": "in another pack already",
        "gone-agency": "no record in the data any more",
        "listco": "in another pack already",
        "postonly": "no e-mail address any more",
    }


def test_pick_more_address_brokers() -> None:
    pick = update.pick_more_address_brokers(RECORDS, {"packed"}, MISFITS)
    assert pick.picked == ["germanlist", "listco", "nodefault", "worldlist"]
    assert pick.dropped == {
        "englishlist": "asks for requests in 'en'; the app writes German letters",
        "phonebook": "phone book publisher",
        "scrapedlist": "record quality 'scraped' (not checked by a person)",
    }
    assert pick.stale == ["gone-co"]


def test_misfits_have_reasons() -> None:
    assert update.MISFITS
    assert all(reason.strip() for reason in update.MISFITS.values())


def test_chosen_credit_agencies_are_the_bundled_pack() -> None:
    assert all(reason.strip() for reason in update.MORE_CREDIT_AGENCIES.values())
    bundled = directory.load_bundled()
    assert sorted(update.MORE_CREDIT_AGENCIES) == bundled.packs["more-credit-agencies"]


def _tar(files: dict[str, bytes], mode: str = "w:gz") -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode=mode) as archive:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def test_records_from_github_tarball() -> None:
    data = _tar(
        {
            "data-abc/companies/listco.json": json.dumps(record("listco")).encode(),
            "data-abc/companies/acme.json": json.dumps(record("acme")).encode(),
            "data-abc/companies/README.txt": b"not a record",
            "data-abc/company-packs/de.json": b"[]",
            "data-abc/templates/de/erasure-default.txt": b"Guten Tag,",
        }
    )
    assert [r["slug"] for r in update.records_from_tar(data)] == ["acme", "listco"]


def test_records_from_git_archive() -> None:
    data = _tar({"companies/listco.json": json.dumps(record("listco")).encode()}, mode="w")
    assert [r["slug"] for r in update.records_from_tar(data)] == ["listco"]


SOURCE: dict[str, Any] = {
    "commits/master": {"sha": "c" * 40, "commit": {"committer": {"date": "2026-11-29"}}},
    "company-packs/de.json": [
        {"slug": "address-brokers", "companies": ["packed"]},
        {"slug": "credit-agencies", "companies": ["bonitas"]},
    ],
    "companies/packed.json": record("packed"),
    "companies/bonitas.json": record("bonitas", categories=["credit agency"]),
}


def _get(url: str) -> bytes:
    if url.endswith(".txt"):
        return b"Guten Tag,"
    for key, value in SOURCE.items():
        if url.endswith(key):
            return json.dumps(value).encode()
    raise directory.NotFound(f"404 {url}")


def test_build_adds_the_pack() -> None:
    asked: list[str] = []

    def all_records(sha: str) -> list[dict[str, Any]]:
        asked.append(sha)
        return RECORDS

    snap, picks = update.build(
        "master",
        _get,
        all_records,
        misfits=MISFITS,
        credit_agencies=CHOSEN,
        marketing_traders={"germanlist": "taken", "shop": "lead trader"},
        checked={},
    )
    assert asked == ["c" * 40]
    assert snap.packs == {
        "address-brokers": ["packed"],
        "credit-agencies": ["bonitas"],
        "more-address-brokers": ["germanlist", "listco", "nodefault", "worldlist"],
        "more-credit-agencies": ["scoreco"],
        "marketing-traders": ["shop"],
    }
    assert picks["marketing-traders"].dropped == {"germanlist": "in another pack already"}
    assert snap.checked == {}
    pick = picks["more-address-brokers"]
    assert picks["more-credit-agencies"].dropped["listco"] == "in another pack already"
    assert snap.companies["scoreco"]["email"] == "datenschutz@scoreco.example"
    assert pick.picked == snap.packs["more-address-brokers"]
    assert "phonebook" in pick.dropped
    listco = snap.companies["listco"]
    assert set(listco) <= set(directory.RECORD_FIELDS)
    assert "categories" not in listco
    assert listco["email"] == "datenschutz@listco.example"
    assert set(snap.templates) == set(directory.TEMPLATES)
    parsed = directory.parse(snap.to_json())
    out = directory.brokers(parsed, packs=["more-address-brokers"])
    assert [b.slug for b in out] == ["germanlist", "listco", "nodefault", "worldlist"]


def _git(repo: Path, *args: str) -> None:
    env = {
        **os.environ,
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "Max Mustermann",
        "GIT_AUTHOR_EMAIL": "max.mustermann@example.org",
        "GIT_COMMITTER_NAME": "Max Mustermann",
        "GIT_COMMITTER_EMAIL": "max.mustermann@example.org",
        "GIT_AUTHOR_DATE": "2026-11-29T18:20:41+01:00",
        "GIT_COMMITTER_DATE": "2026-11-29T18:20:41+01:00",
    }
    subprocess.run(["git", "-C", str(repo), *args], check=True, env=env, capture_output=True)  # noqa: S603, S607


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_main_from_a_local_clone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "data"
    files: dict[str, Any] = {
        "company-packs/de.json": SOURCE["company-packs/de.json"],
        **{f"companies/{r['slug']}.json": r for r in RECORDS},
        "companies/bonitas.json": SOURCE["companies/bonitas.json"],
    }
    for name, value in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(json.dumps(value), "utf-8")
    for name in directory.TEMPLATES:
        (repo / "templates" / "de").mkdir(parents=True, exist_ok=True)
        (repo / "templates" / "de" / f"{name}.txt").write_text(f"{name}: Guten Tag,", "utf-8")
    _git(repo, "init", "-q", "-b", "master")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "data")

    get = update.clone_getter(repo)
    commit = json.loads(get(directory.API_COMMIT_URL.format(ref="master")))
    assert commit["commit"]["committer"]["date"] == "2026-11-29T17:20:41Z"
    sha = commit["sha"]
    raw = get(directory.RAW_URL.format(ref=sha, path="companies/listco.json"))
    assert json.loads(raw)["slug"] == "listco"
    with pytest.raises(directory.NotFound):
        get(directory.RAW_URL.format(ref=sha, path="companies/missing.json"))
    with pytest.raises(directory.NotFound):
        get("https://example.org/other")

    target = tmp_path / "datenanfragen.json"
    monkeypatch.setattr(update.directory, "BUNDLED_PATH", target)
    monkeypatch.setattr(update, "MISFITS", MISFITS)
    monkeypatch.setattr(update, "MORE_CREDIT_AGENCIES", CHOSEN)
    monkeypatch.setattr(update, "CHECKED", {})
    monkeypatch.setattr(update, "MARKETING_TRADERS", {})
    assert update.main(["update_datenanfragen.py", "--clone", str(repo), "master"]) == 0
    written = directory.load_bundled(target)
    assert written.ref == sha
    picked = written.packs["more-address-brokers"]
    assert picked == ["germanlist", "listco", "nodefault", "worldlist"]
    assert written.templates["admonition"] == "admonition: Guten Tag,"
    printed = capsys.readouterr().out
    assert "more-address-brokers: 4 companies" in printed
    assert "left out phonebook: phone book publisher" in printed
    assert "MISFITS entry gone-co matches no candidate any more" in printed
    assert written.packs["more-credit-agencies"] == ["scoreco"]
    assert "more-credit-agencies: 1 companies" in printed
    assert "left out gone-agency: no record in the data any more" in printed


FIXES: dict[str, dict[str, Any]] = {
    "scoreco": {
        "email": "dsb@scoreco.example",
        "required-elements": [{"type": "name", "desc": "Name"}],
        "source": "https://scoreco.example/datenschutz",
        "checked": "2026-12-07",
    },
    "listco": {
        "email": "datenschutz@listco.example",  # the record has this one now
        "source": "https://listco.example/datenschutz",
        "checked": "2026-12-07",
    },
    "germanlist": {"source": "https://germanlist.example/datenschutz", "checked": "2026-12-07"},
    "shop": {"email": "x@shop.example", "source": "https://shop.example", "checked": "2026-12-07"},
}


def test_build_keeps_the_corrections_of_pack_members() -> None:
    snap, _ = update.build(
        "master",
        _get,
        lambda _sha: RECORDS,
        misfits=MISFITS,
        credit_agencies=CHOSEN,
        marketing_traders={},
        checked=FIXES,
    )
    assert set(snap.checked) == {"germanlist", "listco", "scoreco"}  # shop is in no pack
    parsed = directory.parse(snap.to_json())
    scoreco = directory.brokers(parsed, packs=["more-credit-agencies"])[0]
    assert scoreco.email == "dsb@scoreco.example"
    assert parsed.companies["scoreco"]["email"] == "datenschutz@scoreco.example"
    assert update.checked_lines(snap, FIXES) == [
        "germanlist: record confirmed (https://germanlist.example/datenschutz, 2026-12-07)",
        "listco email: Datenanfragen.de has the checked value now; drop it",
        "scoreco email: datenschutz@scoreco.example -> dsb@scoreco.example"
        " (https://scoreco.example/datenschutz, 2026-12-07)",
        "scoreco required-elements: replaced (https://scoreco.example/datenschutz, 2026-12-07)",
        "CHECKED entry shop belongs to no pack",
    ]


def test_checked_entries_name_their_source() -> None:
    for slug, fix in update.CHECKED.items():
        assert fix["source"].startswith(("https://", "http://")), slug
        assert fix["checked"], slug
        assert set(fix) <= {*directory.CHECKED_FIELDS, "source", "checked", "note"}, slug


def test_every_marketing_trader_has_a_checked_source() -> None:
    assert all(reason.strip() for reason in update.MARKETING_TRADERS.values())
    assert set(update.MARKETING_TRADERS) <= set(update.CHECKED)
    bundled = directory.load_bundled()
    assert sorted(update.MARKETING_TRADERS) == bundled.packs["marketing-traders"]
