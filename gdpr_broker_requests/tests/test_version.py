"""The app reports the version Home Assistant shows."""

from __future__ import annotations

import re
from pathlib import Path

from broker_requests import __version__


def test_version_matches_the_app_config() -> None:
    config = (Path(__file__).parent.parent / "config.yaml").read_text(encoding="utf-8")
    match = re.search(r'^version: "([^"]+)"$', config, re.MULTILINE)
    assert match is not None
    assert __version__ == match.group(1)
