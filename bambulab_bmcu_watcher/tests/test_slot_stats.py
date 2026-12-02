"""Print time, prints and dropouts per slot."""

import json

from bmcu_watcher.slot_stats import SlotStats
from bmcu_watcher.state import Snapshot
from bmcu_watcher.store import Store
from conftest import Clock

BASE = "bambulab_bmcu_watcher/01P00A123456789"


class Printer:
    def __init__(self):
        self.last_snapshot = None
        self.data = {}

    def printer_data(self):
        return self.data

    def set(self, state, slot=None, job="Zaunklemme"):
        self.last_snapshot = Snapshot(state, 0, (), "0", "0", job, None)
        self.data = {"ams": {"tray_now": str(slot) if slot is not None else "255"}}


def make(tmp_path, printer, clock):
    published = []
    stats = SlotStats(BASE, Store(tmp_path / "state.json"), printer, clock=clock)
    stats.publish = published.append
    return stats, published


def run(stats, clock, seconds):
    for _ in range(round(seconds / 0.5)):
        clock.now += 0.5
        stats.tick()


def test_print_time_and_prints_per_slot(tmp_path):
    clock, printer = Clock(), Printer()
    stats, published = make(tmp_path, printer, clock)
    printer.set("PREPARE")
    run(stats, clock, 60)
    printer.set("RUNNING", slot=0)
    run(stats, clock, 1800)
    printer.set("RUNNING", slot=2)
    run(stats, clock, 900)
    printer.set("FINISH")
    run(stats, clock, 10)

    assert round(stats.slots[0]["seconds"]) == 1800
    assert round(stats.slots[2]["seconds"]) == 900
    assert stats.slots[0]["prints"] == 1
    assert stats.slots[2]["prints"] == 1
    assert stats.slots[1]["prints"] == 0
    states = dict(stats.states())
    assert states[f"{BASE}/slot_1_print_time"] == "0.5"
    assert json.loads(states[f"{BASE}/slot_3_print_time/attributes"]) == {
        "prints": 1,
        "dropouts": 0,
    }
    assert published and set(published) == {False}

    again, _ = make(tmp_path, printer, clock)
    assert round(again.slots[0]["seconds"]) == 1800
    assert again.slots[2]["prints"] == 1


def test_gaps_and_pauses_do_not_count(tmp_path):
    clock, printer = Clock(), Printer()
    stats, _ = make(tmp_path, printer, clock)
    printer.set("RUNNING", slot=1)
    stats.tick()
    clock.now += 600  # the app was stopped
    stats.tick()
    printer.set("PAUSE", slot=1)
    run(stats, clock, 60)
    assert stats.slots[1]["seconds"] == 0


def test_dropouts_come_from_feed_warnings(tmp_path):
    clock, printer = Clock(), Printer()
    stats, _ = make(tmp_path, printer, clock)
    stats.emit("feed_warning", {"slot": 1, "dropouts": 1})
    stats.emit("feed_warning", {"slot": 1, "dropouts": 2})
    stats.emit("runout", {"slot": 1})
    stats.emit("feed_warning", {"slot": 9})
    assert stats.slots[0]["dropouts"] == 2
    again, _ = make(tmp_path, printer, clock)
    assert again.slots[0]["dropouts"] == 2


def test_four_duration_sensors(tmp_path):
    stats, _ = make(tmp_path, Printer(), Clock())
    entities = stats.entities()
    assert [key for _, key, _ in entities] == [f"slot_{n}_print_time" for n in range(1, 5)]
    assert entities[0][2]["unit_of_measurement"] == "h"
    assert entities[0][2]["state_class"] == "total_increasing"
