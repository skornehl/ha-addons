"""Match incoming mail to requests and guess what the answer means.

Matching, strongest first: the reference in the subject or body, the
In-Reply-To/References headers, then the sender's domain against the
broker's privacy address (all open requests of that broker).

The guess is a keyword heuristic over the broker's own text (quotes cut off),
sentence by sentence. A false "done" hurts most (the request closes silently),
a false "action needed" only costs a notification. So any ask beats any done
wording, closing lines ("Weitere Informationen finden Sie ...") are no asks,
and "done" needs a completed statement ("Ihre Daten wurden gelöscht"), never a
conditional, temporary or negated one. An erasure is only done when the data
is gone, not by a blocklist entry (the letter may let the broker keep one).
Notes name what was found ("an ID document"), never words from the mail. The
status page lets you correct it.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, replace

from .letters import REFERENCE_RE
from .mailbox import IncomingMail
from .store import Request

REPLY = "reply_received"
ACTION = "action_needed"
DONE = "done"

BOUNCE_NOTE = "The mail bounced; the address may be outdated."
ACK_NOTE = "Acknowledgement or auto-reply."
# A delay report or read receipt: not an answer, the request's status stays.
NOTICE_NOTE = "Delivery notice (delayed or read), no answer yet."
POST_ASK = "a letter by post"
POST_NOTE = f"The broker asks for {POST_ASK}."
FORM_ASK = "a form"
FORM_NOTE = f"The broker asks for {FORM_ASK}."
CONFIRM_ASK = "a confirmation"
CONFIRM_NOTE = f"The broker asks for {CONFIRM_ASK}."
# To an erasure only these mean the data is gone. The letter may let the broker
# keep a blocklist entry, and an answer to the objection deletes nothing either.
ERASED = ("deleted", "no data stored")
NO_DELETION_NOTE = "No deletion confirmed ({}); read it and set the status."


def _words(most: int) -> str:
    """Up to ``most`` words in between (a comma after the previous word is fine)."""
    return rf"(?:[,;:]?\s+\S+){{0,{most}}}?"


_BITTEN = r"\b(?:wir\s+bitten\s+sie|bitten\s+wir\s+sie)\b"

# What a broker asks for, most specific first (the note names the first label
# found). Any ask means "needs action", even next to "deleted" wording. A
# confirmation link comes before a form: the mail after a form was sent often
# names the form too ("Ihre Anfrage über unser Formular ... bestätigen Sie den Link").
_ASKS: dict[str, list[str]] = {
    "an ID document": [
        r"ausweis",
        r"identitätsnachweis",
        r"identität\w*\s+(?:zu\s+)?(?:bestätigen|prüfen|nachweisen|nachzuweisen|verifizieren|belegen)",
        # "sobald Sie Ihre Identität bestätigt haben" (you, not "nachdem wir ...")
        rf"\b(?:sobald|wenn|nachdem|bis)\s+sie{_words(3)}\s+identität\w*{_words(3)}\s+"
        r"(?:bestätigt|nachgewiesen|verifiziert|belegt)",
        r"legitimation",
        r"copy\s+of\s+(?:your|an?)\s+(?:\S+\s+)?(?:id|identity|passport)",
        r"verify\s+your\s+identity",
        r"(?:verified|confirmed)\s+your\s+identity",
        r"proof\s+of\s+(?:identity|address)",
    ],
    CONFIRM_ASK: [
        rf"\bbestätigen\s+sie\b{_words(8)}\s+\S*(?:link|button|schaltfläche)\b",
        rf"\bklicken\s+sie\b{_words(5)}\s+\S*(?:link|button|schaltfläche)\b",
        rf"\b\S*(?:link|button|schaltfläche){_words(4)}\s+(?:bestätigen|anklicken|aufrufen)\b",
        rf"{_BITTEN}{_words(12)}\s+zu\s+bestätigen\b",
        r"\bplease\s+confirm\s+(?:your|the|this)\s+(?:request|identity|e-?mail|address)",
        rf"\bconfirm\b{_words(6)}\s+(?:by\s+clicking|via\s+the\s+link|using\s+the\s+link)",
        r"\bclick\s+(?:on\s+)?(?:the\s+)?(?:following\s+|below\s+)?(?:link|button)\b",
        r"\bverify\s+your\s+(?:e-?mail|request)\b",
    ],
    FORM_ASK: [
        r"formular",
        r"\b(?:web|online|request|opt-?out|privacy)\s?forms?\b",
        r"\bgoogle\s+forms?\b",
        r"\b(?:privacy|datenschutz)[- ]?(?:portal|cockpit|cent(?:er|re))\b",
    ],
    "more data": [
        r"(?:weitere|zusätzliche|ergänzende)n?\s+(?:angaben|informationen|daten)",
        r"benötigen\s+wir\s+(?:noch|zusätzlich|ihr|ihre|ihren|eine|einen|die|den)\b",
        r"wir\s+benötigen\s+(?:noch\s+|zusätzlich\s+)?(?:ihr|ihre|ihren|eine|einen|die|den)\b",
        # "bitten wir Sie, uns ... mitzuteilen", "teilen Sie uns bitte ... mit"
        rf"{_BITTEN}{_words(12)}\s+(?:mitzuteilen|anzugeben|nachzureichen|zu\s+ergänzen)\b",
        rf"\bteilen\s+sie\s+uns\b{_words(10)}\s+mit\b",
        r"additional\s+information",
        rf"\bwe\s+(?:need|require){_words(2)}\s+(?:your|a|an|the|additional|further|more|some)\b",
    ],
    "a signature": [
        r"unterschrift",
        r"unterschrieben",
        r"unterschreiben",
        r"\byour\s+signature\b",
        r"\bsigned\s+(?:copy|request|form|letter|application)\b",
        r"\bplease\s+sign\b",
    ],
    # you have to write by post; not "wir senden Ihnen die Auskunft postalisch zu"
    POST_ASK: [
        rf"\b(?:wenden|senden|schicken|richten|stellen)\s+sie{_words(6)}\s+"
        r"(?:postalisch|auf\s+dem\s+postweg|per\s+post)",
        rf"\b(?:postalisch|auf\s+dem\s+postweg|per\s+post){_words(3)}\s+zukommen\s+zu\s+lassen",
        rf"\b(?:ihre[n]?|die|ihr)\s+(?:anfrage|antrag|ersuchen|anliegen){_words(4)}\s+"
        r"(?:postalisch|auf\s+dem\s+postweg|per\s+post)",
        rf"\b(?:bearbeiten|akzeptieren|annehmen|entgegennehmen|nehmen)(?:\s+wir)?{_words(4)}\s+"
        r"(?:nur|ausschließlich)(?:\s+\S+)?\s+(?:postalisch|auf\s+dem\s+postweg|per\s+post)",
        rf"\b(?:please\s+(?:send|submit|mail)|send\s+us|submit\s+your){_words(6)}\s+"
        r"(?:by|via)\s+(?:post|postal\s+mail|regular\s+mail)\b",
    ],
    "something": [
        r"\bbitte\s+(?:senden|schicken|teilen|übermitteln|übersenden|reichen)\s+sie\s+uns\b",
        r"\b(?:senden|schicken|übermitteln|übersenden|reichen)\s+sie\s+uns\b",
        rf"{_BITTEN}{_words(12)}\s+(?:zu\s+senden|zuzusenden|zu\s+übersenden|zu\s+übermitteln"
        r"|zukommen\s+zu\s+lassen|einzureichen|zu\s+schicken|zuzuschicken)\b",
        rf"\b(?:wir\s+bitten|bitten\s+wir)(?:\s+sie)?{_words(3)}\s+um{_words(2)}\s+"
        r"(?:zusendung|übersendung|übermittlung|mitteilung|angabe|nachreichung|rückmeldung"
        r"|ergänzung|bestätigung|vorlage|einreichung)\b",
        r"\bplease\s+(?:send|provide|submit|complete|fill\s+(?:in|out)|forward)\b",
    ],
}

# Where a closing line starts ("Bei Fragen ...", "Weitere Informationen finden
# Sie ..."): the rest of the sentence is neither an ask nor a done statement.
_CLOSING = [
    r"\b(?:bei|für|mit)\s+(?:weiteren\s+|etwaigen\s+|allen\s+|sonstigen\s+|eventuellen\s+)?"
    r"(?:rück)?fragen\b",
    rf"\b(?:sollten|falls|wenn|sofern)\s+sie{_words(4)}\s+(?:rück)?fragen\b",
    r"\b(?:haben\s+sie|gibt\s+es)\s+(?:noch\s+)?(?:weitere\s+)?(?:rück)?fragen\b",
    r"\b(?:für|zu)\s+(?:weitere|zusätzliche|nähere|mehr|ausführliche|allgemeine)n?\s+"
    r"(?:informationen|infos|hinweise|details|auskünfte)\b",
    rf"\b(?:weitere|zusätzliche|nähere|ausführliche|allgemeine)n?\s+informationen{_words(8)}\s+"
    r"(?:finden|erhalten|entnehmen|lesen|stehen)\b",
    rf"\binformationen{_words(6)}\s+(?:finden|erhalten|entnehmen)\s+sie\b",
    r"\bfor\s+(?:additional|more|further|detailed)\s+(?:information|details)\b",
    rf"\b(?:additional|more|further)\s+information{_words(6)}\s+"
    r"(?:can\s+be\s+found|is\s+available|please\s+(?:see|visit|refer))",
    rf"\b(?:if|should)\s+you\s+have(?:\s+any)?{_words(2)}\s+questions\b",
]
# In the clause of a matched ask: reasons it is none.
_NOT_REQUIRED = (
    r"\bnicht\s+(?:mehr\s+)?(?:erforderlich|notwendig|nötig|benötigt)\b"
    r"|\bkein\w*\s+(?:\S+\s+){0,3}?(?:erforderlich|notwendig|nötig)\b"
    r"|\bnot\s+(?:required|necessary|needed)\b|\bno\s+(?:need|longer\s+(?:required|needed))\b"
)
_ASK_EXCEPTIONS = {
    # a received, checked or destroyed ID is no request for one
    "an ID document": (
        r"\b(?:vernichtet|geschwärzt|entsorgt|destroyed|shredded)\b"
        r"|\bdank\w*\s+(?:\S+\s+){0,6}?\S*(?:ausweis|identitätsnachweis|legitimation)"
        r"|\bthank\s+you\s+for\s+(?:\S+\s+){0,5}?(?:id|passport|identity)\b"
        r"|(?:ausweis|identitätsnachweis|legitimation)\w*\s+(?:\S+\s+){0,6}?"
        r"(?:haben|hatten|wurden?|ist|sind)\s+(?:\S+\s+){0,4}?(?:erhalten|gelöscht|geprüft)\b"
        r"|\b(?:wir\s+haben|haben\s+wir)\s+(?:\S+\s+){0,3}?\S*(?:ausweis|identitätsnachweis)"
        r"\w*\s+(?:\S+\s+){0,3}?(?:erhalten|gelöscht|geprüft)\b"
        r"|\bwe\s+(?:have\s+)?(?:received|verified|deleted|destroyed)\b"
    ),
    # "nutzen Sie gerne unser Kontaktformular" is an offer
    FORM_ASK: (
        r"kontakt\w*\s+(?:\S+\s+)?(?:gerne|gern|jederzeit|auch)\b"
        r"|\b(?:gerne|gern|jederzeit|auch)\b.*\bkontakt|\bfeel\s+free\b"
    ),
    # "keine weiteren Daten" is an answer, "ohne weitere Angaben ... nicht" an ask
    "more data": (
        r"^(?!.*\b(?:ohne|without|benötig\w*|brauchen|bitte\w*|senden|teilen|mitteil\w*"
        r"|nachreichen|erforderlich|need\w*|require\w*|provide|send)\b)"
        r".*\b(?:kein\w*|nicht|no|not)\b"
    ),
    CONFIRM_ASK: r"abmelden|abzumelden|abbestellen|newsletter|unsubscribe",
    "a signature": (
        r"ohne\s+(?:\S+\s+)?unterschrift\s+(?:\S+\s+)?(?:gültig|wirksam)"
        r"|maschinell|automatisch\s+erstellt"
    ),
}

# A completed statement: an auxiliary of the past or of a finished state before
# (or, in a "dass" clause, after) the participle. Conditions, "werden" and
# negations are vetoed below.
_AUX = r"(?:wurden|wurde|sind|ist|haben|hat|habe|hatten|hatte|waren|war)"
_GONE = r"(?:gelöscht|entfernt|anonymisiert)"
_CARRIED_OUT = r"(?:vorgenommen|durchgeführt|veranlasst|umgesetzt|abgeschlossen|ausgeführt|erfolgt)"
_NOTED = (
    r"(?:vermerkt|berücksichtigt|umgesetzt|eingetragen|registriert|gespeichert|bearbeitet"
    r"|erfasst|aufgenommen|hinterlegt)"
)
_EN_GONE = r"(?:deleted|erased|removed|anonymi[sz]ed)"
# Off a mailing list is an advertising block, not deleted: "aus unseren Verteilern
# entfernt", "removed you from our mailing list" (but "gelöscht und aus dem
# Verteiler entfernt" is deleted, and so is "aus unseren Adresslisten gelöscht").
_LIST = (
    r"(?:\S*(?:verteiler|newsletter|werbeliste|mailingliste|e-?mail-?liste)\w*"
    r"|(?:mailing|e-?mail|marketing|newsletter|distribution)[- ]?lists?\b|mailings?\b(?![- ]?list))"
    r"(?![- ]?(?:datenbank|database|system))"
)
# a word of the same phrase: not "aus der Datenbank und dem Verteiler", "Systemen, Verteilern"
_WORD = r"(?:(?!(?:und|and|sowie)\b)[^\s,;]+\s+)"
_OFF_A_LIST = [
    rf"\b(?:aus|von|from)\s+{_WORD}{{0,3}}?{_LIST}\s+{_WORD}?{_GONE}\b",
    rf"\b(?:{_GONE}|{_EN_GONE})\s+{_WORD}{{0,3}}?(?:aus|von|from)\s+{_WORD}{{0,3}}?{_LIST}",
]
_BESTAETIGEN_WIR = r"\b(?:wir\s+bestätigen|bestätigen\s+wir)"
# label -> (patterns that need data as their subject, patterns that name it)
_DONE: dict[str, tuple[list[str], list[str]]] = {
    "deleted": (
        [
            rf"\b{_AUX}\b{_words(8)}\s+{_GONE}\b",
            rf"\b{_GONE}(?:\s+worden)?\s+{_AUX}\b",
            rf"\b(?:has|have|had)\s+(?:\S+\s+){{0,2}}?been\s+(?:\S+\s+){{0,2}}?{_EN_GONE}\b",
            rf"\b(?:was|were)\s+(?:\S+\s+){{0,2}}?{_EN_GONE}\b",
            rf"\bwe(?:\s+have|'ve)?\s+(?:\S+\s+){{0,2}}?{_EN_GONE}\b",
        ],
        [
            rf"\blöschung\w*{_words(6)}\s+(?:wurden?|ist|sind|haben\s+wir|hat)"
            rf"{_words(3)}\s+{_CARRIED_OUT}\b",
            rf"\b(?:haben|hat|habe)\b{_words(8)}\s+\S*löschung\w*{_words(6)}\s+{_CARRIED_OUT}\b",
            rf"\blöschung\w*{_words(6)}\s+{_CARRIED_OUT}\s+(?:wurden?|ist|sind|haben|hat)\b",
            rf"{_BESTAETIGEN_WIR}{_words(3)}\s+(?:die|eine)\s+(?:\S+\s+)?löschung\b",
            rf"\b(?:deletion|erasure)\b{_words(5)}\s+(?:has\s+been|was)\s+(?:\S+\s+){{0,2}}?"
            r"(?:completed|carried\s+out|executed)\b",
        ],
    ),
    "advertising block": (
        [
            rf"\b{_AUX}\b{_words(8)}\s+gesperrt\b",
            rf"\bgesperrt(?:\s+worden)?\s+{_AUX}\b",
            r"\b(?:has|have)\s+(?:\S+\s+){0,2}?been\s+(?:\S+\s+){0,2}?"
            r"(?:blocked|suppressed|opted\s+out)\b",
            r"\b(?:have|has|were|was)\s+(?:\S+\s+){0,3}?opted\s+(?:\S+\s+)?out\b",
        ],
        [
            r"\b(?:werbesperr\w*|sperrvermerk\w*|sperrliste\w*|sperrdatei\w*|robinson\w*)"
            rf"{_words(8)}\s+(?:eingerichtet|eingetragen|aufgenommen|gesetzt|hinterlegt|vermerkt"
            r"|angelegt|veranlasst|erfasst|aktiviert)\b",
            rf"\bsperrung\w*{_words(6)}\s+(?:wurden?|ist|sind|haben\s+wir|hat){_words(3)}\s+"
            rf"(?:{_CARRIED_OUT}|eingerichtet)\b",
            r"\bwe(?:\s+have|'ve)?\s+(?:\S+\s+){0,3}?(?:added|placed|put)\s+(?:\S+\s+){0,5}?"
            r"(?:suppression|do[- ]not[- ](?:contact|mail)|opt[- ]out|block)\s*list\b",
            *_OFF_A_LIST,
        ],
    ),
    "objection noted": (
        [],
        [
            rf"widerspruch\w*{_words(6)}\s+(?:wurden?|ist|sind|haben\s+wir|hat){_words(3)}"
            rf"\s+{_NOTED}\b",
            rf"\b(?:haben|hat|habe)\b{_words(6)}\s+\S*widerspruch\w*{_words(6)}\s+{_NOTED}\b",
            rf"widerspruch\w*{_words(6)}\s+{_NOTED}\s+(?:wurden?|ist|sind|haben|hat)\b",
            rf"{_BESTAETIGEN_WIR}{_words(3)}\s+(?:ihren|den)\s+(?:\S+\s+)?\S*widerspruch",
            rf"\bobjection\b{_words(5)}\s+(?:has\s+been|was)\s+(?:\S+\s+){{0,2}}?"
            r"(?:recorded|noted|registered|implemented)\b",
        ],
    ),
    "no data stored": (
        [],
        [
            rf"\b(?:keine|nicht)\s+(?:\S+\s+){{0,2}}?daten{_words(5)}\s+"
            r"(?:gespeichert|vorliegen|vor|verarbeitet|bekannt|erfasst|vorhanden|gefunden)\b",
            r"\b(?:wir\s+(?:speichern|verarbeiten|haben|besitzen|führen)"
            r"|(?:speichern|verarbeiten|haben|besitzen|führen)\s+wir)\s+(?:\S+\s+){0,3}?keine\s+"
            r"(?:\S+\s+){0,2}?daten\b",
            r"\bkeine\s+daten\s+zu\s+ihrer\s+person\b",
            r"\bsind\s+(?:\S+\s+){0,4}?nicht\s+(?:gespeichert|bekannt|erfasst|registriert|vorhanden)\b",
            r"\bwe\s+(?:do\s+not|don't|did\s+not|didn't)\s+(?:currently\s+)?"
            r"(?:hold|store|have|process|keep)\s+(?:\S+\s+){0,2}?(?:personal\s+)?"
            r"(?:data|information|records?)\b",
            r"\bwe\s+(?:have|hold)\s+no\s+(?:personal\s+)?(?:data|information|records?)\b",
            r"\bno\s+(?:personal\s+)?(?:data|information|records?)\s+(?:\S+\s+){0,4}?"
            r"(?:found|stored|held|on\s+file)\b",
        ],
    ),
    "access answered": (
        [],
        [
            r"\b(?:datenkopie|selbstauskunft|datenübersicht|auskunft)\s+"
            r"(?:finden\s+sie\s+|erhalten\s+sie\s+)?(?:anbei|im\s+anhang)\b",
            r"\b(?:anbei|im\s+anhang)\s+(?:erhalten\s+sie\s+|finden\s+sie\s+"
            r"|(?:übersenden|senden)\s+wir\s+ihnen\s+)?(?:die\s+|ihre\s+|eine\s+)?(?:gewünschte\s+)?"
            r"(?:auskunft|datenkopie|selbstauskunft|datenübersicht|übersicht)\b",
            r"\bplease\s+find\s+(?:attached|enclosed)\s+(?:\S+\s+){0,3}?"
            r"(?:copy|report|overview)\s+of\s+(?:\S+\s+){0,2}?(?:data|information)\b",
        ],
    ),
}
# Done only if the sentence is neither conditional nor temporary ...
_NOT_FINAL = re.compile(
    r"\b(?:sobald|bevor|ehe|erst\s+(?:nach|wenn|dann|sobald)|nach\s+(?:dem\s+|der\s+)?"
    r"(?:eingang|erhalt|vorlage|zusendung|übersendung|übermittlung|bestätigung|klärung)"
    r"|vorsorglich\w*|vorläufig\w*|vorübergehend\w*|vorerst|einstweilen|zunächst"
    r"|bis\s+zur\s+(?:\S+\s+)?(?:klärung|prüfung|identifizierung|identifikation|bestätigung"
    r"|vorlage|verifizierung|bearbeitung|entscheidung)|bis\s+auf\s+weiteres"
    r"|once|as\s+soon\s+as|before|after\s+(?:receiving|receipt|we\s+(?:have\s+)?receive)"
    r"|upon\s+receipt|until|pending|temporar\w*|provisional\w*|for\s+now)\b",
    re.IGNORECASE,
)
# ... and its clause, up to the statement, has no negation, future or condition
_VETO = re.compile(
    r"\b(?:nicht|nie|niemals|kein\w*|not|never|no|none|cannot|can't|werden|wird|würden?"
    r"|können|kann|könnten?|müssen|muss|sollen|soll|sollten?|dürfen|darf|möchten|will|would"
    r"|could|should|shall|wenn|falls|sofern|ob|if|unless|whether)\b",
    re.IGNORECASE,
)
_AFTER_VETO = re.compile(
    r"\s*(?:werden|wird|würden?|zu|sein|können|kann|könnten|müssen|muss|sollen|soll|sollten"
    r"|dürfen)\b",
    re.IGNORECASE,
)
# "keine Daten gespeichert" is the statement itself: only conditions and doubt veto it
_NO_DATA_VETO = re.compile(
    r"\b(?:wenn|falls|sofern|ob|if|unless|whether|werden|wird|will|können|kann|can|cannot"
    r"|ausreichend\w*|genügend|genug|eindeutig\w*|enough|sufficient\w*)\b",
    re.IGNORECASE,
)
_NO_DATA_SENTENCE_VETO = re.compile(
    r"identifizier|zuordn|zuzuordnen|identify|\bmatch|locate\s+you", re.IGNORECASE
)
# "Ihre E-Mail wurde gelöscht" (an auto-reply) deletes no data of yours
_DATA_NOUN = re.compile(
    r"daten|adresse|anschrift|konto|account|eintr(?:ag|äge)|informationen|angaben|profil"
    r"|person|kontakt|\bsie\b|\bdata\b|information|records?\b|details|\byou\b",
    re.IGNORECASE,
)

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

# Delivery reports: only a failed delivery is a bounce. A delayed delivery or
# a read receipt is an automatic message. The report fields (Action:, Status:)
# count first; without them, wording only a failure has, then wording of a
# delay or receipt ("could not be delivered for 4 hours" is a delay); anything
# else counts as a bounce: a missed one would wait a month for nothing.
_DSN_FAILED = re.compile(
    r"^\s*(?:action\s*:\s*failed\b|status\s*:\s*5\.\d{1,3}\.\d{1,3})",
    re.IGNORECASE | re.MULTILINE,
)
_DSN_NOT_FAILED = re.compile(
    r"^\s*action\s*:\s*(?:delayed|delivered|relayed|expanded)\b", re.IGNORECASE | re.MULTILINE
)
_FAILED_TEXT = re.compile(
    r"permanent(?:ly)?\s+(?:error|failure|failed)|undeliverable|unzustellbar"
    r"|address\s+not\s+found|user\s+unknown|unknown\s+user|no\s+such\s+user"
    r"|mailbox\s+not\s+found|does\s+not\s+exist|existiert\s+nicht"
    r"|\b5\d\d[\s-]+5\.\d{1,3}\.\d{1,3}\b",
    re.IGNORECASE,
)
_NOT_FAILED_TEXT = re.compile(
    r"delayed|verzögert|warning\s+only|nur\s+eine\s+warnung|not\s+yet\s+been\s+delivered"
    r"|(?:noch|bisher)\s+nicht\s+zugestellt|will\s+(?:keep|continue\s+to)\s+try|will\s+retry"
    r"|will\s+be\s+retried|wird\s+(?:weiterhin|erneut)\s+versucht"
    r"|delivery\s+attempts\s+will\s+continue"
    r"|temporary\s+problem|lesebestätigung|empfangsbestätigung|read\s+receipt|return\s+receipt"
    r"|disposition-notification|^\s*disposition\s*:|was\s+(?:read|displayed)"
    r"|wurde\s+(?:\S+\s+){0,4}?(?:gelesen|angezeigt)\b|(?:gelesen|angezeigt)\s+(?:wurde|worden)",
    re.IGNORECASE | re.MULTILINE,
)
_RECEIPT_SUBJECT = re.compile(
    r"^(?:gelesen|ungelesen|nicht\s+gelesen|read|not\s+read|unread)\s*:", re.IGNORECASE
)

# Quotes: "> " lines, "Am ... schrieb ...:" headers, "Original Message" lines and
# Outlook "Von:/Gesendet:" blocks.
_REPLY_HEADER = re.compile(
    r"(?:(?:am|on)\s.{3,200}?\b(?:schrieb|wrote)\b.{0,200}"
    r"|.{1,200}?\b(?:schrieb|wrote)(?:\s+(?:am|on)\s.{3,80})?)\s*:",
    re.IGNORECASE,
)
_QUOTE_START = re.compile(
    r"-{2,}\s*(?:original|ursprüngliche|weitergeleitete|forwarded)\s*[- ]?(?:nachricht|message)"
    r"|(?:anfang\s+der\s+weitergeleiteten\s+nachricht|begin\s+forwarded\s+message)\s*:"
    # Outlook flattened from HTML: "Von: ... Gesendet: ..." on one line
    r"|\b(?:von|from):\s[^\n]{1,200}?\s(?:gesendet|sent):\s"
    # Gmail flattened from HTML: "Am ... schrieb Name <a@b>:"
    r"|\b(?:am|on)\s[^\n]{3,150}?\b(?:schrieb|wrote)\s[^\n]{0,150}?<\s*[^<>\s]+@[^<>\s]+\s*>\s*:",
    re.IGNORECASE,
)
_HEADER_FROM = re.compile(r"(?:von|from)\s*:", re.IGNORECASE)
_HEADER_NEXT = re.compile(r"(?:gesendet|sent|datum|date)\s*:", re.IGNORECASE)

_SENTENCE_END = re.compile(r"(?<=[.!?;])\s+")
_ABBREVIATION = re.compile(
    r"(?:\b(?:art|abs|nr|bzw|ggf|vgl|inkl|zzgl|ca|str|hr|fr|dr|mr|mrs|ms|no|lit|gem|ziff"
    r"|bspw|evtl|usw|etc|ff|tel|ehem|sog|[a-z])|\d)\.$",
    re.IGNORECASE,
)
_CLAUSE_SEP = re.compile(r"[,:()\[\]\u2013\u2014]|\s-\s")  # en and em dash too


@dataclass(frozen=True)
class Verdict:
    status: str
    note: str
    by_post: bool = False  # the broker wants a letter by post (maybe next to other asks)
    # The company keeps the data blocked instead of deleting it (a Sperrvermerk):
    # "sure" when it says so plainly, "maybe" when the page should only ask you.
    blocked: str | None = None


def _compiled(patterns: list[str]) -> re.Pattern[str]:
    return re.compile("|".join(f"(?:{p})" for p in patterns), re.IGNORECASE)


_ASK_RES = [(label, _compiled(patterns)) for label, patterns in _ASKS.items()]
_CLOSING_RE = _compiled(_CLOSING)
_NOT_REQUIRED_RE = re.compile(_NOT_REQUIRED, re.IGNORECASE)
_ASK_EXCEPTION_RES = {label: re.compile(p, re.IGNORECASE) for label, p in _ASK_EXCEPTIONS.items()}
_DONE_RES = [
    (label, _compiled(needs_noun) if needs_noun else None, _compiled(named))
    for label, (needs_noun, named) in _DONE.items()
]
_OFF_A_LIST_RE = _compiled(_OFF_A_LIST)


def own_text(text: str) -> str:
    """The reply without the quoted mails (our letter has every keyword).

    "> " lines are dropped; a reply header ("Am ... schrieb ...:"), an
    "Original Message" line or an Outlook "Von:/Gesendet:" block cuts off the
    rest. "Am 07.12. schrieben Sie uns, dass ..." is the broker's own text.
    """
    lines = text.splitlines()
    kept: list[str] = []
    for i, raw in enumerate(lines):
        line = raw.strip()
        if line.startswith(">"):
            continue
        following = [n.strip() for n in lines[i + 1 : i + 5]]
        if _is_reply_header(line, following[0] if following else ""):
            rest = [n for n in following if n]
            if rest and rest[0].startswith(">"):
                continue  # the quote below is marked line by line
            break
        if (
            _HEADER_FROM.match(line)
            and any(_HEADER_NEXT.match(n) for n in following)
            and any(k.strip() for k in kept)  # at the very top it heads the broker's own mail
        ):
            break
        found = _QUOTE_START.search(raw)
        if found:
            kept.append(raw[: found.start()])
            break
        kept.append(raw)
    return "\n".join(kept)


def _is_reply_header(line: str, following: str) -> bool:
    if not line:
        return False
    if _REPLY_HEADER.fullmatch(line):
        return True
    # wrapped over two lines ("... schrieb Max Mustermann <" / "max@example.org>:")
    return bool(following) and bool(_REPLY_HEADER.fullmatch(f"{line} {following}"))


def _sentences(*texts: str) -> list[str]:
    """Sentences (wrapped lines joined), each without its closing line."""
    sentences: list[str] = []
    for text in texts:
        for paragraph in re.split(r"\n\s*\n", text):
            current = ""
            for piece in _SENTENCE_END.split(" ".join(paragraph.split())):
                current = f"{current} {piece}" if current else piece
                if not _ABBREVIATION.search(current):
                    sentences.append(current)
                    current = ""
            if current:
                sentences.append(current)
    result = []
    for sentence in sentences:
        closing = _CLOSING_RE.search(sentence)
        kept = sentence[: closing.start()] if closing else sentence
        if kept.strip():
            result.append(kept)
    return result


def _matches(regex: re.Pattern[str], text: str) -> Iterator[re.Match[str]]:
    """Every match, overlapping ones too: a vetoed match must not hide a later one."""
    pos = 0
    while (found := regex.search(text, pos)) is not None:
        yield found
        pos = found.start() + 1


def _clause_start(sentence: str, pos: int) -> int:
    start = 0
    for sep in _CLAUSE_SEP.finditer(sentence, 0, pos):
        start = sep.end()
    return start


def _clause(sentence: str, found: re.Match[str]) -> str:
    sep = _CLAUSE_SEP.search(sentence, found.end())
    return sentence[_clause_start(sentence, found.start()) : sep.start() if sep else None]


def _asks(sentences: list[str]) -> list[str]:
    """What the broker asks for, most specific first."""
    return [label for label, regex in _ASK_RES if _asked(label, regex, sentences)]


def _asked(label: str, regex: re.Pattern[str], sentences: list[str]) -> bool:
    exception = _ASK_EXCEPTION_RES.get(label)
    for sentence in sentences:
        for found in _matches(regex, sentence):
            clause = _clause(sentence, found)
            if _NOT_REQUIRED_RE.search(clause):
                continue
            if exception is not None and exception.search(clause):
                continue
            return True
    return False


def _completed(sentence: str, found: re.Match[str], *, no_data: bool) -> bool:
    head = sentence[_clause_start(sentence, found.start()) : found.end()]
    if no_data:
        return not (_NO_DATA_VETO.search(head) or _NO_DATA_SENTENCE_VETO.search(sentence))
    return not (_VETO.search(head) or _AFTER_VETO.match(sentence, found.end()))


def _done(sentences: list[str]) -> list[str]:
    """What the broker says it has done, in the order of the table."""
    final = [s for s in sentences if not _NOT_FINAL.search(s)]
    return [
        label
        for label, needs_noun, named in _DONE_RES
        if _confirmed(label, needs_noun, named, final)
    ]


def _confirmed(
    label: str,
    needs_noun: re.Pattern[str] | None,
    named: re.Pattern[str],
    sentences: list[str],
) -> bool:
    no_data = label == "no data stored"
    if label == "deleted":  # blanked to the same length, so a later "gelöscht" still counts
        sentences = [_OFF_A_LIST_RE.sub(lambda m: " " * len(m[0]), s) for s in sentences]
        # "gesperrt statt gelöscht", "instead of deleting": no deletion
        sentences = [_INSTEAD_OF_DELETION.sub(lambda m: " " * len(m[0]), s) for s in sentences]
    for sentence in sentences:
        for found in _matches(named, sentence):
            if _completed(sentence, found, no_data=no_data):
                return True
        if needs_noun is None:
            continue
        for found in _matches(needs_noun, sentence):
            if _completed(sentence, found, no_data=no_data) and _DATA_NOUN.search(
                _clause(sentence, found)
            ):
                return True
    return False


def _delivery_failed(mail: IncomingMail) -> bool:
    """For a delivery report: did delivery fail? An unclear one counts as failed."""
    if _DSN_FAILED.search(mail.text):
        return True
    if _DSN_NOT_FAILED.search(mail.text):
        return False
    if _FAILED_TEXT.search(mail.text):
        return True
    return not (_NOT_FAILED_TEXT.search(mail.text) or _RECEIPT_SUBJECT.match(mail.subject))


# A Sperrvermerk: the company blocks the data instead of deleting it. Words that also
# stand in plain deletion confirmations (Werbesperre, Robinsonliste, Sperrliste) do
# not count; a hint needs the block of the data itself, "sure" also "instead of
# deletion" in the same sentence, said as a fact (no negation, condition or offer).
_BLOCK_TERM = re.compile(
    r"\bsperrvermerk\w*"
    r"|\beinschränkung\s+der\s+verarbeitung\b"
    r"|\bverarbeitung\b(?:\s+\S+){0,6}?\s+eingeschränkt\b"
    r"|\bsperrung\s+(?:ihrer|der)\s+(?:personenbezogenen\s+)?daten\b"
    r"|\bdaten\b(?:\s+\S+){0,6}?\s+gesperrt\b"
    r"|\brestrict(?:ion\s+of|ed)\s+(?:the\s+)?processing\b"
    r"|\bdata\b(?:\s+\S+){0,5}?\s+(?:blocked|restricted)\b"
    r"|\b(?:blocked|restricted)\s+(?:\S+\s+){0,3}?data\b",
    re.IGNORECASE,
)
_INSTEAD_OF_DELETION = re.compile(
    r"\b(?:statt|anstatt|anstelle|an\s+stelle)\s+(?:einer\s+|der\s+)?(?:\S+\s+)?löschung\b"
    r"|\b(?:statt|anstatt|anstelle)\s+(?:\S+\s+)?gelöscht\b"
    r"|\b(?:statt|anstatt)\b(?:\s+\S+){0,4}?\s+zu\s+löschen\b"
    r"|\bnicht\b(?!\s+(?:nur|bloß|lediglich|allein)\b)(?:\s+\S+){0,5}?\s+gelöscht\w*"
    r"\s*,?\s*sondern\b"
    r"|\bkeine\s+(?:\S+\s+)?löschung\b(?:\s+\S+){0,6}?\s*,?\s*sondern\b"
    r"|\bund\s+nicht\s+gelöscht\b"
    r"|\b(?:instead\s+of|rather\s+than)\s+(?:being\s+)?"
    r"(?:delet(?:ing|ion|ed)|eras(?:ing|ure|ed))\b",
    re.IGNORECASE,
)
_BLOCK_VETO = re.compile(
    r"\bkeine?[nr]?\s+(?:einschränkung|sperr)"
    r"|\bno\s+(?:restriction|block)"
    r"|\b(?:einschränkung|sperr\w*|restriction)\b[^.]{0,60}?\b(?:nicht|not)\s+"
    r"(?:in\s+betracht|möglich|erforderlich|notwendig|vorgesehen|possible|necessary|required)\b",
    re.IGNORECASE,
)
# Not a fact about this person's data: negated, a condition, an offer, the future.
_NOT_A_FACT = re.compile(
    r"\b(?:nicht|nie|niemals|kein\w*|not|never|cannot"
    r"|wird|werden|würde\w*|kann|können|könnte\w*|soll\w*|müsste\w*|dürfen"
    r"|sofern|soweit|falls|wenn|ob|auf\s+wunsch|verlangen"
    r"|will|would|can|could|may|might|shall|should|if|unless|whether|upon\s+request)\b"
    r"|n't\b",
    re.IGNORECASE,
)
# "damit Ihre Adresse nicht erneut angekauft wird": a purpose, no negation of the block.
_PURPOSE = re.compile(r"\b(?:damit|so\s+that|in\s+order\s+to)\b[^,;]*", re.IGNORECASE)
_ADVERTISING = re.compile(r"\bwerb\w*|\badvertis\w*|\bmarketing\b|\brobinson\w*", re.IGNORECASE)
# The list of rights in many replies ("Recht auf ... Einschränkung der Verarbeitung").
_RIGHTS = re.compile(
    r"\brecht(?:e|s)?\s+(?:auf|zur|zum)\b|\bihre\s+rechte\b|\brights?\s+to\b"
    r"|\bberichtigung|\bdatenübertragbarkeit|\brectification|\bportability"
    r"|\b(?:löschung|erasure|deletion)\s*(?:,|oder|bzw\.?|or)\s*(?:die\s+|der\s+|the\s+)?"
    r"(?:einschränkung|sperrung|restriction)\b",
    re.IGNORECASE,
)


# An answer to an erasure request that keeps name and address for good on the company's
# blocklist (Art. 21(3) GDPR) and speaks of no deletion: the block, kept instead of the
# deletion. "dauerhaft" and stored or blocked in one sentence, the blocklist in it or in
# the sentence before. To an objection or an access request this is the usual
# confirmation, so it counts only for an erasure, and only when the mail confirms no
# objection and says nothing of a deletion (any word for it, not only a confirmation).
_LIST_KEPT = re.compile(r"\b(?:werbe-?)?sperr(?:liste|datei)\w*", re.IGNORECASE)
_FOR_GOOD = re.compile(r"\bdauerhaft\w*", re.IGNORECASE)
_STORED = re.compile(
    r"\b(?:ge)?speicher(?:n|t|te|ten)\b|\b(?:ge)?sperr(?:en|t|te|ten)\b", re.IGNORECASE
)
_ANY_DELETION = re.compile(
    r"lösch\w*|gelöscht|\bentfern\w*|\banonymisier\w*|\bvernicht\w*|\b(?:ge)?tilg\w*"
    r"|\b(?:nachgekommen|entsprochen|umgesetzt|ausgeführt|erledigt|durchgeführt|vollzogen"
    r"|bearbeitet|veranlasst)\b|\bnicht\s+mehr\s+(?:\S+\s+){0,4}?"
    r"(?:gespeichert|vorhanden|vor)\b|\baus\s+(?:\S+\s+){0,2}?(?:bestand|datenbank)\w*",
    re.IGNORECASE,
)
# Naming the request is no deletion ("Ihr Antrag auf Löschung vom ...", "Ihre
# Löschanfrage"); what it says was done with it still counts (umgesetzt, bearbeitet).
_DELETION_REQUEST = re.compile(
    r"\b(?:antrag|anfrage|ersuchen|schreiben|anliegen|e-?mail|nachricht|wunsch|begehren)\w*"
    r"\s+(?:auf|zur|nach|um|bezüglich|betreffend|wegen)\s+(?:\S+\s+){0,2}?löschung\w*"
    r"|\blösch(?:ungs)?(?:antrag|anfrage|ersuchen|begehren|wunsch|auftrag)\w*",
    re.IGNORECASE,
)
# A negation, a condition, an offer, a rule in general, a question (not the future:
# "werden ... gespeichert" is the usual way to say it).
_NOT_SAID = re.compile(
    r"\b(?:nicht|nie|niemals|kein\w*|sofern|soweit|falls|wenn|ob|auf\s+wunsch"
    r"|kann|können|könnte\w*|würde\w*|möchte\w*|verlangen|wünschen"
    r"|bei\s+(?:einem|einer)|im\s+falle?|für\s+den\s+fall|nach\s+(?:einem|einer)"
    r"|einwilligung|zustimmung|vorausgesetzt|es\s+sei\s+denn|bieten|anbieten|empfehl\w*"
    r"|soll\w*|alternativ|grundsätzlich|generell|in\s+der\s+regel|gerne?|üblicherweise)\b"
    r"|\?",
    re.IGNORECASE,
)
# "damit Sie keine Werbung mehr erhalten", "sodass ...": the reason, not the statement
_REASON = re.compile(r"\b(?:damit|sodass|so\s+dass)\b[^,;?]*", re.IGNORECASE)


def _kept_on_the_list(mail: IncomingMail) -> bool:
    """Name and address kept for good on the blocklist, said as a fact (see above)."""
    if mail.auto_submitted:
        return False
    text = own_text(mail.text)
    sentences = _sentences(mail.subject, text)
    if "objection noted" in _done(sentences):
        return False  # the mail answers the objection too
    # (not the subject: a reply carries ours, "Antrag auf Löschung")
    if _ANY_DELETION.search(_DELETION_REQUEST.sub(" ", _INSTEAD_OF_DELETION.sub(" ", text))):
        return False
    for paragraph in re.split(r"\n\s*\n", text):
        said = _sentences(paragraph)
        for i, sentence in enumerate(said):
            core = _REASON.sub(" ", sentence)
            if not (_FOR_GOOD.search(core) and _STORED.search(_LIST_KEPT.sub(" ", core))):
                continue
            named = [core] if _LIST_KEPT.search(core) else []
            if not named and i > 0 and _LIST_KEPT.search(_REASON.sub(" ", said[i - 1])):
                named = [_REASON.sub(" ", said[i - 1]), core]
            if named and not any(_NOT_SAID.search(c) for c in named):
                return True
    return False


def blocked_instead(mail: IncomingMail, kind: str | None = None) -> str | None:
    """Does the company keep the data blocked instead of deleting it? "sure", "maybe"
    (worth a look) or None. Only the company's own text counts, not a quoted letter.
    ``kind``: the request the mail answers (a blocklist entry counts for an erasure)."""
    sentences = _sentences(mail.subject, own_text(mail.text))
    sure = hint = False
    for sentence in sentences:
        core = _PURPOSE.sub(" ", sentence)  # without "damit Sie keine Werbung mehr erhalten"
        if not _BLOCK_TERM.search(core) or _ADVERTISING.search(core) or _RIGHTS.search(core):
            continue
        instead = _INSTEAD_OF_DELETION.search(core)
        if instead is None and _ADVERTISING.search(sentence):
            continue  # a block for the advertising it names
        hint = True
        if instead is None or _BLOCK_VETO.search(core):
            continue
        if not _NOT_A_FACT.search(_INSTEAD_OF_DELETION.sub(" ", core)):
            sure = True
    if not sure and kind == "erasure" and _kept_on_the_list(mail):
        sure = True
    if sure and not any(label in ERASED for label in _done(sentences)):
        return "sure"  # (a deletion or "no data" in the same mail: you decide)
    return "maybe" if hint else None


def classify(mail: IncomingMail, kind: str) -> Verdict:
    verdict = _classify(mail, kind)
    if mail.bounce:
        return verdict
    blocked = blocked_instead(mail, kind)
    if blocked == "sure" and (verdict.status == ACTION or verdict.note == ACK_NOTE):
        blocked = "maybe"  # it asks for something, or only confirms receipt: you decide
    return replace(verdict, blocked=blocked) if blocked else verdict


def _classify(mail: IncomingMail, kind: str) -> Verdict:
    if mail.bounce:
        return (
            Verdict(ACTION, BOUNCE_NOTE) if _delivery_failed(mail) else Verdict(REPLY, NOTICE_NOTE)
        )
    text = own_text(mail.text)
    sentences = _sentences(mail.subject, text)
    asks = _asks(sentences)
    if asks:
        return Verdict(ACTION, f"The broker asks for {asks[0]}.", by_post=POST_ASK in asks)
    done = _done(sentences)
    if kind == "erasure":
        erased = [label for label in done if label in ERASED]
        if done and not erased:
            return Verdict(REPLY, NO_DELETION_NOTE.format(done[0]))
        done = erased
    if done:
        return Verdict(DONE, f"Looks done ({done[0]}).")
    # an automated deletion confirmation is checked above, as any other mail
    if mail.auto_submitted or _ACK_RE.search(f"{mail.subject}\n{text}"):
        return Verdict(REPLY, ACK_NOTE)
    if kind == "access" and mail.attachments:
        return Verdict(DONE, "Answer with attachment, probably the access copy.")
    return Verdict(REPLY, "Reply received; read it and set the status.")


# A forward: the subject starts with a forward marker (not with a reply's), or the
# text holds the header block mail programs put above a forwarded mail.
_FORWARD_SUBJECT_RE = re.compile(r"^\s*(?:fwd?|wg|wtr|tr)\s*(?:\[\d+\])?\s*:", re.IGNORECASE)
_REPLY_SUBJECT_RE = re.compile(r"^\s*(?:re|aw|antw|sv|vs)\s*(?:\[\d+\])?\s*:", re.IGNORECASE)
_FORWARD_TEXT_RE = re.compile(
    r"-{2,}\s*(?:forwarded message|weitergeleitete nachricht)\s*-{2,}"
    r"|^\s*(?:begin forwarded message|anfang der weitergeleiteten nachricht)\s*:",
    re.IGNORECASE | re.MULTILINE,
)


def is_forward(subject: str, text: str) -> bool:
    """Whether a mail forwards another one (say a company's reply you forwarded from
    another mailbox of yours) rather than answering it."""
    if _FORWARD_SUBJECT_RE.match(subject):
        return True
    return not _REPLY_SUBJECT_RE.match(subject) and bool(_FORWARD_TEXT_RE.search(text))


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
