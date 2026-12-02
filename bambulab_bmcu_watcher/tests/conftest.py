from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from bmcu_watcher import config
from bmcu_watcher.diagnostics import Diagnostics
from bmcu_watcher.events import Reporter
from bmcu_watcher.printer_mqtt import Connected, Message, Subscribed
from bmcu_watcher.redact import Redactor
from bmcu_watcher.request_probe import RequestTopicProbe
from bmcu_watcher.retry import RetryEngine, RetrySettings
from bmcu_watcher.store import Store
from bmcu_watcher.watcher import Watcher

SERIAL = "01P00A123456789"
CODE = "ab12cd34"
REPORT = f"device/{SERIAL}/report"
REQUEST = f"device/{SERIAL}/request"


class Clock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class FakeLink:
    def __init__(self) -> None:
        self.subscriptions: list[str] = []
        self.published: list[dict[str, Any]] = []
        self.on_publish: Any = None

    def subscribe(self, topic: str) -> bool:
        self.subscriptions.append(topic)
        return True

    def publish(self, payload: dict[str, Any]) -> bool:
        if self.on_publish is not None:
            self.on_publish(payload)
        self.published.append(payload)
        return True

    def commands(self) -> list[str]:
        return [body["command"] for p in self.published for body in p.values()]


class Rig:
    """A watcher wired to fakes, plus helpers to feed it printer traffic."""

    def __init__(
        self,
        tmp_path: Path,
        retry: RetrySettings | None = None,
        reporter: Reporter | None = None,
    ) -> None:
        self.clock = Clock()
        self.wall = Clock(1_764_500_000.0)
        self.link = FakeLink()
        self.cfg = config.from_mapping(
            {"printer_host": "192.0.2.10", "printer_serial": SERIAL, "access_code": CODE}
        )
        self.diag_dir = tmp_path / "diagnostics"
        self.store = Store(tmp_path / "state.json")
        self.diag = Diagnostics(Redactor([CODE], [SERIAL]), self.diag_dir, clock=self.wall)
        self.probe = RequestTopicProbe(self.store, self.clock, self.wall)
        self.retry = (
            None if retry is None else RetryEngine(retry, self.link, self.diag, clock=self.clock)
        )
        self.watcher = Watcher(
            self.cfg,
            self.link,
            self.diag,
            self.probe,
            clock=self.clock,
            retry=self.retry,
            reporter=reporter,
        )

    def connect(self, request_granted: bool | None = True) -> None:
        self.watcher.handle(Connected())
        self.watcher.handle(Subscribed(REPORT, True, "Granted QoS 0"))
        if request_granted is not None and REQUEST in self.link.subscriptions[-2:]:
            self.watcher.handle(Subscribed(REQUEST, request_granted, "Granted QoS 0"))

    def report(self, **fields: Any) -> None:
        body = {"command": "push_status", "msg": 1, "sequence_id": "0", **fields}
        self.watcher.handle(Message(REPORT, {"print": body}, 100))

    def request(self, payload: dict[str, Any], own: bool = False) -> None:
        self.watcher.handle(Message(REQUEST, payload, 100, own=own))

    def advance(self, seconds: float) -> None:
        self.clock.now += seconds
        self.wall.now += seconds
        self.watcher.tick()

    def run(self, seconds: float, step: float = 0.5) -> None:
        """Advance time in main-loop sized steps."""
        for _ in range(round(seconds / step)):
            self.advance(step)

    def diag_records(self) -> list[dict[str, Any]]:
        records = []
        for path in sorted(self.diag_dir.glob("*.jsonl")):
            records += [json.loads(line) for line in path.read_text().splitlines()]
        return records

    def diag_text(self) -> str:
        return "".join(p.read_text() for p in self.diag_dir.glob("*.jsonl"))


@pytest.fixture
def rig(tmp_path: Path) -> Rig:
    return Rig(tmp_path)


@pytest.fixture
def retry_rig(tmp_path: Path) -> Rig:
    return Rig(tmp_path, RetrySettings(max_retries=3, countdown_seconds=3))
