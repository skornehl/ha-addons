"""Refresh the bundled Datenanfragen.de snapshot.

Run from the app folder:

    .venv/bin/python scripts/update_datenanfragen.py [REF]

REF is a branch or commit of https://github.com/datenanfragen/data (default
master). The script prints e-mail changes against the current snapshot.
Review them, bump the app version and add a CHANGELOG entry.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "rootfs" / "usr" / "src"))

from broker_requests import directory


def main(argv: list[str]) -> int:
    ref = argv[1] if len(argv) > 1 else "master"
    new = directory.fetch(ref, with_templates=True)
    try:
        old = directory.load_bundled()
    except (OSError, ValueError):
        old = None
    data = new.to_json()
    directory.BUNDLED_PATH.write_text(
        json.dumps(data, indent=1, ensure_ascii=False, sort_keys=True) + "\n", "utf-8"
    )
    print(f"Snapshot {new.ref} ({new.ref_date}) with {len(new.companies)} records written.")
    if old is not None:
        for line in directory.email_changes(old, new) or ["no e-mail changes"]:
            print(line)
        changed = [t for t in new.templates if new.templates[t] != old.templates.get(t)]
        print("templates changed: " + (", ".join(changed) or "none"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
