from __future__ import annotations

import json
from datetime import date
from pathlib import Path

from broker_requests import __main__ as main
from conftest import ME, options


def test_preview_with_placeholders(tmp_path: Path) -> None:
    path = tmp_path / "options.json"
    path.write_text(json.dumps({"mode": "dry_run"}))
    lines: list[str] = []
    assert main.preview(path, out=lines.append, today=date(2026, 12, 7)) == 0
    text = "\n".join(lines)
    assert "NOTE: persons is empty: the preview uses a placeholder person" in text
    assert "27 mails to 16 brokers" in text
    # 27 requests, the example admonition and the example complaint
    assert text.count("Mein Zeichen: 2026-XXXXXXXX\nDatum: 07.12.2026") == 29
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
                persons=[{**ME, "address_brokers": False}],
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


class Recorder:
    def __init__(self, *, backfill: bool = False) -> None:
        self.calls: list[str] = []
        self.backfill = backfill

    def pdf_backfill_pending(self) -> bool:
        return self.backfill

    def backfill_pdfs(self, _reader: object) -> int:
        self.calls.append("pdfs")
        self.backfill = False
        return 0

    def check_deadlines(self) -> None:
        self.calls.append("deadlines")

    def check_inbox(self, _reader: object) -> int:
        self.calls.append("inbox")
        return 0

    def send_due(self) -> int:
        self.calls.append("send")
        return 0

    def check_profiles(self) -> int:
        self.calls.append("profiles")
        return 0


def test_the_mailbox_is_checked_before_sending() -> None:
    from datetime import UTC, datetime, timedelta

    from broker_requests import config
    from broker_requests.__main__ import Loop
    from conftest import options

    cfg = config.from_mapping(options())
    tracker = Recorder()
    published: list[bool] = []
    start = datetime(2026, 12, 7, 9, 0, tzinfo=UTC)
    loop = Loop(cfg, tracker, object(), lambda: published.append(True), now=start)  # type: ignore[arg-type]
    loop.tick(start)
    # a reply counts before overdue
    assert tracker.calls == ["inbox", "profiles", "deadlines", "send"]
    loop.tick(start + timedelta(minutes=1))
    # the mailbox every 30 minutes
    assert tracker.calls[4:] == ["profiles", "deadlines", "send"]
    loop.tick(start + timedelta(minutes=2), checking=True)
    assert tracker.calls[7:] == ["inbox", "profiles", "deadlines", "send"]
    loop.tick(start + timedelta(minutes=16))
    assert published == [True]
    dry = Loop(config.from_mapping(options(mode="dry_run")), Recorder(), object(), list)  # type: ignore[arg-type]
    dry.tick(start)
    assert dry.tracker.calls == ["deadlines"]  # type: ignore[attr-defined]


def test_a_failing_mailbox_check_does_not_stop_the_other_steps() -> None:
    from datetime import UTC, datetime

    from broker_requests import config
    from broker_requests.__main__ import Loop
    from conftest import options

    class Broken(Recorder):
        def check_inbox(self, _reader: object) -> int:
            self.calls.append("inbox")
            raise OSError("IMAP server unreachable")

    tracker = Broken()
    loop = Loop(config.from_mapping(options()), tracker, object(), list)  # type: ignore[arg-type]
    loop.tick(datetime(2026, 12, 7, 9, 0, tzinfo=UTC))
    assert tracker.calls == ["inbox", "profiles", "deadlines", "send"]


def test_earlier_pdfs_are_looked_up_after_the_mailbox_check() -> None:
    from datetime import UTC, datetime

    from broker_requests import config
    from broker_requests.__main__ import Loop
    from conftest import options

    tracker = Recorder(backfill=True)
    loop = Loop(config.from_mapping(options()), tracker, object(), list)  # type: ignore[arg-type]
    loop.tick(datetime(2026, 12, 7, 9, 0, tzinfo=UTC))
    assert tracker.calls == ["inbox", "pdfs", "profiles", "deadlines", "send"]
    loop.tick(datetime(2026, 12, 7, 10, 0, tzinfo=UTC))
    assert tracker.calls[5:] == ["inbox", "profiles", "deadlines", "send"]  # once done


def test_no_pdf_lookup_while_the_mailbox_fails() -> None:
    from datetime import UTC, datetime

    from broker_requests import config
    from broker_requests.__main__ import Loop
    from conftest import options

    class Broken(Recorder):
        def check_inbox(self, _reader: object) -> int:
            self.calls.append("inbox")
            raise OSError("IMAP server unreachable")

    tracker = Broken(backfill=True)
    loop = Loop(config.from_mapping(options()), tracker, object(), list)  # type: ignore[arg-type]
    loop.tick(datetime(2026, 12, 7, 9, 0, tzinfo=UTC))
    assert "pdfs" not in tracker.calls  # a failure there would count against a mail
