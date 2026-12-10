from __future__ import annotations

import re
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path

from broker_requests import config, directory, letters
from broker_requests.config import Identity
from broker_requests.directory import (
    PACK_ADDRESS_BROKERS,
    PACK_CREDIT_AGENCIES,
    PACK_MARKETING_TRADERS,
    PACK_MORE_ADDRESS_BROKERS,
    PACK_MORE_CREDIT_AGENCIES,
    Broker,
    Element,
    Snapshot,
)
from conftest import ADDRESS, CHILD_NAME, EMAIL, NAME, OLD_ADDRESS, broker

TODAY = date(2026, 12, 7)
IDENTITY = Identity(NAME, EMAIL, ADDRESS, (OLD_ADDRESS,), date(1970, 1, 1))
NO_HISTORY = Identity(NAME, EMAIL, ADDRESS)
# Represented persons (invented): a minor, and an adult who gave a power of attorney.
CHILD = Identity(
    CHILD_NAME,
    EMAIL,
    ADDRESS,
    birth_date=date(2015, 5, 5),
    key="kind1",
    representation="guardian",
    representative=NAME,
)
GRANTOR = replace(CHILD, key="erika", birth_date=date(1950, 2, 2), representation="attorney")
DOCS = Path(__file__).resolve().parents[1] / "DOCS.md"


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


# writing for someone else ----------------------------------------------------------


def _three_letters(snapshot: Snapshot, identity: Identity) -> list[letters.Letter]:
    """Request, admonition and complaint draft: all carry the representation paragraph."""
    target = _broker(snapshot, "acxiom")
    return [
        letters.request_letter(
            snapshot.templates, target, identity, kind="erasure", reference="2026-ABCDEFGH",
            today=TODAY,
        ),
        letters.admonition_letter(
            snapshot.templates, target, identity, kind="erasure", reference="2026-ABCDEFGH",
            sent=TODAY, replied=False, today=date(2027, 1, 8),
        ),
        letters.complaint_draft(
            snapshot.templates, target, identity, kind="erasure", reference="2026-ABCDEFGH",
            sent=TODAY, admonished=date(2027, 1, 8), admonition_deadline=date(2027, 1, 22),
            today=date(2027, 1, 25),
        ),
    ]  # fmt: skip


def test_guardian_paragraph_fits_every_letter(snapshot: Snapshot) -> None:
    paragraph = (
        "Guten Tag,\n\ndieses Schreiben richte ich als Elternteil und gesetzliche Vertretung "
        "im Namen von Erika Mustermann an Sie. Einen Nachweis der Vertretung reiche ich auf "
        "Anfrage nach. Angaben in der ersten Person beziehen sich im Folgenden auf "
        "Erika Mustermann.\n\n"
    )
    request, admonition, complaint = _three_letters(snapshot, CHILD)
    for letter in (request, admonition, complaint):
        assert paragraph in letter.body, letter.kind
        assert letter.body.endswith(
            "Mit freundlichen Grüßen\nMax Mustermann\n"
            "(gesetzliche Vertretung von Erika Mustermann)\n"
        ), letter.kind
        assert "Vertreter" not in letter.body, letter.kind  # not masculine only
        assert "Anfrage stelle ich" not in letter.body, letter.kind
        assert "„ich“" not in letter.body, letter.kind
    assert f"{paragraph}Ich stelle hiermit Antrag" in request.body  # capitalized after it
    assert f"{paragraph}Am 07.12.2026 hatte ich" in admonition.body
    assert f"{paragraph}Hiermit möchte ich Beschwerde" in complaint.body


def test_attorney_paragraph_fits_every_letter(snapshot: Snapshot) -> None:
    paragraph = (
        "Guten Tag,\n\ndieses Schreiben richte ich mit Vollmacht im Namen von Erika Mustermann "
        "an Sie. Die Vollmacht reiche ich auf Anfrage nach. Angaben in der ersten Person "
        "beziehen sich im Folgenden auf Erika Mustermann.\n\n"
    )
    for letter in _three_letters(snapshot, GRANTOR):
        assert paragraph in letter.body, letter.kind
        assert letter.body.endswith(
            "Mit freundlichen Grüßen\nMax Mustermann\n(mit Vollmacht für Erika Mustermann)\n"
        ), letter.kind


def test_own_letters_have_no_representation(snapshot: Snapshot) -> None:
    for letter in _three_letters(snapshot, IDENTITY):
        assert "im Namen von" not in letter.body, letter.kind
        assert "ersten Person" not in letter.body, letter.kind
        assert letter.body.endswith(f"Mit freundlichen Grüßen\n{NAME}\n"), letter.kind


def test_signature() -> None:
    assert letters.signature(IDENTITY) == NAME
    assert letters.signature(CHILD) == (
        "Max Mustermann\n(gesetzliche Vertretung von Erika Mustermann)"
    )
    assert letters.signature(GRANTOR) == "Max Mustermann\n(mit Vollmacht für Erika Mustermann)"


def test_represent_without_greeting_capitalizes_the_paragraph() -> None:
    text = letters.represent("Hiermit …", CHILD)
    assert text.startswith("Dieses Schreiben richte ich als Elternteil")
    assert text.endswith("\n\nHiermit …")


def test_power_of_attorney_names_who_grants_and_who_gets_it() -> None:
    assert letters.power_of_attorney(GRANTOR) == (
        "Vollmacht\n\n"
        "Ich, Erika Mustermann,\n"
        "geboren am 02.02.1950,\n"
        f"wohnhaft {ADDRESS},\n\n"
        "bevollmächtige hiermit\n\n"
        "Max Mustermann,\n"
        "wohnhaft ______________________________,\n\n"
        "mich gegenüber Unternehmen und Behörden in Angelegenheiten nach der\n"
        "Datenschutz-Grundverordnung (DSGVO) zu vertreten.\n\n"
        "Die bevollmächtigte Person darf in meinem Namen insbesondere Auskunft\n"
        "(Art. 15 DSGVO) und Löschung (Art. 17 DSGVO) verlangen, Widerspruch gegen\n"
        "Werbung (Art. 21 DSGVO) einlegen, Antworten und Auskünfte entgegennehmen,\n"
        "Mahnungen schreiben und Beschwerden bei einer Aufsichtsbehörde\n"
        "(Art. 77 DSGVO) einreichen.\n\n"
        "Die Vollmacht gilt bis auf Widerruf.\n\n\n"
        "Ort, Datum: ______________________________\n\n\n"
        "Unterschrift von Erika Mustermann: ______________________________\n"
    )


def test_power_of_attorney_leaves_unknown_details_blank() -> None:
    text = letters.power_of_attorney(replace(GRANTOR, birth_date=None, representative=""))
    assert "geboren am ______________________________,\n" in text
    assert "bevollmächtige hiermit\n\n______________________________,\nwohnhaft ___" in text


def test_docs_show_the_same_power_of_attorney() -> None:
    blank = replace(
        GRANTOR,
        name="<Vorname Nachname>",
        address="<Anschrift>",
        birth_date=date(1999, 9, 9),
        representative="<Name der bevollmächtigten Person>",
    )
    expected = letters.power_of_attorney(blank).replace("09.09.1999", "<TT.MM.JJJJ>")
    section = DOCS.read_text(encoding="utf-8").split("### Writing for someone else", 1)[1]
    shown = section.split("```text\n", 1)[1].split("```", 1)[0]
    assert shown == expected


# previous addresses follow the person's own packs ---------------------------------


def test_previous_addresses_only_for_a_person_who_wants_the_address_traders() -> None:
    both = broker(
        packs=(PACK_ADDRESS_BROKERS, PACK_CREDIT_AGENCIES),
        elements=(Element("name", "Name"), Element("address", "Adresse")),
    )
    credit_only = replace(IDENTITY, packs=(PACK_CREDIT_AGENCIES,))
    data, _ = letters.id_data(both, credit_only)
    assert OLD_ADDRESS not in data
    assert data == f"Name: {NAME}\nAdresse: {ADDRESS}\n"
    for packs in ((PACK_ADDRESS_BROKERS,), (PACK_ADDRESS_BROKERS, PACK_CREDIT_AGENCIES)):
        data, _ = letters.id_data(both, replace(IDENTITY, packs=packs))
        assert f"Frühere Adressen: {OLD_ADDRESS}" in data, packs


def test_previous_addresses_where_the_record_asks_regardless_of_packs(
    snapshot: Snapshot,
) -> None:
    credit_only = replace(IDENTITY, packs=(PACK_CREDIT_AGENCIES,))
    data, _ = letters.id_data(_broker(snapshot, "infoscore"), credit_only)
    assert f"Vorherige Adresse: {OLD_ADDRESS}" in data
    data, _ = letters.id_data(_broker(snapshot, "crifbuergel"), credit_only)
    assert OLD_ADDRESS not in data
    data, _ = letters.id_data(_broker(snapshot, "crifbuergel"), IDENTITY)
    assert f"Frühere Adressen: {OLD_ADDRESS}" in data


def test_custom_brokers_still_get_previous_addresses() -> None:
    own = broker(source="custom", requests=("access",), elements=(Element("name", "Name"),))
    for packs in ((PACK_CREDIT_AGENCIES,), ()):
        data, _ = letters.id_data(own, replace(IDENTITY, packs=packs))
        assert f"Frühere Adressen: {OLD_ADDRESS}" in data, packs


# more-address-brokers ---------------------------------------------------------------

MORE = replace(IDENTITY, packs=directory.PACKS)


def test_more_address_brokers_are_traders_for_who_wants_them() -> None:
    listco = broker(
        "listco",
        packs=(PACK_MORE_ADDRESS_BROKERS,),
        elements=(Element("name", "Name"), Element("address", "Adresse")),
    )
    assert letters.plan(listco) == ("erasure", "objection")
    assert letters.plan(listco, MORE.packs) == ("erasure", "objection")
    assert letters.plan(listco, IDENTITY.packs) == ()  # off by default
    data, missing = letters.id_data(listco, MORE)
    assert data == f"Name: {NAME}\nAdresse: {ADDRESS}\nFrühere Adressen: {OLD_ADDRESS}\n"
    assert missing == ()
    data, _ = letters.id_data(listco, IDENTITY)
    assert OLD_ADDRESS not in data


def test_no_previous_addresses_to_traders_that_ask_for_no_address() -> None:
    contacts = broker(
        "contactco",
        packs=(PACK_MORE_ADDRESS_BROKERS,),
        elements=(Element("name", "Name"), Element("email", "E-Mail")),
    )
    data, missing = letters.id_data(contacts, MORE)
    assert data == f"Name: {NAME}\nE-Mail: {EMAIL}\n"
    assert missing == ()


def test_letters_for_every_more_address_broker(snapshot: Snapshot) -> None:
    more = directory.brokers(snapshot, packs=[PACK_MORE_ADDRESS_BROKERS])
    assert len(more) == 26
    for target in more:
        assert letters.plan(target, MORE.packs) == ("erasure", "objection"), target.slug
        for kind in letters.plan(target, MORE.packs):
            letter = letters.request_letter(
                snapshot.templates,
                target,
                MORE,
                kind=kind,
                reference="2026-ABCDEFGH",
                today=TODAY,
            )
            assert letter.to == target.email
            assert letter.missing == (), target.slug
            assert f"Name: {NAME}" in letter.body, target.slug
            assert "1970" not in letter.body, target.slug  # nobody in the pack asks for it
            assert letter.body.count(letters.KEEP_BLOCKLIST) == (kind == "erasure"), target.slug
            assert not re.search(r"[{}\[\]<>]", letter.body), target.slug


# more-credit-agencies ---------------------------------------------------------------


def test_more_credit_agencies_get_access_only() -> None:
    scoreco = broker("scoreco", packs=(PACK_MORE_CREDIT_AGENCIES,))
    assert letters.plan(scoreco) == ("access",)
    assert letters.plan(scoreco, MORE.packs) == ("access",)
    assert letters.plan(scoreco, IDENTITY.packs) == ()  # off by default
    both = broker("bothco", packs=(PACK_MORE_ADDRESS_BROKERS, PACK_MORE_CREDIT_AGENCIES))
    assert letters.plan(both) == ("access", "objection")  # no erasure at a credit agency
    data, _ = letters.id_data(scoreco, MORE)
    assert OLD_ADDRESS not in data  # previous addresses only go to address traders


def test_letters_for_every_more_credit_agency(snapshot: Snapshot) -> None:
    more = directory.brokers(snapshot, packs=[PACK_MORE_CREDIT_AGENCIES])
    assert len(more) == 4
    for target in more:
        assert letters.plan(target, MORE.packs) == ("access",), target.slug
        letter = letters.request_letter(
            snapshot.templates,
            target,
            MORE,
            kind="access",
            reference="2026-ABCDEFGH",
            today=TODAY,
        )
        assert letter.to == target.email
        assert letter.missing == (), target.slug
        assert f"Name: {NAME}" in letter.body, target.slug
        assert f"Adresse: {ADDRESS}" in letter.body, target.slug
        assert not re.search(r"[{}\[\]<>]", letter.body), target.slug


def test_demda_gets_birth_date_and_previous_addresses(snapshot: Snapshot) -> None:
    demda = next(
        b
        for b in directory.brokers(snapshot, packs=[PACK_MORE_CREDIT_AGENCIES])
        if b.slug == "demda"
    )
    data, missing = letters.id_data(demda, MORE)
    assert data == (
        f"Name: {NAME}\nGeburtsdatum: 01.01.1970\nAdresse: {ADDRESS}\n"
        f"Frühere Adressen (letzte fünf Jahre): {OLD_ADDRESS}\n"
    )
    assert missing == ()
    data, missing = letters.id_data(demda, replace(MORE, birth_date=None, previous_addresses=()))
    assert data == f"Name: {NAME}\nAdresse: {ADDRESS}\n"
    assert missing == ("Geburtsdatum",)  # the preview says DEMDA may ask back


def test_every_company_asking_for_an_address_gets_the_current_one(snapshot: Snapshot) -> None:
    for target in directory.brokers(snapshot, packs=directory.PACKS):
        if not any(e.type == "address" for e in target.elements):
            continue
        data, _ = letters.id_data(target, MORE)
        assert f": {ADDRESS}\n" in data, target.slug


def test_an_optional_only_address_element_is_the_current_address() -> None:
    target = broker(
        "billco",
        packs=(PACK_MORE_CREDIT_AGENCIES,),
        elements=(Element("name", "Name"), Element("address", "Adresse", optional=True)),
    )
    data, missing = letters.id_data(target, MORE)
    assert data == f"Name: {NAME}\nAdresse: {ADDRESS}\n"
    assert missing == ()


# marketing-traders ---------------------------------------------------------------

POSTAL_TRADERS = {
    "digital-dialog-lab",
    "geminidirect",
    "hcc-gmbh",
    "inside-lead",
    "liveramp-de",
    "performance-profis-de",
    "rohner-direktpartner",
    "supreme-me",
    "zarenga",
}


def test_letters_for_every_marketing_trader(snapshot: Snapshot) -> None:
    traders = directory.brokers(snapshot, packs=[PACK_MARKETING_TRADERS])
    assert len(traders) == 22
    for target in traders:
        assert letters.plan(target, MORE.packs) == ("erasure", "objection"), target.slug
        assert letters.plan(target, IDENTITY.packs) == (), target.slug  # off by default
        for kind in ("erasure", "objection"):
            letter = letters.request_letter(
                snapshot.templates, target, MORE, kind=kind, reference="2026-ABCDEFGH", today=TODAY
            )
            assert letter.to == target.email
            assert letter.missing == (), target.slug
            assert f"Name: {NAME}\nE-Mail: {EMAIL}\n" in letter.body, target.slug
            postal = target.slug in POSTAL_TRADERS
            assert (f"Adresse: {ADDRESS}" in letter.body) == postal, target.slug
            assert (OLD_ADDRESS in letter.body) == postal, target.slug
            assert "1970" not in letter.body, target.slug
            assert letter.body.count(letters.KEEP_BLOCKLIST) == (kind == "erasure"), target.slug
            assert not re.search(r"[{}\[\]<>]", letter.body), target.slug


def test_blocklist_exception_for_every_address_trader(snapshot: Snapshot) -> None:
    traders = directory.brokers(snapshot, packs=[directory.PACK_ADDRESS_BROKERS])
    for target in traders:
        for kind in letters.plan(target, IDENTITY.packs):
            letter = letters.request_letter(
                snapshot.templates,
                target,
                IDENTITY,
                kind=kind,
                reference="2026-ABCDEFGH",
                today=TODAY,
            )
            assert letter.body.count(letters.KEEP_BLOCKLIST) == (kind == "erasure"), target.slug
    acxiom = next(b for b in traders if b.slug == "acxiom")
    letter = letters.request_letter(
        snapshot.templates, acxiom, IDENTITY, kind="erasure", reference="2026-ABCDEFGH", today=TODAY
    )
    assert f"{letters.ERASE_ALL} {letters.KEEP_BLOCKLIST}" in letter.body
    erasure = letters.keep_blocklist(
        snapshot.templates["erasure-default"].replace("[erase_all>", "")
    )
    assert f"{letters.ERASE_ALL} {letters.KEEP_BLOCKLIST}" in erasure


def test_blocklist_exception_without_the_usual_sentence() -> None:
    text = "Guten Tag,\n\nich beantrage die Löschung.\n\nMit freundlichen Grüßen\n"
    assert letters.keep_blocklist(text) == (
        "Guten Tag,\n\nich beantrage die Löschung.\n\n"
        f"{letters.KEEP_BLOCKLIST}\n\nMit freundlichen Grüßen\n"
    )


def test_no_blocklist_exception_for_a_person_without_the_list(snapshot: Snapshot) -> None:
    listco = broker(
        "listco",
        packs=(PACK_MARKETING_TRADERS,),
        elements=(Element("name", "Name"), Element("address", "Adresse")),
    )
    for person, expected in ((IDENTITY, False), (MORE, True)):
        letter = letters.request_letter(
            snapshot.templates,
            listco,
            person,
            kind="erasure",
            reference="2026-ABCDEFGH",
            today=TODAY,
        )
        assert (letters.KEEP_BLOCKLIST in letter.body) == expected


def test_no_blocklist_exception_for_custom_brokers(snapshot: Snapshot) -> None:
    own = broker(source="custom", requests=("erasure",), elements=(Element("name", "Name"),))
    letter = letters.request_letter(
        snapshot.templates, own, MORE, kind="erasure", reference="2026-ABCDEFGH", today=TODAY
    )
    assert letters.ERASE_ALL in letter.body
    assert letters.KEEP_BLOCKLIST not in letter.body


# other e-mail addresses -----------------------------------------------------------

WORK = "max@firma.example"
WITH_WORK = replace(IDENTITY, other_emails=(WORK,), packs=directory.PACKS)


def test_other_emails_next_to_the_e_mail_the_record_asks_for() -> None:
    contacts = broker(
        "contactco",
        packs=(PACK_MARKETING_TRADERS,),
        elements=(Element("name", "Name"), Element("email", "E-Mail")),
    )
    data, _ = letters.id_data(contacts, WITH_WORK)
    assert data == f"Name: {NAME}\nE-Mail: {EMAIL}\nWeitere E-Mail-Adressen: {WORK}\n"


def test_other_emails_to_traders_custom_brokers_not_credit_agencies() -> None:
    elements = (Element("name", "Name"), Element("address", "Adresse"))
    trader = broker("listco", packs=(PACK_MARKETING_TRADERS,), elements=elements)
    data, _ = letters.id_data(trader, WITH_WORK)
    assert data.endswith(f"Weitere E-Mail-Adressen: {WORK}\n")
    data, _ = letters.id_data(trader, replace(WITH_WORK, packs=(PACK_CREDIT_AGENCIES,)))
    assert WORK not in data  # the person did not ask for that pack
    own = broker(source="custom", requests=("access",), elements=(Element("name", "Name"),))
    data, _ = letters.id_data(own, WITH_WORK)
    assert f"Weitere E-Mail-Adressen: {WORK}" in data
    agency = broker("scoreco", packs=(PACK_CREDIT_AGENCIES,), elements=elements)
    data, _ = letters.id_data(agency, WITH_WORK)
    assert WORK not in data


def test_no_other_emails_line_without_other_emails() -> None:
    trader = broker("listco", packs=(PACK_MARKETING_TRADERS,), elements=(Element("name", "Name"),))
    data, _ = letters.id_data(trader, replace(IDENTITY, packs=directory.PACKS))
    assert "Weitere E-Mail-Adressen" not in data
