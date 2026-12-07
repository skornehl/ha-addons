from __future__ import annotations

import re
from datetime import UTC, date, datetime

from broker_requests import config, directory, letters
from broker_requests.config import Identity
from broker_requests.directory import Broker, Element, Snapshot
from conftest import ADDRESS, EMAIL, NAME, OLD_ADDRESS, broker

TODAY = date(2026, 12, 7)
IDENTITY = Identity(NAME, EMAIL, ADDRESS, (OLD_ADDRESS,), date(1970, 1, 1))
NO_HISTORY = Identity(NAME, EMAIL, ADDRESS)


def _broker(snapshot: Snapshot, slug: str) -> Broker:
    return next(b for b in directory.brokers(snapshot) if b.slug == slug)


def test_plan_per_pack(snapshot: Snapshot) -> None:
    assert letters.plan(_broker(snapshot, "acxiom")) == ("erasure", "objection")
    assert letters.plan(_broker(snapshot, "schufa")) == ("access",)
    # In both packs: no erasure (credit data), but access and the marketing objection.
    assert letters.plan(_broker(snapshot, "crifbuergel")) == ("access", "objection")
    own = broker(source="custom", requests=("access",))
    assert letters.plan(own) == ("access",)


def test_reference_format() -> None:
    reference = letters.new_reference(TODAY)
    assert letters.REFERENCE_RE.fullmatch(reference)
    assert reference.startswith("2026-")
    assert letters.REFERENCE_RE.search(f"AW: Antrag (Mein Zeichen: {reference})")
    assert not letters.REFERENCE_RE.search("Rechnung 2026-12345678")


def test_birth_date_only_where_the_record_asks(snapshot: Snapshot) -> None:
    for slug in ("regis24", "infoscore", "informa-his"):
        data, _ = letters.id_data(_broker(snapshot, slug), IDENTITY)
        assert "01.01.1970" in data, slug
    for slug in ("schufa", "acxiom", "deutsche-post-direkt", "crifbuergel", "ihd-kredit"):
        data, _ = letters.id_data(_broker(snapshot, slug), IDENTITY)
        assert "1970" not in data, slug


def test_previous_addresses_to_traders_and_who_asks(snapshot: Snapshot) -> None:
    data, _ = letters.id_data(_broker(snapshot, "acxiom"), IDENTITY)
    assert f"Frühere Adressen: {OLD_ADDRESS}" in data
    data, _ = letters.id_data(_broker(snapshot, "az-direct"), IDENTITY)
    assert f"Voranschriften der letzten zwei Jahre: {OLD_ADDRESS}" in data
    assert data.count(OLD_ADDRESS) == 1
    data, _ = letters.id_data(_broker(snapshot, "infoscore"), IDENTITY)
    assert f"Vorherige Adresse: {OLD_ADDRESS}" in data
    data, _ = letters.id_data(_broker(snapshot, "schufa"), IDENTITY)
    assert OLD_ADDRESS not in data  # SCHUFA wants it only after a recent move


def test_missing_required_birth_date_is_reported(snapshot: Snapshot) -> None:
    data, missing = letters.id_data(_broker(snapshot, "regis24"), NO_HISTORY)
    assert missing == ("Geburtsdatum",)
    assert "Geburtsdatum" not in data


def test_unknown_required_input_is_reported() -> None:
    custom = broker(elements=(Element("name", "Name"), Element("input", "Kundennummer")))
    _, missing = letters.id_data(custom, NO_HISTORY)
    assert missing == ("Kundennummer",)


def test_erasure_letter(snapshot: Snapshot) -> None:
    letter = letters.request_letter(
        snapshot.templates,
        _broker(snapshot, "acxiom"),
        IDENTITY,
        kind="erasure",
        reference="2026-ABCDEFGH",
        today=TODAY,
    )
    assert letter.to == "datenschutz@acxiom.com"
    assert letter.subject == (
        "Antrag auf Löschung personenbezogener Daten gemäß Art. 17 DSGVO "
        "(Mein Zeichen: 2026-ABCDEFGH)"
    )
    body = letter.body
    assert body.startswith("Mein Zeichen: 2026-ABCDEFGH\nDatum: 07.12.2026\n\nGuten Tag,")
    assert "Art. 17 Abs. 1 DSGVO" in body
    assert "Bitte löschen Sie sämtliche" in body
    assert "Bitte löschen Sie die folgenden" not in body  # erase_some is off
    assert "Art. 21 Abs. 1" not in body  # objection goes in its own mail
    assert f"Name: {NAME}\nAdresse: {ADDRESS}" in body
    assert body.endswith(f"Mit freundlichen Grüßen\n{NAME}\n")
    assert not re.search(r"[{}\[\]<>]", body)


def test_objection_lists_brands(snapshot: Snapshot) -> None:
    letter = letters.request_letter(
        snapshot.templates,
        _broker(snapshot, "crifbuergel"),
        IDENTITY,
        kind="objection",
        reference="2026-ABCDEFGH",
        today=TODAY,
    )
    assert letter.subject.startswith("Werbewiderspruch gemäß Art. 21 Abs. 2 DSGVO")
    assert "die folgenden sowie sämtliche weiteren" in letter.body
    assert "HYBRIGHT" in letter.body


def test_access_letter_without_portability(snapshot: Snapshot) -> None:
    letter = letters.request_letter(
        snapshot.templates,
        _broker(snapshot, "schufa"),
        IDENTITY,
        kind="access",
        reference="2026-ABCDEFGH",
        today=TODAY,
    )
    assert letter.subject.startswith("Anfrage bzgl. Auskunft gemäß Art. 15 DSGVO")
    assert "Kopie sämtlicher" in letter.body
    assert "Art. 20" not in letter.body
    assert "die folgenden sowie" not in letter.body  # no runs for SCHUFA


def test_admonition(snapshot: Snapshot) -> None:
    acxiom = _broker(snapshot, "acxiom")
    letter = letters.admonition_letter(
        snapshot.templates,
        acxiom,
        IDENTITY,
        kind="objection",
        reference="2026-ABCDEFGH",
        sent=TODAY,
        replied=False,
        today=date(2027, 1, 8),
    )
    assert letter.subject == (
        "Mahnung: Anfrage nach Art. 21 Abs. 2 DSGVO (Mein Zeichen: 2026-ABCDEFGH)"
    )
    assert "am 07.12.2026 hatte ich bei Ihnen eine Anfrage nach Art. 21 Abs. 2 DSGVO" in letter.body
    assert letters.NO_ANSWER in letter.body
    assert "{" not in letter.body
    replied = letters.admonition_letter(
        snapshot.templates,
        acxiom,
        IDENTITY,
        kind="erasure",
        reference="2026-ABCDEFGH",
        sent=TODAY,
        replied=True,
        today=date(2027, 1, 8),
    )
    assert letters.NO_FINAL_ANSWER in replied.body


def test_complaint_draft(snapshot: Snapshot) -> None:
    letter = letters.complaint_draft(
        snapshot.templates,
        _broker(snapshot, "acxiom"),
        IDENTITY,
        kind="erasure",
        reference="2026-ABCDEFGH",
        sent=TODAY,
        admonished=date(2027, 1, 8),
        admonition_deadline=date(2027, 1, 22),
        today=date(2027, 1, 25),
    )
    assert letter.to is None
    assert letter.subject == "Beschwerde nach Art. 77 DSGVO gegen Acxiom Deutschland GmbH"
    assert "Acxiom Deutschland GmbH\n" in letter.body
    assert "Am 08.01.2027 habe ich ihn gemahnt und eine Frist bis zum 22.01.2027" in letter.body
    assert f"per E-Mail unter {EMAIL}" in letter.body
    assert "{" not in letter.body
    assert "[optional" not in letter.body


def test_to_message_headers(snapshot: Snapshot) -> None:
    letter = letters.request_letter(
        snapshot.templates,
        _broker(snapshot, "acxiom"),
        IDENTITY,
        kind="erasure",
        reference="2026-ABCDEFGH",
        today=TODAY,
    )
    now = datetime(2026, 12, 7, 9, 0, tzinfo=UTC)
    message = letters.to_message(letter, IDENTITY, "sender@example.org", now)
    assert message["To"] == "datenschutz@acxiom.com"
    assert message["From"] == f"{NAME} <sender@example.org>"
    assert "2026-ABCDEFGH" in message["Message-ID"]
    assert message["Message-ID"].endswith("@example.org>")
    assert message.get_content().startswith("Mein Zeichen: 2026-ABCDEFGH")


def test_placeholder_identity_in_dry_run() -> None:
    cfg = config.from_mapping({"mode": "dry_run"})
    assert cfg.identity.placeholder
    assert cfg.identity.name == config.PLACEHOLDER_NAME
