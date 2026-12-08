"""Companies that want requests through their own web form.

Some companies answer a mailed request with "use our web form". Every form
here was checked by hand (read only, nothing sent) on the date given. Most
have a human check (CAPTCHA, Turnstile), so the app only shows the link and
the values to copy on its page, and a to-do. When you sent the form,
"Submitted via the web form" keeps that as a message of the request and
starts its month again.

A form without a human check (``auto``, today only Growbots' objection form)
the app sends by itself when ``submit_web_forms`` is on, once, and keeps the
answer page as proof. With ``open_confirmation_links`` it then opens the
confirmation link of the company's mail once, only on the company's own
domains (``link_domains``) and within LINK_DAYS of its own submission.

A form takes only the kinds it lists. For the others the mailed request
stands, and the company's own privacy notice says so (``by_mail``).
"""

from __future__ import annotations

import html
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from http.client import HTTPException
from urllib.parse import urljoin, urlsplit

from . import replies
from .config import Identity
from .store import Request
from .webclient import Http, Page

# The note on a request whose company asks for its web form.
FORM_NOTE = "The company asks for its web form; the link and the values are on the page."
# The company points to a form that does not take this kind of request.
OTHER_FORM_NOTE = (
    "The company points to its web form, which does not take this request; see the page."
)
NOT_IN_OPTIONS = "(not in the options)"
# The classification of the message "Submitted via the web form" keeps: "<kind>, web form".
SUBMITTED = ", web form"
NOT_SENT = ", web form not sent"  # the app tried, nothing went out
SENDING = ", web form sending"  # written before the app sends: never twice, even after a crash
LINK_OPENED = ", confirmation link"
APP_SENT = "Sent by the app via"  # how the body of the app's own submission starts
APP_SENT_NOTE = "Sent by the app via the web form on {day}."
UNSURE_NOTE = (
    "The app sent the web form, but its answer page did not confirm it; check it and send it "
    "by hand if needed."
)
FAILED_NOTE = "The app could not send the web form ({problem}); send it by hand."
LINK_OPENED_NOTE = "The app opened the confirmation link on {day}."
LINK_MORE_NOTE = (
    "The app opened the confirmation link, but the page asks for more ({problem}); open the "
    "link in the company's mail yourself."
)
LINK_DAYS = 14  # a confirmation mail later than this after the form is left to you
MAX_PROOF = 20000  # characters of an answer page kept as proof
_LINK_WORDS = ("confirm", "verif", "bestaetig", "bestätig", "activat", "optin", "opt-in")
# A confirmation page that says something went wrong, whatever else it says.
_LINK_FAILED = (
    "expired",
    "invalid",
    "not found",
    "not confirmed",
    "could not",
    "couldn't",
    "unable",
    "failed",
    "error",
    "abgelaufen",
    "ungültig",
    "nicht bestätigt",
    "nicht möglich",
    "fehlgeschlagen",
    "fehler",
)
_CHECKS = ("recaptcha", "hcaptcha", "turnstile", 'captcha-on-form-submit="true"')
_SCRIPT_RE = re.compile(r"<(script|style)\b.*?</\1\s*>", re.IGNORECASE | re.DOTALL)
_TAG_RE = re.compile(r"<[^>]+>")
_FBZX_RE = re.compile(r'name="fbzx"\s+value="(-?\d+)"')
# What the network may raise (urllib: OSError; a cut answer: HTTPException).
_NET_ERRORS = (OSError, ValueError, HTTPException)


@dataclass(frozen=True)
class GoogleForm:
    """A Google form with one e-mail field (the entry id) and no human check."""

    entry: str  # e.g. entry.1596228221
    done: tuple[str, ...]  # text of the answer page that confirms it, lower case
    # text of the page behind the confirmation link that confirms it, lower case
    link_done: tuple[str, ...] = ()


class NotSent(Exception):
    """The app did not send the form; ``retry`` if it may work later (network)."""

    def __init__(self, problem: str, *, retry: bool = False) -> None:
        super().__init__(problem)
        self.problem = problem
        self.retry = retry


@dataclass(frozen=True)
class Answer:
    """What a form or a confirmation link answered."""

    ok: bool
    status: int
    url: str
    text: str  # the page as text, for the proof
    problem: str = ""


@dataclass(frozen=True)
class Prepared:
    """A form checked and ready to send: where to and what."""

    target: str
    data: Mapping[str, str]


@dataclass(frozen=True)
class Field:
    """A form field and where its value comes from.

    ``source`` is one of email, name (the person the request is for), sender (who
    writes: the person or their representative), address, previous_addresses,
    birth_date, request_text, for_whom, zoominfo_right, profile:<host> (a profile
    URL from the person's options on that host), or empty for the fixed ``value``.
    """

    label: str
    source: str = ""
    value: str = ""
    hint: str = ""


@dataclass(frozen=True)
class WebForm:
    slug: str
    kinds: tuple[str, ...]
    url: str
    steps: str  # what to do on the form, beyond the values
    fields: tuple[Field, ...]
    checked: str  # when and where it was checked
    by_mail: str = ""  # why the other kinds stay with the mailed request
    auto: GoogleForm | None = None  # the app may send it itself (submit_web_forms)
    link_domains: tuple[str, ...] = ()  # where its confirmation links may lead


FORMS: Mapping[str, WebForm] = {
    form.slug: form
    for form in (
        WebForm(
            slug="contactout",
            kinds=("erasure",),
            url="https://contactout.com/optout",
            steps=(
                "Two steps, each with a human check. Enter the e-mail address; ContactOut "
                "mails you a link. On the page behind it give the name and the profile URL "
                "(find it with a web search for your name and contactout.com) and tick both "
                "boxes."
            ),
            fields=(
                Field("Email", "email"),
                Field("Full name", "name"),
                Field("Page URL (ContactOut profile)", "profile:contactout.com"),
                Field("LinkedIn URL", "profile:linkedin.com", hint="optional"),
                Field("Take down my profile / Remove my contact details", value="tick both"),
            ),
            checked="2026-12-08, contactout.com/optout and contactout.com/privacy_data_subjects",
            by_mail=(
                "ContactOut's form only removes the profile. Its privacy page names "
                "support@contactout.com for access and objection, so the mailed request stands."
            ),
        ),
        WebForm(
            slug="zoominfo",
            kinds=("erasure", "objection", "access"),
            url="https://www.zoominfo.com/trust-center/privacy-request",
            steps=(
                'Choose "Exercise your rights under privacy laws", fill in the values, tick '
                "both confirmations and pass the human check. No ID document is needed."
            ),
            fields=(
                Field("Country or region of residence", value="Germany"),
                Field("Email Address", "email"),
                Field("Request for", "for_whom"),
                Field("Right", "zoominfo_right"),
                Field("Description", "request_text"),
            ),
            checked="2026-12-08, zoominfo.com/trust-center/privacy-request",
        ),
        WebForm(
            slug="dealfront-group-gmbh",
            kinds=("erasure",),
            url="https://privacycockpit.leadfeeder.com/?locale=de-DE",
            steps=(
                "Enter the e-mail address (a hidden check runs). Open the access link Dealfront "
                "mails you and delete every record shown."
            ),
            fields=(Field("E-Mail-Adresse", "email"),),
            checked="2026-12-08, privacycockpit.dealfront.com and Dealfront's Art. 14 notice",
            by_mail=(
                "Dealfront's privacy cockpit only deletes. Its own Art. 14 notice names "
                "privacy@leadfeeder.com for all rights, so the mailed request stands."
            ),
        ),
        WebForm(
            slug="growbots",
            kinds=("objection",),
            url=(
                "https://docs.google.com/forms/d/e/"
                "1FAIpQLSfsJqs7OCQRQv3b1BkcJ5Sc2w0TO7s7D5rxSo_WMPFLQVLjsQ/viewform"
            ),
            steps=(
                "One field. Then click the confirmation link in Growbots' mail. Growbots "
                "says it usually does not handle requests from free mail addresses."
            ),
            fields=(Field("Email", "email"),),
            checked="2026-12-08, forms.gle/S7vW6zXPwgtnZ9ZF9 and growbots.com/privacy",
            by_mail=(
                "Growbots' form takes only the objection; the form itself names "
                "privacy@growbots.com for erasure and access, so the mailed request stands."
            ),
            auto=GoogleForm(
                entry="entry.1596228221",
                done=("confirmation link", "sent an email to your address"),
                link_done=("confirmed", "verified", "bestätigt", "successfully"),
            ),
            link_domains=("growbots.com",),
        ),
        WebForm(
            slug="rocketreach",
            kinds=("erasure", "objection", "access"),
            url="https://verasafe.com/public-resources/contact-data-protection-representative/",
            steps=(
                "VeraSafe is RocketReach's EU representative and passes the request on; the "
                "answer comes from RocketReach. A browser check comes first."
            ),
            fields=(
                Field(
                    "Name of the VeraSafe Client Your Inquiry Is Directed To", value="RocketReach"
                ),
                Field("Provide a Detailed Description of Your Inquiry", "request_text"),
                Field("Your First Name / Your Last Name", "sender"),
                Field("Your Email Address", "email"),
            ),
            checked='2026-12-08, rocketreach.co/privacy ("For EU inquiries")',
        ),
        WebForm(
            slug="infoscore",
            kinds=("access",),
            url="https://selbstauskunft.experian.de/",
            steps=(
                "Only needed if infoscore does not handle the mailed request (its auto-reply "
                "says it does). No ID document; an image code at the end; the answer comes by "
                "post."
            ),
            fields=(
                Field("Vorname / Nachname", "name"),
                Field("Geburtsdatum", "birth_date"),
                Field("Aktuelle Anschrift", "address"),
                Field("Frühere Anschriften", "previous_addresses", hint="optional"),
            ),
            checked="2026-12-08, selbstauskunft.experian.de and experian.de/selbstauskunft",
        ),
    )
}

_ZOOMINFO_RIGHTS = {
    "erasure": "Removal / deletion",
    "access": "Access",
    "objection": "Contact the DPO (the objection goes in the description)",
}


def form_for(slug: str, kind: str) -> WebForm | None:
    """The company's form for this kind of request, if it takes it."""
    form = FORMS.get(slug)
    return form if form is not None and kind in form.kinds else None


def asks_for_form(request: Request) -> WebForm | None:
    """The form an open request waits for: its company asked for it, and it takes it."""
    # replies.FORM_NOTE: the classifier's note, which requests from before 0.10.0 keep
    note = request.status_note or ""
    if request.status != "action_needed" or not (
        note in (FORM_NOTE, replies.FORM_NOTE, UNSURE_NOTE)
        or note.startswith(FAILED_NOTE.split("(", 1)[0])
    ):
        return None
    return form_for(request.broker_slug, request.kind)


def waits_for_app(request: Request) -> WebForm | None:
    """The form the app may send itself now: the company just asked for it."""
    form = form_for(request.broker_slug, request.kind)
    if (
        form is None
        or form.auto is None
        or request.status != "action_needed"
        or request.status_note not in (FORM_NOTE, replies.FORM_NOTE)
    ):
        return None
    return form


def form_note(slug: str, kind: str) -> str | None:
    """The note for a reply that asks for a form: ours if we know the form, None to
    keep the classifier's."""
    if form_for(slug, kind) is not None:
        return FORM_NOTE
    other = FORMS.get(slug)
    if other is not None and other.by_mail:
        return OTHER_FORM_NOTE
    return None


def by_mail(request: Request) -> str | None:
    """Why the mailed request stands, for an open request whose company pointed to a
    form that does not take it."""
    other = FORMS.get(request.broker_slug)
    if (
        other is None
        or not other.by_mail
        or request.kind in other.kinds
        or request.status != "action_needed"
        or request.status_note not in (OTHER_FORM_NOTE, replies.FORM_NOTE)
    ):
        return None
    return other.by_mail


def profile_url(person: Identity, host: str) -> str | None:
    """The person's profile URL on ``host`` (or a subdomain), from the options."""
    for url in person.profile_urls:
        found = (urlsplit(url).hostname or "").lower()
        if found == host or found.endswith(f".{host}"):
            return url
    return None


def values(
    form: WebForm,
    person: Identity,
    request: Request,
    request_text: str,
    adopted: Mapping[str, str] | None = None,
) -> list[tuple[Field, str]]:
    """Each field with the value to copy (NOT_IN_OPTIONS where the options lack it).

    ``adopted``: profile links you entered on the page, by site (after the options).
    """
    out = []
    for field in form.fields:
        out.append((field, _value(field, person, request, request_text, adopted or {})))
    return out


def _value(
    field: Field,
    person: Identity,
    request: Request,
    request_text: str,
    adopted: Mapping[str, str],
) -> str:
    source = field.source
    if not source:
        return field.value
    if source == "email":
        return person.email
    if source == "name":
        return person.name
    if source == "sender":
        return person.sender
    if source == "address":
        return person.address
    if source == "previous_addresses":
        return "; ".join(person.previous_addresses) or NOT_IN_OPTIONS
    if source == "birth_date":
        return f"{person.birth_date:%d.%m.%Y}" if person.birth_date else NOT_IN_OPTIONS
    if source == "request_text":
        return request_text
    if source == "for_whom":
        return (
            "Someone else (attach a proof that you may act for them)"
            if person.represented
            else "Myself"
        )
    if source == "zoominfo_right":
        return _ZOOMINFO_RIGHTS[request.kind]
    if source.startswith("profile:"):
        host = source.removeprefix("profile:")
        return profile_url(person, host) or adopted.get(host) or NOT_IN_OPTIONS
    raise ValueError(f"unknown field source {source}")


# Sending and confirming ----------------------------------------------------------


def page_text(page: str) -> str:
    """An HTML page as plain text for the proof (scripts and tags dropped)."""
    text = html.unescape(_TAG_RE.sub(" ", _SCRIPT_RE.sub(" ", page)))
    return " ".join(text.split())[:MAX_PROOF]


def submit(form: WebForm, http: Http, email: str) -> Answer:
    """Check ``form`` (one with ``auto``) and send it with the e-mail address only."""
    return send(form, http, prepare(form, http, email))


def prepare(form: WebForm, http: Http, email: str) -> Prepared:
    """Open the form and check it is still as checked by hand; nothing is sent.

    Raises NotSent if the form is gone, changed or got a human check, or the
    network failed (``retry``).
    """
    auto = form.auto
    if auto is None:
        raise NotSent("the app does not send this form")
    try:
        page = http.get(form.url)
    except _NET_ERRORS as err:
        raise NotSent(f"no connection: {type(err).__name__}", retry=True) from err
    if page.status in (301, 302, 303, 307, 308) and "accounts.google." in (page.location or ""):
        raise NotSent("the form now asks for a Google sign-in")
    if page.status >= 500:
        raise NotSent(f"the form page answered HTTP {page.status}", retry=True)
    if page.status != 200:
        raise NotSent(f"the form page answered HTTP {page.status}")
    lower = page.text.lower()
    if any(check in lower for check in _CHECKS):
        raise NotSent("the form now has a human check")
    if auto.entry.split(".", 1)[-1] not in page.text:
        raise NotSent("the form changed: its e-mail field is gone")
    data = {auto.entry: email, "fvv": "1", "pageHistory": "0"}
    seed = _FBZX_RE.search(page.text)
    if seed is not None:
        data["fbzx"] = seed.group(1)
        data["partialResponse"] = f'[null,null,"{seed.group(1)}"]'
    return Prepared(form.url.replace("/viewform", "/formResponse"), data)


def send(form: WebForm, http: Http, prepared: Prepared) -> Answer:
    """Send a prepared form. Never raises: an unclear answer is an Answer with ok
    False (it may have gone through, so the app does not send it again)."""
    auto = form.auto
    target = prepared.target
    try:
        answer = http.post(target, prepared.data)
    except _NET_ERRORS as err:
        return Answer(False, 0, target, "", f"no answer: {type(err).__name__}")
    text = page_text(answer.text)
    lowered = text.lower().replace("\u2019", "'")
    ok = (
        auto is not None
        and answer.status == 200
        and any(mark in lowered for mark in auto.done)
        # the form shown again (a check failed) is no confirmation, whatever it says
        and auto.entry not in answer.text
    )
    problem = "" if ok else f"HTTP {answer.status}, no confirmation on the page"
    return Answer(ok, answer.status, target, text, problem)


def _on(url: str, domains: Iterable[str]) -> bool:
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
    except ValueError:
        return False
    return parts.scheme == "https" and any(host == d or host.endswith(f".{d}") for d in domains)


def confirmation_link(form: WebForm, sender: str, links: Iterable[str]) -> str | None:
    """The one confirmation link of a mail from the company, on its own domains.

    None unless the sender is on one of ``link_domains`` and exactly one https link
    there looks like a confirmation (words such as "confirm", "verify", "token").
    """
    domains = form.link_domains
    sender_host = sender.rpartition("@")[2].lower()
    if not domains or not any(sender_host == d or sender_host.endswith(f".{d}") for d in domains):
        return None
    found = {
        link
        for link in (raw.strip().rstrip(".,;:)>]'\"") for raw in links)
        if _on(link, domains)
        and "#" not in link  # a fragment is never sent: such a link needs a browser
        and any(word in link.lower() for word in _LINK_WORDS)
    }
    return found.pop() if len(found) == 1 else None


def open_link(form: WebForm, http: Http, url: str, redirects: int = 3) -> Answer:
    """GET a confirmation link once; redirects only within the company's domains.

    ok when the final page answers 200, asks for nothing more (no form on it) and
    says the request is confirmed (``link_done``), not that something went wrong.
    """
    done = form.auto.link_done if form.auto is not None else ()
    current = url
    for _ in range(redirects + 1):
        if not _on(current, form.link_domains):
            return Answer(False, 0, current, "", "the link leads off the company's site")
        try:
            page: Page = http.get(current)
            if page.status in (301, 302, 303, 307, 308) and page.location:
                current = urljoin(current, page.location)
                continue
        except _NET_ERRORS as err:
            return Answer(False, 0, current, "", f"no answer: {type(err).__name__}")
        text = page_text(page.text)
        lowered = text.lower()
        if page.status != 200:
            return Answer(False, page.status, current, text, f"HTTP {page.status}")
        if "<form" in page.text.lower():
            return Answer(False, page.status, current, text, "the page has a form")
        if any(mark in lowered for mark in _LINK_FAILED):
            return Answer(False, page.status, current, text, "the page reports a problem")
        if not any(mark in lowered for mark in done):
            return Answer(False, page.status, current, text, "the page does not confirm it")
        return Answer(True, page.status, current, text)
    return Answer(False, 0, current, "", "too many redirects")
