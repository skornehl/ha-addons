from __future__ import annotations

import pytest

from broker_requests import replies
from broker_requests.mailbox import IncomingMail
from broker_requests.store import Request

REF = "2026-ABCDEFGH"


def mail(text: str = "", **kw) -> IncomingMail:  # type: ignore[no-untyped-def]
    return IncomingMail(
        uid=1,
        subject=kw.pop("subject", f"AW: Antrag (Mein Zeichen: {REF})"),
        sender=kw.pop("sender", "datenschutz@acxiom.com"),
        text=text,
        **kw,
    )


@pytest.mark.parametrize(
    ("text", "kind", "status"),
    [
        ("Ihre personenbezogenen Daten wurden gelöscht.", "erasure", "done"),
        ("Die Löschung ist erfolgt.", "erasure", "done"),
        ("Wir haben eine Werbesperre für Ihre Anschrift eingerichtet.", "objection", "done"),
        ("Ihr Widerspruch wurde vermerkt.", "objection", "done"),
        ("Zu Ihrer Person sind bei uns keine Daten gespeichert.", "erasure", "done"),
        ("Es liegen uns keine personenbezogenen Daten zu Ihrer Person vor.", "access", "done"),
        ("Anbei erhalten Sie die Auskunft.", "access", "done"),
        ("Bitte senden Sie uns eine Kopie Ihres Personalausweises.", "erasure", "action_needed"),
        ("Zur Prüfung benötigen wir noch Ihr Geburtsdatum.", "access", "action_needed"),
        ("Bitte nutzen Sie unser Formular.", "access", "action_needed"),
        ("Wir haben Ihre Anfrage erhalten und bearbeiten sie.", "erasure", "reply_received"),
        ("Danke für Ihre Nachricht.", "erasure", "reply_received"),
        # ID requests beat "deleted" wording
        ("Nach Prüfung Ihres Ausweises werden Ihre Daten gelöscht.", "erasure", "action_needed"),
        # a footer or the broker sending by post is not a request to you
        (
            "Ihre Daten wurden gelöscht.\n\nDieses Schreiben wurde maschinell erstellt und ist "
            "ohne Unterschrift gültig.",
            "erasure",
            "done",
        ),
        ("Die Datenkopie senden wir Ihnen postalisch zu.", "access", "reply_received"),
        ("Bitte senden Sie uns Ihre Anfrage unterschrieben zurück.", "erasure", "action_needed"),
        ("Bitte richten Sie Ihre Anfrage auf dem Postweg an uns.", "erasure", "action_needed"),
        (
            "Anfragen bearbeiten wir ausschließlich schriftlich per Post.",
            "erasure",
            "action_needed",
        ),
        ("Wir benötigen Ihre eigenhändige Unterschrift.", "erasure", "action_needed"),
        (
            "Bitte wenden Sie sich postalisch an die Datenschutzabteilung.",
            "erasure",
            "action_needed",
        ),
        (
            "Wir bitten Sie, uns Ihre Anfrage auf dem Postweg zukommen zu lassen.",
            "erasure",
            "action_needed",
        ),
        ("Bitte lassen Sie uns den Antrag unterschrieben zukommen.", "erasure", "action_needed"),
        ("Wir benötigen eine Unterschrift.", "erasure", "action_needed"),
        ("Der Antrag ist nur mit Unterschrift gültig.", "erasure", "action_needed"),
        # closing lines do not stop a finished request
        (
            "Ihre Daten wurden gelöscht. Bei Rückfragen richten Sie diese bitte schriftlich "
            "an uns.",
            "erasure",
            "done",
        ),
        (
            "Ihr Widerspruch wurde vermerkt. Rückfragen stellen Sie bitte schriftlich.",
            "objection",
            "done",
        ),
        (
            "Ihre Daten wurden gelöscht. Bei Fragen wenden Sie sich bitte postalisch an uns.",
            "erasure",
            "done",
        ),
        (
            "Auskunftsanfragen beantworten wir aus Datenschutzgründen ausschließlich postalisch.",
            "access",
            "reply_received",
        ),
    ],
)
def test_classify(text: str, kind: str, status: str) -> None:
    assert replies.classify(mail(text), kind).status == status


def test_quoted_letter_does_not_count() -> None:
    text = (
        "Vielen Dank, wir prüfen Ihr Anliegen.\n\n"
        "Am 07.12.2026 schrieb Max Mustermann:\n"
        "> Bitte löschen Sie sämtliche Daten. Ihr Formular ... gelöscht ... Ausweis\n"
    )
    assert replies.classify(mail(text), "erasure").status == "reply_received"


def test_auto_reply_and_bounce() -> None:
    assert replies.classify(mail("gelöscht", auto_submitted=True), "erasure").status == (
        "reply_received"
    )
    bounced = replies.classify(mail("550 user unknown", bounce=True), "erasure")
    assert bounced.status == "action_needed"
    assert "bounced" in bounced.note


def test_attachment_answers_access() -> None:
    answer = mail("Sehr geehrter Herr Mustermann, siehe PDF.", attachments=("auskunft.pdf",))
    assert replies.classify(answer, "access").status == "done"
    assert replies.classify(answer, "erasure").status == "reply_received"


def test_references_in_subject_and_body() -> None:
    found = replies.references_in(mail("Bezug: 2026-ZZZZ2222", subject=f"Re: {REF}"))
    assert found == [REF, "2026-ZZZZ2222"]


@pytest.mark.parametrize(
    ("sender_domain", "broker_domain", "result"),
    [
        ("acxiom.com", "acxiom.com", True),
        ("mail.acxiom.com", "acxiom.com", True),
        ("notacxiom.com", "acxiom.com", False),
        (None, "acxiom.com", False),
    ],
)
def test_domain_matches(sender_domain: str | None, broker_domain: str, result: bool) -> None:
    assert replies.domain_matches(sender_domain, broker_domain) is result


def _request(id_: int, slug: str = "acxiom", reference: str = REF) -> Request:
    return Request(
        id=id_,
        reference=reference,
        broker_slug=slug,
        broker_name=slug,
        kind="erasure",
        recipient=f"datenschutz@{slug}.com",
        cycle=1,
        status="sent",
        status_note=None,
        message_id=f"<{reference}@example.org>",
        sent_at="2026-12-07T09:00:00+00:00",
        sent_on="2026-12-07",
        deadline="2027-01-07",
        reply_at=None,
        reminded_at=None,
        overdue_at=None,
        admonition_text=None,
        admonition_sent_at=None,
        admonition_deadline=None,
        admonition_reminded_at=None,
        closed_at=None,
        updated_at="2026-12-07T09:00:00+00:00",
    )


def test_match_order() -> None:
    by_ref = _request(1)
    by_header = _request(2, reference="2026-HHHHHHHH")
    open_requests = [_request(3, slug="acxiom", reference="2026-OOOOOOOO"), _request(4, "schufa")]

    def run(m: IncomingMail) -> list[int]:
        return [
            r.id
            for r in replies.match(
                m,
                by_reference=lambda ref: by_ref if ref == REF else None,
                by_message_ids=lambda ids: [by_header] if "<h@x>" in ids else [],
                open_requests=open_requests,
                broker_domain=lambda slug: f"{slug}.com",
            )
        ]

    assert run(mail()) == [1]
    assert run(mail(subject="Re: Ihre Anfrage", in_reply_to=("<h@x>",))) == [2]
    assert run(mail(subject="Ihre Anfrage")) == [3]
    assert run(mail(subject="Hallo", sender="news@shop.example")) == []


def test_notes_name_what_was_found_not_mail_text() -> None:
    verdict = replies.classify(
        mail("Bitte senden Sie Herr Max Mustermann uns postalisch zu."), "erasure"
    )
    assert verdict.status == "action_needed"
    assert verdict.note == "The broker asks for a letter by post."
    assert "Mustermann" not in verdict.note
    done = replies.classify(mail("Ihre Daten wurden gelöscht."), "erasure")
    assert done.note == "Looks done (deleted)."
