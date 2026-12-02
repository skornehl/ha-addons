"""Retry mode against a simulated printer (docs/HANDOVER.md §7 and §10)."""

import logging

import pytest

from bmcu_watcher.dispatch import Dispatch, sd_card_url
from bmcu_watcher.printer_mqtt import Disconnected, Message
from bmcu_watcher.retry import SEQUENCE_IDS, Phase, RetrySettings
from conftest import REPORT, Rig

BMCU = 0x0500409D
JOB = {
    "command": "project_file",
    "sequence_id": "20001",
    "param": "Metadata/plate_1.gcode",
    "url": "ftp:///stiftlehre.gcode.3mf",
    "subtask_name": "stiftlehre",
    "use_ams": True,
    "ams_mapping": [3, -1, -1],
    "ams_mapping2": [{"ams_id": 0, "slot_id": 3}],
    "bed_leveling": True,
    "md5": "abc",
}


def answer(rig, body, result="success"):
    rig.watcher.handle(Message(REPORT, {"print": {**body, "result": result, "reason": result}}, 9))


def slicer_sends_job(rig, body=None):
    answer(rig, body or JOB)
    rig.report(gcode_state="FAILED", print_error=0)  # leftover state, like in the field log


def printer_rejects_start(rig):
    rig.report(gcode_state="PREPARE", subtask_name="stiftlehre", subtask_id="0", job_id="0")
    rig.report(gcode_state="FAILED", print_error=BMCU)


def printer_clears_when_acknowledged(rig):
    """Clear the error once clean_print_error went out (what the P1S should do)."""

    def on_publish(payload):
        body = payload.get("print", {})
        if body.get("command") == "clean_print_error":
            rig.report(print_error=0, gcode_state="IDLE")

    rig.link.on_publish = on_publish


def resends(rig):
    return [
        p["print"]
        for p in rig.link.published
        if p.get("print", {}).get("command") == "project_file"
    ]


def own_answer_and_start(rig, ok=True):
    sent = resends(rig)[-1]
    answer(rig, sent, "success")
    rig.report(gcode_state="PREPARE")
    if ok:
        rig.report(gcode_state="RUNNING")
    else:
        rig.report(gcode_state="FAILED", print_error=BMCU)


@pytest.fixture
def ready(retry_rig):
    rig = retry_rig
    rig.connect(request_granted=False)
    rig.report(gcode_state="FAILED", print_error=0, hms=[])
    printer_clears_when_acknowledged(rig)
    return rig


def test_success_after_one_resend(ready, caplog):
    caplog.set_level(logging.INFO)
    rig = ready
    slicer_sends_job(rig)
    printer_rejects_start(rig)
    assert rig.retry.phase is Phase.WAIT_READY
    rig.run(1)
    sent = [next(iter(p.values()))["command"] for p in rig.link.published]
    assert "clean_print_error" in sent
    rig.run(6)
    (resend,) = resends(rig)
    assert resend["url"] == "file:///sdcard/stiftlehre.gcode.3mf"
    assert "md5" not in resend
    assert resend["ams_mapping"] == [3, -1, -1]
    assert resend["ams_mapping2"] == JOB["ams_mapping2"]
    assert "result" not in resend and "reason" not in resend
    assert int(resend["sequence_id"]) in SEQUENCE_IDS
    own_answer_and_start(rig)
    assert rig.retry.totals.successes == 1
    assert rig.retry.phase is Phase.IDLE
    assert "Retry succeeded for 'stiftlehre' after 1 resend(s)" in caplog.text
    assert rig.watcher.last_dispatch.sequence_id == "20001"  # own answer is not a new job


@pytest.mark.parametrize("failures", [1, 2])
def test_success_after_more_resends(ready, failures):
    rig = ready
    slicer_sends_job(rig)
    printer_rejects_start(rig)
    for _ in range(failures):
        rig.run(8)
        own_answer_and_start(rig, ok=False)
    rig.run(8)
    own_answer_and_start(rig)
    assert len(resends(rig)) == failures + 1
    assert rig.retry.totals.successes == 1


def test_exhausted_after_max_retries(ready, caplog):
    caplog.set_level(logging.INFO)
    rig = ready
    slicer_sends_job(rig)
    printer_rejects_start(rig)
    for _ in range(3):
        rig.run(8)
        own_answer_and_start(rig, ok=False)
    rig.run(30)
    assert len(resends(rig)) == 3
    assert rig.retry.totals.exhausted == 1
    assert "Retry gave up on 'stiftlehre': still failing after 3 resends" in caplog.text
    # the same job is never retried again, even if the error shows up once more
    rig.report(print_error=0)
    rig.report(print_error=BMCU)
    rig.run(30)
    assert len(resends(rig)) == 3


def test_resend_only_after_the_wait_from_the_error(ready):
    rig = ready
    slicer_sends_job(rig)
    printer_rejects_start(rig)
    rig.run(2)  # acknowledge commands go out 1.5 s apart; the 3 s count from the error
    assert resends(rig) == []
    rig.run(2)
    assert len(resends(rig)) == 1


def test_default_wait_keeps_resends_away_from_the_error(tmp_path, caplog):
    """Field data 2026-12-02: resends 5-7 s after a 409D crashed the P1S network module."""
    caplog.set_level(logging.INFO)
    rig = Rig(tmp_path, RetrySettings())
    rig.connect(request_granted=False)
    rig.report(gcode_state="FAILED", print_error=0, hms=[])
    printer_clears_when_acknowledged(rig)
    slicer_sends_job(rig)
    printer_rejects_start(rig)
    rig.run(85)
    assert resends(rig) == []
    assert "Printer is ready, resending in" in caplog.text
    rig.run(7)
    assert len(resends(rig)) == 1


def test_commands_are_spaced(ready):
    rig = ready
    rig.link.on_publish = None  # printer does not clear: we only look at the spacing
    slicer_sends_job(rig)
    printer_rejects_start(rig)
    times = []
    rig.link.on_publish = lambda payload: times.append(rig.clock.now)
    rig.run(5)
    assert len(times) == 2  # clean_print_error + uiop close (job_id "0" -> no ignore)
    assert times[1] - times[0] >= 1.5


def test_ignore_is_sent_when_there_is_a_job_id(ready):
    rig = ready
    rig.link.on_publish = None
    slicer_sends_job(rig)
    rig.report(gcode_state="PREPARE", job_id="1234", subtask_id="99")
    rig.report(gcode_state="FAILED", print_error=BMCU)
    rig.run(6)
    bodies = [next(iter(p.values())) for p in rig.link.published]
    clean = next(b for b in bodies if b["command"] == "clean_print_error")
    ignore = next(b for b in bodies if b["command"] == "ignore")
    uiop = next(b for b in bodies if b["command"] == "uiop")
    assert clean["subtask_id"] == "99" and clean["print_error"] == BMCU
    assert ignore["job_id"] == "1234" and ignore["err"] == str(BMCU)
    assert uiop["err"] == "0500409D" and uiop["action"] == "close"


def test_foreign_job_aborts_the_cycle(ready, caplog):
    caplog.set_level(logging.INFO)
    rig = ready
    rig.link.on_publish = None
    slicer_sends_job(rig)
    printer_rejects_start(rig)
    rig.run(1)
    answer(rig, {**JOB, "sequence_id": "20002", "subtask_name": "other"})
    assert "Retry stopped for 'stiftlehre': another client sent a new print job" in caplog.text
    assert rig.retry.phase is Phase.IDLE
    assert rig.retry.dispatch.name == "other"
    assert rig.retry.attempts == 0
    rig.run(30)
    assert resends(rig) == []


def test_busy_answer_aborts(ready, caplog):
    caplog.set_level(logging.INFO)
    rig = ready
    slicer_sends_job(rig)
    printer_rejects_start(rig)
    rig.run(8)
    rig.report(print_error=0x05004004)
    assert "device busy" in caplog.text
    assert rig.retry.totals.aborted == 1
    rig.run(30)
    assert len(resends(rig)) == 1


def test_cancelled_task_aborts(ready):
    rig = ready
    rig.link.on_publish = None
    slicer_sends_job(rig)
    printer_rejects_start(rig)
    rig.report(print_error=0x0300400C)
    assert rig.retry.phase is Phase.IDLE
    rig.run(30)
    assert resends(rig) == []


def test_disconnect_aborts_and_never_resends_blindly(ready):
    rig = ready
    slicer_sends_job(rig)
    printer_rejects_start(rig)
    rig.run(1)
    rig.watcher.handle(Disconnected("lost"))
    rig.run(10)
    rig.connect(request_granted=None)
    rig.report(gcode_state="IDLE", print_error=0)
    rig.run(30)
    assert resends(rig) == []
    assert rig.retry.totals.aborted == 1


def test_developer_mode_off_stops_all_commands(ready, caplog):
    caplog.set_level(logging.INFO)
    rig = ready
    rig.link.on_publish = None
    slicer_sends_job(rig)
    printer_rejects_start(rig)
    rig.run(1)
    rig.report(hms=[{"attr": 0x05000500, "code": 0x00010007}])
    assert rig.retry.developer_mode_required
    assert "needs developer mode" in caplog.text
    count = len(rig.link.published)
    rig.report(print_error=0)
    answer(rig, {**JOB, "sequence_id": "20003"})
    rig.report(print_error=BMCU)
    rig.run(30)
    writes = [p for p in rig.link.published[count:] if "pushing" not in p and "info" not in p]
    assert writes == []


def test_ready_timeout_gives_up(ready, caplog):
    caplog.set_level(logging.INFO)
    rig = ready
    rig.link.on_publish = None  # the error never clears
    slicer_sends_job(rig)
    printer_rejects_start(rig)
    rig.run(25)
    assert "did not become ready within 20 s" in caplog.text
    assert resends(rig) == []


def test_rejected_resend_aborts(ready, caplog):
    caplog.set_level(logging.INFO)
    rig = ready
    slicer_sends_job(rig)
    printer_rejects_start(rig)
    rig.run(8)
    answer(rig, resends(rig)[-1], "fail")
    assert "the printer rejected the resend" in caplog.text


def test_no_job_means_no_commands(ready, caplog):
    caplog.set_level(logging.INFO)
    rig = ready
    printer_rejects_start(rig)
    rig.run(30)
    assert "Not retrying: no print job was seen" in caplog.text
    assert all("pushing" in p or "info" in p for p in rig.link.published)


def test_cloud_url_is_not_resent(ready, caplog):
    caplog.set_level(logging.INFO)
    rig = ready
    slicer_sends_job(rig, {**JOB, "url": "https://cdn.example/x.3mf?sig=1"})
    printer_rejects_start(rig)
    rig.run(30)
    assert "only local files are resent" in caplog.text
    assert resends(rig) == []


def test_old_job_is_not_resent(ready, caplog):
    caplog.set_level(logging.INFO)
    rig = ready
    slicer_sends_job(rig)
    rig.run(700)
    printer_rejects_start(rig)
    assert "is too old" in caplog.text


def test_never_touches_a_running_print(ready):
    rig = ready
    slicer_sends_job(rig)
    rig.report(gcode_state="RUNNING", print_error=0)
    rig.report(print_error=BMCU)  # the code showing up mid-print must not trigger anything
    rig.run(30)
    assert all("pushing" in p or "info" in p for p in rig.link.published)


def test_print_started_elsewhere_while_waiting_aborts(ready):
    rig = ready
    rig.link.on_publish = None
    slicer_sends_job(rig)
    printer_rejects_start(rig)
    rig.run(1)
    rig.report(print_error=0, gcode_state="RUNNING")
    rig.run(30)
    assert resends(rig) == []
    assert rig.retry.totals.aborted == 1


def test_project_file_never_sent_while_printer_is_busy(ready):
    """Guard for every scenario: whenever a job goes out, the printer is idle."""
    rig = ready
    busy_at_send = []

    def check(payload):
        if payload.get("print", {}).get("command") == "project_file":
            snap = rig.watcher.state.snapshot()
            busy_at_send.append(snap.busy or snap.print_error != 0)
        if payload.get("print", {}).get("command") == "clean_print_error":
            rig.report(print_error=0, gcode_state="IDLE")

    rig.link.on_publish = check
    slicer_sends_job(rig)
    printer_rejects_start(rig)
    for _ in range(3):
        rig.run(8)
        own_answer_and_start(rig, ok=False)
    assert busy_at_send == [False, False, False]


def test_same_job_seen_twice_keeps_attempt_count(ready):
    rig = ready
    slicer_sends_job(rig)
    printer_rejects_start(rig)
    rig.run(8)
    rig.request({"print": JOB})  # the original command shows up late on the request topic
    assert rig.retry.attempts == 1


def test_resend_payload_from_answer():
    dispatch = Dispatch(body={**JOB, "result": "success", "reason": "success"}, seen_at=0)
    payload = dispatch.resend_payload("10005")
    expected = {k: v for k, v in JOB.items() if k != "md5"}
    expected |= {"sequence_id": "10005", "url": "file:///sdcard/stiftlehre.gcode.3mf"}
    assert payload == {"print": expected}
    assert dispatch.body["sequence_id"] == "20001"


def test_switching_off_aborts_and_ignores_errors(ready):
    rig = ready
    rig.link.on_publish = None
    slicer_sends_job(rig)
    printer_rejects_start(rig)
    rig.run(1)
    rig.retry.set_enabled(False)
    assert rig.retry.phase is Phase.IDLE
    assert rig.retry.totals.outcomes == ["aborted"]
    answer(rig, {**JOB, "sequence_id": "20009"})
    rig.report(print_error=0)
    rig.report(print_error=BMCU)


def test_new_job_reusing_a_sequence_id_is_not_ignored(ready, caplog):
    """A slicer restart can reuse sequence ids; a different job must replace the old one."""
    caplog.set_level(logging.INFO)
    rig = ready
    slicer_sends_job(rig)
    rig.report(gcode_state="PREPARE", subtask_name="stiftlehre")
    rig.report(gcode_state="RUNNING")
    rig.run(10)
    rig.report(gcode_state="FINISH")
    other = {**JOB, "subtask_name": "deckel", "url": "ftp:///deckel.gcode.3mf", "md5": "def"}
    answer(rig, other)  # same sequence_id "20001"
    assert rig.watcher.last_dispatch.name == "deckel"
    assert rig.retry.dispatch.name == "deckel"
    rig.report(gcode_state="PREPARE", subtask_name="deckel")
    rig.report(gcode_state="FAILED", print_error=BMCU)
    rig.run(8)
    (resend,) = resends(rig)
    assert resend["url"] == "file:///sdcard/deckel.gcode.3mf"


def test_same_command_seen_twice_within_window_is_one_job(ready):
    rig = ready
    rig.request({"print": JOB})
    rig.run(2)
    answer(rig, JOB)
    assert rig.retry.dispatch.source == "request"


def test_job_started_elsewhere_retires_the_remembered_job(ready, caplog):
    """Touchscreen/SD start of another file must never resend the last slicer job."""
    caplog.set_level(logging.INFO)
    rig = ready
    slicer_sends_job(rig)
    rig.report(gcode_state="PREPARE", subtask_name="stiftlehre")
    rig.report(gcode_state="RUNNING")
    rig.run(5)
    rig.report(print_error=0x0300400C, gcode_state="FAILED")  # cancelled on the printer
    rig.report(print_error=0, gcode_state="IDLE")
    rig.report(gcode_state="PREPARE", subtask_name="from_sd_card")
    rig.report(gcode_state="FAILED", print_error=BMCU)
    rig.run(30)
    assert resends(rig) == []
    assert "already handled" in caplog.text


def test_other_job_in_prepare_retires_even_without_cancel(ready):
    rig = ready
    slicer_sends_job(rig)
    rig.report(gcode_state="PREPARE", subtask_name="from_sd_card")
    rig.report(gcode_state="FAILED", print_error=BMCU)
    rig.run(30)
    assert resends(rig) == []


def test_switching_on_later_retries_the_next_job(ready):
    rig = ready
    rig.retry.set_enabled(False)
    slicer_sends_job(rig)  # still remembered while off
    rig.retry.set_enabled(True)
    printer_rejects_start(rig)
    rig.run(8)
    assert len(resends(rig)) == 1


def test_events_reach_the_reporter(tmp_path):
    from bmcu_watcher.events import RecordingReporter
    from bmcu_watcher.retry import RetryEngine, RetrySettings
    from conftest import Rig

    rig = Rig(tmp_path)
    reporter = RecordingReporter()
    rig.retry = RetryEngine(
        RetrySettings(countdown_seconds=3), rig.link, rig.diag, clock=rig.clock, reporter=reporter
    )
    rig.watcher._retry = rig.retry
    rig.watcher._reporter = reporter
    rig.connect(request_granted=False)
    rig.report(gcode_state="FAILED", print_error=0, hms=[])
    printer_clears_when_acknowledged(rig)
    slicer_sends_job(rig)
    printer_rejects_start(rig)
    rig.run(8)
    own_answer_and_start(rig)
    kinds = reporter.kinds()
    for kind in ("connected", "request_topic", "dispatch", "error", "retry", "resend", "success"):
        assert kind in kinds, kind


def test_job_printing_for_a_minute_is_never_resent(ready):
    rig = ready
    slicer_sends_job(rig)
    rig.report(gcode_state="PREPARE", subtask_name="stiftlehre")
    rig.report(gcode_state="RUNNING")
    for _ in range(70):
        rig.advance(1)
        rig.report(mc_percent=1)
    rig.report(gcode_state="IDLE")
    rig.report(gcode_state="FAILED", print_error=BMCU)
    rig.run(30)
    assert resends(rig) == []


def resend_then_lose_connection(rig):
    slicer_sends_job(rig)
    printer_rejects_start(rig)
    rig.run(8)
    answer(rig, resends(rig)[-1], "success")
    rig.run(45)  # the printer goes silent, like the P1S in the field
    rig.watcher.handle(Disconnected("Unspecified error"))
    assert rig.retry.phase is Phase.VERIFY


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("ftp:///stiftlehre.gcode.3mf", "file:///sdcard/stiftlehre.gcode.3mf"),
        ("ftp://stiftlehre.gcode.3mf", "file:///sdcard/stiftlehre.gcode.3mf"),
        ("ftp:///cache/a b.gcode.3mf", "file:///sdcard/cache/a b.gcode.3mf"),
        ("FTP://host/dir/x.3mf", "file:///sdcard/dir/x.3mf"),
        ("file:///sdcard/x.3mf", "file:///sdcard/x.3mf"),
        ("ftp://", None),
        ("https://example.com/x.3mf", None),
        (None, None),
    ],
)
def test_sd_card_url(url, expected):
    assert sd_card_url(url) == expected


def test_job_already_on_the_sd_card_is_resent_unchanged():
    body = {**JOB, "url": "file:///sdcard/stiftlehre.gcode.3mf", "sequence_id": "0"}
    payload = Dispatch(body=body, seen_at=0).resend_payload("10001")
    assert payload["print"]["url"] == body["url"]
    assert payload["print"]["md5"] == "abc"  # nothing was changed, so nothing is dropped


def test_resend_from_sd_card_is_logged(ready, caplog):
    caplog.set_level(logging.INFO)
    rig = ready
    slicer_sends_job(rig)
    printer_rejects_start(rig)
    rig.run(8)
    assert "Resent 'stiftlehre' from the SD card (attempt 1 of 3)" in caplog.text


def test_sequence_ids_are_short_like_studios(ready):
    rig = ready
    slicer_sends_job(rig)
    printer_rejects_start(rig)
    rig.run(8)
    retry_ids = [
        next(iter(p.values()))["sequence_id"]
        for p in rig.link.published
        if next(iter(p.values()))["command"] in {"clean_print_error", "uiop", "project_file"}
    ]
    assert retry_ids
    assert all(len(seq) == 5 and int(seq) in SEQUENCE_IDS for seq in retry_ids)
    assert all(rig.retry.is_own(seq) for seq in retry_ids)
    assert not rig.retry.is_own("20056")  # Bambu Studio's range


def test_print_running_after_reconnect_counts_as_success(ready, caplog):
    caplog.set_level(logging.INFO)
    rig = ready
    resend_then_lose_connection(rig)
    assert "Lost the connection 50 s after the resend" in caplog.text
    rig.run(6)
    rig.connect(request_granted=None)
    rig.report(gcode_state="RUNNING", print_error=0)
    assert rig.retry.totals.successes == 1
    assert len(resends(rig)) == 1


def test_printer_idle_after_a_restart_gets_the_job_once_more(ready, caplog):
    """Field log 2026-12-01 07:27: resend, 53 s silence, back idle; a new start then works."""
    caplog.set_level(logging.INFO)
    rig = ready
    resend_then_lose_connection(rig)
    rig.run(6)
    rig.connect(request_granted=None)
    rig.report(gcode_state="IDLE", print_error=0, subtask_name="")
    for _ in range(40):  # the check is due 15 s after the reconnect at the latest
        rig.run(0.5)
        if rig.retry.phase is Phase.COUNTDOWN:
            break
    assert rig.retry.phase is Phase.COUNTDOWN
    assert len(resends(rig)) == 1
    assert "sending 'stiftlehre' once more in 30 s (attempt 2 of 3)" in caplog.text
    rig.run(29.5)
    assert len(resends(rig)) == 1  # waits 30 s after deciding
    rig.run(1)
    assert len(resends(rig)) == 2
    assert rig.retry.attempts == 2
    assert resends(rig)[-1]["url"] == "file:///sdcard/stiftlehre.gcode.3mf"
    own_answer_and_start(rig)
    assert rig.retry.totals.successes == 1
    assert "clean_print_error" not in rig.link.commands()[-2:]


def test_restart_on_the_last_attempt_gives_up(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    rig = Rig(tmp_path, RetrySettings(max_retries=1, countdown_seconds=3))
    rig.connect(request_granted=False)
    rig.report(gcode_state="FAILED", print_error=0, hms=[])
    printer_clears_when_acknowledged(rig)
    resend_then_lose_connection(rig)
    rig.run(6)
    rig.connect(request_granted=None)
    rig.report(gcode_state="IDLE", print_error=0)
    rig.run(40)
    assert len(resends(rig)) == 1
    assert rig.retry.totals.exhausted == 1
    assert "dropped the connection after the resend (it may have restarted)" in caplog.text


def test_printer_with_an_error_after_the_restart_is_left_alone(ready, caplog):
    caplog.set_level(logging.INFO)
    rig = ready
    resend_then_lose_connection(rig)
    rig.run(6)
    rig.connect(request_granted=None)
    rig.report(gcode_state="IDLE", print_error=0x07008011)  # some other error
    rig.run(40)
    assert len(resends(rig)) == 1
    assert rig.retry.totals.exhausted == 1
    assert "not ready for another attempt" in caplog.text


def test_own_restart_of_the_job_during_the_wait_stops_the_retry(ready, caplog):
    caplog.set_level(logging.INFO)
    rig = ready
    resend_then_lose_connection(rig)
    rig.run(6)
    rig.connect(request_granted=None)
    rig.report(gcode_state="IDLE", print_error=0, subtask_name="")
    rig.run(16)
    assert rig.retry.phase is Phase.COUNTDOWN
    answer(rig, {**JOB, "sequence_id": "20003", "md5": "new"})  # restarted by hand in Studio
    rig.run(20)
    assert len(resends(rig)) == 1
    assert "another client sent a new print job" in caplog.text


def test_still_offline_when_the_check_is_due_aborts(ready, caplog):
    caplog.set_level(logging.INFO)
    rig = ready
    resend_then_lose_connection(rig)
    rig.run(60)  # the P1S needed about a minute to come back
    assert rig.retry.phase is Phase.VERIFY
    rig.run(35)
    assert rig.retry.totals.aborted == 1
    assert "the connection to the printer was lost after the resend" in caplog.text
    rig.connect(request_granted=None)
    rig.report(gcode_state="IDLE", print_error=0)
    rig.run(30)
    assert len(resends(rig)) == 1


def test_reconnect_shortly_before_the_deadline_waits_for_the_report(ready):
    rig = ready
    slicer_sends_job(rig)
    printer_rejects_start(rig)
    rig.run(8)
    answer(rig, resends(rig)[-1], "success")
    rig.run(50)
    rig.watcher.handle(Disconnected("lost"))
    rig.run(2)
    rig.connect(request_granted=None)
    rig.run(10)  # past the original 60 s, the full report is still on its way
    assert rig.retry.phase is Phase.VERIFY
    rig.report(gcode_state="RUNNING", print_error=0)
    assert rig.retry.totals.successes == 1


def test_finish_of_the_previous_print_does_not_retire_a_new_job(retry_rig, caplog):
    """Field log 16:56: the printer still showed FINISH when the next job came in."""
    caplog.set_level(logging.INFO)
    rig = retry_rig
    rig.connect(request_granted=False)
    rig.report(gcode_state="FINISH", print_error=0, hms=[], subtask_name="stiftlehre.gcode.3mf")
    printer_clears_when_acknowledged(rig)
    lid = {**JOB, "subtask_name": "lid", "url": "ftp:///lid.gcode.3mf"}
    answer(rig, lid)
    for _ in range(3):  # deltas while the old FINISH is still the merged state
        rig.run(1)
        rig.report(nozzle_temper=50)
    rig.report(gcode_state="IDLE", subtask_name="lid")
    rig.report(gcode_state="PREPARE")
    rig.report(gcode_state="IDLE", print_error=BMCU)
    rig.run(8)
    (resend,) = resends(rig)
    assert resend["url"] == "file:///sdcard/lid.gcode.3mf"
    assert "already handled" not in caplog.text


def test_cancel_code_of_the_previous_print_does_not_retire_a_new_job(retry_rig):
    rig = retry_rig
    rig.connect(request_granted=False)
    rig.report(gcode_state="FAILED", print_error=0x0300400C, hms=[])
    printer_clears_when_acknowledged(rig)
    answer(rig, JOB)
    rig.report(nozzle_temper=50)
    rig.report(gcode_state="PREPARE", print_error=0, subtask_name="stiftlehre")
    rig.report(gcode_state="IDLE", print_error=BMCU)
    rig.run(8)
    assert len(resends(rig)) == 1


def test_finished_job_is_retired_once_it_ran(ready, caplog):
    caplog.set_level(logging.INFO)
    rig = ready
    slicer_sends_job(rig)
    rig.report(gcode_state="PREPARE", subtask_name="stiftlehre")
    rig.report(gcode_state="RUNNING")
    rig.report(gcode_state="FINISH")
    assert "Not resending 'stiftlehre' any more: the job ended" in caplog.text
    rig.report(gcode_state="IDLE")
    rig.report(gcode_state="FAILED", print_error=BMCU)
    rig.run(30)
    assert resends(rig) == []
    assert "already handled (the job ended)" in caplog.text


def test_error_on_a_job_with_another_name_is_not_retried(ready, caplog):
    caplog.set_level(logging.INFO)
    rig = ready
    slicer_sends_job(rig)
    rig.report(gcode_state="IDLE", subtask_name="from_touchscreen")
    rig.report(gcode_state="FAILED", print_error=BMCU)
    rig.run(30)
    assert resends(rig) == []
    assert "the failing job 'from_touchscreen' is not the one the app saw ('stiftlehre')" in (
        caplog.text
    )
