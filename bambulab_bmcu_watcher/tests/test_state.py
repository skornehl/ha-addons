from bmcu_watcher.state import PrinterState, deep_merge


def test_deep_merge_merges_dicts_and_replaces_lists():
    target = {"a": {"b": 1, "c": [1, 2]}, "x": 1}
    deep_merge(target, {"a": {"c": [3]}, "y": {"z": 1}})
    assert target == {"a": {"b": 1, "c": [3]}, "x": 1, "y": {"z": 1}}


def test_deep_merge_does_not_alias_delta():
    delta = {"n": {"v": 1}}
    target: dict = {}
    deep_merge(target, delta)
    target["n"]["v"] = 2
    assert delta["n"]["v"] == 1


def test_state_keeps_fields_missing_from_deltas():
    state = PrinterState()
    assert not state.has_data
    state.merge(
        {
            "command": "push_status",
            "gcode_state": "IDLE",
            "print_error": 0,
            "hms": [],
            "subtask_name": "Cube",
        }
    )
    snap = state.merge({"command": "push_status", "print_error": 83902621})
    assert snap.gcode_state == "IDLE"
    assert snap.print_error == 0x0500409D
    assert snap.subtask_name == "Cube"
    assert not snap.busy
    snap = state.merge({"gcode_state": "RUNNING", "hms": [{"attr": 1, "code": 2}]})
    assert snap.busy
    assert snap.hms == ("0000000100000002",)


def test_home_flag_bits():
    from bmcu_watcher.state import FLAG_AMS_BACKUP, flag, home_flag

    assert home_flag({}) is None
    assert home_flag({"home_flag": "1024"}) == 1024
    assert home_flag({"home_flag": -1}) == 0xFFFFFFFF
    assert flag(1024, FLAG_AMS_BACKUP) is True
    assert flag(0, FLAG_AMS_BACKUP) is False
