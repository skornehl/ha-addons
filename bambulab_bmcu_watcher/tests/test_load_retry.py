"""Automatic Retry after a failed filament load."""

import logging

import pytest

from bmcu_watcher.events import RecordingReporter
from bmcu_watcher.load_retry import DELAY_SECONDS, LoadRetry, is_load_error
from bmcu_watcher.state import Snapshot
from conftest import Clock, FakeLink

OVERLOADED = 0x07008010


def snap(state="PAUSE", error=OVERLOADED, job="Zaunklemme"):
    return Snapshot(state, error, (), "0", "0", job, None)


class LoadRig:
    def __init__(self, tries=2, blocker=None):
        self.clock = Clock()
        self.link = FakeLink()
        self.reporter = RecordingReporter()
        self.sent = 0
        self.blocker = blocker
        self.retry = LoadRetry(
            self.link,
            _Diag(),
            can_send=lambda: self.blocker,
            on_sent=self._on_sent,
            reporter=self.reporter,
            clock=self.clock,
        )
        self.retry.max_tries = tries

    def _on_sent(self):
        self.sent += 1

    def run(self, seconds, state):
        for _ in range(round(seconds / 0.5)):
            self.clock.now += 0.5
            self.retry.tick(state)

    def resumes(self):
        return [p["print"] for p in self.link.published if p["print"]["command"] == "ams_control"]


class _Diag:
    def event(self, *_args, **_kwargs):
        return None

    def capture(self, *_args, **_kwargs):
        return None


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (0x07008010, True),
        (0x07018006, True),
        (0x07008005, True),
        (0x07008003, False),
        (0x0500409D, False),
    ],
)
def test_load_errors(value, expected):
    assert is_load_error(value) is expected


def test_presses_retry_after_a_delay(caplog):
    caplog.set_level(logging.INFO)
    rig = LoadRig()
    rig.retry.tick(snap())
    rig.run(DELAY_SECONDS - 1, snap())
    assert rig.resumes() == []
    rig.run(1.5, snap())
    (sent,) = rig.resumes()
    assert sent["param"] == "resume"
    assert 50_000 <= int(sent["sequence_id"]) < 60_000
    assert rig.sent == 1
    assert "Filament load failed (0700_8010: AMS A: " in caplog.text
    assert "Pressed Retry for the filament load (try 1 of 2)" in caplog.text
    assert rig.reporter.kinds() == ["load_retry"]


def test_gives_up_after_the_tries(caplog):
    caplog.set_level(logging.INFO)
    rig = LoadRig(tries=2)
    for _ in range(3):
        rig.run(DELAY_SECONDS + 1, snap())
        rig.run(1, snap(error=0))  # the printer clears it on resume, then fails again
    assert len(rig.resumes()) == 2
    assert "still fails (0700_8010) after 2 automatic retries" in caplog.text
    assert rig.reporter.kinds() == ["load_retry", "load_retry", "load_retry_exhausted"]


def test_error_that_stays_after_resume_counts_as_another_failure():
    rig = LoadRig(tries=3)
    rig.run(DELAY_SECONDS + 1, snap())
    rig.run(61, snap())
    rig.run(DELAY_SECONDS + 1, snap())
    assert len(rig.resumes()) == 2


def test_off_by_default_only_logs(caplog):
    caplog.set_level(logging.INFO)
    rig = LoadRig(tries=0)
    rig.run(30, snap())
    assert rig.resumes() == []
    assert "automatic load retry is off" in caplog.text


def test_cleared_error_cancels_the_press():
    rig = LoadRig()
    rig.run(2, snap())
    rig.run(10, snap(error=0))
    assert rig.resumes() == []


def test_not_while_idle_or_for_other_errors():
    rig = LoadRig()
    rig.run(10, snap(state="IDLE"))
    rig.run(10, snap(error=0x07008003))
    assert rig.resumes() == []


def test_blocked_by_the_app(caplog):
    rig = LoadRig(blocker="a retry is in progress")
    rig.run(10, snap())
    assert rig.resumes() == []
    assert "Not retrying the filament load: a retry is in progress" in caplog.text


def test_a_new_print_gets_new_tries():
    rig = LoadRig(tries=1)
    rig.run(DELAY_SECONDS + 1, snap())
    rig.run(1, snap(error=0))
    rig.run(DELAY_SECONDS + 1, snap())
    assert len(rig.resumes()) == 1
    rig.run(1, snap(state="FINISH", error=0))
    rig.run(1, snap(state="PREPARE", error=0, job="Deckel"))
    rig.run(DELAY_SECONDS + 1, snap(job="Deckel"))
    assert len(rig.resumes()) == 2
