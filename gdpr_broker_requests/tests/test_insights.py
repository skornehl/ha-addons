"""The language model reading company mails (insights): checked answers, the queue,
held notifications and the page. A fake model; invented persons only."""

from __future__ import annotations

import io
import json
import urllib.error
from datetime import timedelta
from typing import Any

import pytest

from broker_requests import config, insights, web
from broker_requests.directory import PACK_ADDRESS_BROKERS, Snapshot
from broker_requests.insights import Insights, ModelError, Unreachable
from broker_requests.mailbox import IncomingMail
from broker_requests.store import Request
from broker_requests.web import App
from conftest import BIRTH, NAME, Clock, Rig, broker, options

QUESTION = (
    "Sehr geehrter Herr Mustermann,\n\nvielen Dank für Ihre Anfrage. Bitte teilen Sie uns zur "
    "Identifikation Ihr Geburtsdatum mit.\n\nMit freundlichen Grüßen\nACME"
)
QUOTE = "Bitte teilen Sie uns zur Identifikation Ihr Geburtsdatum mit."
ORIGINAL = f"Am 01.12.2026 schrieb Max Mustermann <max@example.org>:\n> Geburtsdatum: {BIRTH}"


def answer(**fields: Any) -> str:
    data: dict[str, Any] = {
        "summary": "ACME braucht das Geburtsdatum, um die Person zu finden.",
        "asks": [{"kind": "birth_date", "quote": QUOTE}],
        "offer": "",
        "next_step": "Geburtsdatum über Send details schicken.",
        "category": "asks_something",
    }
    data.update(fields)
    return json.dumps(data, ensure_ascii=False)


class FakeModel:
    model = "qwen2.5:7b"
    url = "http://ollama.test:11434"

    def __init__(self, *answers: str | Exception) -> None:
        self.answers = list(answers)
        self.prompts: list[tuple[str, str]] = []
        self.names = ["qwen2.5:7b"]

    def generate(self, system: str, prompt: str, schema: dict[str, Any]) -> str:
        self.prompts.append((system, prompt))
        assert schema is insights.SCHEMA
        item = self.answers.pop(0) if self.answers else answer()
        if isinstance(item, Exception):
            raise item
        return item

    def models(self) -> list[str]:
        return self.names


def setup(snapshot: Snapshot, clock: Clock, *models: str | Exception) -> tuple[Rig, Insights]:
    cfg = config.from_mapping(options(ollama_url="http://ollama.test:11434"))
    acme = broker("acme", "datenschutz@acme.example", packs=(PACK_ADDRESS_BROKERS,))
    rig = Rig(snapshot, cfg, clock, brokers=[acme])
    rig.tracker.send_due()
    reader = Insights(cfg, rig.store, FakeModel(*models), rig.reporter, clock=clock)
    rig.tracker.notice_hold = reader.hold
    return rig, reader


def reply(rig: Rig, text: str = QUESTION, kind: str = "erasure", uid: int = 1) -> Request:
    request = rig.store.latest("acme", kind, "max")
    assert request is not None
    rig.tracker.apply_mail(
        IncomingMail(
            uid=uid,
            subject=f"AW: Ihr Antrag ({request.reference})",
            sender="ACME <privacy@acme.example>",
            message_id=f"<r{uid}-{request.reference}@acme.example>",
            in_reply_to=(request.message_id,) if request.message_id else (),
            date=rig.clock.now,
            text=text,
        )
    )
    found = rig.store.by_reference(request.reference)
    assert found is not None
    return found


def last_in(rig: Rig, request: Request) -> int:
    return max(m.id for m in rig.store.messages(request.id) if m.direction == "in")


def app_for(rig: Rig, snapshot: Snapshot, reader: Insights) -> App:
    return App(
        tracker=rig.tracker,
        snapshot=lambda: snapshot,
        update_directory=list,
        insights=reader,
    )


# checking the model's answer ------------------------------------------------------------


def test_an_ask_needs_the_mails_own_words() -> None:
    raw = answer(
        asks=[
            {"kind": "birth_date", "quote": QUOTE},
            {"kind": "other_emails", "quote": "Bitte senden Sie uns Ihre E-Mail-Adresse."},
        ]
    )
    reading = insights.parse(raw, QUESTION)
    assert [a.kind for a in reading.asks] == ["birth_date"]
    assert reading.dropped == 1
    assert reading.details == ["birth_date"]


def test_an_ask_whose_words_say_something_else_is_no_detail() -> None:
    reading = insights.parse(answer(asks=[{"kind": "phone", "quote": QUOTE}]), QUESTION)
    assert [a.kind for a in reading.asks] == ["other"]
    assert reading.details == []


def test_quotes_tolerate_spacing_and_quote_marks() -> None:
    text = "Wir bitten Sie, uns  „eine Kopie“ Ihres\nAusweises zu senden."
    assert insights.quoted('Wir bitten Sie, uns "eine Kopie" Ihres Ausweises zu senden', text)
    assert not insights.quoted("Ausweis", text)  # too short to prove anything
    assert not insights.quoted("Bitte senden Sie uns Ihre Telefonnummer.", text)


@pytest.mark.parametrize(
    "raw",
    ["no json", "[1]", json.dumps({"summary": "", "asks": [], "category": "other"})],
)
def test_an_unusable_answer_is_a_model_error(raw: str) -> None:
    with pytest.raises(ModelError):
        insights.parse(raw, QUESTION)


def test_unknown_category_becomes_other_and_fields_are_short() -> None:
    reading = insights.parse(answer(category="weird", offer="x" * 1000), QUESTION)
    assert reading.category == "other"
    assert len(reading.offer) == insights.MAX_FIELD


def test_the_model_gets_only_the_companys_words(snapshot: Snapshot, clock: Clock) -> None:
    rig, reader = setup(snapshot, clock)
    request = reply(rig, f"Guten Tag {NAME},\n\n{QUESTION}\n\n{ORIGINAL}")
    assert reader.step()
    system, prompt = reader.model.prompts[0]  # type: ignore[attr-defined]
    assert "German" in system
    assert QUOTE in prompt
    assert BIRTH not in prompt and "01.01.1970" not in prompt
    assert NAME not in prompt
    assert "Guten Tag <" in prompt  # replaced as in the log
    assert request.broker_name in prompt


# the worker ----------------------------------------------------------------------------


def test_needs_you_waits_for_the_summary(snapshot: Snapshot, clock: Clock) -> None:
    rig, reader = setup(snapshot, clock)
    request = reply(rig)
    assert request.status == "action_needed"
    assert rig.reporter.notifications == []  # held
    assert reader.step()
    key, title, message = rig.reporter.notifications[-1]
    assert key == f"request_{request.reference}" and "needs you" in title
    assert "Summary (qwen2.5:7b): ACME braucht das Geburtsdatum" in message
    assert "Asks for: birth date." in message
    assert request.status == rig.store.get(request.id).status  # type: ignore[union-attr]
    reading = reader.latest_reading(request)
    assert reading is not None and reading.category == "asks_something"
    assert not reader.step()  # nothing left


def test_the_model_never_changes_the_status(snapshot: Snapshot, clock: Clock) -> None:
    rig, reader = setup(snapshot, clock, answer(asks=[], category="deleted"))
    request = reply(rig, "Vielen Dank, wir prüfen Ihr Anliegen.")
    reader.step()
    after = rig.store.get(request.id)
    assert after is not None and after.status == request.status
    found = reader.latest_reading(after)
    assert found is not None
    assert "reads this as settled" in (insights.hint(after, found) or "")


def test_ollama_away_sends_the_notification_plain(snapshot: Snapshot, clock: Clock) -> None:
    rig, reader = setup(snapshot, clock, Unreachable("connection refused"))
    request = reply(rig)
    assert reader.step()  # tried
    assert reader.problems() and "cannot be reached" in reader.problems()[0]
    reader.step()  # paused: the held notification goes out as it is
    assert len(rig.reporter.notifications) == 1
    assert "Summary" not in rig.reporter.notifications[0][2]
    insight = rig.store.insight(last_in(rig, request))
    assert insight is None  # not counted as a try
    clock.advance(minutes=2)
    assert reader.step()  # read once Ollama is back
    assert reader.problems() == []
    assert len(rig.reporter.notifications) == 1  # not twice


def test_a_held_notification_waits_at_most_hold(snapshot: Snapshot, clock: Clock) -> None:
    rig, reader = setup(snapshot, clock)
    reply(rig)
    clock.advance(seconds=insights.HOLD.total_seconds())
    reader._send_expired(clock())
    assert len(rig.reporter.notifications) == 1
    assert "Summary" not in rig.reporter.notifications[0][2]


def test_a_mail_that_cannot_be_read_is_tried_three_times(snapshot: Snapshot, clock: Clock) -> None:
    rig, reader = setup(snapshot, clock, "garbage", "garbage", "garbage")
    request = reply(rig)
    row = last_in(rig, request)
    assert reader.step()
    assert len(rig.reporter.notifications) == 1  # released without waiting for a retry
    insight = rig.store.insight(row)
    assert insight is not None and insight.state == "queued" and insight.tries == 1
    assert not reader.step()  # not due yet
    clock.advance(minutes=10)
    assert reader.step()
    clock.advance(minutes=30)
    assert reader.step()
    insight = rig.store.insight(row)
    assert insight is not None and insight.state == "failed" and insight.tries == 3
    assert not reader.step()
    reader.again(row)
    assert reader.step()
    insight = rig.store.insight(row)
    assert insight is not None and insight.state == "done"


def test_a_request_dealt_with_meanwhile_gets_no_notification(
    snapshot: Snapshot, clock: Clock
) -> None:
    rig, reader = setup(snapshot, clock)
    request = reply(rig)
    rig.tracker.set_status(request.reference, "done")
    reader.step()
    assert rig.reporter.notifications == []


def test_old_closed_mails_are_left_alone(snapshot: Snapshot, clock: Clock) -> None:
    cfg = config.from_mapping(options(ollama_url="http://ollama.test:11434"))
    acme = broker("acme", "datenschutz@acme.example", packs=(PACK_ADDRESS_BROKERS,))
    rig = Rig(snapshot, cfg, clock, brokers=[acme])
    rig.tracker.send_due()
    done = reply(rig, "Ihre Daten wurden gelöscht.", kind="erasure", uid=1)
    waiting = reply(rig, "Bitte teilen Sie uns Ihre Anschrift mit.", kind="objection", uid=2)
    assert done.status == "done" and waiting.status == "action_needed"
    model = FakeModel()
    reader = Insights(cfg, rig.store, model, rig.reporter, clock=clock)  # switched on now
    assert reader.step() and not reader.step()
    assert len(model.prompts) == 1 and "objection" in model.prompts[0][1]
    # a new mail is read even when it closes its request
    later = reply(rig, "Wir haben Ihre Daten gelöscht.", kind="objection", uid=3)
    assert reader.step()
    assert rig.store.insight(last_in(rig, later)) is not None


def test_delivery_reports_are_skipped(snapshot: Snapshot, clock: Clock) -> None:
    rig, reader = setup(snapshot, clock)
    request = rig.store.latest("acme", "erasure", "max")
    assert request is not None
    rig.tracker.apply_mail(
        IncomingMail(
            uid=9,
            subject=f"Undelivered Mail Returned to Sender ({request.reference})",
            sender="MAILER-DAEMON@mail.example.org",
            message_id="<bounce@mail.example.org>",
            in_reply_to=(request.message_id,) if request.message_id else (),
            date=clock.now,
            text="550 5.1.1 user unknown",
            bounce=True,
        )
    )
    reader.step()
    assert reader.model.prompts == []  # type: ignore[attr-defined]
    insight = rig.store.insight(last_in(rig, request))
    assert insight is not None and insight.state == "skipped"


def test_a_missing_model_is_named(snapshot: Snapshot, clock: Clock) -> None:
    rig, reader = setup(snapshot, clock, insights.ModelMissing('model "qwen2.5:7b" not found'))
    reader.model.names = ["llama3:8b"]  # type: ignore[attr-defined]
    reply(rig)
    reader.step()
    assert "ollama pull qwen2.5:7b" in reader.problems()[0]
    assert not reader.step()  # paused
    assert len(rig.reporter.notifications) == 1  # not held while it cannot read


def test_held_notifications_go_out_when_reading_is_off(snapshot: Snapshot, clock: Clock) -> None:
    rig, _reader = setup(snapshot, clock)
    reply(rig)
    assert rig.reporter.notifications == []
    assert insights.flush_held(rig.store, rig.reporter) == 1
    assert len(rig.reporter.notifications) == 1
    assert insights.flush_held(rig.store, rig.reporter) == 0


# the page -------------------------------------------------------------------------------


def test_the_page_shows_the_summary_and_ticks_the_asked_details(
    snapshot: Snapshot, clock: Clock
) -> None:
    rig, reader = setup(snapshot, clock)
    request = reply(rig)
    app = app_for(rig, snapshot, reader)
    page = web.render_request(app, "/base", request.reference)
    assert page is not None and "reads it soon" in page
    reader.step()
    page = web.render_request(app, "/base", request.reference)
    assert page is not None
    assert "ACME braucht das Geburtsdatum" in page
    assert "birth date: <span class=muted>„Bitte teilen Sie uns" in page
    details = page.split("<h2>Send details</h2>")[1].split("</form>")[0]
    assert 'name="give_birth_date" value=1 checked' in details
    assert 'name="give_address" value=1>' in details  # not asked: not ticked
    index = web.render_index(app, "/base")
    assert "Summary: ACME braucht das Geburtsdatum" in index


def test_read_again_from_the_page(snapshot: Snapshot, clock: Clock) -> None:
    rig, reader = setup(snapshot, clock)
    request = reply(rig)
    reader.step()
    app = app_for(rig, snapshot, reader)
    row = last_in(rig, request)
    web.handle_action(
        app, {"action": "insight_again", "ref": request.reference, "message": str(row)}
    )
    insight = rig.store.insight(row)
    assert insight is not None and insight.state == "queued"
    other = rig.store.latest("acme", "objection", "max")
    assert other is not None
    with pytest.raises(ValueError, match="no such mail"):
        web.handle_action(
            app, {"action": "insight_again", "ref": other.reference, "message": str(row)}
        )


def test_without_ollama_the_page_and_notifications_are_as_before(
    snapshot: Snapshot, clock: Clock
) -> None:
    cfg = config.from_mapping(options())
    acme = broker("acme", "datenschutz@acme.example", packs=(PACK_ADDRESS_BROKERS,))
    rig = Rig(snapshot, cfg, clock, brokers=[acme])
    rig.tracker.send_due()
    request = reply(rig)
    assert len(rig.reporter.notifications) == 1
    app = App(tracker=rig.tracker, snapshot=lambda: snapshot, update_directory=list)
    page = web.render_request(app, "/base", request.reference)
    assert page is not None and "Summary of the latest mail" not in page
    assert " checked" not in page.split("<h2>Send details</h2>")[1].split("</form>")[0]


# options and the HTTP client --------------------------------------------------------------


def test_options() -> None:
    cfg = config.from_mapping(options())
    assert cfg.ollama_url == "" and cfg.ollama_model == "qwen2.5:7b"
    assert cfg.summary_language == "de"
    cfg = config.from_mapping(
        options(ollama_url="http://76e18fb5-ollama:11434/", summary_language="en")
    )
    assert cfg.ollama_url == "http://76e18fb5-ollama:11434" and cfg.summary_language == "en"
    with pytest.raises(config.ConfigError, match="ollama_url"):
        config.from_mapping(options(ollama_url="76e18fb5-ollama"))
    with pytest.raises(config.ConfigError, match="ollama_model"):
        config.from_mapping(options(ollama_model="bad model"))


class FakeResponse(io.BytesIO):
    def __enter__(self) -> FakeResponse:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()


def test_the_client_asks_for_json_by_schema() -> None:
    sent: list[Any] = []

    def urlopen(request: Any, timeout: float) -> FakeResponse:
        sent.append((request, timeout))
        return FakeResponse(json.dumps({"response": answer()}).encode())

    client = insights.Ollama("http://ollama.test:11434/", "qwen2.5:7b", urlopen=urlopen)
    assert client.generate("sys", "prompt", insights.SCHEMA) == answer()
    request, timeout = sent[0]
    body = json.loads(request.data)
    assert request.full_url == "http://ollama.test:11434/api/generate"
    assert body["format"] == insights.SCHEMA and body["stream"] is False
    assert body["options"]["temperature"] == 0
    assert timeout == insights.TIMEOUT_SECONDS


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (
            urllib.error.HTTPError(
                "u",
                404,
                "Not Found",
                {},
                io.BytesIO(b'{"error":"model \\"x\\" not found"}'),  # type: ignore[arg-type]
            ),
            insights.ModelMissing,
        ),
        (urllib.error.URLError(ConnectionRefusedError("refused")), Unreachable),
        (urllib.error.URLError(TimeoutError("timed out")), ModelError),
        (TimeoutError("timed out"), ModelError),
        (
            urllib.error.HTTPError("u", 500, "boom", {}, io.BytesIO(b"{}")),  # type: ignore[arg-type]
            Unreachable,
        ),
    ],
)
def test_client_errors(error: Exception, expected: type[Exception]) -> None:
    def urlopen(request: Any, timeout: float) -> FakeResponse:
        raise error

    client = insights.Ollama("http://ollama.test:11434", "x", urlopen=urlopen)
    with pytest.raises(expected):
        client.generate("s", "p", insights.SCHEMA)


def test_retry_waits_grow() -> None:
    assert (timedelta(minutes=10), timedelta(minutes=30)) == insights.RETRY_AFTER


def test_a_held_notice_of_a_deleted_request_never_goes_out(
    snapshot: Snapshot, clock: Clock
) -> None:
    """Row numbers of deleted mails come back for new ones: a held "needs you" notice
    of a deleted request must not go out for the request whose mail got its number."""
    rig, _reader = setup(snapshot, clock)
    erasure = reply(rig)  # held, not sent yet
    row = last_in(rig, erasure)
    rig.tracker.delete_request(erasure.reference)
    objection = rig.store.latest("acme", "objection", "max")
    assert objection is not None
    rig.store.update(objection.id, clock.now, status="action_needed")
    reused = rig.store.add_message(
        objection.id,
        direction="in",
        at=clock.now,
        subject="AW",
        sender="privacy@acme.example",
        message_id="<other@acme.example>",
        body="Bitte Ausweis.",
        classification="action_needed",
    )
    assert reused == row
    insights.flush_held(rig.store, rig.reporter)
    assert rig.reporter.notifications == []
