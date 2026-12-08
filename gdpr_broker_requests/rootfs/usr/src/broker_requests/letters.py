"""Which requests go to which broker, and the German letters for them.

Subjects follow Datenanfragen.de; every subject and body carries the
reference ("Mein Zeichen") that replies are matched by.
"""

from __future__ import annotations

import hashlib
import re
import secrets
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from email.message import EmailMessage
from email.utils import format_datetime, formataddr, make_msgid

from . import template
from .config import Identity
from .directory import ACCESS_PACKS, TRADER_PACKS, Broker

KIND_TEMPLATES = {
    "erasure": "erasure-default",
    "objection": "objection-default",
    "access": "access-default",
}
KIND_ARTICLES = {"erasure": "17", "objection": "21 Abs. 2", "access": "15"}
KIND_SUBJECTS = {
    "erasure": "Antrag auf Löschung personenbezogener Daten gemäß Art. 17 DSGVO",
    "objection": "Werbewiderspruch gemäß Art. 21 Abs. 2 DSGVO",
    "access": "Anfrage bzgl. Auskunft gemäß Art. 15 DSGVO",
}
KIND_LABELS = {"erasure": "Erasure", "objection": "Objection", "access": "Access"}
ADMONITION_SUBJECT = "Mahnung: Anfrage nach Art. {article} DSGVO"
COMPLAINT_SUBJECT = "Beschwerde nach Art. 77 DSGVO gegen {recipient}"
NO_ANSWER = (
    "Leider erhielt ich bisher keine Antwort von Ihnen. Damit ist die Frist von einem Monat "
    "nach Art. 12 Abs. 3 S. 1 DSGVO überschritten."
)
NO_FINAL_ANSWER = (
    "Bis heute haben Sie meine Anfrage nicht abschließend beantwortet. Damit ist die Frist "
    "von einem Monat nach Art. 12 Abs. 3 S. 1 DSGVO überschritten."
)
PREVIOUS_ADDRESSES_LABEL = "Frühere Adressen"
OTHER_EMAILS_LABEL = "Weitere E-Mail-Adressen"
# The erasure template's request to erase everything, and what may stay.
ERASE_ALL = (
    "Bitte löschen Sie sämtliche mich betreffenden personenbezogenen Daten "
    "nach der Definition des Art. 4 Nr. 1 DSGVO."
)
KEEP_BLOCKLIST = (
    "Ausgenommen ist ein Eintrag in Ihrer Werbesperrliste, beschränkt auf die dafür "
    "nötigen Angaben, damit meine Daten nicht erneut in Ihren Bestand aufgenommen werden."
)
# For a person someone else writes for: after "Guten Tag," and under the signature.
# The same paragraph goes into requests, admonitions and complaint drafts.
FIRST_PERSON = "Angaben in der ersten Person beziehen sich im Folgenden auf {name}."
REPRESENTATION_TEXT = {
    "guardian": (
        "dieses Schreiben richte ich als Elternteil und gesetzliche Vertretung im Namen von "
        "{name} an Sie. Einen Nachweis der Vertretung reiche ich auf Anfrage nach. " + FIRST_PERSON
    ),
    "attorney": (
        "dieses Schreiben richte ich mit Vollmacht im Namen von {name} an Sie. Die Vollmacht "
        "reiche ich auf Anfrage nach. " + FIRST_PERSON
    ),
}
SIGNATURE_ROLE = {
    "guardian": "gesetzliche Vertretung von {name}",
    "attorney": "mit Vollmacht für {name}",
}
BLANK = "______________________________"
GREETING = "Guten Tag,\n\n"

REFERENCE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
REFERENCE_RE = re.compile(r"\b20\d\d-[A-HJ-NP-Z2-9]{8}\b")


@dataclass(frozen=True)
class Letter:
    kind: str
    to: str | None
    subject: str
    body: str
    reference: str
    missing: tuple[str, ...] = ()


def plan(broker: Broker, packs: tuple[str, ...] | None = None) -> tuple[str, ...]:
    """Requests for one broker (for a person who wants ``packs``; None: all).

    Address traders (both address packs and the marketing traders) get an
    erasure request and an objection to direct marketing. Credit agencies (both credit packs) get an
    access request only: valid credit entries cannot be erased. A broker in
    both kinds of pack gets access and the objection.
    """
    if broker.source == "custom":
        return broker.requests
    member = [p for p in broker.packs if packs is None or p in packs]
    kinds: list[str] = []
    access = any(pack in member for pack in ACCESS_PACKS)
    if access:
        kinds.append("access")
    if any(pack in member for pack in TRADER_PACKS):
        if not access:
            kinds.append("erasure")
        kinds.append("objection")
    return tuple(kinds)


def new_reference(today: date) -> str:
    return f"{today.year}-" + "".join(secrets.choice(REFERENCE_ALPHABET) for _ in range(8))


def german_date(day: date) -> str:
    return day.strftime("%d.%m.%Y")


def id_data(broker: Broker, identity: Identity) -> tuple[str, tuple[str, ...]]:
    """The identification block, limited to what the broker's record asks for.

    Previous addresses go to companies whose record asks for them, to custom
    brokers, and to address traders that ask for the address if the person
    wants that pack (so not to a credit agency that also trades addresses, for
    a person who only asked the credit agencies, nor to a contact-data broker
    that only asks for name and e-mail). The birth date only goes where the
    record asks for it. The first address element is the current address,
    also where the record marks it optional; later ones get the previous
    addresses. Other e-mail addresses of the person go next to the e-mail the
    record asks for, else to traders the person wants and to custom brokers,
    never to a credit agency that does not ask for an e-mail.
    """
    lines: list[str] = []
    missing: list[str] = []
    had_address = had_previous = had_other = False
    for element in broker.elements:
        desc = element.desc or element.type
        if element.type == "name":
            lines.append(f"{desc}: {identity.name}")
        elif element.type == "address" and not had_address:
            lines.append(f"{desc}: {identity.address}")
            had_address = True
        elif element.type == "address":
            if identity.previous_addresses:
                lines.append(f"{desc}: " + "; ".join(identity.previous_addresses))
                had_previous = True
        elif element.type == "birthdate":
            if identity.birth_date is not None:
                lines.append(f"{desc}: {german_date(identity.birth_date)}")
            elif not element.optional:
                missing.append(desc)
        elif element.type == "email":
            lines.append(f"{desc}: {identity.email}")
            if identity.other_emails and not had_other:
                lines.append(f"{OTHER_EMAILS_LABEL}: " + "; ".join(identity.other_emails))
                had_other = True
        elif not element.optional:
            missing.append(desc)
    wants_trader = any(pack in broker.packs and pack in identity.packs for pack in TRADER_PACKS)
    trader = had_address and wants_trader
    if (trader or broker.source == "custom") and identity.previous_addresses and not had_previous:
        lines.append(f"{PREVIOUS_ADDRESSES_LABEL}: " + "; ".join(identity.previous_addresses))
    if (wants_trader or broker.source == "custom") and identity.other_emails and not had_other:
        lines.append(f"{OTHER_EMAILS_LABEL}: " + "; ".join(identity.other_emails))
    return "\n".join(lines) + ("\n" if lines else ""), tuple(missing)


def signature(identity: Identity) -> str:
    """The name under the letter; for a represented person, who signs and for whom."""
    if not identity.represented:
        return identity.name
    role = SIGNATURE_ROLE[identity.representation].format(name=identity.name)
    return f"{identity.representative}\n({role})"


def represent(text: str, identity: Identity) -> str:
    """Say right after the greeting who writes in whose name."""
    if not identity.represented:
        return text
    paragraph = REPRESENTATION_TEXT[identity.representation].format(name=identity.name)
    head, greeting, rest = text.partition(GREETING)
    if not greeting:
        return f"{paragraph[:1].upper()}{paragraph[1:]}\n\n{text}"
    return f"{head}{greeting}{paragraph}\n\n{rest[:1].upper()}{rest[1:]}"


def power_of_attorney(identity: Identity) -> str:
    """A Vollmacht for a represented adult, to print and sign (companies may ask for it).

    The person grants it to their ``representative``, whose own address the app
    does not know: that line stays blank, like any other unknown detail.
    """
    born = german_date(identity.birth_date) if identity.birth_date else BLANK
    return (
        "Vollmacht\n\n"
        f"Ich, {identity.name},\n"
        f"geboren am {born},\n"
        f"wohnhaft {identity.address or BLANK},\n\n"
        "bevollmächtige hiermit\n\n"
        f"{identity.representative or BLANK},\n"
        f"wohnhaft {BLANK},\n\n"
        "mich gegenüber Unternehmen und Behörden in Angelegenheiten nach der\n"
        "Datenschutz-Grundverordnung (DSGVO) zu vertreten.\n\n"
        "Die bevollmächtigte Person darf in meinem Namen insbesondere Auskunft\n"
        "(Art. 15 DSGVO) und Löschung (Art. 17 DSGVO) verlangen, Widerspruch gegen\n"
        "Werbung (Art. 21 DSGVO) einlegen, Antworten und Auskünfte entgegennehmen,\n"
        "Mahnungen schreiben und Beschwerden bei einer Aufsichtsbehörde\n"
        "(Art. 77 DSGVO) einreichen.\n\n"
        "Die Vollmacht gilt bis auf Widerruf.\n\n\n"
        f"Ort, Datum: {BLANK}\n\n\n"
        f"Unterschrift von {identity.name}: {BLANK}\n"
    )


def _frame(reference: str, today: date, text: str, identity: Identity) -> str:
    return (
        f"Mein Zeichen: {reference}\nDatum: {german_date(today)}\n\n"
        f"{represent(text, identity)}{signature(identity)}\n"
    )


def _wanted_in(broker: Broker, identity: Identity, packs: tuple[str, ...]) -> bool:
    """Whether the broker is in one of ``packs`` that the person wants."""
    return any(pack in broker.packs and pack in identity.packs for pack in packs)


def keep_blocklist(text: str) -> str:
    """The erasure text with the blocklist exception after the erasure request.

    Without it a trader deletes the person everywhere, its blocklist included,
    and may buy the address again later.
    """
    if ERASE_ALL in text:
        return text.replace(ERASE_ALL, f"{ERASE_ALL} {KEEP_BLOCKLIST}", 1)
    head, sep, rest = text.partition("\n\n")  # after the greeting
    first, sep2, tail = rest.partition("\n\n")  # after the first paragraph
    return f"{head}{sep}{first}{sep2 or sep}{KEEP_BLOCKLIST}\n\n{tail}"


def request_letter(
    templates: Mapping[str, str],
    broker: Broker,
    identity: Identity,
    *,
    kind: str,
    reference: str,
    today: date,
) -> Letter:
    data, missing = id_data(broker, identity)
    flags = {
        "erase_all": True,
        "erase_some": False,
        "include_objection": False,
        "data_portability": False,
        "runs": bool(broker.runs),
        "has_fields": bool(data),
    }
    variables = {"id_data": data, "runs_list": ", ".join(broker.runs)}
    text = template.render(templates[KIND_TEMPLATES[kind]], flags, variables)
    if kind == "erasure" and _wanted_in(broker, identity, TRADER_PACKS):
        text = keep_blocklist(text)
    return Letter(
        kind=kind,
        to=broker.email,
        subject=f"{KIND_SUBJECTS[kind]} (Mein Zeichen: {reference})",
        body=_frame(reference, today, text, identity),
        reference=reference,
        missing=missing,
    )


def admonition_letter(
    templates: Mapping[str, str],
    broker: Broker,
    identity: Identity,
    *,
    kind: str,
    reference: str,
    sent: date,
    replied: bool,
    today: date,
) -> Letter:
    article = KIND_ARTICLES[kind]
    text = template.render(
        templates["admonition"],
        variables={"request_date": german_date(sent), "request_article": article},
        free_text={"Beschreibung des Problems": NO_FINAL_ANSWER if replied else NO_ANSWER},
    )
    return Letter(
        kind="admonition",
        to=broker.email,
        subject=f"{ADMONITION_SUBJECT.format(article=article)} (Mein Zeichen: {reference})",
        body=_frame(reference, today, text, identity),
        reference=reference,
    )


# "Send details": what a company may ask for to identify the person (Art. 12(6)
# GDPR), in the order of the mail. Each goes out only when you tick it.
DETAIL_LABELS = {
    "birth_date": "Geburtsdatum",
    "address": "Anschrift",
    "previous_addresses": "Frühere Anschriften",
    "other_emails": "Weitere E-Mail-Adressen",
    "phone": "Telefonnummer",
}
DETAILS_INTRO = "wie erbeten, reiche ich zur Identifikation folgende Angaben nach:"
DETAILS_TEXT_MAX = 2000


def detail_values(identity: Identity) -> dict[str, str]:
    """The person's value for each detail ("" where the options have none)."""
    return {
        "birth_date": german_date(identity.birth_date) if identity.birth_date else "",
        "address": identity.address,
        "previous_addresses": "; ".join(identity.previous_addresses),
        "other_emails": ", ".join(identity.other_emails),
        "phone": identity.phone,
    }


def reply_subject(subject: str | None, reference: str) -> str:
    """The answer's subject: Re: and the company's subject, plus the reference."""
    base = " ".join((subject or "").split())
    if not re.match(r"(?i)^(re|aw|antw|wg|fwd?)\s*:", base):
        base = f"Re: {base}" if base else "Re:"
    if reference not in base:
        base = f"{base} (Mein Zeichen: {reference})"
    return base


def details_letter(
    identity: Identity,
    *,
    to: str,
    subject: str,
    reference: str,
    details: Iterable[str],
    text: str,
    today: date,
) -> Letter:
    """A short answer to a company's question: only the chosen details of this
    person and your own words, no request text."""
    values = detail_values(identity)
    chosen = [d for d in DETAIL_LABELS if d in set(details)]
    lines = [f"{DETAIL_LABELS[d]}: {values[d]}" for d in chosen]
    parts = [DETAILS_INTRO]
    if lines:
        parts.append("\n".join(lines))
    if text.strip():
        parts.append(text.strip())
    body = GREETING + "\n\n".join(parts) + "\n\nMit freundlichen Grüßen\n"
    return Letter(
        kind="details",
        to=to,
        subject=subject,
        body=_frame(reference, today, body, identity),
        reference=reference,
    )


def digest(letter: Letter, *context: str) -> str:
    """A check that the mail you looked at is the one that goes out (``context``:
    what else it depends on, such as the mail it answers)."""
    text = "\n".join([letter.to or "", letter.subject, letter.body, *context])
    return hashlib.sha256(text.encode()).hexdigest()[:32]


def complaint_draft(
    templates: Mapping[str, str],
    broker: Broker,
    identity: Identity,
    *,
    kind: str,
    reference: str,
    sent: date,
    admonished: date | None,
    admonition_deadline: date | None,
    today: date,
) -> Letter:
    """Complaint to a supervisory authority. Only a draft: the app never sends it."""
    article = KIND_ARTICLES[kind]
    recipient = broker.name
    if broker.postal_address:
        recipient += "\n" + broker.postal_address
    if broker.email:
        recipient += f"\nE-Mail: {broker.email}"
    story = (
        f"Der Verantwortliche hat meine Anfrage vom {german_date(sent)} (Mein Zeichen: "
        f"{reference}) nicht innerhalb der Frist nach Art. 12 Abs. 3 DSGVO beantwortet."
    )
    if admonished is not None:
        story += f" Am {german_date(admonished)} habe ich ihn gemahnt"
        if admonition_deadline is not None:
            story += f" und eine Frist bis zum {german_date(admonition_deadline)} gesetzt"
        story += ", ohne dass er meine Anfrage erfüllt hat."
    story += " Die Anfrage und die weitere Korrespondenz füge ich bei"
    text = template.render(
        templates["complaint"],
        variables={
            "request_date": german_date(sent),
            "request_article": article,
            "request_recipient_address": recipient,
        },
        free_text={
            "Beschreibung der Verstöße": story,
            "Angabe von Kontaktmöglichkeit": f"per E-Mail unter {identity.email}",
        },
    )
    return Letter(
        kind="complaint",
        to=None,
        subject=COMPLAINT_SUBJECT.format(recipient=broker.name),
        body=_frame(reference, today, text, identity),
        reference=reference,
    )


def to_message(
    letter: Letter, identity: Identity, from_address: str, now: datetime
) -> EmailMessage:
    if not letter.to:
        raise ValueError("letter has no recipient")
    domain = from_address.rsplit("@", 1)[-1]
    message = EmailMessage()
    message["From"] = formataddr((identity.sender, from_address))
    if identity.reply_to and identity.reply_to.lower() != from_address.lower():
        message["Reply-To"] = identity.reply_to
    message["To"] = letter.to
    message["Subject"] = letter.subject
    message["Date"] = format_datetime(now)
    message["Message-ID"] = make_msgid(idstring=letter.reference, domain=domain)
    message.set_content(letter.body, charset="utf-8")
    return message
