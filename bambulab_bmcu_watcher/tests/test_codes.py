import pytest

from bmcu_watcher import codes


def test_print_error_formats():
    assert codes.print_error_hex(83902621) == "0500409D"
    assert codes.format_print_error(0x0500409D) == "0500_409D"
    assert codes.format_print_error(50348044) == "0300_400C"


def test_hms_long_code():
    assert codes.hms_code(0x05000400, 0x00010044) == "0500040000010044"
    assert codes.format_hms("0500040000010044") == "0500_0400_0001_0044"


def test_parse_hms_skips_garbage_and_sorts():
    raw = [
        {"attr": 0x05010400, "code": 0x00010044},
        {"attr": 0x05000400, "code": 0x00010044},
        {"attr": "bad"},
        "nope",
    ]
    assert codes.parse_hms(raw) == ("0500040000010044", "0501040000010044")
    assert codes.parse_hms(None) == ()


@pytest.mark.parametrize(
    ("value", "expected"),
    [(0x0500409D, 0), (0x0503409D, 3), (0x0300400C, None)],
)
def test_ams_index(value, expected):
    assert codes.ams_index(value) == expected


def test_to_int():
    assert codes.to_int(5) == 5
    assert codes.to_int("83902621") == 83902621
    assert codes.to_int("0x0500409D") == 0x0500409D
    assert codes.to_int("x") is None
    assert codes.to_int(True) is None
    assert codes.to_int(None) is None


def test_descriptions():
    assert "AMS 2" in codes.describe_print_error(0x0502409D)
    assert codes.describe_print_error(codes.PRINT_ERROR_TASK_CANCELLED) == "task cancelled"
    assert "busy" in codes.describe_print_error(codes.PRINT_ERROR_DEVICE_BUSY)
    assert codes.describe_print_error(0x12345678) == "unknown"
    assert "AMS 1" in codes.describe_hms("0501040000010044")
    assert "verification" in codes.describe_hms(codes.HMS_MQTT_VERIFY_FAILED)
    assert codes.describe_hms("0300120000020001") == "unknown"


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("0700200000030001", "AMS A slot 1 ran out of filament; the printer uses up what is left"),
        ("0700200000020004", "AMS A slot 1 filament may be broken or stuck in the tool head"),
        ("0701230000020001", "AMS B slot 4 ran out of filament; insert new filament"),
        ("0700210000030002", "AMS A slot 2 ran out of filament; switched to a slot"),
    ],
)
def test_slot_hms_descriptions(code, expected):
    assert codes.describe_hms(code).startswith(expected)


def test_parse_slot_hms():
    assert codes.parse_slot_hms("0700200000030001") == codes.SlotHms(0, 0, "00030001")
    assert codes.parse_slot_hms("0703220000020004") == codes.SlotHms(3, 2, "00020004")
    assert codes.parse_slot_hms("0700240000020001") is None  # slot 5 does not exist
    assert codes.parse_slot_hms("0500040000010044") is None
    assert codes.parse_slot_hms("07002000000300") is None
    assert codes.parse_slot_hms("07002000000300XY") is None
    assert codes.describe_hms("0700200000099999") == "unknown"


def test_ams_print_error_descriptions():
    text = codes.describe_print_error(0x07008003)
    assert text.startswith("AMS A: failed to pull the filament out of the extruder")
    assert codes.describe_print_error(0x07018004).startswith(
        "AMS B: failed to pull the filament back"
    )
    assert codes.describe_print_error(0x07008099) == "unknown"
    assert codes.describe_print_error(0x03008003) == "unknown"
