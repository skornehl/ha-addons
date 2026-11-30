import logging

from bmcu_watcher.redact import (
    MASK,
    RedactingFormatter,
    Redactor,
    mask_serial,
    redact_url,
    url_scheme,
)

SERIAL = "01P00A123456789"
CODE = "ab12cd34"


def test_mask_serial_keeps_last_four():
    assert mask_serial(SERIAL) == "*" * 11 + "6789"
    assert mask_serial("123") == MASK


def test_redact_url_keeps_scheme_and_local_file_name():
    assert redact_url("ftp://192.168.1.50/cache/Cube.gcode.3mf") == "ftp://***/Cube.gcode.3mf"
    assert redact_url("file:///sdcard/Cube.3mf") == "file://***/Cube.3mf"
    assert redact_url("https://s3.example.com/x.3mf?X-Amz-Signature=abc") == "https://***"
    assert redact_url("no-scheme") == MASK
    assert redact_url("") == ""


def test_url_scheme():
    assert url_scheme("FTP://x/y") == "ftp"
    assert url_scheme("nope") is None
    assert url_scheme(None) is None


def test_payload_redaction_is_deep_and_does_not_mutate():
    original = {
        "print": {
            "command": "project_file",
            "url": "https://signed.example.com/a.3mf?token=secret",
            "subtask_name": "Cube",
            "ams_mapping": [0, 1],
            "password": CODE,
            "nested": [{"sn": SERIAL}, f"topic device/{SERIAL}/request"],
        }
    }
    redacted = Redactor([CODE], [SERIAL]).payload(original)
    body = redacted["print"]
    assert body["url"] == "https://***"
    assert body["password"] == MASK
    assert body["ams_mapping"] == [0, 1]
    assert body["nested"][0]["sn"].endswith("6789")
    assert SERIAL not in str(redacted)
    assert original["print"]["url"].startswith("https://signed")


def test_text_masks_secret_and_serial():
    red = Redactor([CODE], [SERIAL])
    assert red.text(f"code {CODE} serial {SERIAL}") == f"code {MASK} serial {mask_serial(SERIAL)}"


def test_formatter_masks_args_and_tracebacks():
    formatter = RedactingFormatter(Redactor([CODE], [SERIAL]), "%(message)s")
    try:
        raise RuntimeError(f"bad code {CODE}")
    except RuntimeError:
        record = logging.LogRecord(
            "x", logging.ERROR, __file__, 1, "serial %s", (SERIAL,), exc_info=True
        )
        import sys

        record.exc_info = sys.exc_info()
    out = formatter.format(record)
    assert CODE not in out
    assert SERIAL not in out


def test_add_secret_later():
    red = Redactor([CODE])
    red.add_secret("brokerpw")
    red.add_secret(None)
    assert red.text("pw brokerpw code ab12cd34") == f"pw {MASK} code {MASK}"
