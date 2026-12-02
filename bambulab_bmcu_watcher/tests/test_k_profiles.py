"""K (flow dynamics) profiles when writing a preset to a tray."""

import copy

import pytest

from bmcu_watcher.preset_ui import K_DEFAULT, K_STORE_KEY, PresetUi
from bmcu_watcher.store import Store
from bmcu_watcher.trays import read_trays
from conftest import Clock, FakeLink
from test_preset_ui import BASE, PRINTER_DATA, FakeCloud

ANSWER = {
    "print": {
        "command": "extrusion_cali_get",
        "filament_id": "Pbdae90c",
        "nozzle_diameter": "0.4",
        "result": "success",
        "filaments": [
            {"cali_idx": 3, "filament_id": "Pbdae90c", "name": "Matte fast", "k_value": "0.024"},
            {"cali_idx": 7, "filament_id": "Pbdae90c", "name": "Matte slow", "k_value": 0.031},
            {"cali_idx": "x", "filament_id": "Pbdae90c", "name": "broken"},
        ],
    }
}
FAST = "Matte fast (K 0.024) #3"


class KRig:
    def __init__(self, tmp_path, cali_version=1, blocker=None):
        self.data = copy.deepcopy(PRINTER_DATA)
        if cali_version is not None:
            self.data["cali_version"] = cali_version
        self.data["nozzle_diameter"] = "0.4"
        self.blocker = blocker
        self.clock = Clock()
        self.link = FakeLink()
        self.store = Store(tmp_path / "state.json")
        self.published = []
        self.ui = PresetUi(
            BASE,
            FakeCloud(),
            self.link,
            trays=lambda: read_trays(self.data),
            write_blocker=lambda: self.blocker,
            publish=self.published.append,
            printer_data=lambda: self.data,
            store=self.store,
            clock=self.clock,
        )

    def sent(self, command):
        return [p["print"] for p in self.link.published if p["print"]["command"] == command]

    def options(self):
        for _, key, config in self.ui.entities():
            if key == "preset_k_profile":
                return config["options"]
        return None

    def choose_matte(self):
        self.ui.handle("preset_tray", "2")
        self.ui.handle("preset_vendor", "Sunlu")
        self.ui.handle("preset_line", "PLA 2.0")
        self.ui.handle("preset_variety", "Matte")


@pytest.fixture
def rig(tmp_path):
    return KRig(tmp_path)


def test_profiles_are_requested_for_the_chosen_preset(rig):
    rig.choose_matte()
    # tray 2 holds Silk, so choosing the tray asked for Silk first
    requests = [r["filament_id"] for r in rig.sent("extrusion_cali_get")]
    assert requests == ["Pcaf25a4", "Pbdae90c"]
    assert rig.sent("extrusion_cali_get")[-1]["nozzle_diameter"] == "0.4"
    assert rig.options() == [K_DEFAULT]
    rig.ui.on_message(ANSWER)
    assert rig.options() == [K_DEFAULT, FAST, "Matte slow (K 0.031) #7"]
    assert rig.published[-1] is True
    # each filament is asked for only once in a while
    rig.ui.handle("preset_variety", "Silk")
    rig.ui.handle("preset_variety", "Matte")
    assert len(rig.sent("extrusion_cali_get")) == 2
    rig.clock.now += 301
    rig.ui.handle("preset_variety", "Matte")
    assert len(rig.sent("extrusion_cali_get")) == 3


def test_writing_selects_the_chosen_profile(rig):
    rig.choose_matte()
    rig.ui.on_message(ANSWER)
    rig.ui.handle("preset_k_profile", FAST)
    rig.ui.handle("write_preset", "PRESS")
    (setting,) = rig.sent("ams_filament_setting")
    (select,) = rig.sent("extrusion_cali_sel")
    assert setting["tray_id"] == 1
    assert select == {
        "sequence_id": select["sequence_id"],
        "command": "extrusion_cali_sel",
        "ams_id": 0,
        "tray_id": 1,
        "slot_id": 1,
        "cali_idx": 3,
        "filament_id": "Pbdae90c",
        "nozzle_diameter": "0.4",
    }
    assert rig.ui.write_status == "tray 2 set to Sunlu PLA 2.0 Matte, K profile Matte fast"
    assert rig.store.get(K_STORE_KEY) == {"2": {"filament_id": "Pbdae90c", "cali_idx": 3}}


def test_default_profile_is_minus_one(rig):
    rig.choose_matte()
    rig.ui.handle("preset_k_profile", "nonsense")
    assert rig.ui.k_profile == K_DEFAULT
    rig.ui.handle("write_preset", "PRESS")
    (select,) = rig.sent("extrusion_cali_sel")
    assert select["cali_idx"] == -1


def test_choice_resets_when_the_preset_changes(rig):
    rig.choose_matte()
    rig.ui.on_message(ANSWER)
    rig.ui.handle("preset_k_profile", FAST)
    rig.ui.handle("preset_variety", "Silk")
    assert rig.ui.k_profile == K_DEFAULT


def test_printer_without_profiles_gets_no_k_select(tmp_path):
    rig = KRig(tmp_path, cali_version=None)
    rig.choose_matte()
    assert rig.options() is None
    assert rig.sent("extrusion_cali_get") == []
    rig.ui.handle("write_preset", "PRESS")
    assert rig.sent("extrusion_cali_sel") == []
    assert len(rig.sent("ams_filament_setting")) == 1


def test_written_profile_is_selected_again_after_a_fallback(rig):
    rig.choose_matte()
    rig.ui.on_message(ANSWER)
    rig.ui.handle("preset_k_profile", FAST)
    rig.ui.handle("write_preset", "PRESS")
    tray = rig.data["ams"]["ams"][0]["tray"][1]
    tray["tray_info_idx"] = "Pbdae90c"
    tray["cali_idx"] = 3
    rig.ui.on_printer_update()
    assert len(rig.sent("extrusion_cali_sel")) == 1
    # after a printer restart the tray reports the default profile again
    tray["cali_idx"] = -1
    rig.ui.on_printer_update()
    selects = rig.sent("extrusion_cali_sel")
    assert len(selects) == 2
    assert selects[-1]["cali_idx"] == 3
    # not again right away, and not while the printer is busy
    tray["k"] = 0.02
    rig.ui.on_printer_update()
    assert len(rig.sent("extrusion_cali_sel")) == 2


def test_no_restore_while_busy_or_for_another_filament(rig):
    rig.store.set(K_STORE_KEY, {"2": {"filament_id": "Pcaf25a4", "cali_idx": 3}})
    tray = rig.data["ams"]["ams"][0]["tray"][1]
    tray["cali_idx"] = -1
    rig.blocker = "the printer is RUNNING"
    rig.ui.on_printer_update()
    assert rig.sent("extrusion_cali_sel") == []
    rig.blocker = None
    tray["tray_info_idx"] = "P64168d8"
    rig.ui.on_printer_update()
    assert rig.sent("extrusion_cali_sel") == []
