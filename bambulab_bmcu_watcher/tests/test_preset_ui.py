"""Preset selects, tray sensors and writing a preset to a tray."""

import json

import pytest

from bmcu_watcher.events import EntityCommand, ModeCommand
from bmcu_watcher.ha_bridge import HaBridge, route
from bmcu_watcher.preset_ui import NONE, PresetUi
from bmcu_watcher.presets import Catalog, parse
from bmcu_watcher.store import Store
from bmcu_watcher.trays import Tray, read_trays
from conftest import FakeLink

P1S = "Bambu Lab P1S 0.4 nozzle"
BASE = "bambulab_bmcu_watcher/01P00A123456789"


def item(name, filament_id, vendor="Sunlu", kind="PLA", temps=(210, 240)):
    return {
        "setting_id": f"PFUS{filament_id}",
        "name": f"{name} @{P1S}",
        "filament_vendor": vendor,
        "filament_id": filament_id,
        "filament_type": kind,
        "nozzle_temperature": list(temps),
    }


CATALOG = Catalog(
    parse(
        {
            "filament": {
                "private": [
                    item("Sunlu PLA 2.0 Silk", "Pcaf25a4"),
                    item("Sunlu PLA 2.0 Matte", "Pbdae90c"),
                    item("Sunlu PLA+ Black", "P64168d8"),
                    item("Elegoo PETG Pro Clear", "P1111111", vendor="Elegoo", kind="PETG"),
                ]
            }
        }
    )
)

PRINTER_DATA = {
    "ams": {
        "ams": [
            {
                "id": "0",
                "tray": [
                    {"id": "0", "tray_info_idx": "", "tray_type": "", "tray_color": "FFFFFF00"},
                    {
                        "id": "1",
                        "tray_info_idx": "Pcaf25a4",
                        "tray_type": "PLA",
                        "tray_color": "A03CF7FF",
                        "nozzle_temp_min": "210",
                        "nozzle_temp_max": "240",
                    },
                    {
                        "id": "2",
                        "tray_info_idx": "P64168d8",
                        "tray_type": "PLA",
                        "tray_color": "F72323FF",
                    },
                    {
                        "id": "3",
                        "tray_info_idx": "Pdeadbee",
                        "tray_type": "PLA",
                        "tray_color": "161616FF",
                    },
                ],
            }
        ]
    }
}


class FakeCloud:
    def __init__(self, catalog=CATALOG):
        self.catalog = catalog
        self.status = "ok"
        self.message = "4 presets for the P1S 0.4 mm"
        self.codes = []
        self.reloads = 0

    def submit_code(self, code):
        self.codes.append(code)

    def reload(self):
        self.reloads += 1


class UiRig:
    def __init__(self, data=PRINTER_DATA, blocker=None):
        self.data = data
        self.blocker = blocker
        self.cloud = FakeCloud()
        self.link = FakeLink()
        self.published = []
        self.ui = PresetUi(
            BASE,
            self.cloud,
            self.link,
            trays=lambda: read_trays(self.data),
            write_blocker=lambda: self.blocker,
            publish=self.published.append,
        )

    def states(self):
        return dict(self.ui.states())

    def options(self, key):
        for component, entity_key, config in self.ui.entities():
            if entity_key == key:
                assert component == "select"
                return config["options"]
        raise KeyError(key)

    def writes(self):
        return [
            p["print"]
            for p in self.link.published
            if p["print"]["command"] == "ams_filament_setting"
        ]


@pytest.fixture
def rig():
    return UiRig()


def test_read_trays():
    trays = read_trays(PRINTER_DATA)
    assert [t.index for t in trays] == [0, 1, 2, 3]
    assert trays[1] == Tray(1, "Pcaf25a4", "PLA", "A03CF7FF", 210, 240)
    assert read_trays({}) == []
    assert read_trays({"ams": {"ams": [{"id": "1", "tray": []}]}}) == []
    assert (
        read_trays({"ams": {"ams": [{"id": "0", "tray": [{"id": "x"}, {"id": "9"}, "?"]}]}}) == []
    )


def test_tray_sensors_show_preset_names(rig):
    states = rig.states()
    assert states[f"{BASE}/tray_1_filament"] == "not set"
    assert states[f"{BASE}/tray_2_filament"] == "Sunlu PLA 2.0 Silk"
    assert states[f"{BASE}/tray_3_filament"] == "Sunlu PLA+ Black"
    assert states[f"{BASE}/tray_4_filament"] == "Unknown (Pdeadbee)"
    attrs = json.loads(states[f"{BASE}/tray_2_filament/attributes"])
    assert attrs["vendor"] == "Sunlu" and attrs["color"] == "#A03CF7" and attrs["type"] == "PLA"
    assert attrs["preset"] == f"Sunlu PLA 2.0 Silk @{P1S}"


def test_missing_ams_reports_not_reported():
    states = UiRig(data={}).states()
    assert states[f"{BASE}/tray_1_filament"] == "not reported"


def test_chain_fills_step_by_step(rig):
    assert rig.options("preset_tray") == ["1", "2", "3", "4"]
    assert rig.options("preset_vendor") == [NONE, "Elegoo", "Sunlu"]
    assert rig.options("preset_line") == [NONE]
    assert rig.ui.handle("preset_vendor", "Sunlu")
    assert rig.options("preset_line") == [NONE, "PLA 2.0", "PLA+"]
    assert rig.options("preset_variety") == [NONE]
    rig.ui.handle("preset_line", "PLA 2.0")
    assert rig.options("preset_variety") == [NONE, "Matte", "Silk"]
    rig.ui.handle("preset_variety", "Matte")
    assert rig.ui.selected().filament_id == "Pbdae90c"
    assert rig.states()[f"{BASE}/selected_preset"] == "Sunlu PLA 2.0 Matte"
    assert rig.published[-1] is False  # variety only changes states
    assert True in rig.published  # option changes republish discovery


def test_single_options_choose_themselves(rig):
    rig.ui.handle("preset_vendor", "Elegoo")
    assert (rig.ui.line, rig.ui.variety) == ("PETG Pro", "Clear")
    rig.ui.handle("preset_vendor", "Sunlu")
    rig.ui.handle("preset_line", "PLA+")
    assert rig.ui.variety == "Black"


def test_changing_an_upper_select_clears_the_lower_ones(rig):
    rig.ui.handle("preset_vendor", "Sunlu")
    rig.ui.handle("preset_line", "PLA 2.0")
    rig.ui.handle("preset_variety", "Silk")
    rig.ui.handle("preset_vendor", "Sunlu")
    assert (rig.ui.line, rig.ui.variety) == (NONE, NONE)


def test_unknown_values_are_ignored(rig):
    rig.ui.handle("preset_vendor", "Nope")
    assert rig.ui.vendor == NONE
    rig.ui.handle("preset_tray", "7")
    assert rig.ui.tray == "1"
    assert not rig.ui.handle("something_else", "x")


def test_choosing_a_tray_shows_its_preset(rig):
    rig.ui.handle("preset_tray", "2")
    assert (rig.ui.vendor, rig.ui.line, rig.ui.variety) == ("Sunlu", "PLA 2.0", "Silk")
    rig.ui.handle("preset_tray", "4")  # unknown preset
    assert (rig.ui.vendor, rig.ui.line, rig.ui.variety) == (NONE, NONE, NONE)


def test_write_preset_keeps_the_tray_colour(rig):
    rig.ui.handle("preset_tray", "3")
    rig.ui.handle("preset_vendor", "Sunlu")
    rig.ui.handle("preset_line", "PLA 2.0")
    rig.ui.handle("preset_variety", "Silk")
    rig.ui.handle("write_preset", "PRESS")
    (write,) = rig.writes()
    assert write == {
        "sequence_id": write["sequence_id"],
        "command": "ams_filament_setting",
        "ams_id": 0,
        "tray_id": 2,
        "tray_info_idx": "Pcaf25a4",
        "tray_color": "F72323FF",
        "nozzle_temp_min": 210,
        "nozzle_temp_max": 240,
        "tray_type": "PLA",
    }
    assert len(write["sequence_id"]) == 5
    attrs = json.loads(rig.states()[f"{BASE}/selected_preset/attributes"])
    assert attrs["write_status"] == "tray 3 set to Sunlu PLA 2.0 Silk"


def test_write_is_refused_while_printing_or_without_a_choice():
    rig = UiRig(blocker="the printer is RUNNING")
    rig.ui.handle("write_preset", "PRESS")
    assert rig.writes() == []
    assert "choose vendor" in rig.ui.write_status
    rig.ui.handle("preset_vendor", "Elegoo")
    rig.ui.handle("write_preset", "PRESS")
    assert rig.writes() == []
    assert rig.ui.write_status == "not written: the printer is RUNNING"


def test_write_needs_the_tray_and_a_working_link():
    rig = UiRig(data={})
    rig.ui.handle("preset_vendor", "Elegoo")
    rig.ui.handle("write_preset", "PRESS")
    assert rig.writes() == []
    assert "does not report tray 1" in rig.ui.write_status
    rig = UiRig()
    rig.link.publish = lambda payload: False
    rig.ui.handle("preset_vendor", "Elegoo")
    rig.ui.handle("write_preset", "PRESS")
    assert "could not send" in rig.ui.write_status


def test_code_and_reload_go_to_the_cloud(rig):
    rig.ui.handle("bambu_code", " 123456 ")
    rig.ui.handle("bambu_code", "")
    rig.ui.handle("reload_presets", "PRESS")
    assert rig.cloud.codes == ["123456"]
    assert rig.cloud.reloads == 1
    assert rig.states()[f"{BASE}/bambu_code"] == ""


def test_catalog_change_drops_a_vanished_choice(rig):
    rig.ui.handle("preset_vendor", "Elegoo")
    rig.cloud.catalog = Catalog(
        parse({"filament": {"private": [item("Sunlu PLA 2.0 Silk", "P1")]}})
    )
    rig.ui.on_catalog_changed()
    assert rig.ui.vendor == "Sunlu"  # only one vendor left, so it is chosen
    assert rig.published[-1] is True


def test_printer_update_publishes_only_on_tray_changes(rig):
    rig.ui.on_printer_update()
    rig.ui.on_printer_update()
    assert rig.published == [False]


def test_cloud_status_sensor(rig):
    states = rig.states()
    assert states[f"{BASE}/cloud_login"] == "ok"
    attrs = json.loads(states[f"{BASE}/cloud_login/attributes"])
    assert attrs["presets_for_printer"] == 4


def test_bridge_publishes_provider_entities(tmp_path, rig):
    bridge = HaBridge(
        "01P00A123456789", "retry", Store(tmp_path / "s.json"), core=None, caller=None
    )
    bridge.add_provider(rig.ui)
    topics = [topic for topic, _ in bridge.discovery_messages()]
    assert (
        "homeassistant/select/bambulab_bmcu_watcher_01P00A123456789/preset_vendor/config" in topics
    )
    assert "homeassistant/text/bambulab_bmcu_watcher_01P00A123456789/bambu_code/config" in topics
    configs = dict(bridge.discovery_messages())
    tray = configs[
        "homeassistant/sensor/bambulab_bmcu_watcher_01P00A123456789/tray_2_filament/config"
    ]
    assert tray["default_entity_id"] == "sensor.bmcu_watcher_tray_2_filament"
    assert f"{BASE}/tray_2_filament" in dict(bridge.state_messages())


def test_route():
    assert route(BASE, f"{BASE}/mode/set", "retry") == ModeCommand("retry")
    assert route(BASE, f"{BASE}/mode/set", "bogus") is None
    assert route(BASE, f"{BASE}/preset_vendor/set", "Sunlu") == EntityCommand(
        "preset_vendor", "Sunlu"
    )
    assert route(BASE, f"{BASE}/a/b/set", "x") is None
    assert route(BASE, "other/preset_vendor/set", "x") is None
