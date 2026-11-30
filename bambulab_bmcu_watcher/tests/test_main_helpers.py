from bmcu_watcher import config
from bmcu_watcher.__main__ import diagnostics_directory, resolve_mode
from bmcu_watcher.store import Store

VALID = {"printer_host": "192.0.2.1", "printer_serial": "01P00A123456789", "access_code": "x"}


def test_mode_from_home_assistant_wins_until_option_changes(tmp_path):
    store = Store(tmp_path / "state.json")
    cfg = config.from_mapping({**VALID, "mode": "observe"})
    assert resolve_mode(cfg, store) == "observe"
    store.set("mode", {"value": "retry", "option": "observe"})
    assert resolve_mode(cfg, store) == "retry"
    changed = config.from_mapping({**VALID, "mode": "retry"})
    store.set("mode", {"value": "observe", "option": "observe"})
    assert resolve_mode(changed, store) == "retry"


def test_diagnostics_move_to_public_folder(tmp_path):
    public = tmp_path / "config"
    private = tmp_path / "data" / "diagnostics"
    private.mkdir(parents=True)
    (private / "2026-11-30.jsonl").write_text("{}\n")
    assert diagnostics_directory(tmp_path / "missing", private) == private
    public.mkdir()
    target = diagnostics_directory(public, private)
    assert target == public / "diagnostics"
    assert (target / "2026-11-30.jsonl").read_text() == "{}\n"
    assert not list(private.glob("*.jsonl"))


def test_option_change_clears_the_select_choice(tmp_path):
    """observe -> select retry -> option retry -> option observe must end in observe."""
    store = Store(tmp_path / "state.json")
    store.set("mode", {"value": "retry", "option": "observe"})
    assert resolve_mode(config.from_mapping({**VALID, "mode": "retry"}), store) == "retry"
    assert resolve_mode(config.from_mapping({**VALID, "mode": "observe"}), store) == "observe"
