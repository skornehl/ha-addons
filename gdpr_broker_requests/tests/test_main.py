from __future__ import annotations

import json
from datetime import date
from pathlib import Path

from broker_requests import __main__ as main
from conftest import options


def test_preview_with_placeholders(tmp_path: Path) -> None:
    path = tmp_path / "options.json"
    path.write_text(json.dumps({"mode": "dry_run"}))
    lines: list[str] = []
    assert main.preview(path, out=lines.append, today=date(2026, 12, 7)) == 0
    text = "\n".join(lines)
    assert "NOTE: full_name, email, address not set" in text
    assert "28 mails to 16 brokers" in text
    # 28 requests, the example admonition and the example complaint
    assert text.count("Mein Zeichen: 2026-XXXXXXXX\nDatum: 07.12.2026") == 30
    assert "===== letter only, not sent: Ikadis Finance GmbH" in text
    assert "example admonition" in text and "example complaint draft" in text
    assert "Max Mustermann" in text
    for markup in ("{", "[has_fields>", "<italic>", "[optional"):
        assert markup not in text


def test_preview_respects_packs_and_custom(tmp_path: Path) -> None:
    path = tmp_path / "options.json"
    path.write_text(
        json.dumps(
            options(
                mode="dry_run",
                address_brokers=False,
                exclude_brokers=["schufa"],
                custom_brokers=[{"name": "Muster AG", "email": "dsb@muster.example"}],
            )
        )
    )
    lines: list[str] = []
    main.preview(path, out=lines.append, with_drafts=False)
    text = "\n".join(lines)
    assert "datenschutz@schufa.de" not in text
    assert "datenschutz@acxiom.com" not in text
    assert "To: dsb@muster.example" in text
    assert "letter only" not in text
