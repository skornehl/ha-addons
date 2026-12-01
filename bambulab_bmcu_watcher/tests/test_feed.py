"""Feed dropouts and run-outs while printing (the jam on 2026-12-01)."""

import logging

import pytest

from bmcu_watcher.events import RecordingReporter
from conftest import Rig

RUNOUT = {"attr": 0x07002000, "code": 0x00030001}  # 0700_2000_0003_0001
BROKEN_IN_HEAD = {"attr": 0x07002000, "code": 0x00020004}  # 0700_2000_0002_0004
PULL_OUT_FAILED = 0x07008003

LOADED = [
    {"id": "0", "tray_info_idx": "Pbcd8308", "tray_type": "PETG", "state": 3},
    {"id": "1", "tray_info_idx": "Pcaf25a4", "tray_type": "PLA", "state": 3},
    {"id": "2", "tray_info_idx": "P64168d8", "tray_type": "PLA", "state": 3},
    {"id": "3", "tray_info_idx": "Pbdae90c", "tray_type": "PLA", "state": 3},
]


def trays(*empty_slots, bare=False):
    """The four slots, with the given slots (1-4) reported empty."""
    out = []
    for tray in LOADED:
        slot = int(tray["id"]) + 1
        if slot in empty_slots:
            out.append({"id": tray["id"]} if bare else {"id": tray["id"], "state": 0})
        else:
            out.append(dict(tray))
    return {"ams": [{"id": "0", "tray": out}]}


@pytest.fixture
def reporter():
    return RecordingReporter()


@pytest.fixture
def printing(tmp_path, reporter):
    """A rig that watches the print 'Zaunklemme' from slot 1."""
    rig = Rig(tmp_path, reporter=reporter)
    rig.connect()
    rig.report(
        gcode_state="RUNNING",
        print_error=0,
        hms=[],
        subtask_name="Zaunklemme",
        layer_num=120,
        ams={**trays(), "tray_now": "0"},
        ams_status=0x0300,
    )
    rig.report(layer_num=121)
    return rig


def dropout(rig, slot=1, seconds=2.0, bare=False, **fields):
    rig.report(ams=trays(slot, bare=bare), **fields)
    rig.advance(seconds)
    rig.report(ams=trays())


def of_kind(reporter, kind):
    return [data for k, data in reporter.events if k == kind]


def test_dropouts_of_the_active_slot_warn(printing, reporter, caplog):
    caplog.set_level(logging.INFO)
    printing.advance(60)
    dropout(printing, seconds=2.1, layer_num=126)
    printing.advance(48)
    dropout(printing, seconds=1.7, bare=True)

    warnings = of_kind(reporter, "feed_warning")
    assert [w["dropouts"] for w in warnings] == [1, 2]
    assert warnings[0] == {
        "ams": "A",
        "slot": 1,
        "duration_s": 2.1,
        "dropouts": 1,
        "job": "Zaunklemme",
        "layer": 126,
    }
    assert printing.watcher.feed.dropouts == 2
    assert "Slot 1 reported empty for 2.1 s while printing 'Zaunklemme' (layer 126, dropout 1" in (
        caplog.text
    )
    assert "the filament may be jamming" in caplog.text
    records = printing.diag_records()
    assert [r["dropouts"] for r in records if r["kind"] == "feed_dropout"] == [1, 2]
    assert any(r.get("reason") == "feed dropout slot 1" for r in records)


def test_dropout_counts_while_the_ams_reports_no_active_slot(printing, reporter):
    printing.report(ams={**trays(1), "tray_now": "255"})
    printing.advance(2)
    printing.report(ams={**trays(), "tray_now": "0"})
    assert [w["slot"] for w in of_kind(reporter, "feed_warning")] == [1]


def test_short_gap_without_active_slot_is_logged(printing, reporter, caplog):
    caplog.set_level(logging.INFO)
    printing.report(ams={"tray_now": "255"})
    printing.advance(2)
    printing.report(ams={"tray_now": "0"})
    assert "briefly reported no active slot (2.0 s) while printing from slot 1" in caplog.text
    assert of_kind(reporter, "feed_warning") == []


def test_filament_change_to_another_slot_is_not_a_gap(printing, caplog):
    caplog.set_level(logging.INFO)
    printing.report(ams={"tray_now": "255"})
    printing.advance(20)
    printing.report(ams={"tray_now": "1"})
    assert "no active slot" not in caplog.text


def test_dropout_of_another_slot_is_only_logged(printing, reporter, caplog):
    caplog.set_level(logging.INFO)
    dropout(printing, slot=3)
    assert of_kind(reporter, "feed_warning") == []
    assert "Slot 3 reported empty for 2.0 s while printing from another slot" in caplog.text


def test_a_slot_empty_for_long_is_no_dropout(printing, reporter, caplog):
    caplog.set_level(logging.INFO)
    dropout(printing, seconds=120)
    assert of_kind(reporter, "feed_warning") == []
    assert "Slot 1 reports a spool again after 120 s" in caplog.text


def test_no_warning_while_idle(tmp_path, reporter):
    rig = Rig(tmp_path, reporter=reporter)
    rig.connect()
    rig.report(gcode_state="IDLE", print_error=0, hms=[], ams={**trays(), "tray_now": "0"})
    rig.report(layer_num=0)
    dropout(rig)
    assert of_kind(reporter, "feed_warning") == []


def test_runout_while_the_slot_still_reports_a_spool(printing, reporter, caplog):
    caplog.set_level(logging.INFO)
    dropout(printing)
    printing.report(hms=[RUNOUT], layer_num=126)

    (runout,) = of_kind(reporter, "runout")
    assert runout == {
        "code": "0700_2000_0003_0001",
        "ams": "A",
        "slot": 1,
        "slot_reports_spool": True,
        "dropouts": 1,
        "job": "Zaunklemme",
        "layer": 126,
    }
    assert "AMS A slot 1 ran out of filament while printing 'Zaunklemme' (layer 126)" in (
        caplog.text
    )
    assert "the filament is probably stuck" in caplog.text
    assert "HMS 0700_2000_0003_0001: AMS A slot 1 ran out of filament; the printer uses up" in (
        caplog.text
    )

    # The pause that followed on 2026-12-01.
    printing.report(gcode_state="PAUSE", print_error=PULL_OUT_FAILED, hms=[RUNOUT, BROKEN_IN_HEAD])
    assert "Print error 0700_8003 (117473283): AMS A: failed to pull the filament out" in (
        caplog.text
    )
    assert "HMS 0700_2000_0002_0004: AMS A slot 1 filament may be broken or stuck" in caplog.text
    assert len(of_kind(reporter, "runout")) == 1


def test_runout_is_reported_once_per_print(printing, reporter):
    printing.report(hms=[RUNOUT])
    printing.report(hms=[])
    printing.report(hms=[RUNOUT])
    assert len(of_kind(reporter, "runout")) == 1


def test_runout_of_an_empty_slot_is_no_jam(printing, reporter, caplog):
    caplog.set_level(logging.INFO)
    printing.report(ams=trays(1))
    printing.report(hms=[RUNOUT])
    (runout,) = of_kind(reporter, "runout")
    assert runout["slot_reports_spool"] is False
    assert "probably stuck" not in caplog.text


def test_runout_code_while_idle_is_ignored(tmp_path, reporter):
    rig = Rig(tmp_path, reporter=reporter)
    rig.connect()
    rig.report(gcode_state="IDLE", print_error=0, hms=[], ams={**trays(), "tray_now": "0"})
    rig.report(hms=[RUNOUT])
    assert of_kind(reporter, "runout") == []


def test_a_new_print_starts_counting_again(printing, reporter):
    dropout(printing)
    printing.report(hms=[RUNOUT])
    printing.report(gcode_state="FINISH", hms=[])
    printing.report(gcode_state="PREPARE", subtask_name="Zaunklemme")
    printing.report(gcode_state="RUNNING")
    assert printing.watcher.feed.dropouts == 0
    printing.report(hms=[RUNOUT])
    dropout(printing)

    assert [w["dropouts"] for w in of_kind(reporter, "feed_warning")] == [1, 1]
    assert len(of_kind(reporter, "runout")) == 2
    resets = of_kind(reporter, "feed_reset")
    assert resets == [{"job": "Zaunklemme"}, {"job": "Zaunklemme"}]


def test_another_job_starts_counting_again(printing, reporter):
    dropout(printing)
    printing.report(subtask_name="Deckel")
    assert printing.watcher.feed.dropouts == 0
    assert of_kind(reporter, "feed_reset")[-1] == {"job": "Deckel"}


def test_no_warning_while_the_ams_changes_filament(printing, reporter):
    printing.report(ams_status=0x0102, ams={"tray_now": "255"})
    dropout(printing)
    printing.report(ams_status=0x0300, ams={"tray_now": "1"})
    assert of_kind(reporter, "feed_warning") == []
    dropout(printing, slot=2)
    assert [w["slot"] for w in of_kind(reporter, "feed_warning")] == [2]


def test_a_failing_feed_check_does_not_stop_the_watcher(printing, caplog, monkeypatch):
    def boom(*_args):
        raise RuntimeError("boom")

    monkeypatch.setattr(printing.watcher.feed, "on_report", boom)
    printing.report(gcode_state="PAUSE")
    assert "Checking the AMS slots failed" in caplog.text
    assert printing.watcher.last_snapshot.gcode_state == "PAUSE"
