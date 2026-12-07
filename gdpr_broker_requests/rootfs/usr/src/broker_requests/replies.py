"""Match incoming mail to requests and guess what the answer means.

Matching, strongest first: the reference in the subject or body, the
In-Reply-To/References headers, then the sender's domain against the
broker's privacy address (all open requests of that broker).

The guess is a keyword heuristic. It never closes a request on a bare
acknowledgement, and asking for an ID beats any "deleted" wording. Notes name
what was found ("an ID document"), never words from the mail. The status page
lets you correct it.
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

# What a broker asks for. Strong signals always mean "needs action"; weak ones
# (a signature, a letter, "please send us") only when the mail does not also
# say the request is done, so closing lines like "Rückfragen bitte per Post"
# do not stop a finished request.
_STRONG_ACTION = {
    "an ID document": [
        r"ausweis",
        r"identitätsnachweis",
        r"identität\w* (?:zu )?(?:bestätigen|prüfen|nachweisen|verifizieren)",
        r"legitimation",
        r"copy of (?:your|an?) (?:id|identity|passport)",
        r"verify your identity",
        r"proof of identity",
    ],
    "a form": [r"formular"],
    "more data": [
        r"(?:weitere|zusätzliche|ergänzende) (?:angaben|informationen|daten)",
        r"benötigen wir (?:noch|zusätzlich|ihr|ihre|eine)",
        r"wir benötigen (?:noch |zusätzlich )?(?:ihr|ihre|ihren|eine|einen|die|den)\b",
        r"additional information",
    ],
}
_WEAK_ACTION = {
    # not "ohne Unterschrift gültig" in a footer
    "a signature": [r"(?<!ohne )unterschrift", r"unterschrieben", r"unterschreiben"],
    # you have to write by post; not "wir senden Ihnen die Auskunft postalisch zu"
    "a letter by post": [
        r"(?:wenden|senden|schicken|richten|stellen) sie (?:\w+ ){0,6}"
        r"(?:postalisch|auf dem postweg|per post)",
        r"(?:postalisch|auf dem postweg|per post) (?:\w+ ){0,3}zukommen zu lassen",
        r"\b(?:ihre[n]?|die|ihr) (?:anfrage|antrag|ersuchen|anliegen) (?:\w+ ){0,4}"
        r"(?:postalisch|auf dem postweg|per post)",
        r"(?:bearbeiten|akzeptieren|annehmen|entgegennehmen|nehmen) (?:wir )?(?:\w+ ){0,4}"
        r"(?:nur|ausschließlich) (?:\w+ )?(?:postalisch|auf dem postweg|per post)",
    ],
    "something": [r"bitte (?:senden|schicken|teilen) sie uns"],
}
_DONE = {
    "deleted": [
        r"(?<!nicht )gelöscht",
        r"löschung\w* (?:wurde |ist |haben wir )?"
        r"(?:erfolgt|vorgenommen|durchgeführt|veranlasst|umgesetzt)",
        r"have been (?:deleted|erased|removed)",
    ],
    "advertising block": [
        r"werbesperre",
        r"sperrvermerk",
        r"(?<!nicht )gesperrt",
        r"opted out",
    ],
    "objection noted": [
        r"widerspruch\w* (?:wurde |ist |haben wir )?(?:\w+ )?"
        r"(?:vermerkt|berücksichtigt|umgesetzt|eingetragen|registriert|gespeichert|bearbeitet)",
    ],
    "no data stored": [
        r"(?:keine|nicht) (?:personenbezogenen )?daten (?:zu ihrer person )?"
        r"(?:gespeichert|vorliegen|vor)",
        r"keine daten zu ihrer person",
        r"liegen (?:uns )?keine (?:personenbezogenen )?daten",
        r"sind (?:bei uns )?nicht (?:gespeichert|bekannt|erfasst)",
        r"(?:we|we do) (?:do )?not (?:hold|store|process) any (?:personal )?data",
    ],
    "access answered": [
        r"(?:datenkopie|selbstauskunft|datenübersicht|auskunft) "
        r"(?:finden sie |erhalten sie )?(?:anbei|im anhang)",
        r"(?:anbei|im anhang) (?:erhalten sie |finden sie )?(?:die |ihre |eine )?"
        r"(?:auskunft|datenkopie|selbstauskunft|datenübersicht|übersicht)",
    ],
}


def _labelled(groups: dict[str, list[str]]) -> tuple[re.Pattern[str], dict[str, str]]:
    """One regex with a named group per label; notes use the label, never mail text."""
    names = {f"g{i}": label for i, label in enumerate(groups)}
    pattern = "|".join(f"(?P<{name}>{'|'.join(groups[label])})" for name, label in names.items())
    return re.compile(pattern, re.IGNORECASE), names


def _label(found: re.Match[str], names: dict[str, str]) -> str:
    return names.get(found.lastgroup or "", "?")


_STRONG_RE, _STRONG_NAMES = _labelled(_STRONG_ACTION)
_WEAK_RE, _WEAK_NAMES = _labelled(_WEAK_ACTION)
_DONE_RE, _DONE_NAMES = _labelled(_DONE)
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
    strong = _STRONG_RE.search(text)
    if strong:
        return Verdict(ACTION, f"The broker asks for {_label(strong, _STRONG_NAMES)}.")
    done = _DONE_RE.search(text)
    weak = _WEAK_RE.search(text)
    if weak and not done:
        return Verdict(ACTION, f"The broker asks for {_label(weak, _WEAK_NAMES)}.")
    if mail.auto_submitted or (_ACK_RE.search(text) and not done):
        return Verdict(REPLY, "Acknowledgement or auto-reply.")
    if done:
        return Verdict(DONE, f"Looks done ({_label(done, _DONE_NAMES)}).")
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
