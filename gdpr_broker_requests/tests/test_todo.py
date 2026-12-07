"""To-do items through a fake Supervisor Core API proxy (no real Home Assistant)."""

from __future__ import annotations

import json
import threading
import urllib.parse
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from broker_requests import todo
from broker_requests.store import Store
from broker_requests.todo import Step, TodoApi, TodoList

TOKEN = "test-token"
ENTITY = "todo.datenschutz"
ALL_FEATURES = 1 | 2 | 4 | 8 | 16 | 32 | 64


class FakeHomeAssistant:
    """In-memory to-do lists behind /core/api, checked like Home Assistant does."""

    def __init__(self) -> None:
        self.lists: dict[str, list[dict[str, Any]]] = {ENTITY: []}
        self.features: dict[str, int] = {ENTITY: ALL_FEATURES}
        self.unavailable: set[str] = set()
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.fail: dict[str, list[int]] = {}  # service or "states" -> statuses to answer once each
        self.no_items: set[str] = set()  # get_items answers without these lists
        self.down = False
        self._next_uid = 0
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self._thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    # helpers for tests -------------------------------------------------------------

    def items(self, entity: str = ENTITY) -> list[dict[str, Any]]:
        return self.lists[entity]

    def services(self) -> list[str]:
        return [path.rsplit("/", 1)[1] for method, path, _ in self.calls if method == "POST"]

    def add_list(self, entity: str, features: int = ALL_FEATURES) -> None:
        self.lists[entity] = []
        self.features[entity] = features

    # request handling --------------------------------------------------------------

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                pass

            def do_GET(self) -> None:
                fake._handle(self, "GET")

            def do_POST(self) -> None:
                fake._handle(self, "POST")

        return Handler

    def _handle(self, handler: BaseHTTPRequestHandler, method: str) -> None:
        url = urllib.parse.urlsplit(handler.path)
        length = int(handler.headers.get("Content-Length") or 0)
        body = json.loads(handler.rfile.read(length)) if length else {}
        self.calls.append((method, url.path, body))
        if handler.headers.get("Authorization") != f"Bearer {TOKEN}":
            return self._send(handler, 401, {"message": "Unauthorized"})
        if self.down:
            return self._send(handler, 502, {"message": "Bad gateway"})
        status, payload = self._route(method, url.path, url.query, body)
        self._send(handler, status, payload)

    def _route(self, method: str, path: str, query: str, body: dict[str, Any]) -> tuple[int, Any]:
        if method == "GET" and path.startswith("/core/api/states/"):
            if self._failing("states"):
                return 500, {"message": "boom"}
            entity = path.rsplit("/", 1)[1]
            if entity not in self.lists:
                return 404, {"message": "Entity not found."}
            open_count = sum(1 for i in self.lists[entity] if i["status"] == "needs_action")
            return 200, {
                "entity_id": entity,
                "state": "unavailable" if entity in self.unavailable else str(open_count),
                "attributes": {"supported_features": self.features[entity]},
            }
        prefix = "/core/api/services/todo/"
        if method != "POST" or not path.startswith(prefix):
            return 404, {"message": "Not found"}
        service = path[len(prefix) :]
        if self._failing(service):
            return 500, {"message": "boom"}
        wants_response = "return_response" in urllib.parse.parse_qs(query, keep_blank_values=True)
        if (service == "get_items") != wants_response:
            return 400, {"message": "return_response does not fit this action"}
        entity = body["entity_id"]
        items = self.lists.get(entity)
        if items is None:
            return 400, {"message": f"Referenced entities {entity} are missing"}
        if service == "add_item":
            return self._add(entity, items, body)
        if service == "update_item":
            return self._update(items, body)
        if service == "get_items":
            statuses = body.get("status") or ["needs_action", "completed"]
            response = (
                {}
                if entity in self.no_items
                else {entity: {"items": [dict(i) for i in items if i["status"] in statuses]}}
            )
            return 200, {"changed_states": [], "service_response": response}
        return 400, {"message": f"unknown action {service}"}

    def _add(
        self, entity: str, items: list[dict[str, Any]], body: dict[str, Any]
    ) -> tuple[int, Any]:
        for field, flag in (("due_date", 16), ("description", 64)):
            if field in body and not self.features[entity] & flag:
                return 400, {"message": f"Entity does not support setting field: {field}"}
        self._next_uid += 1
        item = {"summary": body["item"], "uid": f"uid-{self._next_uid}", "status": "needs_action"}
        if "description" in body:
            item["description"] = body["description"]
        if "due_date" in body:
            item["due"] = body["due_date"]
        items.append(item)
        return 200, []

    def _update(self, items: list[dict[str, Any]], body: dict[str, Any]) -> tuple[int, Any]:
        for item in items:
            if body["item"] in (item["uid"], item["summary"]):
                item["status"] = body["status"]
                return 200, []
        return 400, {"message": f"Unable to find to-do list item: {body['item']}"}

    def _failing(self, name: str) -> bool:
        statuses = self.fail.get(name)
        if statuses:
            statuses.pop(0)
            return True
        return False

    @staticmethod
    def _send(handler: BaseHTTPRequestHandler, status: int, payload: Any) -> None:
        raw = json.dumps(payload).encode()
        handler.send_response(status)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(raw)))
        handler.end_headers()
        handler.wfile.write(raw)


@pytest.fixture
def ha() -> Iterator[FakeHomeAssistant]:
    fake = FakeHomeAssistant()
    fake.start()
    yield fake
    fake.stop()


@pytest.fixture
def store() -> Store:
    return Store(":memory:")


def todo_list(ha: FakeHomeAssistant, store: Store, entity: str = ENTITY) -> TodoList:
    return TodoList(TodoApi(token=TOKEN, base_url=ha.url), store, entity)


def step(reference: str = "2026-ABCDEFGH", what: str = "answer the reply", **kw: Any) -> Step:
    return Step(
        key=f"{reference}/reply",
        summary=todo.summary("max", kw.pop("company", "ACME Adress GmbH"), what),
        description=f"Reference {reference}. Details on the GDPR requests page.",
        **kw,
    )


def test_summary_text() -> None:
    assert todo.summary("max", "ACME Adress GmbH", "send the admonition") == (
        "max: ACME Adress GmbH \u2013 send the admonition"
    )
    assert todo.summary("", "ACME\nAdress  GmbH", "post the letter") == (
        "ACME Adress GmbH \u2013 post the letter"
    )
    assert len(todo.summary("max", "A" * 400, "x")) == todo.MAX_SUMMARY


def test_entity_must_be_a_todo_entity(ha: FakeHomeAssistant, store: Store) -> None:
    with pytest.raises(ValueError):
        todo_list(ha, store, "light.kitchen")
    with pytest.raises(ValueError):
        todo_list(ha, store, "todo.x/../../states")


def test_check(ha: FakeHomeAssistant, store: Store) -> None:
    assert todo_list(ha, store).check() is None
    assert "does not exist" in (todo_list(ha, store, "todo.missing").check() or "")
    ha.add_list("todo.readonly", features=0)
    assert "cannot take new items" in (todo_list(ha, store, "todo.readonly").check() or "")
    ha.unavailable.add(ENTITY)
    checked = todo_list(ha, store)
    assert "unavailable" in (checked.check() or "")
    assert checked.problem is not None
    ha.down = True
    assert "did not answer" in (todo_list(ha, store).check() or "")


def test_adds_an_item_once_across_restarts(ha: FakeHomeAssistant, store: Store) -> None:
    todos = todo_list(ha, store)
    todos.sync([step(due=date(2027, 1, 7))])
    todos.sync([step(due=date(2027, 1, 7))])
    todo_list(ha, store).sync([step(due=date(2027, 1, 7))])  # after a restart
    assert ha.items() == [
        {
            "summary": "max: ACME Adress GmbH \u2013 answer the reply",
            "uid": "uid-1",
            "status": "needs_action",
            "description": "Reference 2026-ABCDEFGH. Details on the GDPR requests page.",
            "due": "2027-01-07",
        }
    ]
    assert ha.services().count("add_item") == 1
    assert todos.problem is None


def test_ticks_off_resolved_steps(ha: FakeHomeAssistant, store: Store) -> None:
    todos = todo_list(ha, store)
    todos.sync([step()])
    todos.sync([])
    assert ha.items()[0]["status"] == "completed"
    assert store.get_meta(todo.META_ITEMS) is None
    calls = len(ha.calls)
    todos.sync([])  # nothing known, nothing wanted: no call at all
    assert len(ha.calls) == calls


def test_deleted_item_is_not_added_again(ha: FakeHomeAssistant, store: Store) -> None:
    todos = todo_list(ha, store)
    todos.sync([step()])
    ha.items().clear()  # you deleted it
    todos.sync([step()])
    todo_list(ha, store).sync([step()])
    assert ha.items() == []
    assert ha.services().count("add_item") == 1
    todos.sync([])  # resolved: nothing to tick off
    assert "update_item" not in ha.services()
    todos.sync([step()])  # the company asks again later: a new item
    assert [i["status"] for i in ha.items()] == ["needs_action"]


def test_ticked_item_stays_ticked(ha: FakeHomeAssistant, store: Store) -> None:
    todos = todo_list(ha, store)
    todos.sync([step()])
    ha.items()[0]["status"] = "completed"  # you ticked it off, the request still waits
    todos.sync([step()])
    assert len(ha.items()) == 1
    todos.sync([])
    assert "update_item" not in ha.services()
    assert store.get_meta(todo.META_ITEMS) is None


def test_unticked_item_is_ticked_off_when_resolved(ha: FakeHomeAssistant, store: Store) -> None:
    todos = todo_list(ha, store)
    todos.sync([step()])
    ha.items()[0]["status"] = "completed"
    todos.sync([step()])
    ha.items()[0]["status"] = "needs_action"  # changed your mind
    todos.sync([step()])
    todos.sync([])
    assert ha.items()[0]["status"] == "completed"


def test_same_text_for_two_steps(ha: FakeHomeAssistant, store: Store) -> None:
    todos = todo_list(ha, store)
    first, second = step("2026-AAAAAAAA"), step("2026-BBBBBBBB")
    assert first.summary == second.summary
    todos.sync([first, second])
    assert [i["uid"] for i in ha.items()] == ["uid-1", "uid-2"]
    todos.sync([second])
    assert [i["status"] for i in ha.items()] == ["completed", "needs_action"]
    stored = json.loads(store.get_meta(todo.META_ITEMS) or "{}")
    assert stored["2026-BBBBBBBB/reply"]["uid"] == "uid-2"


def test_your_own_item_with_the_same_text_is_left_alone(
    ha: FakeHomeAssistant, store: Store
) -> None:
    ha.items().append(
        {"summary": step().summary, "uid": "mine", "status": "needs_action", "description": "x"}
    )
    todos = todo_list(ha, store)
    todos.sync([step()])
    todos.sync([])
    assert [(i["uid"], i["status"]) for i in ha.items()] == [
        ("mine", "needs_action"),
        ("uid-1", "completed"),
    ]


def test_list_without_description_or_due_date(ha: FakeHomeAssistant, store: Store) -> None:
    ha.features[ENTITY] = 1 | 2 | 4
    todos = todo_list(ha, store)
    todos.sync([step(due=date(2027, 1, 7))])
    assert ha.items() == [{"summary": step().summary, "uid": "uid-1", "status": "needs_action"}]
    todos.sync([])
    assert ha.items()[0]["status"] == "completed"


def test_no_items_on_a_list_that_cannot_take_them(ha: FakeHomeAssistant, store: Store) -> None:
    ha.add_list("todo.readonly", features=0)
    todos = todo_list(ha, store, "todo.readonly")
    todos.sync([step()])
    assert "add_item" not in ha.services()
    assert "cannot take new items" in (todos.problem or "")


def test_list_created_later(ha: FakeHomeAssistant, store: Store) -> None:
    todos = todo_list(ha, store, "todo.later")
    assert todos.check() is not None
    todos.sync([step()])
    assert ha.services() == []
    ha.add_list("todo.later")
    todos.sync([step()])
    assert len(ha.items("todo.later")) == 1
    assert todos.problem is None


def test_refused_add_is_tried_again(ha: FakeHomeAssistant, store: Store) -> None:
    ha.fail["add_item"] = [500]
    todos = todo_list(ha, store)
    todos.sync([step()])
    assert ha.items() == []
    assert "could not be updated" in (todos.problem or "")
    assert store.get_meta(todo.META_ITEMS) is None
    todos.sync([step()])
    assert len(ha.items()) == 1
    assert todos.problem is None


def test_item_added_but_uid_not_read(ha: FakeHomeAssistant, store: Store) -> None:
    """The app stopped (or the answer got lost) between add_item and get_items."""
    todos = todo_list(ha, store)
    todos.check()
    ha.fail["get_items"] = [500]
    todos.sync([step()])
    stored = json.loads(store.get_meta(todo.META_ITEMS) or "{}")
    assert stored["2026-ABCDEFGH/reply"]["state"] == todo.ADDING
    todo_list(ha, store).sync([step()])  # after a restart
    assert len(ha.items()) == 1
    stored = json.loads(store.get_meta(todo.META_ITEMS) or "{}")
    assert stored["2026-ABCDEFGH/reply"] == {
        "entity": ENTITY,
        "uid": "uid-1",
        "summary": step().summary,
        "description": step().description,
        "state": todo.OPEN,
    }


def test_add_never_arrived_is_tried_again(ha: FakeHomeAssistant, store: Store) -> None:
    store.set_meta(
        todo.META_ITEMS,
        json.dumps(
            {
                "2026-ABCDEFGH/reply": {
                    "entity": ENTITY,
                    "uid": None,
                    "summary": step().summary,
                    "description": step().description,
                    "state": todo.ADDING,
                }
            }
        ),
    )
    todo_list(ha, store).sync([step()])
    assert len(ha.items()) == 1


def test_home_assistant_down_changes_nothing(ha: FakeHomeAssistant, store: Store) -> None:
    todos = todo_list(ha, store)
    todos.sync([step()])
    before = store.get_meta(todo.META_ITEMS)
    ha.down = True
    todos.sync([])
    assert todos.problem is not None
    assert store.get_meta(todo.META_ITEMS) == before
    ha.down = False
    todos.sync([])
    assert ha.items()[0]["status"] == "completed"
    assert todos.problem is None


def test_list_missing_from_the_answer_is_not_a_deletion(
    ha: FakeHomeAssistant, store: Store
) -> None:
    todos = todo_list(ha, store)
    todos.sync([step()])
    ha.no_items.add(ENTITY)  # Home Assistant still starting
    todos.sync([step()])
    assert todos.problem is not None
    ha.no_items.clear()
    todos.sync([])
    assert ha.items()[0]["status"] == "completed"


def test_items_on_the_list_used_before(ha: FakeHomeAssistant, store: Store) -> None:
    ha.add_list("todo.old")
    ha.add_list("todo.gone")
    todo_list(ha, store, "todo.old").sync([step("2026-AAAAAAAA")])
    todo_list(ha, store, "todo.gone").sync([step("2026-AAAAAAAA"), step("2026-BBBBBBBB")])
    del ha.lists["todo.gone"]
    todos = todo_list(ha, store)  # you picked another list
    todos.sync([step("2026-AAAAAAAA"), step("2026-BBBBBBBB")])
    # The item on the old list stays; the one whose list is gone moves to the new list.
    assert [i["description"] for i in ha.items()] == [step("2026-BBBBBBBB").description]
    todos.sync([])
    assert ha.items("todo.old")[0]["status"] == "completed"
    assert ha.items()[0]["status"] == "completed"
    assert store.get_meta(todo.META_ITEMS) is None
    assert todos.problem is None


def test_unreadable_store_entry(ha: FakeHomeAssistant, store: Store) -> None:
    store.set_meta(todo.META_ITEMS, "{not json")
    todo_list(ha, store).sync([step()])
    assert len(ha.items()) == 1


def test_parse_items() -> None:
    response = {
        ENTITY: {
            "items": [
                {"summary": "a", "uid": "1", "status": "completed", "description": "d"},
                {"summary": "b"},
                {"uid": "x"},
                "junk",
            ]
        }
    }
    assert todo.parse_items(response, ENTITY) == [
        todo.Item(uid="1", summary="a", status="completed", description="d"),
        todo.Item(uid=None, summary="b", status="needs_action"),
    ]
    with pytest.raises(ValueError):
        todo.parse_items({}, ENTITY)
    with pytest.raises(ValueError):
        todo.parse_items(None, ENTITY)


def test_todo_api_state_and_response(ha: FakeHomeAssistant) -> None:
    api = TodoApi(token=TOKEN, base_url=ha.url)
    assert api.state("todo.missing") is None
    assert api.state(ENTITY)["attributes"]["supported_features"] == ALL_FEATURES  # type: ignore[index]
    assert api.service_response("todo", "get_items", {"entity_id": ENTITY}) == {
        ENTITY: {"items": []}
    }
    with pytest.raises(OSError):
        TodoApi(token="wrong", base_url=ha.url).state(ENTITY)


@dataclass
class FakeRequest:
    person_id: str = "kind1"
    reference: str = "2026-ABCDEFGH"
    broker_slug: str = "acme"
    broker_name: str = "ACME Adress GmbH"
    kind: str = "erasure"
    status: str = "sent"
    admonition_sent_at: str | None = None
    admonition_deadline: str | None = None


def test_request_steps() -> None:
    today = date(2027, 2, 1)
    requests = [
        FakeRequest(status="sent"),
        FakeRequest(status="reply_received", kind="objection"),
        FakeRequest(status="done", broker_slug="done"),
        FakeRequest(status="action_needed", broker_slug="asks"),
        FakeRequest(status="overdue", broker_slug="late"),
        FakeRequest(
            status="overdue",
            broker_slug="admonished",
            admonition_sent_at="2027-01-20T09:00:00+00:00",
            admonition_deadline="2027-02-03",
        ),
        FakeRequest(
            status="overdue",
            broker_slug="ignored",
            person_id="max",
            kind="access",
            admonition_sent_at="2027-01-10T09:00:00+00:00",
            admonition_deadline="2027-01-24",
        ),
    ]
    steps = todo.request_steps(requests, today)
    assert [(s.key, s.summary) for s in steps] == [
        ("kind1/asks/erasure/reply", "kind1: ACME Adress GmbH \u2013 reply needed (erasure)"),
        (
            "kind1/late/erasure/admonition",
            "kind1: ACME Adress GmbH \u2013 send the admonition (erasure)",
        ),
        (
            "max/ignored/access/complaint",
            "max: ACME Adress GmbH \u2013 consider a complaint (access)",
        ),
    ]
    assert steps[0].description.startswith("Reference 2026-ABCDEFGH.")


def test_request_steps_follow_the_request(ha: FakeHomeAssistant, store: Store) -> None:
    """Overdue, admonition sent and expired, then done: one item at a time."""
    todos = todo_list(ha, store)
    request = FakeRequest(status="overdue")
    todos.sync(todo.request_steps([request], date(2027, 1, 10)))
    request.admonition_sent_at = "2027-01-10T09:00:00+00:00"
    request.admonition_deadline = "2027-01-24"
    todos.sync(todo.request_steps([request], date(2027, 1, 10)))
    todos.sync(todo.request_steps([request], date(2027, 1, 25)))
    request.status = "done"
    todos.sync(todo.request_steps([request], date(2027, 1, 30)))
    assert [(i["summary"].split(" \u2013 ")[1], i["status"]) for i in ha.items()] == [
        ("send the admonition (erasure)", "completed"),
        ("consider a complaint (erasure)", "completed"),
    ]
    assert store.get_meta(todo.META_ITEMS) is None
