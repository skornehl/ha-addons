"""The web form the app sends itself (Growbots' objection, submit_web_forms) and the
confirmation link it opens after it (open_confirmation_links). Only a fake web
client: no test reaches a real form or link. Only invented persons."""

from __future__ import annotations

import contextlib
import json
import logging
import sqlite3
from collections.abc import Mapping
from datetime import timedelta
from email.message import EmailMessage
from http.client import IncompleteRead
from typing import Any

import pytest

from broker_requests import config, mailbox, replies, todo, web, webforms
from broker_requests.directory import Snapshot
from broker_requests.mailbox import IncomingMail
from broker_requests.store import Request
from broker_requests.tracker import FORM_RETRY, META_CONFIRM_LINKS, Tracker, add_months
from broker_requests.webclient import Page, UrllibHttp
from conftest import CHILD, EMAIL, ME, NAME, Clock, Rig, options
from test_webforms import app_for, ask_for_form, traders

GROWBOTS = webforms.FORMS["growbots"]
FORM_PAGE = (
    '<html><head><script>var x = "<b>";</script></head><body><form action="formResponse">'
    '<input type="email" name="entry.1596228221"><input type="hidden" name="fbzx" '
    'value="-4242"></form></body></html>'
)
DONE_PAGE = (
    "<html><body><div>Your response has been recorded.</div><div>We&#8217;ve sent an email to "
    "your address with a confirmation link.</div></body></html>"
)
LINK = "https://app.growbots.com/gdpr/confirm?token=secret-token-123"
UNSUBSCRIBE = "https://app.growbots.com/unsubscribe?u=1"
CONFIRM_TEXT = "Thank you. Please confirm your request by clicking the link below."
CONFIRMED_PAGE = "<html><body><h1>Thank you, your request is confirmed.</h1></body></html>"


class FakeHttp:
    """Answers from a list per URL; an exception in the list is raised."""

    def __init__(self, pages: Mapping[str, list[Page | Exception]] | None = None) -> None:
        self.pages = {url: list(answers) for url, answers in (pages or {}).items()}
        self.calls: list[tuple[str, str, dict[str, str] | None]] = []

    def __call__(self) -> FakeHttp:  # the tracker asks for a client per form or link
        return self

    def get(self, url: str) -> Page:
        self.calls.append(("GET", url, None))
        return self._answer(url)

    def post(self, url: str, data: Mapping[str, str]) -> Page:
        self.calls.append(("POST", url, dict(data)))
        return self._answer(url)

    def _answer(self, url: str) -> Page:
        answers = self.pages.get(url)
        if not answers:
            raise AssertionError(f"unexpected request to {url}")
        answer = answers.pop(0) if len(answers) > 1 else answers[0]
        if isinstance(answer, Exception):
            raise answer
        return answer

    def posts(self) -> list[tuple[str, str, dict[str, str] | None]]:
        return [c for c in self.calls if c[0] == "POST"]


def response_url() -> str:
    return GROWBOTS.url.replace("/viewform", "/formResponse")


def working_form(*links: tuple[str, list[Page | Exception]]) -> FakeHttp:
    return FakeHttp(
        {
            GROWBOTS.url: [Page(200, GROWBOTS.url, FORM_PAGE)],
            response_url(): [Page(200, response_url(), DONE_PAGE)],
            **dict(links),
        }
    )


def auto_rig(
    snapshot: Snapshot, clock: Clock, http: FakeHttp | None = None, **opts: Any
) -> tuple[Rig, FakeHttp]:
    fake = http or working_form()
    cfg = config.from_mapping(
        options(**{"submit_web_forms": True, "open_confirmation_links": True, **opts})
    )
    rig = Rig(snapshot, cfg, clock, brokers=traders(), web=fake)
    rig.tracker.send_due()
    return rig, fake


def reload(rig: Rig, request: Request) -> Request:
    found = rig.store.by_reference(request.reference)
    assert found is not None
    return found


def out_messages(rig: Rig, request: Request) -> list[Any]:
    return [m for m in rig.store.messages(request.id) if m.direction == "out"]


def confirmation_mail(
    request: Request, sender: str = "noreply@growbots.com", links: tuple[str, ...] = ()
) -> IncomingMail:
    return IncomingMail(
        uid=2,
        subject=f"Confirm your request (Ref {request.reference})",
        sender=sender,
        message_id=f"<confirm-{request.reference}-{len(links)}-{sender}@example>",
        text=CONFIRM_TEXT,
        links=links or (LINK, UNSUBSCRIBE),
    )


# submit: the form itself -----------------------------------------------------------


def test_submit_sends_the_email_address_only() -> None:
    http = working_form()
    answer = webforms.submit(GROWBOTS, http, EMAIL)
    assert answer.ok and answer.status == 200 and answer.url == response_url()
    assert "confirmation link" in answer.text and "<" not in answer.text
    assert http.posts() == [
        (
            "POST",
            response_url(),
            {
                "entry.1596228221": EMAIL,
                "fvv": "1",
                "pageHistory": "0",
                "fbzx": "-4242",
                "partialResponse": '[null,null,"-4242"]',
            },
        )
    ]


@pytest.mark.parametrize(
    ("page", "retry"),
    [
        (Page(200, GROWBOTS.url, FORM_PAGE + '<div class="g-recaptcha"></div>'), False),
        (Page(200, GROWBOTS.url, FORM_PAGE.replace("turnstile", "") + "cf-turnstile"), False),
        (Page(200, GROWBOTS.url, "<form><input name='entry.1'></form>"), False),
        (Page(302, GROWBOTS.url, "", "https://accounts.google.com/ServiceLogin?x=1"), False),
        (Page(404, GROWBOTS.url, "gone"), False),
        (Page(503, GROWBOTS.url, "busy"), True),
        (OSError("down"), True),
    ],
)
def test_submit_sends_nothing_when_the_form_is_not_as_checked(
    page: Page | Exception, retry: bool
) -> None:
    http = FakeHttp({GROWBOTS.url: [page]})
    with pytest.raises(webforms.NotSent) as err:
        webforms.submit(GROWBOTS, http, EMAIL)
    assert err.value.retry is retry
    assert http.posts() == []  # nothing went out


def test_submit_after_the_post_never_raises() -> None:
    unclear = FakeHttp(
        {
            GROWBOTS.url: [Page(200, GROWBOTS.url, FORM_PAGE)],
            response_url(): [Page(200, response_url(), "<p>Something else</p>")],
        }
    )
    answer = webforms.submit(GROWBOTS, unclear, EMAIL)
    assert not answer.ok and answer.status == 200 and "no confirmation" in answer.problem
    lost = FakeHttp(
        {GROWBOTS.url: [Page(200, GROWBOTS.url, FORM_PAGE)], response_url(): [TimeoutError()]}
    )
    answer = webforms.submit(GROWBOTS, lost, EMAIL)
    assert not answer.ok and answer.status == 0 and "TimeoutError" in answer.problem


def test_only_forms_without_a_human_check_are_sent() -> None:
    assert [slug for slug, form in webforms.FORMS.items() if form.auto] == ["growbots"]
    with pytest.raises(webforms.NotSent):
        webforms.submit(webforms.FORMS["contactout"], FakeHttp(), EMAIL)


# submit_forms: when the app sends it ---------------------------------------------------


def test_the_app_sends_the_form_once_and_keeps_proof(
    snapshot: Snapshot, clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    rig, http = auto_rig(snapshot, clock)
    asked = ask_for_form(rig, "growbots", "objection")
    assert webforms.waits_for_app(asked) is GROWBOTS
    # the app's turn: no "needs you", and the page says the app sends it
    assert not rig.reporter.notifications
    page = web.render_request(app_for(rig, snapshot), "", asked.reference)
    assert page is not None and "The app sends this form itself" in page
    assert "Copy" not in page
    clock.advance(days=3)
    rig.tracker.web_forms()
    request = reload(rig, asked)
    today = clock.today()
    assert request.status == "sent"
    assert request.status_note == webforms.APP_SENT_NOTE.format(day=f"{today:%d.%m.%Y}")
    assert request.deadline == add_months(today, 1).isoformat()
    assert len(http.posts()) == 1
    proof = out_messages(rig, request)[-1]
    assert proof.classification == "objection, web form"
    assert proof.body.startswith(webforms.APP_SENT)
    assert clock.now.isoformat(timespec="seconds") in proof.body
    assert "HTTP 200" in proof.body and "Your response has been recorded" in proof.body
    kind, data = rig.reporter.events[-1]
    assert kind == "sent" and data["web_form"] is True and data["by_app"] is True
    # no to-do: nothing left to do for you
    keys = {s.key for s in todo.tracker_steps(rig.tracker)}
    assert todo.step_key("max", "growbots", "objection", todo.STEP_FORM) not in keys
    # once: not again in the next run
    rig.tracker.web_forms()
    assert len(http.posts()) == 1
    # never a name or an address in the log, the events or the notifications
    shown = [caplog.text, json.dumps(rig.reporter.events), repr(rig.reporter.notifications)]
    for text in shown:
        assert NAME not in text and EMAIL not in text


def test_nothing_is_sent_with_the_option_off_or_in_the_dry_run(
    snapshot: Snapshot, clock: Clock
) -> None:
    rig, http = auto_rig(snapshot, clock, submit_web_forms=False)
    ask_for_form(rig, "growbots", "objection")
    rig.tracker.web_forms()
    assert http.calls == []
    dry_cfg = config.from_mapping(options(mode="dry_run", submit_web_forms=True))
    assert any("only work in mode send" in w for w in dry_cfg.warnings)
    dry = Rig(snapshot, dry_cfg, clock, brokers=traders(), web=http)
    dry.tracker.web_forms()
    assert http.calls == []


def test_only_the_kind_the_form_takes(snapshot: Snapshot, clock: Clock) -> None:
    rig, http = auto_rig(snapshot, clock)
    request = ask_for_form(rig, "growbots", "erasure")  # the form takes objections only
    rig.tracker.web_forms()
    assert http.calls == []
    assert reload(rig, request).status_note == webforms.OTHER_FORM_NOTE


def test_a_paused_company_is_not_sent(snapshot: Snapshot, clock: Clock) -> None:
    rig, http = auto_rig(snapshot, clock)
    ask_for_form(rig, "growbots", "objection")
    rig.tracker.pause("growbots")
    rig.tracker.web_forms()
    assert http.calls == []


def test_the_network_gets_three_tries_an_hour_apart(snapshot: Snapshot, clock: Clock) -> None:
    http = FakeHttp({GROWBOTS.url: [OSError("down")]})
    rig, _ = auto_rig(snapshot, clock, http=http)
    asked = ask_for_form(rig, "growbots", "objection")
    form_step = todo.step_key("max", "growbots", "objection", todo.STEP_FORM)
    assert form_step not in {s.key for s in todo.tracker_steps(rig.tracker)}  # the app's turn
    rig.tracker.web_forms()
    assert len(http.calls) == 1
    assert reload(rig, asked).status_note == webforms.FORM_NOTE  # waits, nothing noted yet
    assert form_step not in {s.key for s in todo.tracker_steps(rig.tracker)}
    clock.advance(minutes=30)
    rig.tracker.web_forms()
    assert len(http.calls) == 1
    clock.advance(seconds=FORM_RETRY.total_seconds())
    rig.tracker.web_forms()
    assert len(http.calls) == 2
    clock.advance(seconds=FORM_RETRY.total_seconds())
    rig.tracker.web_forms()
    assert len(http.calls) == 3
    request = reload(rig, asked)
    assert request.status == "action_needed"
    assert request.status_note == webforms.FAILED_NOTE.format(problem="no connection: OSError")
    assert out_messages(rig, request)[-1].classification == "objection, web form not sent"
    assert rig.reporter.notifications[-1][0] == f"request_{request.reference}"
    # left to you: the box and the to-do, never tried again
    assert webforms.asks_for_form(request) is GROWBOTS
    assert rig.tracker.form_offered(request) is GROWBOTS
    keys = {s.key for s in todo.tracker_steps(rig.tracker)}
    assert todo.step_key("max", "growbots", "objection", todo.STEP_FORM) in keys
    clock.advance(days=1)
    rig.tracker.web_forms()
    assert len(http.calls) == 3


def test_a_human_check_leaves_it_to_you_at_once(snapshot: Snapshot, clock: Clock) -> None:
    http = FakeHttp({GROWBOTS.url: [Page(200, GROWBOTS.url, FORM_PAGE + "hcaptcha")]})
    rig, _ = auto_rig(snapshot, clock, http=http)
    asked = ask_for_form(rig, "growbots", "objection")
    rig.tracker.web_forms()
    request = reload(rig, asked)
    assert request.status_note == webforms.FAILED_NOTE.format(
        problem="the form now has a human check"
    )
    assert http.posts() == []
    assert rig.reporter.notifications


def test_an_unclear_answer_is_not_sent_again(snapshot: Snapshot, clock: Clock) -> None:
    http = FakeHttp(
        {
            GROWBOTS.url: [Page(200, GROWBOTS.url, FORM_PAGE)],
            response_url(): [Page(500, response_url(), "<p>Error</p>")],
        }
    )
    rig, _ = auto_rig(snapshot, clock, http=http)
    asked = ask_for_form(rig, "growbots", "objection")
    rig.tracker.web_forms()
    request = reload(rig, asked)
    assert request.status == "action_needed"
    assert request.status_note == webforms.UNSURE_NOTE
    assert request.deadline == asked.deadline  # the month does not start again
    assert out_messages(rig, request)[-1].classification == "objection, web form"
    assert "sent" not in rig.reporter.kinds()[-1:]
    assert rig.reporter.notifications
    assert rig.tracker.form_offered(request) is GROWBOTS  # you check it on the page
    rig.tracker.web_forms()
    assert len(http.posts()) == 1


def test_a_form_sent_by_hand_is_not_sent_again(snapshot: Snapshot, clock: Clock) -> None:
    rig, http = auto_rig(snapshot, clock, submit_web_forms=False)
    asked = ask_for_form(rig, "growbots", "objection")
    rig.tracker.mark_form_submitted(asked.reference, clock.today())
    # the company asks again, and now the option is on
    on = config.from_mapping(options(submit_web_forms=True))
    rig.tracker.cfg = on
    ask_for_form(rig, "growbots", "objection", "Please use our web form again.")
    assert webforms.waits_for_app(reload(rig, asked)) is GROWBOTS
    rig.tracker.web_forms()
    assert http.calls == []


# confirmation links ----------------------------------------------------------------------


def test_the_confirmation_link_of_a_mail() -> None:
    sender = "noreply@growbots.com"
    assert webforms.confirmation_link(GROWBOTS, sender, [LINK, UNSUBSCRIBE]) == LINK
    assert webforms.confirmation_link(GROWBOTS, "a@mail.growbots.com", [LINK + ")."]) == LINK
    # the sender is not the company
    assert webforms.confirmation_link(GROWBOTS, "x@growbots.com.evil.example", [LINK]) is None
    # the link leads elsewhere, or not over https
    for link in (
        "https://growbots.com.evil.example/confirm?token=1",
        "https://evil.example/growbots.com/confirm",
        "http://app.growbots.com/confirm?token=1",
        "javascript:confirm(1)",
    ):
        assert webforms.confirmation_link(GROWBOTS, sender, [link]) is None, link
    # a token after # is never sent: it needs a browser
    assert webforms.confirmation_link(GROWBOTS, sender, [LINK + "#t=1"]) is None
    # a login or opt-out link with a token is no confirmation
    assert (
        webforms.confirmation_link(GROWBOTS, sender, ["https://growbots.com/login?token=1"]) is None
    )
    # two candidates: which one? left to you
    two = [LINK, "https://app.growbots.com/verify?token=2"]
    assert webforms.confirmation_link(GROWBOTS, sender, two) is None
    # a company without link domains never gets one
    contactout = webforms.FORMS["contactout"]
    assert webforms.confirmation_link(contactout, "a@contactout.com", [LINK]) is None


def test_links_are_read_from_text_and_html() -> None:
    message = EmailMessage()
    message["From"] = "noreply@growbots.com"
    message["Subject"] = "Confirm"
    message.set_content(f"Confirm here: {LINK}\nhttp://plain.example/ignored")
    message.add_alternative(
        f'<p><a href="{UNSUBSCRIBE.replace("&", "&amp;")}">x</a><a href="{LINK}">confirm</a></p>',
        subtype="html",
    )
    mail = mailbox.parse(3, bytes(message))
    assert mail.links == (LINK, UNSUBSCRIBE)


def opened_rig(snapshot: Snapshot, clock: Clock, link_page: list[Page | Exception]) -> Any:
    http = working_form((LINK, link_page))
    rig, _ = auto_rig(snapshot, clock, http=http)
    asked = ask_for_form(rig, "growbots", "objection")
    rig.tracker.web_forms()  # the app sends the form
    clock.advance(minutes=5)
    rig.tracker.apply_mail(confirmation_mail(asked))
    return rig, http, asked


def test_the_app_opens_the_confirmation_link_once(snapshot: Snapshot, clock: Clock) -> None:
    rig, http, asked = opened_rig(snapshot, clock, [Page(200, LINK, CONFIRMED_PAGE)])
    waiting = reload(rig, asked)
    assert waiting.status == "action_needed" and waiting.status_note == replies.CONFIRM_NOTE
    assert ("GET", LINK, None) not in http.calls  # not while reading the mail
    clock.advance(days=1)
    rig.tracker.web_forms()
    request = reload(rig, asked)
    today = clock.today()
    assert request.status == "sent"
    assert request.status_note == webforms.LINK_OPENED_NOTE.format(day=f"{today:%d.%m.%Y}")
    assert request.deadline == add_months(today, 1).isoformat()
    proof = out_messages(rig, request)[-1]
    assert proof.classification == "objection, confirmation link"
    assert "app.growbots.com" in proof.body
    # the token stays out of the proof, also when it is in the path
    assert "secret-token" not in proof.body and "gdpr" not in proof.body
    assert "your request is confirmed" in proof.body
    assert rig.store.get_meta(META_CONFIRM_LINKS) is None
    assert http.calls.count(("GET", LINK, None)) == 1
    rig.tracker.web_forms()
    rig.tracker.apply_mail(confirmation_mail(asked, links=(LINK, "https://x.example/")))
    rig.tracker.web_forms()
    assert http.calls.count(("GET", LINK, None)) == 1  # once, never again


@pytest.mark.parametrize(
    ("pages", "problem"),
    [
        ([Page(302, LINK, "", "https://evil.example/phish")], "the link leads off"),
        ([Page(200, LINK, "<form><input name='x'></form>")], "the page has a form"),
        ([Page(410, LINK, "gone")], "HTTP 410"),
        ([TimeoutError()], "no answer: TimeoutError"),
        ([IncompleteRead(b"")], "no answer: IncompleteRead"),
        ([Page(302, LINK, "", "https://[x")], "no answer: ValueError"),
        # an app shell that needs JavaScript, or a page that says nothing
        ([Page(200, LINK, "<div id=root></div><script>confirmed()</script>")], "not confirm"),
        ([Page(200, LINK, "<p>This link has expired, not confirmed.</p>")], "reports a problem"),
        ([Page(200, LINK, "<p>Your request could not be confirmed.</p>")], "reports a problem"),
        ([Page(200, LINK, "<p>Anfrage nicht bestätigt.</p>")], "reports a problem"),
    ],
)
def test_a_link_that_asks_for_more_is_left_to_you(
    snapshot: Snapshot, clock: Clock, pages: list[Page | Exception], problem: str
) -> None:
    rig, http, asked = opened_rig(snapshot, clock, pages)
    rig.tracker.web_forms()
    request = reload(rig, asked)
    assert request.status == "action_needed"
    assert (request.status_note or "").startswith(webforms.LINK_MORE_NOTE.split("(", 1)[0])
    assert problem in (request.status_note or "")
    assert [c[1] for c in http.calls if c[0] == "GET"].count(LINK) == 1
    assert not any("evil.example" in c[1] for c in http.calls)


def test_a_redirect_within_the_company_is_followed(snapshot: Snapshot, clock: Clock) -> None:
    done = "https://growbots.com/thanks"
    http = working_form(
        (LINK, [Page(303, LINK, "", done)]), (done, [Page(200, done, CONFIRMED_PAGE)])
    )
    rig, _ = auto_rig(snapshot, clock, http=http)
    asked = ask_for_form(rig, "growbots", "objection")
    rig.tracker.web_forms()
    rig.tracker.apply_mail(confirmation_mail(asked))
    rig.tracker.web_forms()
    assert reload(rig, asked).status == "sent"
    assert ("GET", done, None) in http.calls


def test_no_link_without_the_apps_own_recent_form(snapshot: Snapshot, clock: Clock) -> None:
    # a form sent by hand: the link stays with you
    rig, http = auto_rig(snapshot, clock, submit_web_forms=False)
    asked = ask_for_form(rig, "growbots", "objection")
    rig.tracker.mark_form_submitted(asked.reference, clock.today())
    rig.tracker.apply_mail(confirmation_mail(asked))
    rig.tracker.web_forms()
    assert http.calls == []
    assert reload(rig, asked).status_note == replies.CONFIRM_NOTE
    # the app's form, but the mail comes later than LINK_DAYS
    rig, http = auto_rig(snapshot, clock)
    asked = ask_for_form(rig, "growbots", "objection")
    rig.tracker.web_forms()
    clock.advance(days=webforms.LINK_DAYS + 1)
    rig.tracker.apply_mail(confirmation_mail(asked))
    rig.tracker.web_forms()
    assert not [c for c in http.calls if c[1] == LINK]


@pytest.mark.parametrize(
    "mail",
    [
        {"sender": "noreply@growbots-mail.example"},  # not the company's domain
        {"links": (LINK, "https://app.growbots.com/verify?token=2")},  # two links
        {"links": ("https://evil.example/confirm?token=1",)},  # off the company's site
    ],
)
def test_no_link_from_an_unclear_mail(snapshot: Snapshot, clock: Clock, mail: Any) -> None:
    rig, http = auto_rig(snapshot, clock)
    asked = ask_for_form(rig, "growbots", "objection")
    rig.tracker.web_forms()
    rig.tracker.apply_mail(confirmation_mail(asked, **mail))
    rig.tracker.web_forms()
    assert [c[0] for c in http.calls] == ["GET", "POST"]  # only the form
    assert reload(rig, asked).status_note == replies.CONFIRM_NOTE


def test_no_link_with_the_option_off(snapshot: Snapshot, clock: Clock) -> None:
    cfg = config.from_mapping(options(open_confirmation_links=True))
    assert any("turn on submit_web_forms too" in w for w in cfg.warnings)
    rig, http = auto_rig(snapshot, clock, open_confirmation_links=False)
    asked = ask_for_form(rig, "growbots", "objection")
    rig.tracker.web_forms()
    rig.tracker.apply_mail(confirmation_mail(asked))
    rig.tracker.web_forms()
    assert not [c for c in http.calls if c[1] == LINK]
    assert rig.store.get_meta(META_CONFIRM_LINKS) is None


def test_a_link_is_not_opened_when_the_request_moved_on(snapshot: Snapshot, clock: Clock) -> None:
    rig, http, asked = opened_rig(snapshot, clock, [Page(200, LINK, CONFIRMED_PAGE)])
    assert rig.store.get_meta(META_CONFIRM_LINKS)
    rig.tracker.set_status(asked.reference, "done")
    rig.tracker.web_forms()
    assert not [c for c in http.calls if c[1] == LINK]
    assert rig.store.get_meta(META_CONFIRM_LINKS) is None


def test_options() -> None:
    cfg = config.from_mapping(options())
    assert not cfg.submit_web_forms and not cfg.open_confirmation_links
    on = config.from_mapping(options(submit_web_forms=True, open_confirmation_links=True))
    assert on.submit_web_forms and on.open_confirmation_links and not on.warnings
    with pytest.raises(config.ConfigError, match="submit_web_forms must be true or false"):
        config.from_mapping(options(submit_web_forms="yes"))


@pytest.mark.parametrize(
    "url", ["http://growbots.com/confirm", "file:///etc/passwd", "ftp://growbots.com/x"]
)
def test_the_client_opens_https_only(url: str) -> None:
    client = UrllibHttp()
    with pytest.raises(ValueError, match="only https"):
        client.get(url)
    with pytest.raises(ValueError, match="only https"):
        client.post(url, {})


def test_a_form_shown_again_is_no_confirmation() -> None:
    again = FakeHttp(
        {
            GROWBOTS.url: [Page(200, GROWBOTS.url, FORM_PAGE)],
            response_url(): [Page(200, response_url(), FORM_PAGE + DONE_PAGE)],
        }
    )
    answer = webforms.submit(GROWBOTS, again, EMAIL)
    assert not answer.ok


class FailingWrites:
    """Makes the store fail on messages with this classification suffix."""

    def __init__(self, rig: Rig, suffix: str) -> None:
        self.add = rig.store.add_message
        self.suffix = suffix

    def __call__(self, request_id: int, **kw: Any) -> Any:
        if (kw.get("classification") or "").endswith(self.suffix):
            raise sqlite3.OperationalError("database or disk is full")
        return self.add(request_id, **kw)


def test_never_twice_when_the_proof_cannot_be_written(
    snapshot: Snapshot, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig, http = auto_rig(snapshot, clock)
    asked = ask_for_form(rig, "growbots", "objection")
    monkeypatch.setattr(rig.store, "add_message", FailingWrites(rig, webforms.SUBMITTED))
    with pytest.raises(sqlite3.OperationalError):
        rig.tracker.web_forms()
    assert len(http.posts()) == 1
    for _ in range(3):  # the next runs, and after a restart
        clock.advance(minutes=1)
        with contextlib.suppress(sqlite3.OperationalError):
            rig.tracker.web_forms()
    # you are told once that it may have gone out
    told = [n for n in rig.reporter.notifications if "kept no answer" in n[2]]
    assert len(told) == 1 and told[0][0] == f"request_{asked.reference}"
    again = Tracker(
        rig.cfg, rig.store, list(rig.tracker.brokers.values()), {}, web=http,
        reporter=rig.reporter,
    )  # fmt: skip
    again.web_forms()
    assert len(http.posts()) == 1
    # what is left: check it yourself
    request = reload(rig, asked)
    assert request.status_note == webforms.UNSURE_NOTE
    assert rig.tracker.form_offered(request) is GROWBOTS
    assert out_messages(rig, request)[-1].classification == "objection, web form sending"
    # once you set the status yourself, no more reminders, also after a restart
    rig.tracker.set_status(asked.reference, "sent")
    told = len(rig.reporter.notifications)
    third = Tracker(
        rig.cfg, rig.store, list(rig.tracker.brokers.values()), {}, web=http,
        reporter=rig.reporter,
    )  # fmt: skip
    third.web_forms()
    assert len(rig.reporter.notifications) == told


def test_nothing_is_sent_when_the_note_before_cannot_be_written(
    snapshot: Snapshot, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig, http = auto_rig(snapshot, clock)
    ask_for_form(rig, "growbots", "objection")
    monkeypatch.setattr(rig.store, "add_message", FailingWrites(rig, webforms.SENDING))
    with pytest.raises(sqlite3.OperationalError):
        rig.tracker.web_forms()
    assert http.posts() == []


def test_the_app_resets_an_old_admonition(snapshot: Snapshot, clock: Clock) -> None:
    rig, _ = auto_rig(snapshot, clock)
    request = rig.store.latest("growbots", "objection", "max")
    assert request is not None
    clock.set_day(add_months(clock.today(), 1) + timedelta(days=1))
    rig.tracker.check_deadlines()
    rig.tracker.send_admonition(request.reference)
    assert reload(rig, request).admonition_sent_at
    asked = ask_for_form(rig, "growbots", "objection")
    assert asked.status == "action_needed"
    rig.tracker.web_forms()
    sent = reload(rig, asked)
    assert sent.status == "sent"
    assert sent.admonition_sent_at is None and sent.admonition_text is None
    assert sent.admonition_deadline is None and sent.overdue_at is None


def test_two_persons_leave_the_link_to_you(snapshot: Snapshot, clock: Clock) -> None:
    http = working_form((LINK, [Page(200, LINK, CONFIRMED_PAGE)]))
    cfg = config.from_mapping(
        options(persons=[ME, CHILD], submit_web_forms=True, open_confirmation_links=True)
    )
    rig = Rig(snapshot, cfg, clock, brokers=traders(), web=http)
    rig.tracker.send_due()
    asked = []
    for person in ("max", "kind1"):
        request = rig.store.latest("growbots", "objection", person)
        assert request is not None
        rig.tracker.apply_mail(
            IncomingMail(
                uid=1,
                subject=f"AW: Antrag (Mein Zeichen: {request.reference})",
                sender="noreply@elsewhere.example",
                message_id=f"<form-{request.reference}@example>",
                text="Bitte nutzen Sie unser Web-Formular.",
            )
        )
        asked.append(request)
    rig.tracker.web_forms()
    assert len(http.posts()) == 2
    for request in asked:
        rig.tracker.apply_mail(confirmation_mail(request))
    rig.tracker.web_forms()
    assert not [c for c in http.calls if c[1] == LINK]  # which one? left to you
    assert all(reload(rig, r).status_note == replies.CONFIRM_NOTE for r in asked)


def test_no_link_after_you_sent_the_form_again(snapshot: Snapshot, clock: Clock) -> None:
    http = FakeHttp(
        {
            GROWBOTS.url: [Page(200, GROWBOTS.url, FORM_PAGE)],
            response_url(): [Page(200, response_url(), "<p>Hmm</p>")],
            LINK: [Page(200, LINK, CONFIRMED_PAGE)],
        }
    )
    rig, _ = auto_rig(snapshot, clock, http=http)
    asked = ask_for_form(rig, "growbots", "objection")
    rig.tracker.web_forms()
    assert reload(rig, asked).status_note == webforms.UNSURE_NOTE
    clock.advance(minutes=10)
    rig.tracker.mark_form_submitted(asked.reference, clock.today())  # sent by hand
    clock.advance(minutes=10)
    rig.tracker.apply_mail(confirmation_mail(asked))
    rig.tracker.web_forms()
    assert not [c for c in http.calls if c[1] == LINK]


def test_no_link_when_another_person_sent_the_form_by_hand(
    snapshot: Snapshot, clock: Clock
) -> None:
    http = working_form((LINK, [Page(200, LINK, CONFIRMED_PAGE)]))
    cfg = config.from_mapping(
        options(persons=[ME, CHILD], submit_web_forms=True, open_confirmation_links=True)
    )
    rig = Rig(snapshot, cfg, clock, brokers=traders(), web=http)
    rig.tracker.send_due()
    asked = {}
    for person in ("max", "kind1"):
        request = rig.store.latest("growbots", "objection", person)
        assert request is not None
        rig.tracker.apply_mail(
            IncomingMail(
                uid=1,
                subject=f"AW: Antrag (Mein Zeichen: {request.reference})",
                sender="noreply@elsewhere.example",
                message_id=f"<form-{request.reference}@example>",
                text="Bitte nutzen Sie unser Web-Formular.",
            )
        )
        asked[person] = request
    rig.tracker.mark_form_submitted(asked["kind1"].reference, clock.today())  # by hand
    rig.tracker.web_forms()
    assert len(http.posts()) == 1  # only the other person's
    # whose submission does the mail confirm? left to you
    rig.tracker.apply_mail(confirmation_mail(asked["max"]))
    rig.tracker.web_forms()
    assert not [c for c in http.calls if c[1] == LINK]
