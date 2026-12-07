"""Match incoming mail to requests and guess what the answer means.

Matching, strongest first: the reference in the subject or body, the
In-Reply-To/References headers, then the sender's domain against the
broker's privacy address (all open requests of that broker).

The guess is a keyword heuristic. It never closes a request on a bare
acknowledgement, and asking for an ID beats any "deleted" wording. The status
page lets you correct it.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass

from .letters import REFERENCE_RE
from .mailbox import IncomingMail
from .store import Request

REPLY = "reply_received"
ACTION = "action_needed"
DONE = "done"

_ACTION_PATTERNS = [
    r"ausweis",
    r"identitätsnachweis",
    r"identität\w* (?:zu )?(?:bestätigen|prüfen|nachweisen|verifizieren)",
    r"legitimation",
    # your signature, not the footer "ohne Unterschrift gültig"
    r"(?:ihre[rn]?|eigenhändige[rn]?|handschriftliche[rn]?) unterschrift",
    r"unterschrieben\w* (?:\w+ ){0,3}(?:zurück|an uns|per post)",
    r"bitte unterschreiben",
    r"formular",
    r"(?:weitere|zusätzliche|ergänzende) (?:angaben|informationen|daten)",
    r"bitte (?:senden|schicken|teilen) sie uns",
    r"benötigen wir (?:noch|zusätzlich|ihr|ihre|eine)",
    # you have to write by post, not "wir senden Ihnen die Auskunft postalisch zu"
    r"(?:senden|schicken|richten|stellen) sie (?:\w+ ){0,6}"
    r"(?:postalisch|auf dem postweg|per post|schriftlich)",
    r"(?:anfragen?|anträge|antrag|ersuchen|anliegen) (?:\w+ ){0,4}(?:nur|ausschließlich) "
    r"(?:postalisch|auf dem postweg|per post|schriftlich)",
    r"copy of (?:your|an?) (?:id|identity|passport)",
    r"verify your identity",
    r"proof of identity",
    r"additional information",
]
_DONE_PATTERNS = [
    r"(?<!nicht )gelöscht",
    r"löschung\w* (?:wurde |ist |haben wir )?"
    r"(?:erfolgt|vorgenommen|durchgeführt|veranlasst|umgesetzt)",
    r"werbesperre",
    r"sperrvermerk",
    r"(?<!nicht )gesperrt",
    r"widerspruch\w* (?:wurde |ist |haben wir )?(?:\w+ )?"
    r"(?:vermerkt|berücksichtigt|umgesetzt|eingetragen|registriert|gespeichert|bearbeitet)",
    r"(?:keine|nicht) (?:personenbezogenen )?daten (?:zu ihrer person )?"
    r"(?:gespeichert|vorliegen|vor)",
    r"keine daten zu ihrer person",
    r"liegen (?:uns )?keine (?:personenbezogenen )?daten",
    r"sind (?:bei uns )?nicht (?:gespeichert|bekannt|erfasst)",
    r"have been (?:deleted|erased|removed)",
    r"(?:we|we do) (?:do )?not (?:hold|store|process) any (?:personal )?data",
    r"opted out",
    r"(?:datenkopie|selbstauskunft|datenübersicht|auskunft) "
    r"(?:finden sie |erhalten sie )?(?:anbei|im anhang)",
    r"(?:anbei|im anhang) (?:erhalten sie |finden sie )?(?:die |ihre |eine )?"
    r"(?:auskunft|datenkopie|selbstauskunft|datenübersicht|übersicht)",
]
_ACK_PATTERNS = [
    r"eingangsbestätigung",
    r"automatische antwort",
    r"abwesenheitsnotiz",
    r"(?:ihre|ihr) (?:anfrage|nachricht|e-mail|schreiben) (?:ist )?(?:bei uns )?eingegangen",
    r"wir haben ihre (?:anfrage|nachricht|e-mail) erhalten",
    r"ticket",
    r"auto(?:matic)?[ -]?reply",
    r"out of office",
    r"we (?:have )?received your (?:request|message|e-mail|email)",
]
_ACTION_RE = re.compile("|".join(_ACTION_PATTERNS), re.IGNORECASE)
_DONE_RE = re.compile("|".join(_DONE_PATTERNS), re.IGNORECASE)
_ACK_RE = re.compile("|".join(_ACK_PATTERNS), re.IGNORECASE)
_QUOTE_RE = re.compile(
    r"^(?:>.*|-{2,} ?(?:original|ursprüngliche).*|am .{5,80} schrieb.*|on .{5,80} wrote:.*)$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Verdict:
    status: str
    note: str


def own_text(text: str) -> str:
    """The reply without the quoted original below it (our letter has every keyword)."""
    lines = []
    for line in text.splitlines():
        if _QUOTE_RE.match(line.strip()):
            break
        lines.append(line)
    return "\n".join(lines)


def classify(mail: IncomingMail, kind: str) -> Verdict:
    if mail.bounce:
        return Verdict(ACTION, "The mail bounced; the address may be outdated.")
    text = f"{mail.subject}\n{own_text(mail.text)}"
    action = _ACTION_RE.search(text)
    if action:
        return Verdict(ACTION, f"The broker asks for something ('{action.group(0)}').")
    if mail.auto_submitted or (_ACK_RE.search(text) and not _DONE_RE.search(text)):
        return Verdict(REPLY, "Acknowledgement or auto-reply.")
    done = _DONE_RE.search(text)
    if done:
        return Verdict(DONE, f"Looks done ('{done.group(0)}').")
    if kind == "access" and mail.attachments:
        return Verdict(DONE, "Answer with attachment, probably the access copy.")
    return Verdict(REPLY, "Reply received; read it and set the status.")


def references_in(mail: IncomingMail) -> list[str]:
    found = REFERENCE_RE.findall(mail.subject) + REFERENCE_RE.findall(mail.text)
    return list(dict.fromkeys(found))


def domain_matches(sender_domain: str | None, broker_domain: str | None) -> bool:
    if not sender_domain or not broker_domain:
        return False
    return sender_domain == broker_domain or sender_domain.endswith("." + broker_domain)


def match(
    mail: IncomingMail,
    *,
    by_reference: Callable[[str], Request | None],
    by_message_ids: Callable[[Iterable[str]], list[Request]],
    open_requests: Iterable[Request],
    broker_domain: Callable[[str], str | None],
) -> list[Request]:
    """Requests this mail answers (empty if it is unrelated)."""
    found = [r for r in (by_reference(ref) for ref in references_in(mail)) if r is not None]
    if found:
        return _unique(found)
    found = by_message_ids(mail.in_reply_to)
    if found:
        return _unique(found)
    return _unique(
        r for r in open_requests if domain_matches(mail.sender_domain, broker_domain(r.broker_slug))
    )


def _unique(requests: Iterable[Request]) -> list[Request]:
    seen: dict[int, Request] = {}
    for request in requests:
        seen.setdefault(request.id, request)
    return list(seen.values())
