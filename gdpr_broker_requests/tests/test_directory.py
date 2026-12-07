from __future__ import annotations

import json
from pathlib import Path

import pytest

from broker_requests import directory
from broker_requests.directory import Snapshot
from conftest import broker


def test_bundled_snapshot_is_complete(snapshot: Snapshot) -> None:
    assert len(snapshot.ref) == 40
    assert set(snapshot.packs) == {"address-brokers", "credit-agencies"}
    assert len(snapshot.packs["address-brokers"]) == 13
    assert {"schufa", "infoscore", "crifbuergel"} <= set(snapshot.packs["credit-agencies"])
    assert set(snapshot.templates) == set(directory.TEMPLATES)
    for slug in snapshot.packs["address-brokers"] + snapshot.packs["credit-agencies"]:
        assert slug in snapshot.companies


def test_brokers_are_unique_and_know_their_packs(snapshot: Snapshot) -> None:
    brokers = directory.brokers(snapshot)
    slugs = [b.slug for b in brokers]
    assert len(slugs) == len(set(slugs)) == 17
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


def test_records_without_elements_ask_for_name_and_address(snapshot: Snapshot) -> None:
    quadress = next(b for b in directory.brokers(snapshot) if b.slug == "quadress")
    assert [e.type for e in quadress.elements] == ["name", "address"]


def _raw(**companies: dict[str, object]) -> dict[str, object]:
    return {
        "ref": "a" * 40,
        "ref_date": "2026-12-01",
        "fetched": "2026-12-07T10:00:00+00:00",
        "packs": {"address-brokers": list(companies), "credit-agencies": []},
        "companies": companies,
        "templates": {},
    }


def test_update_overlays_companies_but_keeps_templates(tmp_path: Path, snapshot: Snapshot) -> None:
    updated = tmp_path / "datenanfragen.json"
    updated.write_text(json.dumps(_raw(acme={"slug": "acme", "name": "ACME", "email": "a@b.de"})))
    loaded = directory.load(directory.BUNDLED_PATH, updated)
    assert loaded.ref == "a" * 40
    assert list(loaded.companies) == ["acme"]
    assert loaded.templates == snapshot.templates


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

    snap = directory.fetch(with_templates=True, get=get)
    assert snap.ref == "b" * 40
    assert snap.packs == {"address-brokers": ["acme"], "credit-agencies": ["acme", "bonitas"]}
    assert snap.companies["acme"] == {"slug": "acme", "name": "ACME", "email": "a@acme.de"}
    assert snap.templates["admonition"] == "Guten Tag,"
    assert all("b" * 40 in url for url in requested[1:])  # pinned to the resolved commit


def test_fetch_errors_become_snapshot_errors() -> None:
    def get(url: str) -> bytes:
        raise OSError("offline")

    with pytest.raises(directory.SnapshotError):
        directory.fetch(get=get)


def test_email_changes() -> None:
    old = directory.parse(_raw(a={"email": "x@a.de"}, b={"email": "y@b.de"}))
    new = directory.parse(_raw(a={"email": "x@a.de"}, b={"email": "z@b.de"}, c={"email": "c@c"}))
    assert directory.email_changes(old, new) == ["b: y@b.de -> z@b.de", "c: - -> c@c"]
