from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest

from broker_requests import config
from conftest import ADDRESS, EMAIL, ME, NAME, OLD_ADDRESS, options, person_options


def test_full_options() -> None:
    cfg = config.from_mapping(options())
    assert cfg.mode == "send"
    assert not cfg.dry_run
    assert cfg.identity.birth_date == date(1970, 1, 1)
    assert cfg.identity.previous_addresses == (OLD_ADDRESS,)
    assert cfg.smtp is not None and cfg.smtp.from_address == EMAIL
    # IMAP falls back to the SMTP login
    assert cfg.imap is not None and cfg.imap.username == "max"
    assert cfg.imap.password == "secret-smtp"
    assert cfg.packs == ("address-brokers", "credit-agencies")
    assert cfg.warnings == ()


def test_repr_hides_personal_data_and_passwords() -> None:
    text = repr(config.from_mapping(options()))
    for secret in (NAME, EMAIL, ADDRESS, OLD_ADDRESS, "1970", "secret-smtp"):
        assert secret not in text


def test_dry_run_without_identity_uses_placeholders() -> None:
    cfg = config.from_mapping({"mode": "dry_run"})
    assert cfg.dry_run
    assert cfg.identity.placeholder
    assert cfg.identity.birth_date == config.PLACEHOLDER_BIRTH_DATE
    assert any("placeholder" in w for w in cfg.warnings)
    assert cfg.smtp is None and cfg.imap is None


def test_send_needs_identity_and_smtp() -> None:
    with pytest.raises(config.ConfigError) as err:
        config.from_mapping(options(persons=[{**ME, "full_name": ""}], smtp_host=""))
    assert "full_name" in str(err.value)
    assert "smtp_host" in str(err.value)


def test_send_without_imap_warns() -> None:
    cfg = config.from_mapping(options(imap_host=""))
    assert cfg.imap is None
    assert any("IMAP" in w for w in cfg.warnings)


@pytest.mark.parametrize("value", ["1970-01-31", "31.01.1970"])
def test_birth_date_formats(value: str) -> None:
    cfg = config.from_mapping(person_options(birth_date=value))
    assert cfg.identity.birth_date == date(1970, 1, 31)


def test_birth_date_optional_in_send_mode() -> None:
    assert config.from_mapping(person_options(birth_date="")).identity.birth_date is None


@pytest.mark.parametrize(
    ("overrides", "fragment"),
    [
        ({"persons": [{**ME, "birth_date": "31/01/1970"}]}, "persons max: birth_date"),
        ({"email": "not-an-address"}, "email"),
        ({"mode": "fire"}, "mode"),
        ({"smtp_security": "tls13"}, "smtp_security"),
        ({"smtp_password": ""}, "smtp_password"),
        ({"resend_months": 99}, "resend_months"),
        ({"notify_service": "mobile_app"}, "notify_service"),
        ({"custom_brokers": [{"name": "X", "email": "x"}]}, "custom_brokers"),
        ({"custom_brokers": [{"name": "X", "email": "a@b.de", "requests": "delete"}]}, "requests"),
    ],
)
def test_invalid_values(overrides: dict[str, object], fragment: str) -> None:
    with pytest.raises(config.ConfigError, match=fragment):
        config.from_mapping(options(**overrides))


def test_custom_brokers() -> None:
    cfg = config.from_mapping(
        options(
            custom_brokers=[
                {"name": "Muster Adressen GmbH", "email": "privacy@muster.example"},
                {
                    "name": "Bonitas AG",
                    "email": "dsb@bonitas.example",
                    "requests": "access, access",
                },
            ]
        )
    )
    first, second = cfg.custom_brokers
    assert first.slug == "custom-muster-adressen-gmbh"
    assert first.requests == ("erasure", "objection")
    assert first.source == "custom"
    assert second.requests == ("access",)


def test_packs_and_excludes() -> None:
    cfg = config.from_mapping(
        options(
            persons=[{**ME, "address_brokers": False}],
            exclude_brokers=["SCHUFA", " "],
        )
    )
    assert cfg.packs == ("credit-agencies",)
    assert cfg.exclude_brokers == frozenset({"schufa"})


def test_more_address_brokers_per_person() -> None:
    cfg = config.from_mapping(
        options(persons=[ME, {**ME, "id": "erika", "more_address_brokers": True}])
    )
    me, erika = cfg.persons
    assert me.packs == ("address-brokers", "credit-agencies")  # off by default
    assert erika.packs == ("address-brokers", "credit-agencies", "more-address-brokers")
    assert cfg.packs == ("address-brokers", "credit-agencies", "more-address-brokers")
    with pytest.raises(config.ConfigError, match="more_address_brokers must be true or false"):
        config.from_mapping(person_options(more_address_brokers="yes"))


def test_more_credit_agencies_per_person() -> None:
    cfg = config.from_mapping(
        options(persons=[ME, {**ME, "id": "erika", "more_credit_agencies": True}])
    )
    me, erika = cfg.persons
    assert me.packs == ("address-brokers", "credit-agencies")  # off by default
    assert erika.packs == ("address-brokers", "credit-agencies", "more-credit-agencies")
    with pytest.raises(config.ConfigError, match="more_credit_agencies must be true or false"):
        config.from_mapping(person_options(more_credit_agencies="yes"))


def test_ssl_ports_default() -> None:
    raw = options(smtp_security="ssl")
    del raw["smtp_port"]
    assert config.from_mapping(raw).smtp.port == 465  # type: ignore[union-attr]


def test_the_other_modes_standard_port_is_swapped() -> None:
    cfg = config.from_mapping(options(smtp_security="ssl", imap_security="starttls"))
    assert cfg.smtp is not None and cfg.smtp.port == 465
    assert cfg.imap is not None and cfg.imap.port == 143
    assert any("smtp_port 587" in w for w in cfg.warnings)
    custom = config.from_mapping(options(smtp_security="ssl", smtp_port=2465))
    assert custom.smtp is not None and custom.smtp.port == 2465


def test_redact_hides_your_address_and_logins() -> None:
    cfg = config.from_mapping(options(smtp_username="max.login@example.org"))
    text = cfg.redact(
        f"553 <{EMAIL.upper()}>: rejected for MAX.LOGIN@example.org ({NAME}); "
        "datenschutz@acme.example unknown"
    )
    assert EMAIL.lower() not in text.lower() and "max.login" not in text.lower()
    assert NAME not in text
    assert "datenschutz@acme.example" in text  # the broker's address stays


def test_load_from_file(tmp_path: Path) -> None:
    path = tmp_path / "options.json"
    path.write_text(json.dumps(options()))
    assert config.load(path).identity.name == NAME
    with pytest.raises(config.ConfigError):
        config.load(tmp_path / "missing.json")


def test_marketing_traders_per_person() -> None:
    cfg = config.from_mapping(
        options(persons=[ME, {**ME, "id": "erika", "marketing_traders": True}])
    )
    me, erika = cfg.persons
    assert me.packs == ("address-brokers", "credit-agencies")  # off by default
    assert erika.packs == ("address-brokers", "credit-agencies", "marketing-traders")
    with pytest.raises(config.ConfigError, match="marketing_traders must be true or false"):
        config.from_mapping(person_options(marketing_traders="yes"))


# other e-mail addresses ----------------------------------------------------------

WORK = "max@firma.example"


def test_other_emails_are_read_checked_and_deduplicated() -> None:
    cfg = config.from_mapping(
        person_options(other_emails=[WORK, " ", WORK.upper(), "old@x.example"])
    )
    assert cfg.identity.other_emails == (WORK, "old@x.example")
    cfg = config.from_mapping(person_options(other_emails=f"{WORK}, old@x.example"))
    assert cfg.identity.other_emails == (WORK, "old@x.example")
    with pytest.raises(config.ConfigError, match="other_emails has an entry"):
        config.from_mapping(person_options(other_emails=["no-address"]))
    assert config.from_mapping(options()).identity.other_emails == ()


def test_redact_and_repr_hide_other_emails() -> None:
    cfg = config.from_mapping(person_options(other_emails=[WORK]))
    assert WORK not in cfg.redact(f"550 <{WORK}> unknown")
    assert WORK not in repr(cfg)


def test_options_of_the_growbots_form_are_gone() -> None:
    """submit_web_forms and open_confirmation_links were only for Growbots' form: a
    leftover setting does nothing and does not stop the app."""
    cfg = config.from_mapping(options(submit_web_forms=True, open_confirmation_links=False))
    assert not hasattr(cfg, "submit_web_forms")
    assert any(w.startswith("submit_web_forms is gone") for w in cfg.warnings)
    assert not any("open_confirmation_links" in w for w in cfg.warnings)  # off: nothing to say
