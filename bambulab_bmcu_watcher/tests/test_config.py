import json

import pytest

from bmcu_watcher import config

VALID = {
    "printer_host": "192.168.1.50",
    "printer_serial": "01P00A123456789",
    "access_code": "ab12cd34",
    "log_level": "info",
}


def test_valid_options_use_default_codes():
    cfg = config.from_mapping(VALID)
    assert cfg.printer_host == "192.168.1.50"
    assert cfg.report_topic == "device/01P00A123456789/report"
    assert cfg.request_topic == "device/01P00A123456789/request"
    assert 0x0500409D in cfg.error_codes
    assert len(cfg.error_codes) == 4
    assert "0500040000010044" in cfg.suppress_hms_codes


def test_access_code_not_in_repr():
    assert "ab12cd34" not in repr(config.from_mapping(VALID))


def test_codes_are_normalised():
    cfg = config.from_mapping(
        {**VALID, "error_codes": ["0500409d"], "suppress_hms_codes": ["0500040000010044"]}
    )
    assert cfg.error_codes == frozenset({0x0500409D})


@pytest.mark.parametrize(
    ("override", "message"),
    [
        ({"printer_host": ""}, "printer_host is empty"),
        ({"printer_host": "mqtts://printer:8883/x"}, "plain IP address"),
        ({"printer_host": "[2001:db8::5]"}, "no brackets"),
        ({"printer_serial": "abc"}, "printer_serial"),
        ({"access_code": ""}, "access_code is empty"),
        ({"error_codes": ["xyz"]}, "error_codes has invalid entries: xyz"),
        ({"error_codes": "0500409D"}, "error_codes must be a list"),
        ({"log_level": "loud"}, "log_level"),
    ],
)
def test_invalid_options(override, message):
    with pytest.raises(config.ConfigError, match=message):
        config.from_mapping({**VALID, **override})


def test_all_problems_reported_together():
    with pytest.raises(config.ConfigError) as err:
        config.from_mapping({"printer_host": "", "printer_serial": "", "access_code": ""})
    assert str(err.value).count(";") == 2


def test_load_file(tmp_path):
    path = tmp_path / "options.json"
    path.write_text(json.dumps(VALID), encoding="utf-8")
    assert config.load(path).printer_serial == "01P00A123456789"


def test_load_missing_file(tmp_path):
    with pytest.raises(config.ConfigError, match="not found"):
        config.load(tmp_path / "missing.json")


def test_retry_options():
    cfg = config.from_mapping({**VALID, "mode": "retry", "max_retries": 5})
    assert cfg.mode == "retry"
    assert cfg.max_retries == 5
    assert config.from_mapping(VALID).mode == "observe"


def test_wait_before_a_resend_defaults_to_90_seconds():
    cfg = config.from_mapping(VALID)
    assert (cfg.retry_countdown_seconds, cfg.max_retries) == (90, 5)
    assert (
        config.from_mapping({**VALID, "retry_countdown_seconds": 120}).retry_countdown_seconds
        == 120
    )


def test_old_short_countdown_is_raised(caplog):
    """0.7.x defaulted to 3 s; resends that fast crashed the P1S network module."""
    cfg = config.from_mapping({**VALID, "retry_countdown_seconds": 3})
    assert cfg.retry_countdown_seconds == 90
    assert "retry_countdown_seconds 3 is shorter than 60 s" in caplog.text


@pytest.mark.parametrize(
    ("override", "message"),
    [
        ({"mode": "notify"}, "mode must be one of observe, retry"),
        ({"max_retries": 11}, "max_retries must be a whole number from 1 to 10"),
        ({"retry_countdown_seconds": True}, "retry_countdown_seconds"),
        ({"retry_countdown_seconds": 301}, "retry_countdown_seconds must be a whole number from 1"),
        ({"ready_timeout_seconds": "20"}, "ready_timeout_seconds"),
    ],
)
def test_invalid_retry_options(override, message):
    with pytest.raises(config.ConfigError, match=message):
        config.from_mapping({**VALID, **override})


def test_ha_options():
    cfg = config.from_mapping(
        {**VALID, "ha_mqtt_discovery": False, "notify_service": "notify.mobile_app_pixel"}
    )
    assert cfg.ha_mqtt_discovery is False
    assert cfg.notify_service == "notify.mobile_app_pixel"
    assert config.from_mapping(VALID).notify_service is None
    with pytest.raises(config.ConfigError, match="notify_service"):
        config.from_mapping({**VALID, "notify_service": "persistent_notification.create"})


def test_ipv6_without_brackets_is_fine():
    assert (
        config.from_mapping({**VALID, "printer_host": "2001:db8::5"}).printer_host == "2001:db8::5"
    )


def test_bambu_account_options():
    cfg = config.from_mapping(
        {**VALID, "bambu_email": " user@example.com ", "bambu_password": "not-a-real-password"}
    )
    assert cfg.bambu_email == "user@example.com"
    assert cfg.bambu_password == "not-a-real-password"
    assert "example.com" not in repr(cfg)
    assert "not-a-real-password" not in repr(cfg)
    plain = config.from_mapping(VALID)
    assert (plain.bambu_email, plain.bambu_password) == (None, None)
    with pytest.raises(config.ConfigError, match="bambu_email"):
        config.from_mapping({**VALID, "bambu_email": "not-an-address"})


def test_update_spools_on_refresh_is_off_by_default():
    assert config.from_mapping(VALID).update_spools_on_refresh is False
    options = {**VALID, "update_spools_on_refresh": True}
    assert config.from_mapping(options).update_spools_on_refresh is True
    with pytest.raises(config.ConfigError, match="update_spools_on_refresh"):
        config.from_mapping({**VALID, "update_spools_on_refresh": "yes"})
