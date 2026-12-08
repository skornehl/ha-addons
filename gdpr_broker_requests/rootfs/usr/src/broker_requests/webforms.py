"""Companies that want requests through their own web form.

Some companies answer a mailed request with "use our web form". Every form
here was checked by hand (read only, nothing sent) on the date given: each has
a human check (CAPTCHA, Turnstile), an e-mail link or both, so the app never
fills it in. It shows the link and the values to copy on its page, and a
to-do. When you sent the form, "Submitted via the web form" keeps that as a
message of the request and starts its month again.

A form takes only the kinds it lists. For the others the mailed request
stands, and the company's own privacy notice says so (``by_mail``).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from urllib.parse import urlsplit

from . import replies
from .config import Identity
from .store import Request

# The note on a request whose company asks for its web form.
FORM_NOTE = "The company asks for its web form; the link and the values are on the page."
# The company points to a form that does not take this kind of request.
OTHER_FORM_NOTE = (
    "The company points to its web form, which does not take this request; see the page."
)
NOT_IN_OPTIONS = "(not in the options)"
# The classification of the message "Submitted via the web form" keeps: "<kind>, web form".
SUBMITTED = ", web form"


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
    if request.status != "action_needed" or request.status_note not in (
        FORM_NOTE,
        replies.FORM_NOTE,
    ):
        return None
    return form_for(request.broker_slug, request.kind)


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
    form: WebForm, person: Identity, request: Request, request_text: str
) -> list[tuple[Field, str]]:
    """Each field with the value to copy (NOT_IN_OPTIONS where the options lack it)."""
    out = []
    for field in form.fields:
        out.append((field, _value(field, person, request, request_text)))
    return out


def _value(field: Field, person: Identity, request: Request, request_text: str) -> str:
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
        return profile_url(person, source.removeprefix("profile:")) or NOT_IN_OPTIONS
    raise ValueError(f"unknown field source {source}")
