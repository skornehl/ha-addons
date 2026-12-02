"""Numbers, buttons, switches and the last job sensor for Home Assistant."""

import json

import pytest

from bmcu_watcher.controls import SETTINGS_KEY, Controls
from bmcu_watcher.dispatch import Dispatch
from bmcu_watcher.load_retry import LoadRetry
from bmcu_watcher.retry import RetryEngine, RetrySettings
from bmcu_watcher.state import Snapshot
from bmcu_watcher.store import Store
from conftest import Clock, FakeLink

BASE = "bambulab_bmcu_watcher/01P00A123456789"
# bit 10 = AMS backup on, bit 19 = tangle detection supported, bit 20 = on
BACKUP_ON = 1 << 10
TANGLE_SUPPORTED = 1 << 19
TANGLE_ON = 1 << 20


class Diag:
    def event(self, *_args, **_kwargs):
        return None

    def capture(self, *_args, **_kwargs):
        return None


class Printer:
    def __init__(self):
        self.connected = True
        self.data = {}
        self.last_snapshot = Snapshot("IDLE", 0, (), "0", "0", "Cube", None)

    def printer_data(self):
        return self.data


class ControlsRig:
    def __init__(self, tmp_path, options=None):
        self.clock = Clock()
        self.link = FakeLink()
        self.store = Store(tmp_path / "state.json")
        self.printer = Printer()
        self.retry = RetryEngine(RetrySettings(), self.link, Diag(), clock=self.clock)
        self.load = LoadRetry(self.link, Diag(), can_send=lambda: None, clock=self.clock)
        self.published = []
        self.options = options or {"max_retries": 3, "retry_countdown": 90}
        self.controls = self.make()

    def make(self):
        return Controls(
            BASE,
            self.retry,
            self.load,
            self.printer,
            link=self.link,
            store=self.store,
            options=self.options,
            publish=self.published.append,
            clock=self.clock,
            wall_clock=lambda: 1_796_036_000.0,
        )

    def keys(self):
        return [key for _, key, _ in self.controls.entities()]

    def states(self):
        return dict(self.controls.states())


@pytest.fixture
def rig(tmp_path):
    return ControlsRig(tmp_path)


def test_entities_without_home_flag(rig):
    assert rig.keys() == [
        "max_retries",
        "retry_countdown",
        "load_retries",
        "resend_job",
        "abort_retry",
        "last_job",
    ]
    number = rig.controls.entities()[0]
    assert number[0] == "number"
    assert number[2]["min"] == 1
    assert number[2]["max"] == 10
    assert number[2]["command_topic"] == f"{BASE}/max_retries/set"


def test_switches_follow_the_home_flag(rig):
    rig.printer.data = {"home_flag": BACKUP_ON}
    assert rig.keys()[-1] == "ams_backup"
    assert rig.states()[f"{BASE}/ams_backup"] == "ON"
    rig.printer.data = {"home_flag": TANGLE_SUPPORTED | TANGLE_ON}
    assert rig.keys()[-2:] == ["ams_backup", "tangle_detect"]
    assert rig.states()[f"{BASE}/ams_backup"] == "OFF"
    assert rig.states()[f"{BASE}/tangle_detect"] == "ON"
    rig.printer.data = {"home_flag": -1}  # signed in some reports
    assert rig.states()[f"{BASE}/ams_backup"] == "ON"


def test_switch_sends_print_option(rig):
    rig.printer.data = {"home_flag": 0}
    assert rig.controls.handle("ams_backup", "ON")
    assert rig.controls.handle("tangle_detect", "OFF")
    sent = [p["print"] for p in rig.link.published]
    assert sent[0]["command"] == "print_option"
    assert sent[0]["auto_switch_filament"] is True
    assert sent[1]["filament_tangle_detect"] is False
    assert 60_000 <= int(sent[0]["sequence_id"]) < 70_000


def test_switch_needs_a_connection_and_developer_mode(rig):
    rig.printer.connected = False
    rig.controls.handle("ams_backup", "ON")
    rig.printer.connected = True
    rig.retry.developer_mode_required = True
    rig.controls.handle("ams_backup", "ON")
    assert rig.link.published == []
    assert "developer mode is off" in rig.controls.last_result


def test_numbers_change_the_settings_and_are_kept(rig, tmp_path):
    rig.controls.handle("max_retries", "5")
    rig.controls.handle("retry_countdown", "120.0")
    rig.controls.handle("load_retries", "2")
    rig.controls.handle("max_retries", "99")  # clamped
    assert rig.retry.max_retries == 10
    assert rig.retry.countdown_seconds == 120
    assert rig.load.max_tries == 2
    states = rig.states()
    assert states[f"{BASE}/max_retries"] == "10"
    assert states[f"{BASE}/load_retries"] == "2"

    again = ControlsRig(tmp_path)
    assert again.retry.max_retries == 10
    assert again.retry.countdown_seconds == 120
    assert again.load.max_tries == 2


def test_wait_before_a_resend_stays_at_least_a_minute(rig):
    """Resends a few seconds after the error made a P1S restart its network module."""
    rig.controls.handle("retry_countdown", "5")
    assert rig.retry.countdown_seconds == 60
    rig.controls.handle("retry_countdown", "900")
    assert rig.retry.countdown_seconds == 300


def test_old_short_countdown_gives_way_to_the_new_option(tmp_path):
    """A value set in 0.7.x belongs to the old 3 s option and does not survive the update."""
    old = ControlsRig(tmp_path, options={"max_retries": 3, "retry_countdown": 3})
    old.store.set(
        SETTINGS_KEY,
        {
            "retry_countdown": {"value": 4, "option": 3},
            "max_retries": {"value": 5, "option": 3},
        },
    )
    updated = ControlsRig(tmp_path, options={"max_retries": 3, "retry_countdown": 90})
    assert updated.retry.countdown_seconds == 90
    assert updated.retry.max_retries == 5


def test_changed_option_wins_over_the_stored_value(rig, tmp_path):
    rig.controls.handle("max_retries", "5")
    again = ControlsRig(tmp_path, options={"max_retries": 4, "retry_countdown": 90})
    assert again.retry.max_retries == 4
    assert again.store.get(SETTINGS_KEY)["max_retries"]["value"] == 5  # until changed again


def test_garbage_number_is_ignored(rig):
    rig.controls.handle("max_retries", "lots")
    assert rig.retry.max_retries == 3


def test_last_job_sensor_and_send_again(rig):
    attributes = json.loads(rig.states()[f"{BASE}/last_job/attributes"])
    assert rig.states()[f"{BASE}/last_job"] == "none"
    assert attributes["can_send_again"] is False
    assert attributes["why_not"] == "no print job was seen since the app started"

    body = {
        "command": "project_file",
        "sequence_id": "20001",
        "param": "Metadata/plate_1.gcode",
        "url": "ftp:///Cube.gcode.3mf",
        "subtask_name": "Cube",
        "ams_mapping": [0],
    }
    rig.retry.on_dispatch(Dispatch(body=body, source="answer", seen_at=rig.clock()))
    rig.clock.now += 90
    states = rig.states()
    attributes = json.loads(states[f"{BASE}/last_job/attributes"])
    assert states[f"{BASE}/last_job"] == "Cube"
    assert attributes["can_send_again"] is True
    assert attributes["file"] == "Metadata/plate_1.gcode"
    assert attributes["seen"] == "2026-11-30T10:51:50+00:00"  # wall clock minus 90 s

    assert rig.controls.handle("resend_job", "PRESS")
    assert rig.controls.last_result == "sending 'Cube' again"
    assert rig.controls.handle("abort_retry", "PRESS")
    assert rig.controls.last_result == "retry stopped"
    rig.controls.handle("abort_retry", "PRESS")
    assert rig.controls.last_result == "not stopped: no retry is running"


def test_unknown_keys_are_not_ours(rig):
    assert rig.controls.handle("preset_tray", "1") is False


def test_refresh_publishes_only_on_changes(rig):
    rig.controls.refresh()
    rig.controls.refresh()
    assert rig.published == [True]
    rig.printer.data = {"home_flag": BACKUP_ON}
    rig.controls.refresh()
    assert rig.published == [True, True]  # new switch: discovery again
    rig.printer.data = {"home_flag": 0}
    rig.controls.refresh()
    assert rig.published == [True, True, False]
