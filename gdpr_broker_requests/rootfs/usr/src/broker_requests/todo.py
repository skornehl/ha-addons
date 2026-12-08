"""Manual steps as items on a Home Assistant to-do list.

When a request needs you (answer a company's question, send an admonition,
think about a complaint, post a letter), an item goes on the to-do list you
picked, and it is ticked off when the step is resolved. Items carry the
person's short id, the company and the step: never names or addresses.

Which item belongs to which step is kept in /data, so a restart does not add
an item twice. An item you delete is not added again for the same step, and
one you tick off stays ticked. When the step comes back later (a company asks
again after you answered), it gets a new item.

The calls go through the Supervisor's Core API proxy (``homeassistant_api``).
The app keeps its open items in alphabetical order (company, then person) on
the places they hold on the list; the REST API cannot move items, so that goes
through the Core WebSocket API (``ws://supervisor/core/websocket``, ``todo/item/move``)
with the same Supervisor token. Items you added yourself are never moved.
"""

from __future__ import annotations

import http.client
import json
import logging
import re
import threading
import urllib.error
from collections.abc import Callable, Iterable, Mapping, Sequence, Set
from dataclasses import dataclass
from datetime import date
from http import HTTPStatus
from typing import Any, Protocol

import websocket

from . import replies, webforms
from .config import PERSON_ID_RE
from .directory import name_key
from .ha import SUPERVISOR_URL, Caller, SupervisorApi
from .store import Request
from .tracker import Planned, Tracker

_LOGGER = logging.getLogger(__name__)

ENTITY_PATTERN = re.compile(r"^todo\.[a-z0-9_]+$")
META_ITEMS = "todo_items"
MAX_SUMMARY = 255
ADD_MISSES = 3  # runs an added item may stay out of sight before it is added again
DASH = "\u2013"  # en dash between company and step

# TodoListEntityFeature (homeassistant/components/todo/const.py)
FEATURE_CREATE = 1
FEATURE_UPDATE = 4
FEATURE_MOVE = 8
FEATURE_DUE_DATE = 16
FEATURE_DESCRIPTION = 64

NEEDS_ACTION = "needs_action"
COMPLETED = "completed"

# Steps a request can need from you.
STEP_REPLY = "reply"  # the company asked something
STEP_POST = "post"  # the company asked for a letter, or the mail bounced
STEP_ADMONITION = "admonition"  # the deadline passed
STEP_COMPLAINT = "complaint"  # the admonition's deadline passed too
STEP_LETTER = "letter"  # a request due by post (letters only, or posted last time)
STEP_FORM = "form"  # the company asked for its web form
STEP_PROFILE = "profile"  # check whether the company has a profile (profiles.CHECKS)
PROFILE_KIND = "profile"  # the kind part of its key: it is for every request kind
STEP_TEXTS = {
    STEP_REPLY: "reply needed",
    STEP_POST: "send the request by post",
    STEP_ADMONITION: "send the admonition",
    STEP_COMPLAINT: "consider a complaint",
    STEP_LETTER: "send the request by post",
    STEP_FORM: "fill in the web form",
    STEP_PROFILE: "check whether it has a profile",
}
PAGE_HINT = "Details and drafts on the GDPR requests page in Home Assistant."
FORM_HINT = (
    "The company's form: {url}\nThe values to copy are on the GDPR requests page in Home "
    "Assistant; mark the request as submitted there."
)
PROFILE_HINT = (
    "Nothing goes to the company until you checked it. The search link and the buttons "
    '"Profile found" and "No profile" are on the GDPR requests page in Home Assistant.'
)
LETTER_HINT = (
    "Print the letter on the GDPR requests page in Home Assistant and mark it as posted there."
)

# What the app knows about an item it added.
ADDING = "adding"  # add_item was called, the item's uid is not known yet
OPEN = "open"  # on the list, not ticked off
TICKED = "ticked"  # you ticked it off while the step is still open
DELETED = "deleted"  # you deleted it while the step is still open
STATES = (ADDING, OPEN, TICKED, DELETED)

# Home Assistant away, restarting or answering garbage: nothing changes, next run again.
ERRORS = (OSError, ValueError, http.client.HTTPException)
# Sorting the list failed: the items are there all the same, the next run tries again.
SORT_ERRORS = (*ERRORS, websocket.WebSocketException)
WEBSOCKET_TIMEOUT = 10  # seconds per answer
WEBSOCKET_SKIP = 20  # other messages read while waiting for one answer
# "<person id>: " at the start of an item (see ``summary``)
_PERSON_PREFIX = re.compile(rf"^({PERSON_ID_RE.pattern.strip('^$')}): (.*)$", re.DOTALL)


class CoreApi(Protocol):
    def call_service(self, domain: str, service: str, data: Mapping[str, Any]) -> None: ...

    def service_response(self, domain: str, service: str, data: Mapping[str, Any]) -> Any: ...

    def state(self, entity_id: str) -> Mapping[str, Any] | None: ...

    def move_items(self, entity_id: str, moves: Sequence[tuple[str, str | None]]) -> None: ...


class Meta(Protocol):
    def get_meta(self, key: str) -> str | None: ...

    def set_meta(self, key: str, value: str | None) -> None: ...


class TodoApi(SupervisorApi):
    """The Core API calls the to-do list needs, through the Supervisor proxy."""

    def __init__(
        self,
        token: str | None = None,
        base_url: str = SUPERVISOR_URL,
        connect: Callable[..., Any] | None = None,
    ) -> None:
        super().__init__(token, base_url)
        self._connect = connect or websocket.create_connection

    def move_items(self, entity_id: str, moves: Sequence[tuple[str, str | None]]) -> None:
        """Move items with ``todo/item/move`` over the Core WebSocket API.

        Each ``(uid, previous_uid)`` puts the item right after ``previous_uid``, or
        first for None. One connection for all moves; any failure raises.
        """
        if not moves:
            return
        url = "ws" + self._base.removeprefix("http") + "/core/websocket"
        ws = self._connect(url, timeout=WEBSOCKET_TIMEOUT)
        try:
            _expect(ws, "auth_required")
            ws.send(json.dumps({"type": "auth", "access_token": self._token}))
            _expect(ws, "auth_ok")
            for number, (uid, previous) in enumerate(moves, start=1):
                command: dict[str, Any] = {
                    "id": number,
                    "type": "todo/item/move",
                    "entity_id": entity_id,
                    "uid": uid,
                }
                if previous is not None:
                    command["previous_uid"] = previous
                ws.send(json.dumps(command))
                answer = _answer(ws, number)
                if not answer.get("success"):
                    error = answer.get("error")
                    reason = error.get("message") if isinstance(error, Mapping) else None
                    raise ValueError(f"todo/item/move was refused: {reason or answer}")
        finally:
            ws.close()

    def service_response(self, domain: str, service: str, data: Mapping[str, Any]) -> Any:
        """Call an action that answers with data (``?return_response``)."""
        result = self._request(
            "POST", f"/core/api/services/{domain}/{service}?return_response", dict(data)
        )
        if not isinstance(result, Mapping) or "service_response" not in result:
            raise ValueError(f"{domain}.{service} answered without a service_response")
        return result["service_response"]

    def state(self, entity_id: str) -> Mapping[str, Any] | None:
        """The entity's state object, or None if Home Assistant does not know it."""
        try:
            result = self._request("GET", f"/core/api/states/{entity_id}")
        except urllib.error.HTTPError as err:
            if err.code == HTTPStatus.NOT_FOUND:
                return None
            raise
        if not isinstance(result, Mapping):
            raise ValueError(f"unexpected state answer for {entity_id}")
        return result


@dataclass(frozen=True)
class Step:
    """A manual step that belongs on the list as long as it is wanted."""

    key: str  # stable per step, e.g. "<person id>/<slug>/<kind>/reply"
    summary: str
    description: str = ""
    due: date | None = None


@dataclass(frozen=True)
class Item:
    uid: str | None
    summary: str
    status: str
    description: str | None = None


def summary(person_id: str, company: str, step: str) -> str:
    """Item text "<person id>: <company> \u2013 <step>" on one line."""
    text = f"{company} {DASH} {step}"
    if person_id:
        text = f"{person_id}: {text}"
    return " ".join(text.split())[:MAX_SUMMARY]


def step_key(person_id: str, slug: str, kind: str, step: str) -> str:
    """One step per person, company and request kind: "<person>/<slug>/<kind>/<step>"."""
    return f"{person_id}/{slug}/{kind}/{step}"


def tracker_steps(tracker: Tracker) -> list[Step]:
    """Everything the requests need from you now.

    Nothing for a paused company (its items are ticked off and come back when
    you resume it), nothing for a person no longer in the options, nothing
    for a form the app sends itself (submit_web_forms) until it could not, and
    only the profile check for a request that waits for it (profile_first).
    """
    # No tracker.lock: the store reads are atomic, and a send holds the lock for a
    # while, which would hold up the events behind this run.
    cfg = tracker.cfg
    today = tracker.today()
    requests = [
        r
        for r in tracker.store.open()
        if cfg.person(r.person_id) is not None
        and not tracker.request_paused(r)
        and tracker.form_by_app(r) is None
        and tracker.profile_first(r) is None  # its only item: the profile check
    ]
    due_by_post = tracker.post_due()  # without paused companies
    return [
        *request_steps(requests, today),
        *letter_steps(due_by_post),
        *profile_steps(tracker),
    ]


def profile_steps(tracker: Tracker) -> list[Step]:
    """Profile checks that wait for you: no search key, a represented person, or the
    search failed. Without names: the search link is only on the page."""
    steps = []
    for person, check in tracker.profile_needed():
        if tracker.profile_by_search(person):
            continue
        broker = tracker.brokers.get(check.slug)
        company = broker.name if broker is not None else check.company
        steps.append(
            Step(
                key=step_key(person.key, check.slug, PROFILE_KIND, STEP_PROFILE),
                summary=summary(person.key, company, STEP_TEXTS[STEP_PROFILE]),
                description=PROFILE_HINT,
            )
        )
    return steps


def request_steps(requests: Iterable[Request], today: date) -> list[Step]:
    """The steps open requests need from you.

    A company asked something: reply, or send the request by post if it asked
    for a letter or the mail bounced. Deadline passed: send the admonition.
    The admonition's deadline passed too: think about a complaint (its draft is
    on the page). Other requests wait for the company.
    """
    steps = []
    for request in requests:
        step = request_step(request, today)
        if step is None:
            continue
        steps.append(
            Step(
                key=step_key(request.person_id, request.broker_slug, request.kind, step),
                summary=summary(
                    request.person_id, request.broker_name, f"{STEP_TEXTS[step]} ({request.kind})"
                ),
                description=f"Reference {request.reference}. {_hint(request, step)}",
            )
        )
    return steps


def _hint(request: Request, step: str) -> str:
    form = webforms.asks_for_form(request) if step == STEP_FORM else None
    return FORM_HINT.format(url=form.url) if form is not None else PAGE_HINT


def request_step(request: Request, today: date) -> str | None:
    if webforms.asks_for_form(request) is not None:
        return STEP_FORM
    if request.status == "action_needed":
        by_post = request.status_note in (replies.POST_NOTE, replies.BOUNCE_NOTE) or (
            request.post_asked and not request.posted_on
        )
        return STEP_POST if by_post else STEP_REPLY
    if request.status != "overdue":
        return None
    if not request.admonition_sent_at:
        return STEP_ADMONITION
    deadline = request.admonition_deadline_date
    if deadline is not None and deadline < today:
        return STEP_COMPLAINT
    return None


def letter_steps(due_by_post: Iterable[Planned]) -> list[Step]:
    """Requests due by post: print them and mark them as posted on the page."""
    return [
        Step(
            key=step_key(p.person.key, p.broker.slug, p.kind, STEP_LETTER),
            summary=summary(p.person.key, p.broker.name, f"{STEP_TEXTS[STEP_LETTER]} ({p.kind})"),
            description=LETTER_HINT,
        )
        for p in due_by_post
    ]


def parse_items(response: Any, entity_id: str) -> list[Item]:
    """Items of one list from a ``todo.get_items`` service response.

    A response without the list (Home Assistant still starting, the list
    removed) raises: it must not look like a list whose items were deleted.
    """
    if not isinstance(response, Mapping):
        raise ValueError("todo.get_items answered without data")
    entry = response.get(entity_id)
    if not isinstance(entry, Mapping) or not isinstance(entry.get("items"), list):
        raise ValueError(f"todo.get_items returned no items for {entity_id}")
    items = []
    for raw in entry["items"]:
        if not isinstance(raw, Mapping) or not isinstance(raw.get("summary"), str):
            continue
        uid = raw.get("uid")
        description = raw.get("description")
        items.append(
            Item(
                uid=str(uid) if uid else None,
                summary=raw["summary"],
                status=str(raw.get("status") or NEEDS_ACTION),
                description=description if isinstance(description, str) else None,
            )
        )
    return items


class TodoList:
    """Keeps the wanted steps on one Home Assistant to-do list."""

    def __init__(self, api: CoreApi, meta: Meta, entity_id: str) -> None:
        if not ENTITY_PATTERN.fullmatch(entity_id):
            raise ValueError(f"not a to-do entity: {entity_id!r}")
        self.entity_id = entity_id
        self._api = api
        self._meta = meta
        self._lock = threading.RLock()
        self._features: int | None = None
        self._check_problem: str | None = None
        self._sync_problem: str | None = None
        self._logged: str | None = None
        self._sort_logged: str | None = None

    @property
    def problem(self) -> str | None:
        """Why items cannot be added or ticked off right now, for the status page."""
        return self._check_problem or self._sync_problem

    # start-up check ---------------------------------------------------------------

    def check(self) -> str | None:
        """Whether the list exists and takes new items. Returns the problem, if any."""
        with self._lock:
            self._features = None
            try:
                problem = self._state_problem(self._api.state(self.entity_id))
            except ERRORS as err:
                problem = f"Home Assistant did not answer about {self.entity_id}: {err}"
            self._check_problem = problem
            self._log(self.problem)
            return problem

    def _state_problem(self, state: Mapping[str, Any] | None) -> str | None:
        if state is None:
            return f"The to-do list {self.entity_id} does not exist in Home Assistant."
        if state.get("state") == "unavailable":
            return f"The to-do list {self.entity_id} is unavailable."
        attributes = state.get("attributes")
        raw = attributes.get("supported_features") if isinstance(attributes, Mapping) else None
        features = raw if isinstance(raw, int) else 0
        if not features & FEATURE_CREATE or not features & FEATURE_UPDATE:
            return f"The to-do list {self.entity_id} cannot take new items or tick them off."
        self._features = features
        return None

    # keeping the list in step -----------------------------------------------------

    def sync(self, steps: Iterable[Step]) -> None:
        """Add an item for each new step, tick off the items of resolved steps.

        Errors leave everything as it is for the next run; what was done so far
        is kept.
        """
        wanted = {step.key: step for step in steps}
        with self._lock:
            if self._check_problem:
                self.check()  # the list may be back (Home Assistant restarted, list created)
            records = self._load()
            if not wanted and not records:
                return
            lists = _Lists(self._api)
            try:
                # First the list in use: if Home Assistant cannot show it (starting,
                # restarting), nothing must look deleted or gone.
                lists.items(self.entity_id)
                self._settle(records, wanted, lists)
                self._add(records, wanted, lists)
            except ERRORS as err:
                self._sync_problem = f"The to-do list could not be updated: {err}"
                self._log(self.problem)
                return
            finally:
                self._save(records)
            self._sync_problem = None
            self._log(self.problem)
            self._sort(records, lists)

    def _sort(self, records: Mapping[str, Mapping[str, Any]], lists: _Lists) -> None:
        """Put the app's open items in alphabetical order (company, then person).

        A list that cannot move items stays as it is. A failure is logged: the
        items are on the list all the same, and the next run tries again.
        """
        if not (self._features or 0) & FEATURE_MOVE:
            return
        ours = {
            str(record["uid"])
            for record in records.values()
            if record["entity"] == self.entity_id and record.get("uid") and record["state"] == OPEN
        }
        try:
            moves = sort_moves(lists.items(self.entity_id), ours) if len(ours) > 1 else []
            self._api.move_items(self.entity_id, moves)
        except SORT_ERRORS as err:
            self._log_sort(f"The to-do list {self.entity_id} could not be sorted: {err}")
            return
        if moves:
            _LOGGER.info("Sorted %d items on the to-do list %s", len(moves), self.entity_id)
        self._log_sort(None)

    def _log_sort(self, problem: str | None) -> None:
        if problem == self._sort_logged:
            return
        if problem:
            _LOGGER.warning("%s", problem)
        elif self._sort_logged:
            _LOGGER.info("The to-do list %s can be sorted again", self.entity_id)
        self._sort_logged = problem

    def _settle(
        self, records: dict[str, dict[str, Any]], wanted: Mapping[str, Step], lists: _Lists
    ) -> None:
        """Bring each known item up to date; tick off those of resolved steps."""
        for key in list(records):
            record = records[key]
            entity = record["entity"]
            try:
                items = lists.items(entity)
            except ERRORS:
                if entity == self.entity_id:
                    raise
                # An item on the list you used before: let it go once that list is gone.
                if lists.gone(entity):
                    del records[key]
                continue
            if record["state"] == ADDING:
                item = _adopt(record, items, records)
                if item is None:
                    misses = int(record.get("misses") or 0) + 1
                    if key not in wanted or misses >= ADD_MISSES:
                        del records[key]  # it never got there: added again below if wanted
                    else:
                        record["misses"] = misses  # a list may show it a little later
                    continue
                record["uid"] = item.uid
                record.pop("misses", None)
            else:
                item = _find(record, items)
            if key in wanted:
                if item is None:
                    record["state"] = DELETED
                elif item.status == COMPLETED:
                    record["state"] = TICKED
                else:
                    record["state"] = OPEN
                continue
            if item is not None and item.status == NEEDS_ACTION:
                self._tick_off(record, item)
            del records[key]

    def _tick_off(self, record: Mapping[str, Any], item: Item) -> None:
        try:
            self._api.call_service(
                "todo",
                "update_item",
                {
                    "entity_id": record["entity"],
                    "item": item.uid or item.summary,
                    "status": COMPLETED,
                },
            )
        except urllib.error.HTTPError as err:
            if not _refused(err):
                raise
            # Gone meanwhile, or a list that cannot be changed any more: leave it.
            _LOGGER.info("Cannot tick off the to-do item '%s': %s", record["summary"], err)
            return
        _LOGGER.info("Ticked off the to-do item '%s'", record["summary"])

    def _add(
        self, records: dict[str, dict[str, Any]], wanted: Mapping[str, Step], lists: _Lists
    ) -> None:
        new = sorted(
            (step for key, step in wanted.items() if key not in records),
            key=lambda step: item_key(step.summary),
        )
        if not new or not self._can_add():
            return
        features = self._features or 0
        before = lists.items(self.entity_id)
        for step in new:
            data: dict[str, Any] = {"entity_id": self.entity_id, "item": step.summary}
            if step.description and features & FEATURE_DESCRIPTION:
                data["description"] = step.description
            if step.due and features & FEATURE_DUE_DATE:
                data["due_date"] = step.due.isoformat()
            record: dict[str, Any] = {
                "entity": self.entity_id,
                "uid": None,
                "summary": step.summary,
                "description": data.get("description"),
                "state": ADDING,
            }
            records[step.key] = record
            self._save(records)  # a crash during the call must not add it twice
            try:
                self._api.call_service("todo", "add_item", data)
            except urllib.error.HTTPError as err:
                if _refused(err):
                    del records[step.key]  # refused: nothing was added
                    self._features = None  # the list may have changed: check it again
                raise  # otherwise it may be there: the record stays, the next run looks
            _LOGGER.info("Added the to-do item '%s'", step.summary)
            lists.forget(self.entity_id)
            after = lists.items(self.entity_id)
            item = _adopt(record, after, records, before=before)
            before = after
            if item is not None:
                record["uid"] = item.uid
                record["state"] = OPEN

    def _can_add(self) -> bool:
        if self._features is None:
            self.check()
        return self._features is not None

    # persistence ------------------------------------------------------------------

    def _load(self) -> dict[str, dict[str, Any]]:
        raw = self._meta.get_meta(META_ITEMS)
        if not raw:
            return {}
        try:
            data = json.loads(raw)
        except ValueError:
            _LOGGER.warning("The stored to-do items are unreadable; starting afresh")
            return {}
        if not isinstance(data, dict):
            return {}
        return {
            str(key): value
            for key, value in data.items()
            if isinstance(value, dict)
            and value.get("entity")
            and value.get("summary")
            and value.get("state") in STATES
        }

    def _save(self, records: Mapping[str, Mapping[str, Any]]) -> None:
        self._meta.set_meta(META_ITEMS, json.dumps(records, sort_keys=True) if records else None)

    def _log(self, problem: str | None) -> None:
        if problem == self._logged:
            return
        if problem:
            _LOGGER.warning("%s", problem)
        elif self._logged:
            _LOGGER.info("The to-do list %s works again", self.entity_id)
        self._logged = problem


class _Lists:
    """``todo.get_items`` per list, fetched (or failed) once per run."""

    def __init__(self, api: CoreApi) -> None:
        self._api = api
        self._cache: dict[str, list[Item]] = {}
        self._failed: dict[str, Exception] = {}
        self._gone: dict[str, bool] = {}

    def items(self, entity_id: str) -> list[Item]:
        if entity_id in self._failed:
            raise self._failed[entity_id]
        if entity_id not in self._cache:
            try:
                response = self._api.service_response(
                    "todo",
                    "get_items",
                    {"entity_id": entity_id, "status": [NEEDS_ACTION, COMPLETED]},
                )
                self._cache[entity_id] = parse_items(response, entity_id)
            except ERRORS as err:
                self._failed[entity_id] = err
                raise
        return self._cache[entity_id]

    def forget(self, entity_id: str) -> None:
        self._cache.pop(entity_id, None)

    def gone(self, entity_id: str) -> bool:
        """Whether Home Assistant no longer knows the list."""
        if entity_id not in self._gone:
            self._gone[entity_id] = self._api.state(entity_id) is None
        return self._gone[entity_id]


def item_key(summary: str) -> tuple[Any, ...]:
    """Sort key of an item text "<person id>: <company> \u2013 <step>": company, person, step."""
    match = _PERSON_PREFIX.match(summary)
    person, rest = (match.group(1), match.group(2)) if match else ("", summary)
    company = rest.rsplit(f" {DASH} ", 1)[0]
    return name_key(company), person, name_key(rest)


def sort_moves(items: Sequence[Item], ours: Set[str]) -> list[tuple[str, str | None]]:
    """Moves that put the open items with a uid in ``ours`` into alphabetical order.

    They keep the places they hold on the list; every other item (yours, ticked
    off ones) stays where it is and is never moved. Empty if the order is right
    already, or if an item has no uid or shares one (it could not be told apart).
    """
    order = [str(item.uid) for item in items]
    if any(item.uid is None for item in items) or len(set(order)) != len(order):
        return []
    slots = [i for i, item in enumerate(items) if item.uid in ours and item.status == NEEDS_ACTION]
    wanted = sorted((items[i] for i in slots), key=lambda item: item_key(item.summary))
    target = list(order)
    for slot, item in zip(slots, wanted, strict=True):
        target[slot] = str(item.uid)
    if target == order:
        return []
    moves: list[tuple[str, str | None]] = []
    current = list(order)
    for slot in slots:
        uid = target[slot]
        previous = target[slot - 1] if slot else None
        at = current.index(uid)
        if (previous is None and at == 0) or (
            previous is not None and at == current.index(previous) + 1
        ):
            continue
        current.pop(at)
        current.insert(0 if previous is None else current.index(previous) + 1, uid)
        moves.append((uid, previous))
    return moves if current == target else []


def _expect(ws: Any, kind: str) -> None:
    message = json.loads(ws.recv())
    if not isinstance(message, Mapping) or message.get("type") != kind:
        found = message.get("type") if isinstance(message, Mapping) else message
        raise ValueError(f"the WebSocket API answered {found!r}, not {kind!r}")


def _answer(ws: Any, number: int) -> Mapping[str, Any]:
    """The result for command ``number``; other messages are skipped."""
    for _ in range(WEBSOCKET_SKIP):
        message = json.loads(ws.recv())
        if (
            isinstance(message, Mapping)
            and message.get("id") == number
            and message.get("type") == "result"
        ):
            return message
    raise ValueError(f"no answer to todo/item/move {number}")


def _refused(err: urllib.error.HTTPError) -> bool:
    """Home Assistant answered and said no (a 5xx may still have done it)."""
    return 400 <= err.code < 500


def _find(record: Mapping[str, Any], items: list[Item]) -> Item | None:
    uid = record.get("uid")
    if uid:
        return next((item for item in items if item.uid == uid), None)
    # A list without uids: the first item with the text, open ones first.
    matches = [item for item in items if item.summary == record["summary"]]
    matches.sort(key=lambda item: item.status != NEEDS_ACTION)
    return matches[0] if matches else None


def _adopt(
    record: Mapping[str, Any],
    items: list[Item],
    records: Mapping[str, Mapping[str, Any]],
    *,
    before: list[Item] | None = None,
) -> Item | None:
    """The new item for a step being added: open and not taken by another step.

    Right after the add (``before``: the list just before it) that is the one
    item that is new, whatever text the list gave it. Later, after a restart,
    it is found by its text.
    """
    taken = {r.get("uid") for r in records.values() if r is not record and r.get("uid")}
    free = [i for i in items if i.status == NEEDS_ACTION and (i.uid is None or i.uid not in taken)]
    if before is not None and all(i.uid for i in items):
        known = {i.uid for i in before}
        fresh = [i for i in free if i.uid not in known]
        same = [i for i in fresh if i.summary == record["summary"]]
        if not same:
            return fresh[0] if len(fresh) == 1 else None
    else:
        same = [i for i in free if i.summary == record["summary"]]
    described = [i for i in same if i.description == record.get("description")]
    pick = described or same
    return pick[-1] if pick else None


class TodoSync:
    """Keeps the list in step from the background thread, one run at a time.

    ``wake`` after each change and now and then: runs asked for while one is
    waiting fold into it.
    """

    def __init__(
        self,
        todos: TodoList,
        steps: Callable[[], Iterable[Step]],
        caller: Caller,
        *,
        active: bool = True,
    ) -> None:
        self.todos = todos
        self._steps = steps
        self._caller = caller
        self._active = active  # False in dry run: the list is checked, items stay as they are
        self._lock = threading.Lock()
        self._queued = False

    def start(self) -> None:
        self._caller.submit("to-do list check", self._check)
        self.wake()

    def problems(self) -> list[str]:
        """The warning for the status page, if any."""
        problem = self.todos.problem
        return [problem] if problem else []

    def wake(self) -> None:
        with self._lock:
            if self._queued:
                return
            self._queued = True
        self._caller.submit("to-do list", self._run)

    def _check(self) -> None:
        self.todos.check()

    def _run(self) -> None:
        with self._lock:
            self._queued = False
        if self._active:
            self.todos.sync(self._steps())
        elif self.todos.problem:
            self.todos.check()  # dry run: the page warning goes once the list is there
