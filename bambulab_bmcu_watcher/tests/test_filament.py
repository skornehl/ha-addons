"""Filament library: what a print takes off the spools."""

import json

import pytest

from bmcu_watcher.events import RecordingReporter
from bmcu_watcher.filament import Filament
from bmcu_watcher.presets import Catalog, Preset
from bmcu_watcher.print_weights import WeightsResult
from bmcu_watcher.spools import LibraryError
from bmcu_watcher.state import Snapshot
from bmcu_watcher.store import Store
from conftest import Clock, FakeLink

BASE = "bambulab_bmcu_watcher/01P00A123456789"
BACKUP_ON = 1 << 10
PRESET = Preset("Acme PLA", "Pabc1234", "s1", "Acme", "PLA", 200, 230, "Bambu Lab P1S", True)


def tray(index, **changes):
    return {
        "id": str(index),
        "tray_info_idx": "Pabc1234",
        "tray_type": "PLA",
        "tray_color": "112233FF",
        "nozzle_temp_min": "200",
        "nozzle_temp_max": "230",
        "state": 3,
        **changes,
    }


class Rig:
    def __init__(self, tmp_path):
        self.clock, self.wall = Clock(), Clock(1_800_000_000.0)
        self.link, self.reporter = FakeLink(), RecordingReporter()
        self.last_snapshot = None
        self.trays = [tray(i) for i in range(4)]
        self.data = {"home_flag": BACKUP_ON, "ams": {"tray_now": "255"}}
        self.path = tmp_path / "state.json"
        self.blocker = None
        self.asked = 0
        self.published = []
        self.start()

    def start(self):
        self.app = Filament(
            BASE,
            Store(self.path),
            self,
            self.link,
            catalog=lambda: Catalog([PRESET]),
            write_blocker=lambda: self.blocker,
            request_weights=self.ask,
            reporter=self.reporter,
            clock=self.clock,
            wall_clock=self.wall,
        )
        self.app.publish = self.published.append

    def ask(self):
        self.asked += 1

    def printer_data(self):
        return self.data

    def printer(self, state, percent=None, slot=None, job="Bracket"):
        self.last_snapshot = Snapshot(state, 0, (), "0", "0", job, None)
        self.data["ams"] = {
            "tray_now": "255" if slot is None else str(slot - 1),
            "ams": [{"id": "0", "tray": self.trays}],
        }
        if percent is not None:
            self.data["mc_percent"] = percent
        self.clock.now += 1
        self.app.tick()

    def weights(self, **grams):
        """weights(slot3=100): what the integration shows for this print."""
        self.app.on_weights(
            WeightsResult("sensor.weight", {int(k[4:]) - 1: float(v) for k, v in grams.items()})
        )

    def spool(self, slot=None, **values):
        spool = self.app.add_spool({"name": "Acme PLA", "type": "PLA", **values})
        if slot is not None:
            self.app.assign(slot - 1, spool.id, write=False)
        return spool.id

    def left(self, spool_id):
        return round(self.app.remaining(self.app.library.get(spool_id)), 1)

    def states(self):
        return {k.removeprefix(BASE + "/"): v for k, v in self.app.states()}

    def attributes(self, slot):
        return json.loads(self.states()[f"slot_{slot}_remaining/attributes"])


@pytest.fixture
def rig(tmp_path):
    rig = Rig(tmp_path)
    rig.app.set_purge(0)
    rig.printer("IDLE", percent=100)
    return rig


def test_a_finished_print_takes_its_weight_off_the_spool(rig):
    spool = rig.spool(slot=3, remaining=500)
    rig.printer("PREPARE", percent=100)  # still the old print's progress
    rig.printer("RUNNING", percent=0, slot=3)
    rig.weights(slot3=200)
    rig.printer("RUNNING", percent=25, slot=3)
    assert rig.left(spool) == 450
    assert rig.states()["slot_3_remaining"] == "450"
    rig.printer("RUNNING", percent=97, slot=3)
    rig.printer("FINISH", percent=100)
    assert rig.left(spool) == 300
    rig.printer("FINISH", percent=100)
    assert rig.left(spool) == 300
    assert rig.app.history[0]["used"] == [{"spool": "#1 Acme PLA", "grams": 200.0}]


def test_the_old_progress_never_counts(rig):
    spool = rig.spool(slot=1, remaining=500)
    rig.printer("PREPARE", percent=100)
    rig.printer("RUNNING", percent=100, slot=1)
    rig.weights(slot1=100)
    assert rig.left(spool) == 500
    rig.printer("RUNNING", percent=1, slot=1)
    assert rig.left(spool) == 499


def test_a_stopped_print_counts_up_to_its_progress(rig):
    spool = rig.spool(slot=2, remaining=500)
    rig.printer("PREPARE", percent=0)
    rig.printer("RUNNING", percent=0, slot=2)
    rig.weights(slot2=100)
    rig.printer("RUNNING", percent=30, slot=2)
    rig.printer("FAILED", percent=30)
    assert rig.left(spool) == 470
    assert rig.app.history[0]["result"] == "stopped"


def test_a_start_the_printer_rejected_costs_nothing(rig):
    spool = rig.spool(slot=2, remaining=500)
    rig.printer("PREPARE", percent=0)
    rig.weights(slot2=100)
    rig.printer("IDLE", percent=0)
    assert rig.left(spool) == 500
    assert rig.app.history == []


def test_the_weight_may_arrive_late_or_be_corrected(rig):
    spool = rig.spool(slot=1, remaining=500)
    rig.printer("PREPARE", percent=0)
    rig.printer("RUNNING", percent=0, slot=1)
    rig.weights(slot1=400)  # the sensor still shows the last print
    rig.printer("RUNNING", percent=50, slot=1)
    rig.weights(slot1=100)
    assert rig.left(spool) == 450


def test_without_weights_nothing_is_taken_off(rig, caplog):
    spool = rig.spool(slot=1, remaining=500)
    rig.printer("PREPARE", percent=0)
    rig.printer("RUNNING", percent=50, slot=1)
    rig.printer("FINISH", percent=100)
    assert rig.left(spool) == 500
    assert rig.app.history[0]["weights_known"] is False
    assert "is unknown" in caplog.text


def test_run_out_empties_the_spool_and_the_next_one_goes_on(rig):
    first = rig.spool(slot=3, remaining=60)
    second = rig.spool(slot=4, remaining=900)
    rig.printer("PREPARE", percent=0)
    rig.printer("RUNNING", percent=0, slot=3)
    rig.weights(slot3=200)
    rig.printer("RUNNING", percent=20, slot=3)
    rig.printer("RUNNING", percent=24)  # uses up the filament in the tube
    rig.app.emit("runout", {"ams": "A", "slot": 3, "slot_reports_spool": False})
    assert rig.app.library.get(first).left_at_runout == 12
    assert rig.app.slots == [None, None, None, second]
    rig.printer("RUNNING", percent=24, slot=4)
    rig.printer("RUNNING", percent=50, slot=4)
    assert rig.left(second) == 848
    rig.printer("FINISH", percent=100)
    assert rig.left(second) == 748
    assert rig.left(first) == 0
    assert [h["result"] for h in rig.app.history] == ["finished", "ran_out"]


def test_a_jam_does_not_empty_the_spool(rig):
    spool = rig.spool(slot=3, remaining=600)
    rig.app.emit("runout", {"ams": "A", "slot": 3, "slot_reports_spool": True})
    rig.app.emit("runout", {"ams": "B", "slot": 3, "slot_reports_spool": False})
    rig.app.emit("feed_warning", {"slot": 3})
    assert rig.left(spool) == 600


def test_several_filaments_in_one_print(rig):
    one = rig.spool(slot=1, remaining=500)
    two = rig.spool(slot=2, remaining=500)
    three = rig.spool(slot=3, remaining=500)
    rig.printer("PREPARE", percent=0)
    rig.printer("RUNNING", percent=0, slot=1)
    rig.weights(slot1=100, slot2=40)
    rig.printer("RUNNING", percent=50, slot=1)
    assert (rig.left(one), rig.left(two)) == (450, 500)  # slot 2 was not used yet
    rig.printer("RUNNING", percent=60, slot=2)
    assert (rig.left(one), rig.left(two)) == (440, 476)
    # Slot 1 runs out and slot 3 replaces it; slot 2 keeps its own part.
    rig.app.emit("runout", {"ams": "A", "slot": 1, "slot_reports_spool": False})
    rig.printer("RUNNING", percent=60, slot=2)
    rig.printer("RUNNING", percent=60, slot=1)
    rig.app.emit("runout", {"ams": "A", "slot": 1, "slot_reports_spool": False})
    rig.printer("RUNNING", percent=60, slot=3)
    rig.printer("FINISH", percent=100)
    assert (rig.left(one), rig.left(two), rig.left(three)) == (0, 460, 460)


def test_the_app_restarts_during_a_print(rig):
    spool = rig.spool(slot=1, remaining=500)
    rig.printer("PREPARE", percent=0)
    rig.printer("RUNNING", percent=0, slot=1)
    rig.weights(slot1=100)
    rig.printer("RUNNING", percent=30, slot=1)
    rig.start()
    assert rig.left(spool) == 470
    rig.printer("RUNNING", percent=40, slot=1)
    assert rig.left(spool) == 460
    rig.start()
    rig.printer("FINISH", percent=100)  # finished while the app was off
    assert rig.left(spool) == 400


def test_another_print_ran_while_the_app_was_off(rig):
    spool = rig.spool(slot=1, remaining=500)
    rig.printer("PREPARE", percent=0)
    rig.printer("RUNNING", percent=0, slot=1)
    rig.weights(slot1=100)
    rig.printer("RUNNING", percent=80, slot=1)
    rig.start()
    rig.printer("RUNNING", percent=10, slot=1)  # the same file again
    assert rig.left(spool) == 420
    assert rig.app.ledger.last in (0.0, 10.0)
    rig.start()
    rig.printer("RUNNING", percent=5, slot=1, job="Other")
    assert rig.app.ledger.job == "Other"


def test_first_seen_in_the_middle_of_a_print(tmp_path):
    rig = Rig(tmp_path)
    rig.app.set_purge(0)
    spool = rig.spool(slot=1, remaining=500)
    rig.printer("RUNNING", percent=60, slot=1)
    rig.weights(slot1=100)
    assert rig.left(spool) == 500
    rig.printer("RUNNING", percent=70, slot=1)
    assert rig.left(spool) == 490


def test_weighing_during_a_print(rig):
    spool = rig.spool(slot=1, remaining=500)
    rig.app.set_purge(2)
    rig.printer("PREPARE", percent=0)
    rig.printer("RUNNING", percent=0, slot=1)
    rig.weights(slot1=100)
    rig.printer("RUNNING", percent=50, slot=1)
    assert rig.left(spool) == 448
    rig.app.update_spool(spool, {"remaining": 300})
    assert rig.left(spool) == 300
    rig.printer("FINISH", percent=100)
    assert rig.left(spool) == 250


def test_warns_once_when_a_spool_will_not_last(rig):
    rig.spool(slot=3, remaining=50)
    rig.data["filam_bak"] = []
    rig.printer("PREPARE", percent=0)
    rig.printer("RUNNING", percent=0, slot=3)
    rig.weights(slot3=400)  # maybe the last print's weight
    assert rig.reporter.events == []
    rig.clock.now += 200
    rig.weights(slot3=200)
    rig.weights(slot3=200)
    (event,) = rig.reporter.events
    assert event == (
        "filament_short",
        {
            "slot": 3,
            "spool": "Acme PLA",
            "left_g": 50,
            "needed_g": 200,
            "backup_slot": None,
            "job": "Bracket",
        },
    )
    assert rig.attributes(3)["lasts"] is False
    assert rig.attributes(3)["print_needs"] == 200
    assert rig.attributes(4)["print_needs"] == 0


def test_backup_slots(rig):
    rig.printer("IDLE")
    rig.data["filam_bak"] = [0b1100]
    assert rig.app.backups(2) == [3]
    assert rig.app.backups(0) == []
    del rig.data["filam_bak"]  # compare the slots instead
    rig.trays[1]["tray_color"] = "000000FF"
    rig.trays[3]["state"] = 0
    assert rig.app.backups(0) == [2]
    rig.data["home_flag"] = 0
    assert rig.app.backups(0) == []


def test_assigning_writes_the_filament_to_the_slot(rig):
    spool = rig.spool(filament_id="Pabc1234", color="#445566", temp_min=200, temp_max=230)
    assert rig.app.assign(1, spool) == "written to the printer"
    body = rig.link.published[-1]["print"]
    assert body["command"] == "ams_filament_setting"
    assert (body["tray_id"], body["tray_color"], body["tray_info_idx"]) == (
        1,
        "445566FF",
        "Pabc1234",
    )
    rig.trays[1]["tray_color"] = "445566FF"
    assert rig.app.assign(1, spool) == "already set at the printer"
    rig.app.assign(0, spool, write=False)  # one spool is in one slot only
    assert rig.app.slots == [spool, None, None, None]
    assert len(rig.link.published) == 1


def test_other_nozzle_temperatures_are_written_too(rig):
    spool = rig.spool(filament_id="Pabc1234", color="#112233", temp_min=205, temp_max=230)
    assert rig.app.assign(1, spool) == "written to the printer"
    assert rig.link.published[-1]["print"]["nozzle_temp_min"] == 205
    rig.trays[1]["nozzle_temp_min"] = "0"  # the printer does not say
    assert rig.app.assign(1, spool) == "already set at the printer"


def test_not_written_while_the_print_uses_the_slot(rig):
    spool = rig.spool(filament_id="Pabc1234", color="#445566", temp_min=200, temp_max=230)
    rig.printer("PREPARE", percent=0)
    assert rig.app.assign(0, spool) == "not written: the printer is PREPARE"
    rig.printer("RUNNING", percent=5, slot=1)
    rig.weights(slot1=100, slot2=10)
    assert "uses this slot" in rig.app.assign(0, spool)
    assert "uses this slot" in rig.app.assign(1, spool)
    assert rig.link.published == []
    assert rig.app.assign(3, spool) == "written to the printer"
    rig.blocker = "a retry is in progress"
    rig.trays[3]["tray_color"] = "000000FF"
    assert rig.app.assign(3, spool) == "not written: a retry is in progress"
    assert "no filament preset" in rig.app.assign(3, rig.spool())


def test_an_emptied_slot_asks_for_the_spool(rig):
    spool = rig.spool(slot=2)
    rig.trays[1]["state"] = 0
    rig.printer("IDLE")
    assert rig.app.confirm[1] is False
    rig.clock.now += 30
    rig.printer("IDLE")
    rig.trays[1]["state"] = 3
    rig.printer("IDLE")
    assert rig.attributes(2)["confirm_spool"] is True
    rig.app.assign(1, spool, write=False)
    assert rig.attributes(2)["confirm_spool"] is False


def test_selects_and_sensors(rig):
    keys = [key for _, key, _ in rig.app.entities()]
    assert keys[:2] == ["slot_1_remaining", "slot_1_spool"]
    assert len(keys) == 8
    rig.spool(remaining=250)
    rig.app.tick()
    assert rig.published[-1] is True  # new option
    assert rig.app.handle("slot_4_spool", "#1 Acme PLA")
    assert rig.states()["slot_4_spool"] == "#1 Acme PLA"
    assert rig.states()["slot_4_remaining"] == "250"
    assert rig.attributes(4)["percent"] == 25
    assert rig.app.handle("slot_4_spool", "none")
    assert rig.states()["slot_4_remaining"] == "None"
    assert not rig.app.handle("max_retries", "3")


def test_weights_are_requested_only_while_printing(rig):
    assert rig.asked == 0
    rig.printer("PREPARE", percent=0)
    rig.printer("RUNNING", percent=0, slot=1)
    assert rig.asked == 1
    rig.clock.now += 61
    rig.printer("RUNNING", percent=1, slot=1)
    assert rig.asked == 2


def test_view_and_removal(rig):
    spool = rig.spool(slot=2, remaining=400)
    view = rig.app.view()
    assert view["slots"][1]["spool_id"] == spool
    assert view["slots"][1]["tray"]["name"] == "Acme PLA"
    assert view["spools"][0]["slot"] == 2
    assert view["presets"][0]["filament_id"] == "Pabc1234"
    json.dumps(view)
    rig.app.remove_spool(spool)
    assert rig.app.slots[1] is None
    with pytest.raises(LibraryError):
        rig.app.assign(1, spool)
    with pytest.raises(LibraryError):
        rig.app.assign(7, None)


def test_broken_storage_is_ignored(tmp_path):
    store = Store(tmp_path / "state.json")
    store.set("filament", {"slots": "x", "ledger": {"job": 1}, "weights": {"a": "b"}, "purge": "?"})
    store.set("spools", {"items": [{"id": "1"}, "x"]})
    app = Rig(tmp_path).app
    assert app.slots == [None] * 4
    assert app.ledger is None
    assert len(app.library) == 0
