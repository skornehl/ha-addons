"""The stored spools."""

import pytest

from bmcu_watcher.spools import LibraryError, SpoolLibrary, clean_color
from bmcu_watcher.store import Store
from conftest import Clock


@pytest.fixture
def library(tmp_path):
    return SpoolLibrary(Store(tmp_path / "state.json"), wall_clock=Clock(5.0))


def test_add_update_and_reload(library, tmp_path):
    spool = library.add({"name": "  Acme   PLA ", "color": "#a1b2c3", "full": "750", "tare": ""})
    assert (spool.name, spool.color, spool.full, spool.remaining) == (
        "Acme PLA",
        "A1B2C3FF",
        750,
        750,
    )
    library.update(spool.id, {"note": "shelf", "tare": 210})
    library.remove(library.add({"name": "Gone"}).id)
    again = SpoolLibrary(Store(tmp_path / "state.json"))
    assert again.get("1") == library.get("1")
    assert again.add({"name": "Next"}).id == "3"  # numbers are never used twice


def test_run_out_and_refill(library):
    spool = library.add({"name": "Acme", "remaining": 30})
    library.use(spool.id, 40)
    assert library.get(spool.id).remaining == 0
    library.ran_out(spool.id, 12.34)
    assert (library.get(spool.id).emptied, library.get(spool.id).left_at_runout) == (5.0, 12.3)
    library.update(spool.id, {"remaining": 1000})
    assert library.get(spool.id).emptied is None


@pytest.mark.parametrize(
    "values",
    [
        {},
        {"name": " "},
        {"name": "x", "color": "red"},
        {"name": "x", "full": 0},
        {"name": "x", "remaining": -1},
        {"name": "x", "remaining": "nan"},
        {"name": "x", "remaining": True},
        {"name": "x", "remaining": "much"},
        {"name": "x", "tare": 99999},
        {"name": "x", "filament_id": "a b"},
        {"name": "x", "temp_min": 20},
        {"name": "x", "temp_max": "hot"},
    ],
)
def test_refuses_bad_values(library, values):
    with pytest.raises(LibraryError):
        library.add(values)
    assert len(library) == 0


def test_unknown_spool_and_colors(library):
    with pytest.raises(LibraryError):
        library.update("9", {"note": "x"})
    library.use("9", 5)
    library.ran_out("9", 5)
    assert library.get(None) is None
    assert clean_color("11223344") == "11223344"
    assert clean_color(None) == ""
