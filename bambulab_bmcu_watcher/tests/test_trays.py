"""Reading the BMCU slots from the printer state."""

from bmcu_watcher.trays import Tray, active_slot, read_trays


def test_empty_follows_the_state_when_reported():
    assert Tray(0, "Pbcd8308", "PETG", "FFFFFF00", 220, 240, state=3).empty is False
    assert Tray(0, "Pbcd8308", "PETG", "FFFFFF00", 220, 240, state=0).empty is True
    assert Tray(0, "", "", "", None, None, state=3).empty is False


def test_empty_without_state_means_no_filament_info():
    assert Tray(0, "", "", "", None, None).empty is True
    assert Tray(0, "", "PLA", "", None, None).empty is False


def test_read_trays_keeps_the_state():
    data = {"ams": {"ams": [{"id": "0", "tray": [{"id": "0", "state": 0}, {"id": "1"}]}]}}
    first, second = read_trays(data)
    assert (first.state, first.empty) == (0, True)
    assert (second.state, second.empty) == (None, True)


def test_active_slot():
    assert active_slot({"ams": {"tray_now": "0"}}) == 0
    assert active_slot({"ams": {"tray_now": 3}}) == 3
    assert active_slot({"ams": {"tray_now": "254"}}) is None
    assert active_slot({"ams": {"tray_now": "255"}}) is None
    assert active_slot({"ams": {}}) is None
    assert active_slot({}) is None
