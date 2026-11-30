"""Parsing and grouping of the account's own filament presets (made-up data)."""

import pytest

from bmcu_watcher.presets import Catalog, Preset, details_fit, needs_details, parse, split_name

P1S = "Bambu Lab P1S 0.4 nozzle"


def item(name, filament_id, vendor="Sunlu", kind="PLA", temps=(210, 240), *, setting_id=None):
    return {
        "setting_id": setting_id or f"PFUS{filament_id}",
        "name": name,
        "filament_vendor": vendor,
        "filament_id": filament_id,
        "filament_type": kind,
        "nozzle_temperature": list(temps),
    }


SETTINGS = {
    "filament": {
        "private": [
            item(f"Sunlu PLA 2.0 Silk @{P1S}", "Pcaf25a4"),
            item(f"Sunlu PLA 2.0 Matte @{P1S}", "Pbdae90c"),
            item(f"Sunlu PLA+ Black @{P1S}", "P64168d8"),
            item("Sunlu PLA 2.0 Silk @Bambu Lab X1 Carbon 0.6 nozzle", "Pcaf25a4"),
            item(f"Elegoo PETG Pro Clear @{P1S}", "P1111111", vendor="Elegoo", kind="PETG"),
            item("Generic TPU", "P2222222", vendor="", kind="TPU", setting_id="PFUSnoprinter"),
            item("Broken", ""),
        ],
        "public": [item("Bambu PLA Basic", "GFA00", vendor="Bambu Lab")],
    }
}


def test_parse_keeps_own_presets_and_marks_the_ones_for_the_p1s():
    presets = parse(SETTINGS)
    names = [p.full_name for p in presets]
    assert f"Sunlu PLA 2.0 Silk @{P1S}" in names
    assert all(p.filament_id != "GFA00" for p in presets)  # public presets stay out
    assert len(presets) == 6
    by_name = {p.full_name: p for p in presets}
    assert by_name[f"Sunlu PLA 2.0 Silk @{P1S}"].fits
    assert not by_name["Sunlu PLA 2.0 Silk @Bambu Lab X1 Carbon 0.6 nozzle"].fits
    assert not by_name["Generic TPU"].fits
    silk = by_name[f"Sunlu PLA 2.0 Silk @{P1S}"]
    assert (silk.temp_min, silk.temp_max, silk.type) == (210, 240, "PLA")


def test_preset_without_printer_fits_when_its_details_say_so():
    assert needs_details({"name": "Generic TPU"})
    assert not needs_details({"name": f"Sunlu PLA @{P1S}"})
    assert details_fit({"setting": {"compatible_printers": [P1S, "Bambu Lab X1C 0.4 nozzle"]}})
    assert details_fit({"setting": {"compatible_printers": ""}})  # empty = all printers
    assert not details_fit({"setting": {"compatible_printers": ["Bambu Lab A1 0.4 nozzle"]}})
    presets = parse(SETTINGS, fitting_details=["PFUSnoprinter"])
    tpu = next(p for p in presets if p.name == "Generic TPU")
    assert tpu.fits
    assert tpu.vendor == "Other"


@pytest.mark.parametrize(
    ("name", "vendor", "kind", "expected"),
    [
        ("Sunlu PLA 2.0 Silk", "Sunlu", "PLA", ("PLA 2.0", "Silk")),
        ("Sunlu PLA+ Black", "Sunlu", "PLA", ("PLA+", "Black")),
        ("Elegoo PETG Pro Clear", "Elegoo", "PETG", ("PETG Pro", "Clear")),
        ("Sunlu PLA", "Sunlu", "PLA", ("PLA", "Standard")),
        ("My Silk PLA V2 gold", "Other", "PLA", ("PLA V2", "My Silk gold")),
        ("sunlu pla 2.0 silk", "Sunlu", "PLA", ("pla 2.0", "silk")),
        ("Sunlu", "Sunlu", "PLA", ("PLA", "Standard")),
    ],
)
def test_split_name(name, vendor, kind, expected):
    preset = Preset(name, "P0", "S0", vendor, kind, None, None, P1S, True)
    assert split_name(preset) == expected


def test_catalog_tree_and_lookup():
    catalog = Catalog(parse(SETTINGS))
    assert catalog.vendors() == ["Elegoo", "Sunlu"]
    assert catalog.lines("Sunlu") == ["PLA 2.0", "PLA+"]
    assert catalog.varieties("Sunlu", "PLA 2.0") == ["Matte", "Silk"]
    silk = catalog.find("Sunlu", "PLA 2.0", "Silk")
    assert silk is not None and silk.filament_id == "Pcaf25a4"
    assert catalog.locate("Pcaf25a4") == ("Sunlu", "PLA 2.0", "Silk")
    assert catalog.locate("P2222222") is None  # does not fit the P1S
    # names work for every own preset, the P1S variant wins for shared ids
    assert catalog.get("Pcaf25a4").printer == P1S
    assert catalog.get("P2222222").name == "Generic TPU"
    assert catalog.get("Pnothere") is None
    assert (len(catalog), catalog.fitting) == (6, 4)


def test_duplicate_varieties_get_the_filament_id():
    settings = {
        "filament": {
            "private": [
                item(f"Sunlu PLA Silk @{P1S}", "Paaaaaaa"),
                item(f"Sunlu  PLA Silk @{P1S}", "Pbbbbbbb"),
            ]
        }
    }
    catalog = Catalog(parse(settings))
    assert catalog.varieties("Sunlu", "PLA") == ["Silk", "Silk (Paaaaaaa)"]


def test_catalog_survives_a_json_round_trip_and_bad_data():
    catalog = Catalog(parse(SETTINGS), fetched_at=123.0)
    again = Catalog.from_json(catalog.to_json())
    assert again.fetched_at == 123.0
    assert again.vendors() == catalog.vendors()
    assert len(Catalog.from_json(None)) == 0
    assert len(Catalog.from_json({"presets": [{"bogus": 1}]})) == 0


def test_odd_values_do_not_break_parsing():
    settings = {
        "filament": {
            "private": [
                {"name": f"X PLA @{P1S}", "filament_id": "P3", "nozzle_temperature": ["200", None]},
                {"name": f"Y PLA @{P1S}", "filament_id": "P4", "nozzle_temperature": "x"},
                "not a dict",
            ]
        }
    }
    presets = parse(settings)
    assert [(p.temp_min, p.temp_max) for p in presets] == [(200, None), (None, None)]
    assert parse({}) == []
    assert parse({"filament": {"private": "nope"}}) == []
