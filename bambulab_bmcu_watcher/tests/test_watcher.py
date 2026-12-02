import logging

from bmcu_watcher.printer_mqtt import ConnectFailed, Disconnected, Message
from conftest import CODE, REPORT, REQUEST, SERIAL

PROJECT_FILE = {
    "print": {
        "command": "project_file",
        "sequence_id": "20000",
        "param": "Metadata/plate_1.gcode",
        "url": "ftp://192.0.2.10/cache/Cube.gcode.3mf",
        "subtask_name": "Cube",
        "use_ams": True,
        "ams_mapping": [0, 1, -1, -1],
        "bed_leveling": True,
    }
}


def test_connect_subscribes_both_topics_and_requests_status(rig):
    rig.connect()
    assert rig.link.subscriptions == [REPORT, REQUEST]
    assert rig.link.commands() == ["pushall", "get_version"]


def test_only_read_commands_are_ever_published(rig):
    rig.connect()
    rig.report(gcode_state="IDLE", print_error=0, hms=[])
    rig.request(PROJECT_FILE)
    rig.report(gcode_state="FAILED", print_error=83902621)
    rig.report(print_error=0, gcode_state="IDLE")
    rig.watcher.handle(Disconnected("lost"))
    rig.advance(400)
    rig.connect()
    rig.advance(400)
    assert set(rig.link.commands()) <= {"pushall", "get_version"}


def test_bmcu_error_after_lan_dispatch(rig, caplog):
    caplog.set_level(logging.INFO)
    rig.connect()
    rig.report(gcode_state="IDLE", print_error=0, hms=[], subtask_name="Old")
    rig.advance(1)
    rig.request(PROJECT_FILE)
    rig.advance(3)
    rig.report(gcode_state="PREPARE", subtask_name="Cube")
    rig.report(gcode_state="FAILED", print_error=83902621)

    assert rig.watcher.bmcu_errors == 1
    text = caplog.text
    assert "BMCU start error 0500_409D (print_error 83902621, AMS 0) for job 'Cube'" in text
    assert "print job seen 3 s earlier" in text
    assert "could be resent automatically" in text
    assert "ftp://***/Cube.gcode.3mf" in text

    records = rig.diag_records()
    error = next(r for r in records if r["kind"] == "bmcu_error")
    assert error["code"] == "0500_409D"
    assert error["dispatch"]["ams_mapping"] == [0, 1, -1, -1]
    assert error["dispatch"]["url"] == "ftp://***/Cube.gcode.3mf"
    assert any(r["kind"] == "capture_start" for r in records)
    assert any(r["kind"] == "msg" and r["topic"] == "request" for r in records)


def test_bmcu_error_without_dispatch_says_not_resendable(rig, caplog):
    caplog.set_level(logging.INFO)
    rig.connect()
    rig.report(gcode_state="IDLE", print_error=0, hms=[])
    rig.report(print_error=0x0501409D)
    assert "AMS 1" in caplog.text
    assert "no print job was seen" in caplog.text


def test_cloud_dispatch_with_https_url_is_not_resendable(rig, caplog):
    caplog.set_level(logging.INFO)
    rig.connect()
    rig.report(gcode_state="IDLE", print_error=0, hms=[])
    cloud = {"print": {**PROJECT_FILE["print"], "url": "https://cdn.example/x.3mf?sig=s3cr3t"}}
    rig.request(cloud)
    rig.report(print_error=83902621)
    assert "could not be resent automatically (url scheme https" in caplog.text
    assert "s3cr3t" not in caplog.text
    assert "s3cr3t" not in rig.diag_text()


def test_other_print_errors_are_logged_but_not_bmcu(rig, caplog):
    caplog.set_level(logging.INFO)
    rig.connect()
    rig.report(gcode_state="RUNNING", print_error=0, hms=[])
    rig.report(print_error=50348044)
    rig.report(print_error=0)
    assert rig.watcher.bmcu_errors == 0
    assert "Print error 0300_400C (50348044): task cancelled" in caplog.text
    assert "Print error 0300_400C cleared" in caplog.text


def test_baseline_with_pending_bmcu_error_is_reported(rig, caplog):
    caplog.set_level(logging.INFO)
    rig.connect()
    rig.report(gcode_state="FAILED", print_error=83902621, hms=[])
    assert "Printer state: FAILED, print_error 0500_409D" in caplog.text
    assert rig.watcher.bmcu_errors == 1


def test_hms_changes(rig, caplog):
    caplog.set_level(logging.INFO)
    rig.connect()
    rig.report(gcode_state="IDLE", print_error=0, hms=[])
    rig.report(hms=[{"attr": 0x05000400, "code": 0x00010044}])
    rig.report(hms=[{"attr": 0x05000500, "code": 0x00010007}])
    assert "HMS 0500_0400_0001_0044: firmware of AMS 0 does not match" in caplog.text
    assert "(expected with a BMCU)" in caplog.text
    assert "Developer mode looks off" in caplog.text


def test_own_messages_are_ignored(rig, caplog):
    caplog.set_level(logging.DEBUG)
    rig.connect()
    rig.request({"pushing": {"command": "pushall", "sequence_id": "1"}}, own=True)
    assert "Another client" not in caplog.text


def test_foreign_commands_are_logged(rig, caplog):
    caplog.set_level(logging.INFO)
    rig.connect()
    rig.request({"print": {"command": "clean_print_error", "sequence_id": "9"}})
    rig.request({"pushing": {"command": "pushall", "sequence_id": "8"}})
    assert "Another client sent print.clean_print_error" in caplog.text
    assert "pushing.pushall" not in caplog.text


def test_project_file_answer_is_logged(rig, caplog):
    caplog.set_level(logging.INFO)
    rig.connect()
    rig.watcher.handle(
        Message(REPORT, {"print": {"command": "project_file", "result": "fail", "reason": "x"}}, 9)
    )
    assert "Printer answered project_file: result fail, reason x" in caplog.text


def test_versions_logged_once(rig, caplog):
    caplog.set_level(logging.INFO)
    rig.connect()
    info = {
        "info": {
            "command": "get_version",
            "module": [
                {"name": "ota", "sw_ver": "01.10.00.00", "hw_ver": "OTA", "sn": SERIAL},
                {"name": "ams/0", "sw_ver": "11.00.00.00", "hw_ver": "AMS08", "sn": "BMCU1"},
            ],
        }
    }
    rig.watcher.handle(Message(REPORT, info, 300))
    assert "Firmware versions: ota 01.10.00.00 (OTA); ams/0 11.00.00.00 (AMS08)" in caplog.text
    assert SERIAL not in rig.diag_text()
    rig.advance(400)
    assert rig.link.commands().count("get_version") == 1


def test_get_version_retried_a_few_times_when_unanswered(rig):
    rig.connect()
    rig.report(gcode_state="IDLE", print_error=0, hms=[])
    for _ in range(10):
        rig.advance(61)
    assert rig.link.commands().count("get_version") == 5


def test_pushall_rate_limited_across_reconnects(rig):
    rig.connect()
    rig.report(gcode_state="IDLE", print_error=0, hms=[])
    rig.watcher.handle(Disconnected("lost"))
    rig.advance(10)
    rig.connect()
    assert rig.link.commands().count("pushall") == 1
    rig.advance(300)
    assert rig.link.commands().count("pushall") == 2
    rig.advance(600)
    assert rig.link.commands().count("pushall") == 2


def test_request_topic_rejected_is_remembered(rig, caplog):
    caplog.set_level(logging.INFO)
    rig.connect(request_granted=False)
    assert "does not let the app read its request topic" in caplog.text
    rig.watcher.handle(Disconnected("lost"))
    rig.link.subscriptions.clear()
    rig.connect()
    assert rig.link.subscriptions == [REPORT]
    assert "Not reading the request topic" in caplog.text


def test_request_topic_becomes_active(rig, caplog):
    caplog.set_level(logging.INFO)
    rig.connect()
    rig.advance(11)
    assert rig.probe.active
    assert "accepted the request topic subscription" in caplog.text


def test_auth_failure_is_an_error_without_secret(rig, caplog):
    caplog.set_level(logging.INFO)
    rig.watcher.handle(ConnectFailed("Bad user name or password", auth_error=True))
    assert "refused the login" in caplog.text
    assert CODE not in caplog.text


def test_non_json_message_is_ignored(rig):
    rig.connect()
    rig.watcher.handle(Message(REPORT, None, 3))
    assert not rig.watcher.state.has_data


def test_job_answer_counts_as_dispatch(rig, caplog):
    caplog.set_level(logging.INFO)
    rig.connect(request_granted=False)
    rig.report(gcode_state="IDLE", print_error=0, hms=[])
    answer = {**PROJECT_FILE["print"], "result": "success"}
    rig.watcher.handle(Message(REPORT, {"print": answer}, 9))
    rig.advance(2)
    rig.report(gcode_state="FAILED", print_error=83902621)
    assert "print job seen 2 s earlier (printer's answer)" in caplog.text
    assert "could be resent automatically" in caplog.text


def test_probe_disconnects_do_not_delay_full_status(rig, caplog):
    """Field log 2026-11-30: three quick disconnects during the request topic probe."""
    caplog.set_level(logging.INFO)
    for _ in range(3):
        rig.connect(request_granted=None)
        rig.advance(1)
        rig.watcher.handle(Disconnected("Unspecified error"))
        rig.advance(5)
    rig.connect(request_granted=None)
    rig.report(wifi_signal="-50dBm")  # a delta without the printer state
    assert "Printer state:" not in caplog.text
    rig.advance(30)
    assert rig.link.commands().count("pushall") == 2
    rig.report(gcode_state="IDLE", print_error=0, hms=[])
    assert "Printer state: IDLE, print_error none, HMS none" in caplog.text
    rig.advance(600)
    assert rig.link.commands().count("pushall") == 2


def test_unanswered_pushall_falls_back_to_slow_retries(rig):
    rig.connect()
    for _ in range(10):
        rig.advance(31)
    # first pushall + 3 quick retries, then at most one per 5 minutes
    assert rig.link.commands().count("pushall") == 4
    rig.advance(300)
    assert rig.link.commands().count("pushall") == 5


def test_project_file_answer_contents_are_logged(rig, caplog):
    caplog.set_level(logging.INFO)
    rig.connect(request_granted=False)
    rig.report(gcode_state="IDLE", print_error=0, hms=[])
    answer = {**PROJECT_FILE["print"], "result": "success"}
    rig.watcher.handle(Message(REPORT, {"print": answer}, 300))
    rig.report(gcode_state="PREPARE", gcode_file="Metadata/plate_1.gcode", subtask_name="Cube")
    text = caplog.text
    assert "Print job sent to the printer (printer answered): 'Cube'" in text
    assert "The project_file answer contains ams_mapping, bed_leveling, command" in text
    assert "url ftp://***/Cube.gcode.3mf" in text
    assert "PREPARE ('Cube'), file Metadata/plate_1.gcode" in text


def test_failed_project_file_answer_is_not_a_dispatch(rig):
    rig.connect(request_granted=False)
    rig.report(gcode_state="IDLE", print_error=0, hms=[])
    answer = {**PROJECT_FILE["print"], "result": "fail", "reason": "busy"}
    rig.watcher.handle(Message(REPORT, {"print": answer}, 9))
    assert rig.watcher.last_dispatch is None


def test_same_job_on_request_topic_and_in_answer_is_one_dispatch(rig, caplog):
    caplog.set_level(logging.INFO)
    rig.connect()
    rig.request(PROJECT_FILE)
    answer = {**PROJECT_FILE["print"], "result": "success"}
    rig.watcher.handle(Message(REPORT, {"print": answer}, 9))
    assert caplog.text.count("Print job sent to the printer") == 1


def test_versions_from_other_clients_are_logged_once(rig, caplog):
    caplog.set_level(logging.INFO)
    rig.connect()
    info = {"info": {"command": "get_version", "module": [{"name": "ota", "sw_ver": "1"}]}}
    rig.watcher.handle(Message(REPORT, info, 9))
    rig.watcher.handle(Message(REPORT, info, 9))
    assert caplog.text.count("Firmware versions") == 1


def test_unexpected_hms_logs_ams_state(rig, caplog):
    caplog.set_level(logging.INFO)
    rig.connect()
    rig.report(
        gcode_state="RUNNING",
        print_error=0,
        hms=[],
        ams_status=768,
        layer_num=12,
        ams={"tray_now": "2", "tray_tar": "3", "tray_pre": "2"},
    )
    rig.report(hms=[{"attr": 0x07000200, "code": 0x00020001}])
    assert (
        "HMS 0700_0200_0002_0001: unknown; AMS state: tray_now 2, tray_tar 3, tray_pre 2, "
        "ams_status 768, gcode_state RUNNING, layer 12" in caplog.text
    )


def test_printer_log_lines_about_the_ams_are_logged(rig, caplog):
    caplog.set_level(logging.INFO)
    rig.connect()

    def log(line):
        rig.watcher.handle(
            Message(REPORT, {"mc_print": {"command": "push_info", "param": line}}, 50)
        )

    log("[AMS] filament feed timeout ch0\n")
    log("[AMS] filament feed timeout ch0\n")  # repeated within a minute: once
    log("[AMS][TASK]ams0 temp:22.0;humidity:20%;humidity_idx:5")  # faked by the BMCU
    log("[LINK] GcodeLine (8) l=15 from 0600 ok: M106 P2 S255")
    assert caplog.text.count("Printer log: [AMS] filament feed timeout ch0") == 1
    assert "humidity" not in caplog.text
    assert "GcodeLine" not in caplog.text
    rig.advance(61)
    log("[AMS] filament feed timeout ch0")
    assert caplog.text.count("Printer log: [AMS] filament feed timeout ch0") == 2
    assert any(r["kind"] == "printer_log" for r in rig.diag_records())


def test_printer_log_is_rate_limited(rig, caplog):
    caplog.set_level(logging.INFO)
    rig.connect()
    for n in range(40):
        rig.watcher.handle(
            Message(REPORT, {"mc_print": {"command": "push_info", "param": f"[AMS] line {n}"}}, 9)
        )
    assert caplog.text.count("Printer log:") == 20
