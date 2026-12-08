"""ContactOut gets a request only once it is known to have a profile of the person
(profiles.CHECKS). Only invented persons; the search is a fake, nothing goes out."""

from __future__ import annotations

import io
import json
import logging
import urllib.error
import urllib.request
from datetime import date, timedelta
from email.message import Message
from typing import Any

import pytest

from broker_requests import config, profiles, todo, web, webforms
from broker_requests.directory import PACK_ADDRESS_BROKERS, Snapshot
from broker_requests.profiles import SearchError
from broker_requests.store import Request
from broker_requests.web import App
from conftest import CHILD, CHILD_NAME, ME, NAME, Clock, Rig, broker, options

CONTACTOUT = profiles.CHECKS["contactout"]
FOUND = "https://contactout.com/Max-Mustermann-email-12345"
TODAY = "07.12.2026"  # the test clock's day
NOTE = f"Closed: no ContactOut profile found (checked {TODAY})"


def companies() -> list[Any]:
    return [
        broker("contactout", "support@contactout.example", name="Contactout Limited",
               packs=(PACK_ADDRESS_BROKERS,)),
        broker("acme", "datenschutz@acme.example", packs=(PACK_ADDRESS_BROKERS,)),
    ]  # fmt: skip


class FakeSearch:
    """Answers with the given links, or fails with ``error``; keeps the queries."""

    def __init__(self, links: list[str] | None = None, error: str | None = None) -> None:
        self.links = links or []
        self.error = error
        self.queries: list[str] = []

    def search(self, query: str) -> list[str]:
        self.queries.append(query)
        if self.error is not None:
            raise SearchError(self.error)
        return list(self.links)


def rig_for(
    snapshot: Snapshot,
    clock: Clock,
    search: FakeSearch | None = None,
    persons: list[dict[str, Any]] | None = None,
    **overrides: Any,
) -> Rig:
    cfg = config.from_mapping(options(persons=persons or [ME], **overrides))
    return Rig(snapshot, cfg, clock, brokers=companies(), search=search)


def slugs(planned: list[Any]) -> set[tuple[str, str]]:
    return {(p.person.key, p.broker.slug) for p in planned}


def earlier_request(rig: Rig, kind: str = "erasure", person: str = "max") -> Request:
    """A ContactOut request sent before the check existed."""
    sent = rig.clock.now - timedelta(days=10)
    request = rig.store.add_request(
        reference=f"2026-CO{kind[:3].upper()}{person[:1].upper()}",
        broker_slug="contactout",
        broker_name="Contactout Limited",
        kind=kind,
        recipient="support@contactout.example",
        cycle=1,
        message_id=None,
        sent_at=sent,
        sent_on=sent.date(),
        deadline=sent.date() + timedelta(days=31),
        body="Text",
        subject="Antrag",
        person_id=person,
    )
    return request


def reload(rig: Rig, request: Request) -> Request:
    found = rig.store.by_reference(request.reference)
    assert found is not None
    return found


def app_for(rig: Rig, snapshot: Snapshot) -> App:
    return App(tracker=rig.tracker, snapshot=lambda: snapshot, update_directory=list)


# matching -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "link"),
    [
        (NAME, "https://contactout.com/Max-Mustermann-email-12345"),
        (NAME, "https://contactout.com/Max-Mustermann-987"),
        (NAME, "https://www.contactout.com/max-mustermann-email-55/"),
        ("Max Peter Mustermann", "https://contactout.com/Max-Mustermann-123"),
        (NAME, "https://contactout.com/Max-Peter-Mustermann-123"),
        ("Erika Groß-Mustermann", "https://contactout.com/Erika-Gross-Mustermann-4711"),
        ("Erika Groß-Mustermann", "https://contactout.com/Erika-Gro%C3%9F-Mustermann-4711"),
        ("Erika Groß-Mustermann", "https://contactout.com/Erika-Mustermann-4711"),
        ("Max Mustermüller", "https://contactout.com/Max-Mustermueller-1234"),
        ("Max Mustermüller", "https://contactout.com/Max-Mustermuller-1234"),
        ("Max Mustermueller", "https://contactout.com/Max-Musterm%C3%BCller-1234"),
        ("Dr. Max Mustermann", "https://contactout.com/Max-Mustermann-1234"),
        ("Prof. Dr. med. Max Mustermann", "https://contactout.com/Max-Mustermann-1234"),
        ("Erika Mustermann geb. Musterfrau", "https://contactout.com/Erika-Mustermann-77"),
        # it errs towards a profile: no profile closes the open requests
        (NAME, "https://contactout.com/Max-Mustermann-Schmidt-12345"),
        ("Max", "https://contactout.com/Max-12345"),
    ],
)
def test_a_profile_of_the_person_is_a_hit(name: str, link: str) -> None:
    assert profiles.hit(CONTACTOUT, name, ["https://example.org/x", link]) == link


@pytest.mark.parametrize(
    "link",
    [
        "https://contactout.com/Max-Musterfrau-email-12345",  # another last name
        "https://contactout.com/Erika-Mustermann-12345",  # another first name
        "https://contactout.com/Mustermann-Max-12345",
        "https://contactout.com/Max-12345",  # the first name only
        "http://contactout.com/Max-Mustermann-12345",  # not https
        "https://contactout.example/Max-Mustermann-12345",
        "https://contactout.com.example/Max-Mustermann-12345",
        "https://contactout.com/company/Max-Mustermann-12345",  # not a profile
        "https://contactout.com/Max-Mustermann",  # no number
        "https://contactout.com/Max-Mustermann-12345?ref=x",
    ],
)
def test_anything_else_is_no_hit(link: str) -> None:
    assert profiles.hit(CONTACTOUT, NAME, [link]) is None


def test_the_first_hit_counts_and_an_empty_name_finds_nothing() -> None:
    first, second = FOUND, "https://contactout.com/Max-Mustermann-999"
    assert profiles.hit(CONTACTOUT, NAME, [first, second]) == first
    assert profiles.hit(CONTACTOUT, " - ", [first]) is None


def test_the_links_of_an_answer() -> None:
    raw = json.dumps(
        {"web": {"results": [{"url": FOUND}, {"title": "no url"}, "odd", {"url": ""}]}}
    ).encode()
    assert profiles.links(raw) == [FOUND]
    assert profiles.links(b"{}") == []
    assert profiles.links(b'{"web": {"results": "none"}}') == []
    assert profiles.links(b"[]") == []
    with pytest.raises(SearchError, match="unreadable"):
        profiles.links(b"<html>")


def test_the_search_link_and_the_query() -> None:
    assert profiles.search_link(CONTACTOUT, NAME) == (
        "https://www.google.com/search?q=%22Max+Mustermann%22+contactout.com"
    )
    assert profiles.query(CONTACTOUT, NAME) == '"Max Mustermann" site:contactout.com'
    assert profiles.on_site(CONTACTOUT, "https://www.contactout.com/x")
    assert not profiles.on_site(CONTACTOUT, "http://contactout.com/x")
    assert not profiles.on_site(CONTACTOUT, "https://notcontactout.com/x")
    assert not profiles.on_site(CONTACTOUT, "https://[bad")


# the Brave Search API, mocked -----------------------------------------------------


class FakeResponse(io.BytesIO):
    def __enter__(self) -> FakeResponse:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()


def test_brave_search_asks_with_the_key_in_a_header(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[urllib.request.Request, float]] = []

    def urlopen(request: urllib.request.Request, timeout: float) -> FakeResponse:
        seen.append((request, timeout))
        return FakeResponse(json.dumps({"web": {"results": [{"url": FOUND}]}}).encode())

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    links = profiles.BraveSearch("test-key").search(profiles.query(CONTACTOUT, NAME))
    assert links == [FOUND]
    (request, timeout), = seen  # fmt: skip
    assert timeout == profiles.TIMEOUT_SECONDS
    assert request.full_url.startswith("https://api.search.brave.com/res/v1/web/search?")
    assert "q=%22Max+Mustermann%22+site%3Acontactout.com" in request.full_url
    assert "test-key" not in request.full_url
    assert request.get_header("X-subscription-token") == "test-key"


@pytest.mark.parametrize(
    ("error", "problem"),
    [
        (urllib.error.HTTPError(profiles.BRAVE_URL, 401, "no", Message(), None), "refused"),
        (urllib.error.HTTPError(profiles.BRAVE_URL, 403, "no", Message(), None), "refused"),
        (urllib.error.HTTPError(profiles.BRAVE_URL, 429, "slow", Message(), None), "HTTP 429"),
        (urllib.error.URLError("down"), "no answer"),
        (TimeoutError(), "no answer"),
    ],
)
def test_brave_search_errors(
    monkeypatch: pytest.MonkeyPatch, error: Exception, problem: str
) -> None:
    def urlopen(request: urllib.request.Request, timeout: float) -> FakeResponse:
        raise error

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    with pytest.raises(SearchError) as err:
        profiles.BraveSearch("test-key").search("q")
    assert problem in err.value.problem
    assert "test-key" not in err.value.problem


# holding the requests --------------------------------------------------------------


def test_nothing_goes_to_contactout_before_the_check(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    assert slugs(rig.tracker.due()) == {("max", "acme")}
    assert slugs(rig.tracker.profile_waiting()) == {("max", "contactout")}
    assert len(rig.tracker.profile_waiting()) == 2  # objection and erasure
    assert [(p.key, c.slug) for p, c in rig.tracker.profile_needed()] == [("max", "contactout")]
    assert rig.tracker.send_due() == 2
    assert rig.store.latest("contactout", "erasure", "max") is None
    (step,) = [s for s in todo.tracker_steps(rig.tracker) if "/contactout/" in s.key]
    assert step.key == "max/contactout/profile/profile"
    assert step.summary == f"max: Contactout Limited {todo.DASH} check whether it has a profile"
    assert NAME not in step.description and "Max" not in step.description


def test_a_profile_found_lets_them_go(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    result = rig.tracker.set_profile("max", "contactout", True)
    assert result == profiles.Result(True, date(2026, 12, 7), "you")
    assert rig.tracker.profile_waiting() == []
    assert rig.tracker.send_due() == 4
    assert rig.store.latest("contactout", "erasure", "max") is not None
    assert not any("/contactout/" in s.key for s in todo.tracker_steps(rig.tracker))


def test_a_profile_link_in_the_options_counts_as_found(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock, persons=[{**ME, "profile_urls": [FOUND]}])
    result = rig.tracker.profile_result("max", "contactout")
    assert result is not None and result.found and result.by == "options"
    assert rig.tracker.send_due() == 4


def test_no_profile_sends_nothing_and_is_checked_again_next_cycle(
    snapshot: Snapshot, clock: Clock
) -> None:
    rig = rig_for(snapshot, clock)
    rig.tracker.set_profile("max", "contactout", False)
    assert rig.tracker.send_due() == 2
    assert rig.store.latest("contactout", "erasure", "max") is None
    assert slugs(rig.tracker.profile_waiting()) == {("max", "contactout")}
    assert rig.tracker.profile_needed() == []  # checked: no to-do item this cycle
    assert not any("/contactout/" in s.key for s in todo.tracker_steps(rig.tracker))
    clock.set_day(date(2027, 6, 6))
    assert rig.tracker.profile_result("max", "contactout") is not None
    clock.set_day(date(2027, 6, 7))  # resend_months (6) later
    assert rig.tracker.profile_result("max", "contactout") is None
    assert [(p.key, c.slug) for p, c in rig.tracker.profile_needed()] == [("max", "contactout")]
    assert "contactout" not in {p.broker.slug for p in rig.tracker.due()}


def test_a_check_counts_for_good_without_cycles(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock, resend_months=0)
    rig.tracker.set_profile("max", "contactout", False)
    clock.advance(days=3000)
    result = rig.tracker.profile_result("max", "contactout")
    assert result is not None and not result.found


def test_your_button_overrides_the_search(snapshot: Snapshot, clock: Clock) -> None:
    search = FakeSearch(links=[])
    rig = rig_for(snapshot, clock, search)
    assert rig.tracker.check_profiles() == 1
    result = rig.tracker.profile_result("max", "contactout")
    assert result is not None and not result.found and result.by == "search"
    rig.tracker.set_profile("max", "contactout", True)
    assert rig.tracker.send_due() == 4
    assert rig.tracker.check_profiles() == 0  # checked: no new search
    assert len(search.queries) == 1


def test_wrong_entries_are_refused(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    with pytest.raises(ValueError, match="only goes with a profile found"):
        rig.tracker.set_profile("max", "contactout", False, FOUND)
    with pytest.raises(ValueError, match=r"https link on contactout\.com"):
        rig.tracker.set_profile("max", "contactout", True, "http://contactout.com/Max-1234")
    with pytest.raises(ValueError, match=r"https link on contactout\.com"):
        rig.tracker.set_profile("max", "contactout", True, "https://example.org/Max-1234")
    with pytest.raises(ValueError, match="needs no profile check"):
        rig.tracker.set_profile("max", "acme", True)
    with pytest.raises(ValueError, match="not in the options"):
        rig.tracker.set_profile("nobody", "contactout", True)
    assert rig.tracker.profile_result("max", "contactout") is None


def test_a_broker_of_yours_under_the_slug_needs_no_check(snapshot: Snapshot, clock: Clock) -> None:
    own = broker("contactout", "privacy@own.example", name="Own", source="custom",
                 requests=("erasure",))  # fmt: skip
    cfg = config.from_mapping(options())
    rig = Rig(snapshot, cfg, clock, brokers=[own])
    assert rig.tracker.profile_check("contactout") is None
    assert slugs(rig.tracker.due()) == {("max", "contactout")}
    assert rig.tracker.profile_needed() == []


# requests that went out before -------------------------------------------------------


def test_open_requests_stay_until_checked(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    request = earlier_request(rig)
    rig.tracker.check_deadlines()
    kept = reload(rig, request)
    assert kept.status == "sent" and kept.status_note is None
    # it needs a check, and sending it again waits for one
    assert [(p.key, c.slug) for p, c in rig.tracker.profile_needed()] == [("max", "contactout")]
    assert rig.tracker.resend_blocker(kept) == (
        "first check whether ContactOut has a profile (see the overview)"
    )


def test_no_profile_closes_the_open_requests(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock, persons=[ME, {**CHILD, "address_brokers": True}])
    erasure = earlier_request(rig)
    objection = earlier_request(rig, "objection")
    child = earlier_request(rig, "erasure", "kind1")
    events, sent = len(rig.reporter.events), len(rig.sender.sent)
    rig.tracker.set_profile("max", "contactout", False)
    for request in (erasure, objection):
        closed = reload(rig, request)
        assert closed.status == "done"
        assert closed.status_note == NOTE
        assert closed.admonition_text is None
        assert ">Closed</span>" in web._status_badge(closed)
        assert (
            rig.tracker.resend_blocker(closed) == f"no ContactOut profile found (checked {TODAY})"
        )
    assert reload(rig, child).status == "sent"  # another person, not checked yet
    assert "done" not in rig.reporter.kinds()[events:]  # ContactOut confirmed nothing
    # past the deadline: no reminder, no admonition
    clock.advance(days=60)
    rig.tracker.check_deadlines()
    assert len(rig.sender.sent) == sent
    assert reload(rig, erasure).admonition_text is None
    assert not any(k.key.startswith("max/contactout/") for k in todo.tracker_steps(rig.tracker))
    # set back to open by hand: closed again
    rig.tracker.set_status(erasure.reference, "reply_received")
    rig.tracker.check_deadlines()
    assert reload(rig, erasure).status == "done"


def test_a_profile_found_later_lets_you_send_again(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    request = earlier_request(rig)
    rig.tracker.set_profile("max", "contactout", False)
    rig.tracker.set_profile("max", "contactout", True)
    closed = reload(rig, request)
    assert closed.status == "done"  # closed stays closed
    assert rig.tracker.resend_blocker(closed) is None  # but "send again now" works


# the search ------------------------------------------------------------------------


def test_the_search_finds_the_profile_and_keeps_only_yes_and_the_day(
    snapshot: Snapshot, clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    search = FakeSearch(links=["https://contactout.com/company/acme-1", FOUND])
    rig = rig_for(snapshot, clock, search)
    assert rig.tracker.profile_by_search(rig.cfg.persons[0])
    assert not any("/contactout/" in s.key for s in todo.tracker_steps(rig.tracker))
    assert rig.tracker.check_profiles() == 1
    assert search.queries == ['"Max Mustermann" site:contactout.com']
    result = rig.tracker.profile_result("max", "contactout")
    assert result == profiles.Result(True, date(2026, 12, 7), "search")
    stored = rig.store.get_meta("profile_checks") or ""
    assert json.loads(stored) == {
        "max/contactout": {"found": True, "checked": "2026-12-07", "by": "search"}
    }
    assert rig.tracker.found_link("max", "contactout") == FOUND  # shown, not stored
    assert rig.tracker.adopted_profiles("max") == {}
    assert rig.tracker.send_due() == 4
    assert NAME not in caplog.text and "Mustermann" not in caplog.text
    assert "ContactOut profile of max: found (checked by search)" in caplog.text


def test_the_search_finds_nothing(snapshot: Snapshot, clock: Clock) -> None:
    search = FakeSearch(links=["https://contactout.com/Moritz-Mustermann-1234"])
    rig = rig_for(snapshot, clock, search)
    request = earlier_request(rig)
    assert rig.tracker.check_profiles() == 1
    assert rig.tracker.found_link("max", "contactout") is None
    assert reload(rig, request).status_note == NOTE
    assert rig.tracker.send_due() == 2


def test_a_failed_search_is_tried_again_tomorrow(
    snapshot: Snapshot, clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    search = FakeSearch(error="the search key was refused (HTTP 401)")
    rig = rig_for(snapshot, clock, search)
    changes = rig.reporter.changes
    assert rig.tracker.check_profiles() == 0
    assert rig.reporter.changes > changes
    assert rig.tracker.profile_result("max", "contactout") is None
    assert "Could not check the ContactOut profile of max" in caplog.text
    assert NAME not in caplog.text
    # meanwhile it is yours: the to-do item is there
    assert not rig.tracker.profile_by_search(rig.cfg.persons[0])
    assert any(s.key == "max/contactout/profile/profile" for s in todo.tracker_steps(rig.tracker))
    clock.advance(hours=12)
    rig.tracker.check_profiles()
    assert len(search.queries) == 1
    search.error = None
    search.links = [FOUND]
    clock.advance(hours=13)
    assert rig.tracker.check_profiles() == 1
    assert len(search.queries) == 2
    assert rig.tracker.profile_by_search(rig.cfg.persons[0])


def test_the_name_of_a_represented_person_goes_to_no_search(
    snapshot: Snapshot, clock: Clock
) -> None:
    search = FakeSearch(links=[FOUND])
    rig = rig_for(snapshot, clock, search, persons=[ME, {**CHILD, "address_brokers": True}])
    assert slugs(rig.tracker.profile_waiting()) == {("max", "contactout"), ("kind1", "contactout")}
    assert rig.tracker.check_profiles() == 1
    assert all(CHILD_NAME not in q and "Erika" not in q for q in search.queries)
    assert rig.tracker.profile_result("kind1", "contactout") is None
    keys = [s.key for s in todo.tracker_steps(rig.tracker) if "/contactout/" in s.key]
    assert keys == ["kind1/contactout/profile/profile"]
    assert all(CHILD_NAME not in s.summary for s in todo.tracker_steps(rig.tracker))


def test_the_dry_run_searches_nothing(snapshot: Snapshot, clock: Clock) -> None:
    search = FakeSearch(links=[FOUND])
    rig = rig_for(snapshot, clock, search, mode="dry_run")
    assert rig.tracker.check_profiles() == 0
    assert search.queries == []
    assert not rig.tracker.profile_by_search(rig.cfg.persons[0])


def test_without_a_key_nothing_is_searched(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    assert rig.tracker.check_profiles() == 0
    assert not rig.tracker.profile_by_search(rig.cfg.persons[0])


# the page ----------------------------------------------------------------------------


def test_the_page_shows_the_check_with_the_search_link(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    page = web.render_index(app_for(rig, snapshot), "/base")
    assert "<h2>ContactOut profile</h2>" in page
    assert "Not checked: nothing goes out until you check it." in page
    assert 'href="https://www.google.com/search?q=%22Max+Mustermann%22+contactout.com"' in page
    assert "<button>Profile found</button>" in page and "<button>No profile</button>" in page
    assert "2 mails wait for this check" in page
    # checked: the state and the day
    rig.tracker.set_profile("max", "contactout", False)
    page = web.render_index(app_for(rig, snapshot), "/base")
    assert f"No profile found (by you, {TODAY})" in page


def test_no_check_card_without_contactout(snapshot: Snapshot, clock: Clock) -> None:
    cfg = config.from_mapping(options())
    rig = Rig(snapshot, cfg, clock, brokers=[broker("acme", "datenschutz@acme.example")])
    assert "profile</h2>" not in web.render_index(app_for(rig, snapshot), "/base")


def test_the_buttons(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    request = earlier_request(rig)
    app = app_for(rig, snapshot)
    form = {"action": "profile", "profile_person": "max", "slug": "contactout", "found": "no"}
    assert web.handle_action(app, form) == ""
    assert reload(rig, request).status_note == NOTE
    assert app.pop_flash() == [
        "Recorded: no profile. Nothing is sent, and the open requests are closed."
    ]
    form = {**form, "found": "yes", "url": FOUND}
    web.handle_action(app, form)
    assert rig.tracker.adopted_profiles("max") == {"contactout.com": FOUND}
    assert app.pop_flash() == [
        "Recorded: profile found. Due requests go out at the next run; a closed one goes out "
        "with Send again now on its page."
    ]
    page = web.render_index(app, "/base")
    assert f"Profile found (by you, {TODAY})" in page
    with pytest.raises(ValueError, match="https link"):
        web.handle_action(app, {**form, "url": "https://example.org/x"})


def test_a_link_the_search_found_is_taken_over_by_a_button(
    snapshot: Snapshot, clock: Clock
) -> None:
    rig = rig_for(snapshot, clock, FakeSearch(links=[FOUND]))
    rig.tracker.check_profiles()
    app = app_for(rig, snapshot)
    page = web.render_index(app, "/base")
    assert f"Profile found (by the search, {TODAY})" in page
    assert f'The search found <a href="{FOUND}"' in page
    assert "<button>Use this link</button>" in page
    web.handle_action(
        app, {"action": "profile", "profile_person": "max", "slug": "contactout", "found": "yes",
              "url": FOUND}
    )  # fmt: skip
    assert rig.tracker.found_link("max", "contactout") is None
    assert rig.tracker.adopted_profiles("max") == {"contactout.com": FOUND}
    stored = json.loads(rig.store.get_meta("profile_checks") or "")
    assert stored["max/contactout"]["by"] == "you"
    assert "The search found" not in web.render_index(app, "/base")


def test_the_form_box_uses_the_link_you_entered(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    rig.tracker.set_profile("max", "contactout", True, FOUND)
    rig.tracker.send_due()
    request = rig.store.latest("contactout", "erasure", "max")
    assert request is not None
    form = webforms.FORMS["contactout"]
    person = rig.cfg.persons[0]
    values = dict(
        (f.label, v)
        for f, v in webforms.values(form, person, request, "T", rig.tracker.adopted_profiles("max"))
    )
    without = dict((f.label, v) for f, v in webforms.values(form, person, request, "T"))
    assert FOUND in values.values()
    assert FOUND not in without.values()
    # the options win over what you entered
    other = "https://contactout.com/Max-Mustermann-1"
    cfg = config.from_mapping(options(persons=[{**ME, "profile_urls": [other]}]))
    in_options = dict(
        (f.label, v)
        for f, v in webforms.values(
            form, cfg.persons[0], request, "T", rig.tracker.adopted_profiles("max")
        )
    )
    assert other in in_options.values() and FOUND not in in_options.values()


# the option ------------------------------------------------------------------------


def test_the_search_key_option() -> None:
    cfg = config.from_mapping(options(brave_search_api_key="secret-brave-key"))
    assert cfg.brave_search_api_key == "secret-brave-key"
    assert "secret-brave-key" not in repr(cfg)
    assert cfg.redact("refused secret-brave-key") == "refused <key>"
    assert not any("brave" in w for w in cfg.warnings)
    dry = config.from_mapping(options(mode="dry_run", brave_search_api_key="secret-brave-key"))
    assert any("brave_search_api_key only works in mode send" in w for w in dry.warnings)
    assert config.from_mapping(options()).brave_search_api_key == ""


# found in review ---------------------------------------------------------------------


def test_the_buttons_on_a_page_filtered_by_person(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock, persons=[ME, {**CHILD, "address_brokers": True}])
    app = app_for(rig, snapshot)
    page = web.render_index(app, "/base", "max")
    assert "<button>No profile</button>" in page
    assert 'name="profile_person" value="max"' in page
    assert 'name="person" value="max"' in page  # the filter stays after the post
    assert 'name="profile_person" value="kind1"' not in page
    form = {
        "action": "profile",
        "profile_person": "kind1",
        "person": "max",
        "slug": "contactout",
        "found": "no",
    }
    assert web.handle_action(app, form) == ""
    assert rig.tracker.profile_result("kind1", "contactout") is not None
    assert rig.tracker.profile_result("max", "contactout") is None
    assert "Recorded: no profile" in web.render_index(app, "/base", "max")


def test_letters_by_post_wait_for_the_check(snapshot: Snapshot, clock: Clock) -> None:
    by_post = broker("contactout", "", name="Contactout Limited", packs=(PACK_ADDRESS_BROKERS,),
                     postal_address="1 Example Street, Example City")  # fmt: skip
    cfg = config.from_mapping(options())
    rig = Rig(snapshot, cfg, clock, brokers=[by_post])
    assert rig.tracker.post_due() == []
    assert len(rig.tracker.profile_waiting()) == 2
    assert [(p.key, c.slug) for p, c in rig.tracker.profile_needed()] == [("max", "contactout")]
    keys = [s.key for s in todo.tracker_steps(rig.tracker)]
    assert keys == ["max/contactout/profile/profile"]
    with pytest.raises(KeyError):
        rig.tracker.mark_posted("max", "contactout", "erasure", clock.today())
    rig.tracker.set_profile("max", "contactout", False)
    assert rig.tracker.post_due() == []
    rig.tracker.set_profile("max", "contactout", True)
    assert {p.kind for p in rig.tracker.post_due()} == {"objection", "erasure"}


def test_no_profile_during_a_running_send_stops_it(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    rig.tracker.set_profile("max", "contactout", True)

    def pause(seconds: float) -> None:  # you press "No profile" between two mails
        rig.tracker.set_profile("max", "contactout", False)

    rig.tracker._sleep = pause
    rig.tracker.send_due()
    sent_to = [str(m["To"]) for m in rig.sender.sent]
    assert sent_to.count("support@contactout.example") <= 1
    assert len(sent_to) < 4


def test_the_search_keeps_what_you_decided_meanwhile(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    request = earlier_request(rig)

    class Slow(FakeSearch):
        def search(self, query: str) -> list[str]:
            rig.tracker.set_profile("max", "contactout", True, FOUND)  # pressed meanwhile
            return []

    rig.tracker._search = Slow()
    assert rig.tracker.check_profiles() == 0
    result = rig.tracker.profile_result("max", "contactout")
    assert result == profiles.Result(True, date(2026, 12, 7), "you", FOUND)
    assert reload(rig, request).status == "sent"
    assert rig.tracker.found_link("max", "contactout") is None


def test_an_odd_search_answer_is_a_failed_search(
    snapshot: Snapshot, clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    assert profiles.links(b'{"web": "x"}') == []

    class Odd(FakeSearch):
        def search(self, query: str) -> list[str]:
            self.queries.append(query)
            raise AttributeError("odd")

    search = Odd()
    rig = rig_for(snapshot, clock, search)
    assert rig.tracker.check_profiles() == 0
    assert "unexpected answer of the search: AttributeError" in caplog.text
    clock.advance(minutes=1)
    rig.tracker.check_profiles()
    assert len(search.queries) == 1  # not again every minute


def test_a_later_search_without_a_hit_drops_the_link(snapshot: Snapshot, clock: Clock) -> None:
    search = FakeSearch(links=[FOUND])
    rig = rig_for(snapshot, clock, search)
    rig.tracker.check_profiles()
    assert rig.tracker.found_link("max", "contactout") == FOUND
    clock.set_day(date(2027, 6, 8))  # the next cycle
    search.links = []
    assert rig.tracker.check_profiles() == 1
    assert rig.tracker.found_link("max", "contactout") is None


def test_a_link_in_the_options_cannot_be_overruled_on_the_page(
    snapshot: Snapshot, clock: Clock
) -> None:
    rig = rig_for(snapshot, clock, persons=[{**ME, "profile_urls": [FOUND]}])
    with pytest.raises(ValueError, match="remove it there first"):
        rig.tracker.set_profile("max", "contactout", False)
    page = web.render_index(app_for(rig, snapshot), "/base")
    assert "Profile found (in the options)" in page
    assert "<button>No profile</button>" not in page


def test_an_unchecked_open_request_waits_for_the_check(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock)
    request = earlier_request(rig)
    clock.advance(days=40)
    rig.tracker.check_deadlines()
    overdue = reload(rig, request)
    assert overdue.status == "overdue" and overdue.admonition_text
    waits = "first check whether ContactOut has a profile (see the overview)"
    assert rig.tracker.profile_first(overdue) == waits
    with pytest.raises(ValueError, match="first check whether ContactOut"):
        rig.tracker.send_admonition(overdue.reference)
    keys = [s.key for s in todo.tracker_steps(rig.tracker) if "/contactout/" in s.key]
    assert keys == ["max/contactout/profile/profile"]
    page = web.render_request(app_for(rig, snapshot), "/base", overdue.reference)
    assert page is not None and f"Waits: {waits}." in page
    assert f"Not yet: {waits}." in page and "<button>Send admonition</button>" not in page
    # asked for its form: no box and no form item until checked
    rig.tracker.set_status(overdue.reference, "action_needed", webforms.FORM_NOTE)
    assert rig.tracker.form_offered(reload(rig, request)) is None
    rig.tracker.set_profile("max", "contactout", True)
    assert rig.tracker.profile_first(reload(rig, request)) is None
    assert rig.tracker.form_offered(reload(rig, request)) is not None


def test_no_search_link_for_a_represented_person(snapshot: Snapshot, clock: Clock) -> None:
    rig = rig_for(snapshot, clock, persons=[ME, {**CHILD, "address_brokers": True}])
    page = web.render_index(app_for(rig, snapshot), "/base")
    assert f'href="{profiles.search_link(CONTACTOUT, NAME)}"' in page
    assert profiles.search_link(CONTACTOUT, CHILD_NAME) not in page
    assert "Erika+Mustermann" not in page  # in no search link (the mails show the name)
    assert "No search link for a represented person" in page
    assert 'name="profile_person" value="kind1"' in page  # the buttons stay
    only_child = web.render_index(app_for(rig, snapshot), "/base", "kind1")
    assert "Search the web" not in only_child
