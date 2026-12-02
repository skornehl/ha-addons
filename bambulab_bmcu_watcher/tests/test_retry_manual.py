"""Retry settings at runtime, "send again" and "stop retry" from Home Assistant."""

import logging

import pytest

from bmcu_watcher.retry import Phase
from test_retry import (
    JOB,
    answer,
    own_answer_and_start,
    printer_clears_when_acknowledged,
    printer_rejects_start,
    resends,
    slicer_sends_job,
)


@pytest.fixture
def ready(retry_rig):
    rig = retry_rig
    rig.connect(request_granted=False)
    rig.report(gcode_state="FAILED", print_error=0, hms=[])
    printer_clears_when_acknowledged(rig)
    return rig


def exhaust(rig):
    slicer_sends_job(rig)
    printer_rejects_start(rig)
    for _ in range(rig.retry.max_retries):
        rig.run(8)
        own_answer_and_start(rig, ok=False)
    rig.run(30)
    assert rig.retry.totals.exhausted == 1


def press(rig):
    return rig.retry.resend_now(rig.watcher.last_snapshot, rig.watcher.connected)


def test_max_retries_and_countdown_change_at_runtime(ready):
    rig = ready
    rig.retry.set_max_retries(1)
    rig.retry.set_countdown(10)
    assert (rig.retry.max_retries, rig.retry.countdown_seconds) == (1, 10)
    slicer_sends_job(rig)
    printer_rejects_start(rig)
    rig.run(8)
    assert resends(rig) == []  # still counting down
    rig.run(6)
    own_answer_and_start(rig, ok=False)
    rig.run(30)
    assert len(resends(rig)) == 1
    assert rig.retry.totals.exhausted == 1


def test_send_again_after_the_retry_gave_up(ready, caplog):
    caplog.set_level(logging.INFO)
    rig = ready
    exhaust(rig)
    assert rig.retry.manual_blocker(rig.watcher.last_snapshot, True) is None
    assert press(rig) is None
    assert "Sending 'stiftlehre' again, requested in Home Assistant" in caplog.text
    rig.run(8)
    assert len(resends(rig)) == 4
    assert resends(rig)[-1]["url"] == "file:///sdcard/stiftlehre.gcode.3mf"
    own_answer_and_start(rig)
    assert rig.retry.totals.successes == 1
    assert rig.retry.manual_blocker(rig.watcher.last_snapshot, True) == "the job was printed"


def test_send_again_acknowledges_a_pending_error_first(ready):
    rig = ready
    rig.retry.set_enabled(False)  # observe mode: nothing happens on its own
    slicer_sends_job(rig)
    printer_rejects_start(rig)
    rig.run(10)
    assert resends(rig) == []
    assert press(rig) is None
    rig.run(8)
    commands = [body["command"] for p in rig.link.published for body in p.values()]
    assert commands[-3:] == ["clean_print_error", "uiop", "project_file"]


def test_send_again_is_refused_while_printing_or_without_a_job(ready):
    rig = ready
    assert press(rig) == "no print job was seen since the app started"
    slicer_sends_job(rig)
    rig.report(gcode_state="PREPARE", subtask_name="stiftlehre")
    assert press(rig) == "the printer is PREPARE"
    rig.report(gcode_state="RUNNING")
    assert press(rig) == "the job was printed"
    assert resends(rig) == []


def test_send_again_is_refused_after_another_job_started(ready):
    rig = ready
    exhaust(rig)
    rig.report(gcode_state="PREPARE", subtask_name="touchscreen print")
    rig.report(gcode_state="FAILED", print_error=0)
    assert press(rig) == "the printer started another job ('touchscreen print')"


def test_new_job_clears_the_block(ready):
    rig = ready
    exhaust(rig)
    rig.report(gcode_state="RUNNING", subtask_name="stiftlehre")
    rig.report(gcode_state="FINISH", print_error=0)
    assert press(rig) == "the job was printed"
    answer(rig, {**JOB, "sequence_id": "20002"})
    assert rig.retry.manual_blocker(rig.watcher.last_snapshot, True) is None


def test_send_again_needs_a_connection_and_developer_mode(ready):
    rig = ready
    exhaust(rig)
    assert rig.retry.manual_blocker(rig.watcher.last_snapshot, False) == (
        "the printer is not connected"
    )
    rig.retry.developer_mode_required = True
    assert press(rig) == "developer mode is off on the printer"


def test_stop_retry(ready, caplog):
    caplog.set_level(logging.INFO)
    rig = ready
    assert rig.retry.abort() == "no retry is running"
    slicer_sends_job(rig)
    printer_rejects_start(rig)
    assert rig.retry.phase is Phase.WAIT_READY
    assert rig.retry.abort() is None
    assert rig.retry.phase is Phase.IDLE
    assert "Retry stopped for 'stiftlehre': stopped in Home Assistant" in caplog.text
    rig.run(30)
    assert resends(rig) == []
    # stopped, not printed: it may be sent again by hand
    rig.report(print_error=0, gcode_state="IDLE")
    assert rig.retry.manual_blocker(rig.watcher.last_snapshot, True) is None


def test_command_sent_elsewhere_arms_the_developer_mode_check(ready):
    rig = ready
    rig.retry.command_sent()
    rig.report(hms=[{"attr": 0x05000500, "code": 0x00010007}])
    assert rig.retry.developer_mode_required is True
