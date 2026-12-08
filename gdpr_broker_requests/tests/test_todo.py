"""To-do items through a fake Supervisor Core API proxy (no real Home Assistant)."""

from __future__ import annotations

import json
import logging
import threading
import time
import urllib.parse
from collections.abc import Callable, Iterator
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from broker_requests import __main__ as app_main
from broker_requests import config, replies, todo, web
from broker_requests.directory import Snapshot
from broker_requests.ha import BackgroundCaller, HaBridge
from broker_requests.store import Store
from broker_requests.todo import Step, TodoApi, TodoList, TodoSync
from broker_requests.tracker import Summary, Tracker
from conftest import CHILD, ME, Clock, Rig, broker, options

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
        # service or "states" -> per call: an error status to answer, or None for a normal answer
        self.fail: dict[str, list[int | None]] = {}
        self.fail_after: dict[str, list[int]] = {}  # done, but answered with this status
        self.no_items: set[str] = set()  # get_items answers without these lists
        self.hide_new = 0  # new items show in get_items only after this many calls
        self.rewrite: Callable[[str], str] | None = None  # the list changes the item text
        self.down = False
        self.ws_down = False  # the WebSocket API cannot be reached
        self.ws_urls: list[str] = []
        self.ws_calls: list[dict[str, Any]] = []  # messages sent over the WebSocket API
        self._hidden: dict[str, int] = {}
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

    def summaries(self, entity: str = ENTITY) -> list[str]:
        return [item["summary"] for item in self.lists[entity]]

    def moves(self) -> list[dict[str, Any]]:
        return [m for m in self.ws_calls if m["type"] == "todo/item/move"]

    # the Core WebSocket API --------------------------------------------------------

    def connect(self, url: str, timeout: float | None = None) -> FakeSocket:
        if self.ws_down:
            raise ConnectionRefusedError("WebSocket API not reachable")
        self.ws_urls.append(url)
        return FakeSocket(self)

    def move(self, message: dict[str, Any]) -> dict[str, Any]:
        """``todo/item/move`` as local_todo does it."""
        result: dict[str, Any] = {"id": message["id"], "type": "result"}
        entity = message["entity_id"]
        if not self.features.get(entity, 0) & 8:
            error = {"code": "not_supported", "message": "To-do list does not support reordering"}
            return {**result, "success": False, "error": error}
        items = self.lists[entity]
        uids = [item["uid"] for item in items]
        previous = message.get("previous_uid")
        if message["uid"] not in uids or (previous is not None and previous not in uids):
            return {**result, "success": False, "error": {"code": "not_found", "message": "x"}}
        item = items.pop(uids.index(message["uid"]))
        at = [i["uid"] for i in items].index(previous) + 1 if previous else 0
        items.insert(at, item)
        return {**result, "success": True, "result": None}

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
            if failed := self._failing("states"):
                return failed, {"message": "boom"}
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
        if failed := self._failing(service):
            return failed, {"message": "boom"}
        wants_response = "return_response" in urllib.parse.parse_qs(query, keep_blank_values=True)
        if (service == "get_items") != wants_response:
            return 400, {"message": "return_response does not fit this action"}
        entity = body["entity_id"]
        items = self.lists.get(entity)
        if items is None:
            return 400, {"message": f"Referenced entities {entity} are missing"}
        if service in ("add_item", "update_item"):
            if service == "add_item":
                status, payload = self._add(entity, items, body)
            else:
                status, payload = self._update(items, body)
            after = self.fail_after.get(service)
            if status == 200 and after:
                return after.pop(0), {"message": "Bad gateway"}
            return status, payload
        if service == "get_items":
            statuses = body.get("status") or ["needs_action", "completed"]
            shown = []
            for item in items:
                if self._hidden.get(item["uid"], 0) > 0:
                    self._hidden[item["uid"]] -= 1
                elif item["status"] in statuses:
                    shown.append(dict(item))
            response = {} if entity in self.no_items else {entity: {"items": shown}}
            return 200, {"changed_states": [], "service_response": response}
        return 400, {"message": f"unknown action {service}"}

    def _add(
        self, entity: str, items: list[dict[str, Any]], body: dict[str, Any]
    ) -> tuple[int, Any]:
        for field, flag in (("due_date", 16), ("description", 64)):
            if field in body and not self.features[entity] & flag:
                return 400, {"message": f"Entity does not support setting field: {field}"}
        self._next_uid += 1
        text = self.rewrite(body["item"]) if self.rewrite else body["item"]
        item = {"summary": text, "uid": f"uid-{self._next_uid}", "status": "needs_action"}
        if self.hide_new:
            self._hidden[item["uid"]] = self.hide_new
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

    def _failing(self, name: str) -> int | None:
        statuses = self.fail.get(name)
        return statuses.pop(0) if statuses else None

    @staticmethod
    def _send(handler: BaseHTTPRequestHandler, status: int, payload: Any) -> None:
        raw = json.dumps(payload).encode()
        handler.send_response(status)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(raw)))
        handler.end_headers()
        handler.wfile.write(raw)


class FakeSocket:
    """One connection to the fake's WebSocket API: auth, then commands."""

    def __init__(self, fake: FakeHomeAssistant) -> None:
        self.fake = fake
        self.out: list[dict[str, Any]] = [{"type": "auth_required", "ha_version": "2026.12.0"}]
        self.authed = False

    def recv(self) -> str:
        return json.dumps(self.out.pop(0))

    def send(self, text: str) -> None:
        message = json.loads(text)
        self.fake.ws_calls.append(message)
        if message["type"] == "auth":
            self.authed = message.get("access_token") == TOKEN
            self.out.append({"type": "auth_ok" if self.authed else "auth_invalid"})
            return
        assert self.authed
        self.out.append({"id": 999, "type": "event", "event": {}})  # something else first
        self.out.append(self.fake.move(message))

    def close(self) -> None:
        self.fake.ws_calls.append({"type": "closed"})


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
    return TodoList(TodoApi(token=TOKEN, base_url=ha.url, connect=ha.connect), store, entity)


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
    assert "add_item" not in ha.services()
    ha.add_list("todo.later")
    todos.sync([step()])
    assert len(ha.items("todo.later")) == 1
    assert todos.problem is None


def test_refused_add_is_tried_again(ha: FakeHomeAssistant, store: Store) -> None:
    ha.fail["add_item"] = [400]
    todos = todo_list(ha, store)
    todos.sync([step()])
    assert ha.items() == []
    assert "could not be updated" in (todos.problem or "")
    assert store.get_meta(todo.META_ITEMS) is None
    todos.sync([step()])
    assert len(ha.items()) == 1
    assert todos.problem is None


def test_server_error_after_the_add_adds_nothing_twice(ha: FakeHomeAssistant, store: Store) -> None:
    """Home Assistant restarting during the call: the item is there, the answer a 502."""
    ha.fail_after["add_item"] = [502]
    todos = todo_list(ha, store)
    todos.sync([step()])
    assert todos.problem is not None
    todos.sync([step()])
    todos.sync([step()])
    assert len(ha.items()) == 1
    assert ha.services().count("add_item") == 1
    assert todos.problem is None


def test_server_error_without_the_add_is_tried_again_later(
    ha: FakeHomeAssistant, store: Store
) -> None:
    ha.fail["add_item"] = [500]
    todos = todo_list(ha, store)
    for _ in range(todo.ADD_MISSES):
        todos.sync([step()])
        assert ha.items() == []
    todos.sync([step()])
    assert len(ha.items()) == 1
    assert ha.services().count("add_item") == 2


def test_item_added_but_uid_not_read(ha: FakeHomeAssistant, store: Store) -> None:
    """The app stopped (or the answer got lost) between add_item and get_items."""
    todos = todo_list(ha, store)
    todos.check()
    ha.fail["get_items"] = [None, 500]  # the list before the add, then the one after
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
    todos = todo_list(ha, store)
    for _ in range(todo.ADD_MISSES - 1):
        todos.sync([step()])
    assert ha.items() == []  # it may still show up
    todos.sync([step()])
    assert len(ha.items()) == 1


def test_a_list_that_shows_new_items_late(ha: FakeHomeAssistant, store: Store) -> None:
    ha.hide_new = 2
    todos = todo_list(ha, store)
    todos.sync([step()])
    todos.sync([step()])
    todos.sync([step()])
    assert len(ha.items()) == 1
    stored = json.loads(store.get_meta(todo.META_ITEMS) or "{}")
    assert stored["2026-ABCDEFGH/reply"]["uid"] == "uid-1"


def test_a_list_that_changes_the_text(ha: FakeHomeAssistant, store: Store) -> None:
    ha.rewrite = str.upper
    ha.items().append({"summary": "MINE", "uid": "mine", "status": "needs_action"})
    todos = todo_list(ha, store)
    todos.sync([step()])
    todos.sync([step()])
    todos.sync([step()])
    assert [i["uid"] for i in ha.items()] == ["mine", "uid-1"]
    todos.sync([])
    assert [(i["uid"], i["status"]) for i in ha.items()] == [
        ("mine", "needs_action"),
        ("uid-1", "completed"),
    ]


def test_an_item_that_cannot_be_ticked_off_blocks_nothing(
    ha: FakeHomeAssistant, store: Store
) -> None:
    todos = todo_list(ha, store)
    todos.sync([step("2026-AAAAAAAA")])
    ha.fail["update_item"] = [400]
    todos.sync([step("2026-BBBBBBBB")])
    assert [i["status"] for i in ha.items()] == ["needs_action", "needs_action"]
    stored = json.loads(store.get_meta(todo.META_ITEMS) or "{}")
    assert list(stored) == ["2026-BBBBBBBB/reply"]
    assert todos.problem is None


def test_starting_home_assistant_loses_nothing(ha: FakeHomeAssistant, store: Store) -> None:
    ha.add_list("todo.old")
    todo_list(ha, store, "todo.old").sync([step()])
    before = store.get_meta(todo.META_ITEMS)
    del ha.lists["todo.old"]  # not loaded yet
    ha.no_items.add(ENTITY)
    todos = todo_list(ha, store)
    todos.sync([step()])
    assert store.get_meta(todo.META_ITEMS) == before
    assert todos.problem is not None


def test_an_unavailable_old_list_is_asked_once_per_run(ha: FakeHomeAssistant, store: Store) -> None:
    ha.add_list("todo.old")
    todo_list(ha, store, "todo.old").sync([step("2026-AAAAAAAA"), step("2026-BBBBBBBB")])
    ha.no_items.add("todo.old")
    todos = todo_list(ha, store)
    ha.calls.clear()
    todos.sync([step("2026-AAAAAAAA"), step("2026-BBBBBBBB"), step("2026-CCCCCCCC")])
    old = [b for m, path, b in ha.calls if b.get("entity_id") == "todo.old" or "todo.old" in path]
    assert len(old) == 2  # one get_items, one state
    assert len(ha.items()) == 1  # the new step still goes on the list in use
    assert todos.problem is None


def test_warning_goes_without_steps(ha: FakeHomeAssistant, store: Store) -> None:
    todos = todo_list(ha, store, "todo.later")
    assert todos.check() is not None
    ha.add_list("todo.later")
    todos.sync([])
    assert todos.problem is None


def test_stored_entry_without_state_is_skipped(ha: FakeHomeAssistant, store: Store) -> None:
    store.set_meta(
        todo.META_ITEMS,
        json.dumps({"x": {"entity": ENTITY, "summary": "a", "uid": "u"}}),
    )
    todos = todo_list(ha, store)
    todos.sync([step()])
    assert len(ha.items()) == 1
    assert todos.problem is None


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


# steps from the tracker ---------------------------------------------------------------

ACME = broker("acme", packs=("address-brokers",))
LETTERS = broker(
    "letters",
    email=None,
    name="Brief GmbH",
    packs=("address-brokers",),
    postal_address="Postfach 1, 12345 Musterstadt",
)


@pytest.fixture
def two(snapshot: Snapshot, clock: Clock) -> Rig:
    cfg = config.from_mapping(options(persons=[ME, CHILD], todo_entity=ENTITY))
    return Rig(snapshot, cfg, clock, brokers=[ACME, LETTERS])


def keys(rig: Rig) -> list[str]:
    return sorted(s.key for s in todo.tracker_steps(rig.tracker))


def reference(rig: Rig, person: str, kind: str, slug: str = "acme") -> str:
    request = rig.store.latest(slug, kind, person)
    assert request is not None
    return request.reference


def test_letters_by_post_are_steps(two: Rig) -> None:
    assert keys(two) == [
        "kind1/letters/erasure/letter",
        "kind1/letters/objection/letter",
        "max/letters/erasure/letter",
        "max/letters/objection/letter",
    ]
    two.tracker.mark_posted("max", "letters", "erasure", two.clock.today())
    assert "max/letters/erasure/letter" not in keys(two)
    two.tracker.pause("letters", "kind1")
    assert keys(two) == ["max/letters/objection/letter"]


def test_request_steps_follow_the_requests(two: Rig) -> None:
    two.tracker.pause("letters")
    assert two.tracker.send_due() == 4
    assert keys(two) == []  # all wait for the company
    two.tracker.set_status(reference(two, "max", "erasure"), "action_needed", "ID document")
    two.store.update(
        two.store.latest("acme", "objection", "kind1").id,  # type: ignore[union-attr]
        two.clock(),
        status="action_needed",
        status_note=replies.POST_NOTE,
    )
    assert keys(two) == ["kind1/acme/objection/post", "max/acme/erasure/reply"]
    # the deadline passes: the two waiting requests need an admonition
    two.clock.set_day(two.clock.today() + timedelta(days=40))
    two.tracker.check_deadlines()
    assert keys(two) == [
        "kind1/acme/erasure/admonition",
        "kind1/acme/objection/post",
        "max/acme/erasure/reply",
        "max/acme/objection/admonition",
    ]
    two.tracker.send_admonition(reference(two, "kind1", "erasure"))
    assert "kind1/acme/erasure/admonition" not in keys(two)
    two.clock.advance(days=15)
    two.tracker.check_deadlines()
    assert "kind1/acme/erasure/complaint" in keys(two)
    two.tracker.set_status(reference(two, "kind1", "erasure"), "done")
    assert "kind1/acme/erasure/complaint" not in keys(two)
    # a paused company needs nothing from you
    two.tracker.pause("acme", "kind1")
    assert keys(two) == ["max/acme/erasure/reply", "max/acme/objection/admonition"]


def test_steps_name_the_person_by_id_only(two: Rig) -> None:
    two.tracker.pause("letters")
    two.tracker.send_due()
    for person in ("max", "kind1"):
        two.tracker.set_status(reference(two, person, "erasure"), "action_needed")
    steps = todo.tracker_steps(two.tracker)
    assert [s.summary for s in steps] == [
        "max: ACME Adress GmbH \u2013 reply needed (erasure)",
        "kind1: ACME Adress GmbH \u2013 reply needed (erasure)",
    ]
    for step in steps:
        text = step.summary + step.description
        assert "Mustermann" not in text and "Musterstra" not in text
        assert step.description.startswith("Reference 2026-")


def test_no_steps_for_a_person_removed_from_the_options(two: Rig) -> None:
    two.tracker.pause("letters")
    two.tracker.send_due()
    two.tracker.set_status(reference(two, "kind1", "erasure"), "action_needed")
    assert keys(two) == ["kind1/acme/erasure/reply"]
    only_me = Tracker(
        config.from_mapping(options()), two.store, [ACME], {}, local_today=two.clock.today
    )
    assert todo.tracker_steps(only_me) == []


def test_a_post_asked_before_counts_until_posted(two: Rig) -> None:
    two.tracker.pause("letters")
    two.tracker.send_due()
    request = two.store.latest("acme", "erasure", "max")
    assert request is not None
    two.store.update(request.id, two.clock(), status="action_needed", post_asked=1)
    assert keys(two) == ["max/acme/erasure/post"]
    two.tracker.mark_request_posted(request.reference, two.clock.today())
    assert keys(two) == []
    two.tracker.set_status(request.reference, "action_needed", "ID document")
    assert keys(two) == ["max/acme/erasure/reply"]  # asked again after the letter


# running it in the app --------------------------------------------------------------


class InlineCaller:
    def __init__(self) -> None:
        self.labels: list[str] = []

    def submit(self, label: str, call: Callable[[], None]) -> None:
        self.labels.append(label)
        call()


def test_todo_sync_keeps_the_list_in_step(two: Rig, ha: FakeHomeAssistant) -> None:
    two.tracker.pause("letters")
    caller = InlineCaller()
    sync = TodoSync(todo_list(ha, two.store), lambda: todo.tracker_steps(two.tracker), caller)
    sync.start()
    assert caller.labels == ["to-do list check", "to-do list"]
    two.tracker.send_due()
    two.tracker.set_status(reference(two, "max", "erasure"), "action_needed")
    sync.wake()
    assert [(i["summary"], i["status"]) for i in ha.items()] == [
        ("max: ACME Adress GmbH \u2013 reply needed (erasure)", "needs_action")
    ]
    two.tracker.set_status(reference(two, "max", "erasure"), "reply_received")
    sync.wake()
    assert ha.items()[0]["status"] == "completed"


def test_todo_sync_folds_runs_together(store: Store, ha: FakeHomeAssistant) -> None:
    queued: list[Callable[[], None]] = []

    class LaterCaller:
        def submit(self, label: str, call: Callable[[], None]) -> None:
            queued.append(call)

    runs: list[int] = []

    def steps() -> list[Step]:
        runs.append(1)
        return []

    sync = TodoSync(todo_list(ha, store), steps, LaterCaller())
    sync.wake()
    sync.wake()
    assert len(queued) == 1
    queued.pop()()
    sync.wake()  # after the run started: one more
    assert len(queued) == 1 and runs == [1]


def test_dry_run_checks_the_list_but_adds_nothing(store: Store, ha: FakeHomeAssistant) -> None:
    caller = InlineCaller()
    sync = TodoSync(todo_list(ha, store, "todo.later"), lambda: [step()], caller, active=False)
    sync.start()
    assert sync.problems() == ["The to-do list todo.later does not exist in Home Assistant."]
    ha.add_list("todo.later")
    sync.wake()  # checks again while there is a problem
    assert sync.problems() == []
    calls = len(ha.calls)
    sync.wake()
    assert len(ha.calls) == calls
    assert ha.items("todo.later") == []
    assert "add_item" not in ha.services()


def test_bridge_tells_listeners_about_changes() -> None:
    bridge = HaBridge(lambda _person=None: Summary(), "send", core=None, caller=None)
    calls: list[int] = []
    bridge.add_listener(lambda: calls.append(1))
    bridge.changed()
    assert calls == [1]


def test_option_todo_entity() -> None:
    assert config.from_mapping(options()).todo_entity is None
    assert config.from_mapping(options(todo_entity=" ")).todo_entity is None
    assert config.from_mapping(options(todo_entity=ENTITY)).todo_entity == ENTITY
    with pytest.raises(config.ConfigError, match="todo_entity"):
        config.from_mapping(options(todo_entity="light.kitchen"))


def test_main_sets_up_the_list(
    two: Rig, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SUPERVISOR_TOKEN", raising=False)
    caller = InlineCaller()
    plain = config.from_mapping(options())
    assert app_main.todo_sync(plain, two.store, two.tracker, caller) is None
    with caplog.at_level(logging.INFO):
        assert app_main.todo_sync(two.cfg, two.store, two.tracker, None) is None
    assert "no to-do items" in caplog.text
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    sync = app_main.todo_sync(two.cfg, two.store, two.tracker, caller)
    assert sync is not None and sync.todos.entity_id == ENTITY
    dry = config.from_mapping(options(mode="dry_run", todo_entity=ENTITY))
    dry_sync = app_main.todo_sync(dry, two.store, two.tracker, caller)
    assert dry_sync is not None
    dry_sync.wake()  # no problem known: no call
    assert caller.labels == ["to-do list"]


def test_page_shows_the_list_problem(two: Rig, snapshot: Snapshot, ha: FakeHomeAssistant) -> None:
    sync = TodoSync(
        todo_list(ha, two.store, "todo.later"), lambda: [], InlineCaller(), active=False
    )
    app = web.App(
        tracker=two.tracker,
        snapshot=lambda: snapshot,
        update_directory=list,
        problems=sync.problems,
    )
    assert "todo.later" not in web.render_index(app, "")
    sync.start()
    assert "The to-do list todo.later does not exist" in web.render_index(app, "")
    ha.add_list("todo.later")
    sync.wake()
    assert "todo.later" not in web.render_index(app, "")


def test_background_caller_runs_a_wake_during_a_run(store: Store, ha: FakeHomeAssistant) -> None:
    running, release = threading.Event(), threading.Event()
    runs: list[int] = []

    def steps() -> list[Step]:
        runs.append(1)
        if len(runs) == 1:
            running.set()
            release.wait(5)
        return []

    caller = BackgroundCaller()
    caller.start()
    sync = TodoSync(todo_list(ha, store), steps, caller)
    sync.wake()
    assert running.wait(5)
    sync.wake()  # during the run: one more after it
    sync.wake()
    release.set()
    caller.stop()
    caller.join(5)
    assert runs == [1, 1]


def test_stop_waits_for_the_running_call() -> None:
    done: list[int] = []
    caller = BackgroundCaller()
    caller.start()

    def slow() -> None:
        time.sleep(0.2)
        done.append(1)

    caller.submit("slow", slow)
    caller.stop()
    caller.join(5)
    assert done == [1]


# alphabetical order ---------------------------------------------------------------


def company_step(company: str, person: str = "max") -> Step:
    return Step(key=f"{person}/{company}/erasure/reply", summary=todo.summary(person, company, "x"))


def own_item(uid: str, summary: str, status: str = "needs_action") -> dict[str, Any]:
    return {"summary": summary, "uid": uid, "status": status}


def test_new_items_are_added_in_alphabetical_order(ha: FakeHomeAssistant, store: Store) -> None:
    todo_list(ha, store).sync(
        [company_step("Zeta GmbH"), company_step("Ärzte GmbH"), company_step("acme GmbH")]
    )
    assert ha.summaries() == [
        "max: acme GmbH \u2013 x",
        "max: Ärzte GmbH \u2013 x",
        "max: Zeta GmbH \u2013 x",
    ]
    assert ha.ws_urls == []  # in order already: no WebSocket at all


def test_the_whole_list_is_sorted_and_your_items_stay(ha: FakeHomeAssistant, store: Store) -> None:
    todos = todo_list(ha, store)
    steps = [company_step("Zeta GmbH"), company_step("Ärzte GmbH")]
    todos.sync(steps)
    ha.items().insert(0, own_item("own-1", "Milch kaufen"))
    ha.items().insert(2, own_item("own-2", "Arzttermin"))
    ha.items().append(own_item("own-3", "Altpapier", "completed"))
    steps += [company_step("Beta AG"), company_step("acme GmbH", "kind1")]
    todos.sync(steps)
    assert ha.summaries() == [
        "Milch kaufen",
        "kind1: acme GmbH \u2013 x",
        "Arzttermin",
        "max: Ärzte GmbH \u2013 x",
        "Altpapier",  # ticked off, in another section of the list: stays where it is
        "max: Beta AG \u2013 x",
        "max: Zeta GmbH \u2013 x",
    ]
    assert not {m["uid"] for m in ha.moves()} & {"own-1", "own-2", "own-3"}
    assert ha.ws_urls[-1].endswith("/core/websocket")
    moves = len(ha.moves())
    todos.sync(steps)  # sorted: nothing to move
    assert len(ha.moves()) == moves


def test_company_first_then_person(ha: FakeHomeAssistant, store: Store) -> None:
    todos = todo_list(ha, store)
    todos.sync([company_step("Beta AG", "kind1")])
    todos.sync([company_step("Beta AG", "kind1"), company_step("Acme GmbH", "max")])
    todos.sync(
        [
            company_step("Beta AG", "kind1"),
            company_step("Acme GmbH", "max"),
            company_step("Acme GmbH", "kind1"),
        ]
    )
    assert ha.summaries() == [
        "kind1: Acme GmbH \u2013 x",
        "max: Acme GmbH \u2013 x",
        "kind1: Beta AG \u2013 x",
    ]


def test_a_failed_sort_still_adds_the_items(
    ha: FakeHomeAssistant, store: Store, caplog: pytest.LogCaptureFixture
) -> None:
    todos = todo_list(ha, store)
    todos.sync([company_step("Zeta GmbH")])
    ha.ws_down = True
    steps = [company_step("Zeta GmbH"), company_step("Acme GmbH")]
    with caplog.at_level(logging.INFO, logger="broker_requests.todo"):
        todos.sync(steps)
        todos.sync(steps)  # logged once
        assert ha.summaries() == ["max: Zeta GmbH \u2013 x", "max: Acme GmbH \u2013 x"]
        assert todos.problem is None
        warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert warnings == [
            f"The to-do list {ENTITY} could not be sorted: WebSocket API not reachable"
        ]
        ha.ws_down = False
        todos.sync(steps)
    assert ha.summaries() == ["max: Acme GmbH \u2013 x", "max: Zeta GmbH \u2013 x"]
    assert f"The to-do list {ENTITY} can be sorted again" in caplog.messages


def test_a_list_that_cannot_move_items_is_left_as_it_is(
    ha: FakeHomeAssistant, store: Store
) -> None:
    ha.features[ENTITY] = 1 | 4
    todos = todo_list(ha, store)
    todos.sync([company_step("Zeta GmbH")])
    todos.sync([company_step("Zeta GmbH"), company_step("Acme GmbH")])
    assert ha.summaries() == ["max: Zeta GmbH \u2013 x", "max: Acme GmbH \u2013 x"]
    assert ha.ws_urls == []


def test_move_items_over_the_websocket_api(ha: FakeHomeAssistant) -> None:
    ha.items().extend([own_item("a", "A"), own_item("b", "B"), own_item("c", "C")])
    api = TodoApi(token=TOKEN, base_url="http://supervisor", connect=ha.connect)
    api.move_items(ENTITY, [("c", None), ("a", "b")])
    assert ha.ws_urls == ["ws://supervisor/core/websocket"]
    assert ha.ws_calls == [
        {"type": "auth", "access_token": TOKEN},
        {"id": 1, "type": "todo/item/move", "entity_id": ENTITY, "uid": "c"},
        {"id": 2, "type": "todo/item/move", "entity_id": ENTITY, "uid": "a", "previous_uid": "b"},
        {"type": "closed"},
    ]
    assert [i["uid"] for i in ha.items()] == ["c", "b", "a"]
    api.move_items(ENTITY, [])  # nothing to move: no connection
    assert len(ha.ws_urls) == 1
    with pytest.raises(ValueError, match="refused"):
        api.move_items(ENTITY, [("missing", None)])
    assert ha.ws_calls[-1] == {"type": "closed"}
    secure = TodoApi(token=TOKEN, base_url="https://ha.example:8123", connect=ha.connect)
    secure.move_items(ENTITY, [("a", None)])
    assert ha.ws_urls[-1] == "wss://ha.example:8123/core/websocket"
    wrong = TodoApi(token="wrong", base_url="http://supervisor", connect=ha.connect)
    with pytest.raises(ValueError, match="auth_invalid"):
        wrong.move_items(ENTITY, [("a", None)])
    assert ha.ws_calls[-1] == {"type": "closed"}


def test_sort_moves() -> None:
    def item(uid: str | None, summary: str, status: str = "needs_action") -> todo.Item:
        return todo.Item(uid=uid, summary=summary, status=status)

    ours = {"1", "2", "3"}
    in_order = [item("1", "max: A"), item("x", "mine"), item("2", "max: B")]
    assert todo.sort_moves(in_order, ours) == []
    mixed = [item("2", "max: B"), item("x", "mine"), item("1", "max: a")]
    assert todo.sort_moves(mixed, ours) == [("1", None), ("2", "x")]
    ticked = [item("2", "max: B", "completed"), item("1", "max: A")]
    assert todo.sort_moves(ticked, ours) == []  # ticked-off items stay where they are
    assert todo.sort_moves([item(None, "no uid"), *mixed], ours) == []
    assert todo.sort_moves([*mixed, item("2", "yours, same uid")], ours) == []
    assert todo.item_key("max: Ärzte GmbH \u2013 x") < todo.item_key("kind1: Beta AG \u2013 x")
