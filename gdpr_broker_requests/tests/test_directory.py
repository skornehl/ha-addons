from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from urllib.error import HTTPError

import pytest

from broker_requests import directory
from broker_requests.directory import Snapshot
from conftest import broker


def test_bundled_snapshot_is_complete(snapshot: Snapshot) -> None:
    assert len(snapshot.ref) == 40
    assert set(snapshot.packs) == {
        "address-brokers",
        "credit-agencies",
        "more-address-brokers",
        "more-credit-agencies",
        "marketing-traders",
    }
    assert len(snapshot.packs["address-brokers"]) == 13
    assert {"schufa", "infoscore", "crifbuergel"} <= set(snapshot.packs["credit-agencies"])
    assert set(snapshot.templates) == set(directory.TEMPLATES)
    for members in snapshot.packs.values():
        for slug in members:
            assert slug in snapshot.companies


def test_bundled_more_address_brokers(snapshot: Snapshot) -> None:
    more = snapshot.packs["more-address-brokers"]
    assert len(more) == len(set(more)) == 26
    assert not set(more) & set(directory.REMOVED)  # growbots, rocketreach: out for good
    source = set(snapshot.packs["address-brokers"]) | set(snapshot.packs["credit-agencies"])
    assert not source & set(more)
    assert all(snapshot.companies[slug].get("email") for slug in more)
    assert "dastelefonbuch" not in more  # a misfit, see scripts/update_datenanfragen.py


def test_bundled_more_credit_agencies(snapshot: Snapshot) -> None:
    more = snapshot.packs["more-credit-agencies"]
    assert len(more) == len(set(more)) == 4
    others = {
        s
        for pack, members in snapshot.packs.items()
        if pack != "more-credit-agencies"
        for s in members
    }
    assert not others & set(more)
    assert all(snapshot.companies[slug].get("email") for slug in more)
    assert {"demda", "bfs-health-finance"} <= set(more)


def test_bundled_marketing_traders(snapshot: Snapshot) -> None:
    traders = snapshot.packs["marketing-traders"]
    assert len(traders) == len(set(traders)) == 22
    others = {
        s
        for pack, members in snapshot.packs.items()
        if pack != "marketing-traders"
        for s in members
    }
    assert not others & set(traders)
    out = directory.brokers(snapshot, packs=["marketing-traders"])
    assert all(b.email for b in out)
    assert {"payback", "deutschlandcard"}.isdisjoint(traders)  # loyalty programmes stay out
    by_slug = {b.slug: b for b in out}
    assert by_slug["aventura"].email == "info@de.aventurapost.com"  # checked, not the record's
    # The addresses the privacy pages named did not work (2026-12-08):
    assert "4wave" not in by_slug  # blueleads: removed for good (both addresses bounce)
    assert by_slug["mygimi"].email == "privacy@mygimi.com"  # the record's again
    assert "email" not in snapshot.checked["mygimi"]
    assert "unconfirmed" in snapshot.checked["mygimi"]["note"]
    assert by_slug["complead"].name == "Skyline Performance GmbH (complead)"
    for target in out:  # every trader gets the e-mail address to find the leads
        assert "email" in [e.type for e in target.elements], target.slug


def test_shared_mail_providers_give_no_domain(snapshot: Snapshot) -> None:
    hcc = next(
        b for b in directory.brokers(snapshot, packs=["marketing-traders"]) if b.slug == "hcc-gmbh"
    )
    assert hcc.email == "info-hcc@email.de"
    assert hcc.domain is None
    assert broker("own", email="Privacy@GMAIL.com").domain is None
    assert broker("own", email="dsb@mail.acme.example").domain == "mail.acme.example"


def test_brokers_are_unique_and_know_their_packs(snapshot: Snapshot) -> None:
    brokers = directory.brokers(snapshot)
    slugs = [b.slug for b in brokers]
    assert len(slugs) == len(set(slugs)) == 17  # the default leaves more-address-brokers out
    crif = next(b for b in brokers if b.slug == "crifbuergel")
    assert crif.packs == ("address-brokers", "credit-agencies")
    assert crif.runs  # CRIF runs several brands
    assert crif.domain == "crif.com"


def test_letter_only_broker_has_no_email(snapshot: Snapshot) -> None:
    ikadis = next(b for b in directory.brokers(snapshot) if b.slug == "universum-business")
    assert ikadis.email is None
    assert not ikadis.by_email
    assert ikadis.postal_address


def test_pack_choice_exclude_and_custom(snapshot: Snapshot) -> None:
    own = broker("custom-acme")
    out = directory.brokers(snapshot, packs=["credit-agencies"], exclude=["SCHUFA "], custom=[own])
    slugs = {b.slug for b in out}
    assert "schufa" not in slugs
    assert "acxiom" not in slugs
    assert "custom-acme" in slugs
    assert "infoscore" in slugs


def test_own_record_without_datenanfragen(snapshot: Snapshot) -> None:
    out = directory.brokers(snapshot, packs=["marketing-traders"])
    rohner = next(b for b in out if b.slug == "rohner-direktpartner")
    assert rohner.email == "office@rohner.biz"
    assert "Küsnacht" in (rohner.postal_address or "")
    assert [e.type for e in rohner.elements] == ["name", "email", "address"]
    assert snapshot.checked["rohner-direktpartner"]["source"].startswith("https://")


def test_custom_broker_on_the_list_gives_way(snapshot: Snapshot) -> None:
    own = broker("custom-rohner-direktpartner", email="Office@Rohner.biz", source="custom")
    out = directory.brokers(snapshot, packs=["marketing-traders"], custom=[own])
    slugs = [b.slug for b in out]
    assert "rohner-direktpartner" in slugs
    assert "custom-rohner-direktpartner" not in slugs


def test_more_address_brokers_on_request(snapshot: Snapshot) -> None:
    out = directory.brokers(snapshot, packs=directory.PACKS)
    assert len(out) == 17 + 26 + 4 + 22
    assert not {"growbots", "rocketreach"} & {b.slug for b in out}  # removed for good
    panadress = next(b for b in out if b.slug == "panadress")
    assert panadress.packs == ("more-address-brokers",)
    assert panadress.by_email
    only = directory.brokers(snapshot, packs=["more-address-brokers"], exclude=["panadress"])
    assert len(only) == 25
    assert {b.packs for b in only} == {("more-address-brokers",)}


def test_records_without_elements_ask_for_name_and_address(snapshot: Snapshot) -> None:
    quadress = next(b for b in directory.brokers(snapshot) if b.slug == "quadress")
    assert [e.type for e in quadress.elements] == ["name", "address"]


def _raw(more: list[str] | None = None, **companies: dict[str, object]) -> dict[str, Any]:
    traders = [s for s in companies if s not in (more or [])]
    packs: dict[str, list[str]] = {"address-brokers": traders, "credit-agencies": []}
    if more is not None:
        packs["more-address-brokers"] = more
    return {
        "ref": "a" * 40,
        "ref_date": "2026-12-01",
        "fetched": "2026-12-07T10:00:00+00:00",
        "packs": packs,
        "companies": companies,
        "templates": {},
    }


def test_update_overlays_companies_but_keeps_templates(tmp_path: Path, snapshot: Snapshot) -> None:
    updated = tmp_path / "datenanfragen.json"
    updated.write_text(json.dumps(_raw(acme={"slug": "acme", "name": "ACME", "email": "a@b.de"})))
    loaded = directory.load(directory.BUNDLED_PATH, updated)
    assert loaded.ref == "a" * 40
    assert loaded.packs["address-brokers"] == ["acme"]
    assert loaded.companies["acme"]["email"] == "a@b.de"
    assert "schufa" not in loaded.companies
    assert loaded.templates == snapshot.templates


def test_own_pack_members_come_from_the_image(tmp_path: Path) -> None:
    bundled = tmp_path / "bundled.json"
    image = _raw(
        more=["listco", "mailco"],
        acme={"email": "a@acme.example"},
        listco={"email": "old@listco.example"},
        mailco={"email": "dsb@mailco.example"},
    )
    image["templates"] = {"erasure-default": "Guten Tag,"}
    bundled.write_text(json.dumps(image))
    # An update made by 0.1.0 does not know the pack at all.
    old_update = tmp_path / "old.json"
    old_update.write_text(json.dumps(_raw(acme={"email": "new@acme.example"})))
    loaded = directory.load(bundled, old_update)
    assert loaded.packs["more-address-brokers"] == ["listco", "mailco"]
    assert loaded.companies["listco"]["email"] == "old@listco.example"
    assert loaded.companies["acme"]["email"] == "new@acme.example"
    # A newer update refreshes the records it has; mailco vanished upstream.
    update = tmp_path / "new.json"
    update.write_text(
        json.dumps(
            _raw(
                more=["listco"],
                acme={"email": "a@acme.example"},
                listco={"email": "new@listco.example"},
            )
        )
    )
    loaded = directory.load(bundled, update)
    assert loaded.packs["more-address-brokers"] == ["listco", "mailco"]
    assert loaded.companies["listco"]["email"] == "new@listco.example"
    assert loaded.companies["mailco"]["email"] == "dsb@mailco.example"
    assert loaded.templates == {"erasure-default": "Guten Tag,"}


def test_bundled_checked_corrections(snapshot: Snapshot) -> None:
    own = set(snapshot.packs["more-credit-agencies"]) | set(snapshot.packs["marketing-traders"])
    # and one more address broker whose own privacy notice names another address
    assert set(snapshot.checked) == own | {"dealfront-group-gmbh"}
    for fix in snapshot.checked.values():
        assert fix["source"].startswith(("https://", "http://"))
        assert fix["checked"] in {"2026-12-07", "2026-12-08", "2026-12-09"}
    demda = next(
        b for b in directory.brokers(snapshot, packs=["more-credit-agencies"]) if b.slug == "demda"
    )
    more = {b.slug: b for b in directory.brokers(snapshot, packs=["more-address-brokers"])}
    assert more["dealfront-group-gmbh"].email == "privacy@leadfeeder.com"
    assert demda.email == "koehler@demda.de"  # info@demda.de in the Datenanfragen.de record
    assert snapshot.companies["demda"]["email"] == "info@demda.de"
    assert demda.postal_address is not None
    assert demda.postal_address.startswith("Am Wandrahm 2")
    assert [(e.type, e.optional) for e in demda.elements] == [
        ("name", False),
        ("birthdate", False),
        ("address", False),
        ("address", True),
    ]


def _checked_image(tmp_path: Path) -> Path:
    bundled = tmp_path / "bundled.json"
    image = _raw(acme={"email": "info@acme.example", "name": "ACME"})
    image["checked"] = {
        "acme": {
            "email": "dsb@acme.example",
            "note": "not a record field",
            "source": "https://acme.example/datenschutz",
            "checked": "2026-12-07",
        }
    }
    bundled.write_text(json.dumps(image))
    return bundled


def test_checked_corrections_win_over_an_update(tmp_path: Path) -> None:
    bundled = _checked_image(tmp_path)
    image = directory.load_bundled(bundled)
    assert image.record("acme") == {"email": "dsb@acme.example", "name": "ACME"}
    update = tmp_path / "update.json"
    update.write_text(json.dumps(_raw(acme={"email": "new@acme.example", "name": "ACME"})))
    loaded = directory.load(bundled, update)
    assert loaded.companies["acme"]["email"] == "new@acme.example"
    assert [b.email for b in directory.brokers(loaded)] == ["dsb@acme.example"]
    assert directory.email_changes(image, loaded) == []  # the app still writes to the same address


def test_an_update_stores_no_corrections(tmp_path: Path) -> None:
    image = directory.load_bundled(_checked_image(tmp_path))
    target = tmp_path / "data" / "datenanfragen.json"
    directory.save_update(image, target)
    assert json.loads(target.read_text())["checked"] == {}


def test_checked_corrections_need_a_source() -> None:
    raw = _raw(acme={"email": "info@acme.example"})
    raw["checked"] = {"acme": {"email": "dsb@acme.example", "checked": "2026-12-07"}}
    with pytest.raises(directory.SnapshotError, match="without a source: acme"):
        directory.parse(raw)


def test_derived_members(tmp_path: Path) -> None:
    bundled = tmp_path / "bundled.json"
    bundled.write_text(json.dumps(_raw(more=["listco"], listco={"email": "a@listco.example"})))
    assert directory.derived_members(bundled) == {"more-address-brokers": ["listco"]}
    bundled.write_text(json.dumps(_raw(acme={"email": "a@acme.example"})))
    assert directory.derived_members(bundled) == {}
    assert directory.derived_members(tmp_path / "missing.json") == {}


def test_broken_update_falls_back_to_bundle(tmp_path: Path, snapshot: Snapshot) -> None:
    updated = tmp_path / "datenanfragen.json"
    updated.write_text('{"ref": "x", "packs": {"address-brokers": ["gone"]}, "companies": {}}')
    assert directory.load(directory.BUNDLED_PATH, updated).ref == snapshot.ref


def test_save_update_drops_templates(tmp_path: Path, snapshot: Snapshot) -> None:
    target = tmp_path / "datenanfragen.json"
    directory.save_update(snapshot, target)
    data = json.loads(target.read_text())
    assert data["templates"] == {}
    assert data["license"] == "CC0-1.0"


def _getter(files: dict[str, Any], requested: list[str] | None = None) -> directory.Fetcher:
    def get(url: str) -> bytes:
        if requested is not None:
            requested.append(url)
        if url.endswith(".txt"):
            return b"Guten Tag,"
        for key, value in files.items():
            if url.endswith(key):
                if isinstance(value, Exception):
                    raise value
                return json.dumps(value).encode()
        raise directory.NotFound(f"404 {url}")

    return get


SOURCE_FILES: dict[str, Any] = {
    "commits/master": {"sha": "b" * 40, "commit": {"committer": {"date": "2026-12-01"}}},
    "company-packs/de.json": [
        {"slug": "address-brokers", "companies": ["acme"]},
        {"slug": "credit-agencies", "companies": ["acme"]},
    ],
    "companies/acme.json": {"slug": "acme", "name": "ACME", "email": "a@acme.de"},
}


def test_fetch_refreshes_own_pack_records() -> None:
    files = {
        **SOURCE_FILES,
        "companies/listco.json": {"slug": "listco", "name": "ListCo", "email": "d@listco.de"},
    }
    derived = {"more-address-brokers": ["acme", "listco", "gone"]}
    snap = directory.fetch(derived=derived, get=_getter(files))
    assert snap.packs["more-address-brokers"] == ["acme", "listco"]  # gone: 404 upstream
    assert snap.companies["listco"]["email"] == "d@listco.de"
    assert "gone" not in snap.companies
    directory.parse(snap.to_json())  # consistent


def test_fetch_fails_on_other_errors_for_own_pack_records() -> None:
    files = {**SOURCE_FILES, "companies/listco.json": OSError("connection reset")}
    with pytest.raises(directory.SnapshotError):
        directory.fetch(derived={"more-address-brokers": ["listco"]}, get=_getter(files))


def test_fetch_takes_own_pack_members_from_the_image(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(directory, "derived_members", lambda: {"more-address-brokers": ["x"]})
    snap = directory.fetch(get=_getter({**SOURCE_FILES, "companies/x.json": {"slug": "x"}}))
    assert snap.packs["more-address-brokers"] == ["x"]


def test_fetch_does_not_look_up_own_records(tmp_path: Path) -> None:
    requested: list[str] = []
    derived = {"marketing-traders": ["acme", "rohner-direktpartner"]}
    snap = directory.fetch(derived=derived, get=_getter(SOURCE_FILES, requested))
    assert not [u for u in requested if "rohner" in u]
    assert snap.packs["marketing-traders"] == ["acme"]
    updated = tmp_path / "update.json"
    directory.save_update(snap, updated)
    loaded = directory.load(updated_path=updated)
    assert "rohner-direktpartner" in loaded.packs["marketing-traders"]
    assert loaded.record("rohner-direktpartner")["email"] == "office@rohner.biz"


def test_http_get_turns_404_into_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    def urlopen(request: object, timeout: float) -> object:
        raise HTTPError("https://example.org/x", 404, "Not Found", None, None)  # type: ignore[arg-type]

    monkeypatch.setattr(directory.urllib.request, "urlopen", urlopen)
    with pytest.raises(directory.NotFound):
        directory.http_get("https://example.org/x")

    def broken(request: object, timeout: float) -> object:
        raise HTTPError("https://example.org/x", 500, "Server Error", None, None)  # type: ignore[arg-type]

    monkeypatch.setattr(directory.urllib.request, "urlopen", broken)
    with pytest.raises(HTTPError) as err:
        directory.http_get("https://example.org/x")
    assert not isinstance(err.value, directory.NotFound)


def test_fetch_reads_packs_records_and_templates() -> None:
    files = {
        "commits/master": {"sha": "b" * 40, "commit": {"committer": {"date": "2026-12-01"}}},
        "company-packs/de.json": [
            {"slug": "address-brokers", "companies": ["acme"]},
            {"slug": "credit-agencies", "companies": ["acme", "bonitas"]},
            {"slug": "commerce", "companies": ["shop"]},
        ],
        "companies/acme.json": {"slug": "acme", "name": "ACME", "email": "a@acme.de", "x": 1},
        "companies/bonitas.json": {"slug": "bonitas", "name": "Bonitas", "email": "d@bon.de"},
    }
    requested: list[str] = []

    def get(url: str) -> bytes:
        requested.append(url)
        if url.endswith(".txt"):
            return b"Guten Tag,"
        for key, value in files.items():
            if url.endswith(key):
                return json.dumps(value).encode()
        raise OSError(f"404 {url}")

    snap = directory.fetch(with_templates=True, derived={}, get=get)
    assert snap.ref == "b" * 40
    assert snap.packs == {"address-brokers": ["acme"], "credit-agencies": ["acme", "bonitas"]}
    assert snap.companies["acme"] == {"slug": "acme", "name": "ACME", "email": "a@acme.de"}
    assert snap.templates["admonition"] == "Guten Tag,"
    assert all("b" * 40 in url for url in requested[1:])  # pinned to the resolved commit


def test_fetch_errors_become_snapshot_errors() -> None:
    def get(url: str) -> bytes:
        raise OSError("offline")

    with pytest.raises(directory.SnapshotError):
        directory.fetch(derived={}, get=get)


def test_email_changes() -> None:
    old = directory.parse(_raw(a={"email": "x@a.de"}, b={"email": "y@b.de"}))
    new = directory.parse(_raw(a={"email": "x@a.de"}, b={"email": "z@b.de"}, c={"email": "c@c"}))
    assert directory.email_changes(old, new) == ["b: y@b.de -> z@b.de", "c: - -> c@c"]
