# Home Assistant App: Bambu Lab BMCU Watcher

Watches a Bambu Lab printer with a
[BMCU](https://github.com/jarczakpawel/BMCU-C-PJARCZAK) (open-source AMS
replacement) for the `050X_409D` start error.

Since the P1 series firmware added authorization control, the printer often
rejects a print start when a BMCU is attached. Sending the same job again
usually works after one to three tries. The goal of this app is to spot that
error over the printer's local MQTT connection and resend the job for you,
without touching printer or BMCU firmware.

> **Status:** experimental. Version 0.2 only observes: it logs print jobs,
> print errors and HMS codes and explains each BMCU start error. The automatic
> retry follows in a later version. See the Documentation tab.

## Tested with

| Printer | Firmware | Mode | Result |
| --- | --- | --- | --- |
| P1S with BMCU 11.00.00.00 | 01.10.00.00 | LAN only, developer mode | Status reports readable. The request topic is not: the printer drops the connection right after the subscription. Print error code still to be confirmed. |

## Development

```bash
cd bambulab_bmcu_watcher
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/pytest
.venv/bin/ruff check . && .venv/bin/ruff format --check . && .venv/bin/mypy
```

The design notes (in German) are in [docs/HANDOVER.md](docs/HANDOVER.md).
They were written for a standalone repository; the app now lives here.

## License

Copyright (C) 2026 Sebastian Kornehl

This app is licensed under the GNU Affero General Public License v3.0 or later
(AGPL-3.0-or-later), see [LICENSE](LICENSE). The rest of this repository is
MIT licensed.
