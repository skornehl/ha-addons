from __future__ import annotations

from datetime import date

import pytest

from broker_requests import directory, letters, replies
from broker_requests.config import Config
from broker_requests.directory import Snapshot
from broker_requests.mailbox import IncomingMail
from broker_requests.store import Request

REF = "2026-ABCDEFGH"
GREETING = "Sehr geehrter Herr Mustermann,\n\n"
SIGNATURE = (
    "\n\nMit freundlichen Grüßen\nIhr Datenschutz-Team\n\n"
    "ACME Adress GmbH | Musterweg 5 | 10115 Berlin\n"
    "Geschäftsführer: Erika Beispiel | Amtsgericht Berlin HRB 12345\n"
)
REPLY_NOTE = "Reply received; read it and set the status."
ACK_NOTE = "Acknowledgement or auto-reply."
NOTICE_NOTE = "Delivery notice (delayed or read), no answer yet."
BOUNCE_NOTE = "The mail bounced; the address may be outdated."
BLOCK_NOTE = "No deletion confirmed (advertising block); read it and set the status."
OBJECTION_NOTE = "No deletion confirmed (objection noted); read it and set the status."
DELETED = "Looks done (deleted)."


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
                request_domain=lambda r: f"{r.broker_slug}.com",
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


def _note(text: str, kind: str = "erasure", **kw) -> str:  # type: ignore[no-untyped-def]
    return replies.classify(mail(text, **kw), kind).note


# A false "done" is the worst outcome: it needs a completed statement.
@pytest.mark.parametrize(
    ("text", "note"),
    [
        # conditional
        (
            "Bevor Ihre Daten gelöscht werden, bitte senden Sie uns eine Kopie Ihrer "
            "Meldebescheinigung.",
            "The broker asks for something.",
        ),
        (
            "Ihre Daten werden gelöscht, sobald uns Ihr Antrag mit Ihrer Unterschrift vorliegt.",
            "The broker asks for a signature.",
        ),
        ("Ihre Daten werden innerhalb von 30 Tagen gelöscht.", REPLY_NOTE),
        ("Die Löschung erfolgt nach Ablauf der Aufbewahrungsfrist.", REPLY_NOTE),
        ("Ihre Daten sind gelöscht, sobald die Frist abgelaufen ist.", REPLY_NOTE),
        ("Nach Eingang Ihres Antrags sind Ihre Daten gesperrt.", REPLY_NOTE),
        ("Your data will be deleted within 30 days.", REPLY_NOTE),
        # temporary
        (
            "Ihre Daten haben wir vorsorglich gesperrt. Ihren Antrag auf Löschung bearbeiten wir "
            "ausschließlich per Post.",
            "The broker asks for a letter by post.",
        ),
        (
            "Ihre Adresse ist bis zur Klärung gesperrt. Bitte schicken Sie uns Ihre vollständige "
            "frühere Anschrift.",
            "The broker asks for something.",
        ),
        ("Ihre Daten haben wir vorläufig gesperrt.", REPLY_NOTE),
        # negated, also further away than right before the participle
        (
            "Ihre Daten können derzeit nicht vollständig gelöscht werden, da gesetzliche "
            "Aufbewahrungsfristen bestehen.",
            REPLY_NOTE,
        ),
        ("Ihre Daten wurden noch nicht gelöscht.", REPLY_NOTE),
        ("Es wurden keine Daten gelöscht.", REPLY_NOTE),
        ("Wir prüfen, ob Ihre Daten gelöscht wurden.", REPLY_NOTE),
        ("Your data has not been deleted yet.", REPLY_NOTE),
        # not your data, not enough data to find you
        ("Ihre Nachricht wurde automatisch gelöscht.", REPLY_NOTE),
        ("Leider liegen uns keine ausreichenden Daten vor, um Sie zu identifizieren.", REPLY_NOTE),
        # completed statements
        ("Hiermit bestätigen wir, dass Ihre Daten gelöscht wurden.", "Looks done (deleted)."),
        ("Wir haben Ihre Anfrage geprüft und Ihre Daten gelöscht.", "Looks done (deleted)."),
        ("Ihre Daten wurden, wie gewünscht, gelöscht.", "Looks done (deleted)."),
        (
            "Ihre Daten wurden gelöscht, soweit keine gesetzlichen Aufbewahrungspflichten "
            "bestehen.",
            "Looks done (deleted).",
        ),
        ("Die Löschung Ihrer Daten wurde am 04.12.2026 durchgeführt.", "Looks done (deleted)."),
        ("Wir haben Ihre personenbezogenen Daten\ngelöscht.", "Looks done (deleted)."),
        ("Your personal data has been deleted.", "Looks done (deleted)."),
        # to an erasure a block alone is no deletion (see test_erasure_needs_the_data_gone)
        ("Ihre Adresse wurde für Werbezwecke gesperrt.", BLOCK_NOTE),
        ("Wir haben Ihre Anschrift in unsere Robinsonliste aufgenommen.", BLOCK_NOTE),
        ("Ihren Widerspruch haben wir in unserem System gespeichert.", OBJECTION_NOTE),
        ("Zu Ihrer Person liegen uns keine weiteren Daten vor.", "Looks done (no data stored)."),
        ("We do not hold any personal data about you.", "Looks done (no data stored)."),
    ],
)
def test_done_needs_a_completed_statement(text: str, note: str) -> None:
    assert _note(GREETING + text + SIGNATURE) == note


# The erasure letter may let the broker keep a blocklist entry: confirming it
# deletes nothing, nor does an answer to the objection. To an objection a block
# is the answer.
@pytest.mark.parametrize(
    ("text", "kind", "status", "note"),
    [
        (
            "Ihre Daten wurden in unsere Werbesperrliste aufgenommen.",
            "erasure",
            "reply_received",
            BLOCK_NOTE,
        ),
        (
            "Ihrem Wunsch entsprechend haben wir Ihre Anschrift in unsere Werbesperrliste "
            "aufgenommen. So erhalten Sie von uns keine Werbung mehr.",
            "erasure",
            "reply_received",
            BLOCK_NOTE,
        ),
        ("We have added you to our suppression list.", "erasure", "reply_received", BLOCK_NOTE),
        (
            "Your details have been suppressed from all future mailings.",
            "erasure",
            "reply_received",
            BLOCK_NOTE,
        ),
        # an acknowledgement that also confirms the block: the block is the news
        (
            "Wir haben Ihre Anfrage erhalten. Ihre Daten wurden in unsere Werbesperrliste "
            "aufgenommen.",
            "erasure",
            "reply_received",
            BLOCK_NOTE,
        ),
        # deleted, with or without the blocklist entry
        (
            "wie gewünscht haben wir Ihre Daten gelöscht. Damit Sie keine Werbung mehr erhalten, "
            "haben wir Ihre Anschrift in unsere Werbesperrliste aufgenommen.",
            "erasure",
            "done",
            "Looks done (deleted).",
        ),
        (
            "We have added your e-mail address to our suppression list. All other personal data "
            "has been deleted.",
            "erasure",
            "done",
            "Looks done (deleted).",
        ),
        # nothing to delete
        (
            "Zu Ihrer Person sind bei uns keine Daten gespeichert. Ihre E-Mail-Adresse haben wir "
            "in unsere Sperrliste aufgenommen.",
            "erasure",
            "done",
            "Looks done (no data stored).",
        ),
        # a block that is not final is no block
        ("Ihre Daten haben wir vorläufig gesperrt.", "erasure", "reply_received", REPLY_NOTE),
        # off a mailing list is a block, not a deletion
        (
            "We have removed you from our mailing list. We have also added you to our "
            "suppression list.",
            "erasure",
            "reply_received",
            BLOCK_NOTE,
        ),
        (
            "Wir haben Ihre Anschrift aus unseren Werbeverteilern entfernt und in unsere "
            "Robinsonliste aufgenommen.",
            "erasure",
            "reply_received",
            BLOCK_NOTE,
        ),
        (
            "Wir haben Sie von unserer Mailingliste entfernt.",
            "erasure",
            "reply_received",
            BLOCK_NOTE,
        ),
        # a deletion next to it still counts, and other lists are no mailing lists
        (
            "Ihre Daten wurden gelöscht und aus unserem Verteiler entfernt.",
            "erasure",
            "done",
            "Looks done (deleted).",
        ),
        (
            "Wir haben Sie aus unserem Verteiler entfernt und Ihre Daten gelöscht.",
            "erasure",
            "done",
            "Looks done (deleted).",
        ),
        (
            "We have removed you from our mailing list and deleted your data.",
            "erasure",
            "done",
            "Looks done (deleted).",
        ),
        ("Ihre Daten wurden aus unseren Adresslisten gelöscht.", "erasure", "done", DELETED),
        (
            "Ihre Daten wurden aus allen Systemen, Datenbanken, Verteilern gelöscht.",
            "erasure",
            "done",
            DELETED,
        ),
        (
            "We have deleted all your data from our mailing list database.",
            "erasure",
            "done",
            DELETED,
        ),
        (
            "Your personal data has been removed from our database.",
            "erasure",
            "done",
            "Looks done (deleted).",
        ),
        (
            "Your data has been deleted from our systems and mailing lists.",
            "erasure",
            "done",
            "Looks done (deleted).",
        ),
        (
            "Ihre Daten wurden aus unserer Datenbank und allen Verteilern entfernt.",
            "erasure",
            "done",
            "Looks done (deleted).",
        ),
        # an answer to the objection or to an access request is no deletion either
        (
            "Ihren Widerspruch haben wir vermerkt und Ihre Adresse in unsere Werbesperrliste "
            "aufgenommen.",
            "erasure",
            "reply_received",
            BLOCK_NOTE,
        ),
        ("Ihr Widerspruch wurde vermerkt.", "erasure", "reply_received", OBJECTION_NOTE),
        (
            "Anbei erhalten Sie die Auskunft.",
            "erasure",
            "reply_received",
            "No deletion confirmed (access answered); read it and set the status.",
        ),
        # to an objection the block is the answer
        (
            "Ihre Daten wurden in unsere Werbesperrliste aufgenommen.",
            "objection",
            "done",
            "Looks done (advertising block).",
        ),
        (
            "We have added you to our suppression list.",
            "objection",
            "done",
            "Looks done (advertising block).",
        ),
        (
            "We have removed you from our mailing list.",
            "objection",
            "done",
            "Looks done (advertising block).",
        ),
        ("Sie werden aus unserem Verteiler entfernt.", "objection", "reply_received", REPLY_NOTE),
    ],
)
def test_erasure_needs_the_data_gone(text: str, kind: str, status: str, note: str) -> None:
    verdict = replies.classify(mail(GREETING + text + SIGNATURE), kind)
    assert (verdict.status, verdict.note) == (status, note)


# Any ask, also a weak one, beats done wording.
@pytest.mark.parametrize(
    ("text", "note"),
    [
        (
            "Ihre Daten wurden für Werbezwecke gesperrt. Für die Löschung bitte senden Sie uns "
            "Ihre Kundennummer.",
            "The broker asks for something.",
        ),
        (
            "Ihre Daten wurden gelöscht. Den Werbewiderspruch nehmen wir nur per Post entgegen.",
            "The broker asks for a letter by post.",
        ),
        (
            "Ihre Adresse wurde gesperrt. Bitte lassen Sie uns den Antrag unterschrieben zukommen.",
            "The broker asks for a signature.",
        ),
        (
            "Your data has been deleted. To close your account, please send us your customer "
            "number.",
            "The broker asks for something.",
        ),
    ],
)
def test_any_ask_beats_done(text: str, note: str) -> None:
    assert _note(GREETING + text + SIGNATURE) == note


# Closing lines are no asks; real asks in the same words still are.
@pytest.mark.parametrize(
    ("text", "note"),
    [
        (
            "wir haben Ihre personenbezogenen Daten gelöscht und Ihre Anschrift in unsere "
            "Werbesperrdatei aufgenommen.\n\nWeitere Informationen zum Datenschutz finden Sie "
            "unter www.acme.example/datenschutz.",
            "Looks done (deleted).",
        ),
        (
            "vielen Dank für die Übersendung Ihrer Ausweiskopie. Ihre Daten wurden gelöscht; die "
            "Ausweiskopie haben wir nach der Prüfung ebenfalls vernichtet.",
            "Looks done (deleted).",
        ),
        (
            "Ihr Widerspruch wurde vermerkt. Sie erhalten von uns keine Werbung mehr.\n\nBei "
            "Fragen nutzen Sie gerne unser Kontaktformular unter www.acme.example/kontakt.",
            OBJECTION_NOTE,
        ),
        (
            "Ihr Widerspruch wurde vermerkt. Nutzen Sie für Anliegen gerne unser Kontaktformular.",
            OBJECTION_NOTE,
        ),
        (
            "Ihre Adresse wurde für Werbezwecke gesperrt.\n\nFür weitere Informationen zur "
            "Verarbeitung Ihrer Daten lesen Sie bitte unsere Datenschutzhinweise.",
            BLOCK_NOTE,
        ),
        (
            "your data have been deleted.\n\nFor additional information please see our privacy "
            "policy. If you have any questions, please send us an e-mail.",
            "Looks done (deleted).",
        ),
        (
            "Ihre Daten wurden gelöscht. Sollten Sie noch Fragen haben, wenden Sie sich bitte "
            "postalisch an uns.",
            "Looks done (deleted).",
        ),
        (
            "Ihre Daten wurden gelöscht. Eine Unterschrift ist dafür nicht erforderlich.",
            "Looks done (deleted).",
        ),
        ("Zu Ihrer Person liegen uns keine weiteren Daten vor.", "Looks done (no data stored)."),
        # still asks
        (
            "Bitte stellen Sie Ihren Antrag über unser Kontaktformular.",
            "The broker asks for a form.",
        ),
        (
            "Ohne weitere Angaben können wir Ihre Anfrage nicht bearbeiten.",
            "The broker asks for more data.",
        ),
        (
            "Vielen Dank für Ihre Ausweiskopie. Leider ist sie nicht lesbar, bitte senden Sie uns "
            "eine neue Kopie.",
            "The broker asks for something.",
        ),
        (
            "Bitte senden Sie uns eine Kopie Ihres Ausweises, die nach der Prüfung vernichtet "
            "wird.",
            "The broker asks for an ID document.",
        ),
    ],
)
def test_closing_lines_are_no_asks(text: str, note: str) -> None:
    assert _note(GREETING + text + SIGNATURE) == note


EARLIER_ID_REQUEST = (
    "Sehr geehrter Herr Mustermann,\n\nbitte senden Sie uns eine Kopie Ihres Ausweises und "
    "Ihre Unterschrift. Wir benötigen zusätzlich Ihr Geburtsdatum."
)


@pytest.mark.parametrize(
    "header",
    [
        "-----Ursprüngliche Nachricht-----\nVon: ACME Datenschutz <datenschutz@acme.example>\n"
        "Gesendet: Freitag, 4. Dezember 2026 09:00\nAn: Max Mustermann\nBetreff: Ihr Antrag\n",
        "-----Original Message-----\nFrom: ACME Privacy <privacy@acme.example>\n"
        "Sent: Friday, December 4, 2026 9:00 AM\nTo: Max Mustermann\nSubject: Your request\n",
        "________________________________\nVon: ACME Datenschutz <datenschutz@acme.example>\n"
        "Gesendet: Freitag, 4. Dezember 2026 09:00\nAn: Max Mustermann\nBetreff: Ihr Antrag\n",
        "From: ACME Privacy <privacy@acme.example>\nSent: Friday, December 4, 2026 9:00 AM\n"
        "To: Max Mustermann\nSubject: Your request\n",
        # Outlook HTML flattened into one line
        "Von: ACME Datenschutz <datenschutz@acme.example> Gesendet: Freitag, 4. Dezember 2026 "
        "09:00 An: Max Mustermann Betreff: Ihr Antrag ",
        # Gmail header wrapped over two lines, quote not marked with ">"
        "Am Fr., 4. Dez. 2026 um 09:00 Uhr schrieb ACME Datenschutz <\n"
        "datenschutz@acme.example>:\n",
    ],
)
def test_outlook_and_unmarked_quotes_are_cut(header: str) -> None:
    text = f"Ihre Daten wurden gelöscht.{SIGNATURE}\n{header}{EARLIER_ID_REQUEST}"
    assert _note(text) == "Looks done (deleted)."


@pytest.mark.parametrize(
    ("text", "note"),
    [
        (
            "um Ihre Anfrage bearbeiten zu können, bitten wir Sie, uns Ihr Geburtsdatum "
            "mitzuteilen.",
            "The broker asks for more data.",
        ),
        (
            "zur Prüfung teilen Sie uns bitte Ihre frühere Anschrift mit.",
            "The broker asks for more data.",
        ),
        (
            "damit Ihre Daten gelöscht werden können, senden Sie uns bitte Ihre frühere Anschrift.",
            "The broker asks for something.",
        ),
        (
            "Ihre Daten werden gelöscht, sobald Sie Ihre Identität bestätigt haben.",
            "The broker asks for an ID document.",
        ),
        (
            "bitte bestätigen Sie Ihre Anfrage über den folgenden Link: "
            "https://acme.example/bestaetigen?id=1",
            "The broker asks for a confirmation.",
        ),
        (
            "um Ihre Anfrage zu bestätigen, klicken Sie bitte auf den folgenden Link.",
            "The broker asks for a confirmation.",
        ),
        (
            "Please confirm your request by clicking the link below.",
            "The broker asks for a confirmation.",
        ),
        ("Wir bitten um Mitteilung Ihres Geburtsdatums.", "The broker asks for something."),
    ],
)
def test_more_asks(text: str, note: str) -> None:
    assert _note(GREETING + text + SIGNATURE) == note


def test_only_a_header_line_starts_a_quote() -> None:
    # "Am ... schrieben Sie uns" is the broker's own text
    assert _note(
        "Am 07.12.2026 schrieben Sie uns wegen Ihrer Daten. Bitte senden Sie uns eine Kopie "
        "Ihres Ausweises."
    ) == ("The broker asks for an ID document.")
    assert _note(
        "Am 07.12. schrieben Sie uns, dass Sie keine Werbung mehr wünschen. Ihr Widerspruch "
        "wurde vermerkt.",
        "objection",
    ) == ("Looks done (objection noted).")
    # a header line with a colon starts one; "> " lines are left out, not the text below
    quoted = (
        "Ihre Daten wurden gelöscht.\n\n"
        "Am 04.12.2026 um 09:00 schrieb ACME Datenschutz <datenschutz@acme.example>:\n"
        "> Bitte senden Sie uns eine Kopie Ihres Ausweises.\n"
    )
    assert _note(quoted) == "Looks done (deleted)."
    bottom = (
        "On Fri, Dec 4, 2026 at 9:00 AM Max Mustermann <max.mustermann@example.org> wrote:\n"
        "> Bitte löschen Sie sämtliche Daten. Ausweis ... Formular\n\n"
        "Ihre Daten wurden gelöscht."
    )
    assert _note(bottom) == "Looks done (deleted)."
    assert replies.own_text(bottom).strip() == "Ihre Daten wurden gelöscht."
    # a ticket system heading the broker's own mail is no quote
    ticket = (
        "Von: ACME Datenschutz <datenschutz@acme.example>\nDatum: 07.12.2026\n"
        "Betreff: Ihre Anfrage\n\nBitte senden Sie uns eine Kopie Ihres Ausweises."
    )
    assert _note(ticket) == "The broker asks for an ID document."


POSTFIX_DELAY = (
    "This is the mail system at host mail.example.org.\n\n"
    "# THIS IS A WARNING ONLY. YOU DO NOT NEED TO RESEND YOUR MESSAGE. #\n\n"
    "Your message could not be delivered for 4.0 hours.\n"
    "It will be retried until it is 5.0 days old.\n\n"
    "From: Max Mustermann <max.mustermann@example.org>\nTo: datenschutz@acme.example\n"
    f"Subject: Antrag auf Löschung (Mein Zeichen: {REF})"
)
POSTFIX_FAILED = (
    "This is the mail system at host mail.example.org.\n\n"
    "I'm sorry to have to inform you that your message could not be delivered to one or more "
    "recipients.\n\n<datenschutz@acme.example>: host mx.acme.example said: 550 5.1.1 "
    "<datenschutz@acme.example>: Recipient address rejected: User unknown"
)


@pytest.mark.parametrize(
    ("text", "subject", "note"),
    [
        ("550 user unknown", "Undelivered Mail Returned to Sender", BOUNCE_NOTE),
        (POSTFIX_FAILED, "Undelivered Mail Returned to Sender", BOUNCE_NOTE),
        (
            "Reporting-MTA: dns; mail.example.org\n\nFinal-Recipient: rfc822; "
            "datenschutz@acme.example\nAction: failed\nStatus: 5.1.1",
            "Delivery Status Notification (Failure)",
            BOUNCE_NOTE,
        ),
        # a report that says nothing clear counts as a bounce
        (f"Subject: Antrag (Mein Zeichen: {REF})", "Returned mail", BOUNCE_NOTE),
        (POSTFIX_DELAY, "Delayed Mail (still being retried)", NOTICE_NOTE),
        (
            "Reporting-MTA: dns; mail.example.org\n\nFinal-Recipient: rfc822; "
            "datenschutz@acme.example\nAction: delayed\nStatus: 4.4.1",
            "Delivery Status Notification (Delay)",
            NOTICE_NOTE,
        ),
        (
            "Die Zustellung an diese Empfänger oder Gruppen ist verzögert: "
            "datenschutz@acme.example",
            "Zustellung verzögert: Antrag",
            NOTICE_NOTE,
        ),
        # read receipts
        (
            "Ihre Nachricht\n\nAn: datenschutz@acme.example\nBetreff: Antrag\n\n"
            "wurde am 07.12.2026 10:20 gelesen.",
            f"Gelesen: Antrag (Mein Zeichen: {REF})",
            NOTICE_NOTE,
        ),
        (
            "This is a Return Receipt for the mail that you sent to datenschutz@acme.example.",
            f"Return Receipt (displayed) - Antrag (Mein Zeichen: {REF})",
            NOTICE_NOTE,
        ),
    ],
)
def test_only_a_failed_delivery_is_a_bounce(text: str, subject: str, note: str) -> None:
    assert _note(text, subject=subject, bounce=True, auto_submitted=True) == note


def test_returned_letter_does_not_change_the_report(snapshot: Snapshot, cfg: Config) -> None:
    letter = _letters(snapshot, cfg)[0]
    returned = f"\n\n{letter.subject}\n{letter.body}"
    assert _note(POSTFIX_FAILED + returned, bounce=True) == BOUNCE_NOTE
    assert _note(POSTFIX_DELAY + returned, bounce=True) == NOTICE_NOTE


@pytest.mark.parametrize(
    ("text", "note"),
    [
        ("Ihre Daten wurden gelöscht.", "Looks done (deleted)."),
        (
            "Wir haben Ihre Anfrage erhalten. Zur Bearbeitung benötigen wir eine Kopie Ihres "
            "Ausweises.",
            "The broker asks for an ID document.",
        ),
        ("Eingangsbestätigung: Wir haben Ihre Anfrage erhalten.", ACK_NOTE),
        ("gelöscht", ACK_NOTE),
        ("Ich bin bis zum 15.12.2026 nicht im Büro.", ACK_NOTE),
        ("Dieses Postfach wird nicht mehr betreut. Ihre E-Mail wurde gelöscht.", ACK_NOTE),
    ],
)
def test_automated_mail_is_read_for_asks_and_done_first(text: str, note: str) -> None:
    assert _note(text, auto_submitted=True) == note


def _letters(snapshot: Snapshot, cfg: Config) -> list[letters.Letter]:
    """Every request and admonition this app sends, for every bundled broker."""
    out: list[letters.Letter] = []
    for broker in directory.brokers(snapshot):
        for kind in letters.plan(broker):
            out.append(
                letters.request_letter(
                    snapshot.templates,
                    broker,
                    cfg.identity,
                    kind=kind,
                    reference=REF,
                    today=date(2026, 12, 7),
                )
            )
            out.extend(
                letters.admonition_letter(
                    snapshot.templates,
                    broker,
                    cfg.identity,
                    kind=kind,
                    reference=REF,
                    sent=date(2026, 11, 2),
                    replied=replied,
                    today=date(2026, 12, 7),
                )
                for replied in (False, True)
            )
    return out


def test_own_letters_trigger_nothing(snapshot: Snapshot, cfg: Config) -> None:
    sent = _letters(snapshot, cfg)
    assert {letter.kind for letter in sent} == {"erasure", "objection", "access", "admonition"}
    for letter in sent:
        # unquoted, as in a returned mail or a ticket system's history
        assert _note(letter.body, "access", subject=f"AW: {letter.subject}") == REPLY_NOTE
        quoted = "\n".join(f"> {line}" for line in letter.body.splitlines())
        reply = (
            f"Ihre Daten wurden gelöscht.{SIGNATURE}\n"
            f"Am 07.12.2026 um 10:15 schrieb Max Mustermann <max.mustermann@example.org>:\n"
            f"{quoted}"
        )
        assert _note(reply, subject=f"AW: {letter.subject}") == "Looks done (deleted)."
        outlook = (
            f"Vielen Dank für Ihre Nachricht.{SIGNATURE}\n-----Ursprüngliche Nachricht-----\n"
            f"Von: Max Mustermann <max.mustermann@example.org>\nGesendet: Montag, 7. Dezember "
            f"2026 10:15\nAn: datenschutz@acme.example\nBetreff: {letter.subject}\n\n{letter.body}"
        )
        assert _note(outlook, subject=f"AW: {letter.subject}") == REPLY_NOTE
