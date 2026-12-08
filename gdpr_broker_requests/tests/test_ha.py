from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from datetime import date
from typing import Any

from broker_requests.ha import HaBridge, SupervisorApi
from broker_requests.tracker import Summary


class FakeCore:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []
        self.services: list[tuple[str, str, dict[str, Any]]] = []

    def fire_event(self, event_type: str, data: Mapping[str, Any]) -> None:
        self.events.append((event_type, dict(data)))

    def call_service(self, domain: str, service: str, data: Mapping[str, Any]) -> None:
        self.services.append((domain, service, dict(data)))


class InlineCaller:
    def submit(self, label: str, call: Callable[[], None]) -> None:
        call()


class FakePublisher:
    def __init__(self) -> None:
        self.published: dict[str, str] = {}

    def publish(self, topic: str, payload: str, retain: bool = False) -> None:
        assert retain
        self.published[topic] = payload


def summary(_person: str | None = None) -> Summary:
    return Summary(
        open=3,
        overdue=1,
        action_needed=1,
        done=2,
        next_deadline=date(2027, 1, 7),
        next_deadline_broker="Acxiom Deutschland GmbH (erasure)",
        by_status={
            "sent": ["Acxiom Deutschland GmbH (erasure)"],
            "reply_received": [],
            "action_needed": ["SCHUFA Holding AG (access)"],
            "overdue": ["Regis24 GmbH (objection)"],
            "done": ["ABIS GmbH (erasure)", "ABIS GmbH (objection)"],
        },
    )


def test_discovery_sensors() -> None:
    bridge = HaBridge(summary, "send", core=None, caller=None)
    messages = dict(bridge.discovery_messages())
    keys = {topic.split("/")[3] for topic in messages}
    assert keys == {"open", "overdue", "action_needed", "done", "next_deadline", "mode"}
    deadline = messages["homeassistant/sensor/gdpr_broker_requests/next_deadline/config"]
    assert deadline["device_class"] == "date"
    assert deadline["unique_id"] == "gdpr_broker_requests_next_deadline"
    assert deadline["default_entity_id"] == "sensor.gdpr_broker_requests_next_deadline"
    assert deadline["availability_topic"] == "gdpr_broker_requests/availability"


def test_states_published() -> None:
    bridge = HaBridge(summary, "dry_run", core=None, caller=None)
    publisher = FakePublisher()
    bridge.attach(publisher)
    bridge.changed()
    published = publisher.published
    assert published["gdpr_broker_requests/open"] == "3"
    assert published["gdpr_broker_requests/overdue"] == "1"
    assert published["gdpr_broker_requests/done"] == "2"
    assert published["gdpr_broker_requests/next_deadline"] == "2027-01-07"
    assert published["gdpr_broker_requests/mode"] == "dry_run"
    open_attrs = json.loads(published["gdpr_broker_requests/open/attributes"])
    assert len(open_attrs["requests"]) == 3


def test_no_deadline_is_none() -> None:
    bridge = HaBridge(lambda _p: Summary(), "send", core=None, caller=None)
    states = dict(bridge.state_messages())
    assert states["gdpr_broker_requests/next_deadline"] == "None"


def test_events_and_notifications() -> None:
    core = FakeCore()
    bridge = HaBridge(
        summary, "send", core=core, caller=InlineCaller(), notify_service="notify.mobile_app_x"
    )
    bridge.event("overdue", {"broker": "Acxiom", "reference": "2026-ABCDEFGH", "obj": object()})
    assert core.events == [
        ("gdpr_broker_requests_overdue", {"broker": "Acxiom", "reference": "2026-ABCDEFGH"})
    ]
    bridge.notify("overdue", "Title", "Text")
    assert core.services[0] == (
        "persistent_notification",
        "create",
        {"title": "Title", "message": "Text", "notification_id": "gdpr_broker_requests_overdue"},
    )
    assert core.services[1] == ("notify", "mobile_app_x", {"title": "Title", "message": "Text"})


def test_a_notification_is_taken_back() -> None:
    core = FakeCore()
    bridge = HaBridge(summary, "send", core=core, caller=InlineCaller())
    bridge.dismiss("request_2026-ABCDEFGH")
    assert core.services == [
        (
            "persistent_notification",
            "dismiss",
            {"notification_id": "gdpr_broker_requests_request_2026-ABCDEFGH"},
        )
    ]
    HaBridge(summary, "send", core=None, caller=None).dismiss("x")  # no core: nothing


def test_without_core_nothing_happens() -> None:
    bridge = HaBridge(summary, "send", core=None, caller=None)
    bridge.event("sent", {})
    bridge.notify("x", "t", "m")


def test_supervisor_without_token() -> None:
    assert not SupervisorApi(token="").available
