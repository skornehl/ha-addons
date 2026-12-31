# Home Assistant App: Bambu Lab BMCU Helper

Watches a Bambu Lab printer with a
[BMCU](https://github.com/jarczakpawel/BMCU-C-PJARCZAK) (open-source AMS
replacement) for the `050X_409D` start error.

Since the P1 series firmware added authorization control, the printer often
rejects a print start when a BMCU is attached. Sending the same job again
usually works after one to three tries. The goal of this app is to spot that
error over the printer's local MQTT connection and resend the job for you,
without touching printer or BMCU firmware.

> **Status:** experimental. By default the app only observes. With
> `mode: retry` (needs developer mode on the printer) it acknowledges the BMCU
> start error and sends the job again. It adds a BMCU Helper device with
> status, counters, retry controls (max retries, send again, stop) and AMS
> switches to Home Assistant, can retry failed filament loads, and warns when
> the slot in use briefly reports "empty" during a print, an early sign of a
> jam. Its filament library estimates what is left on each spool.
> A guided cold pull for cleaning the nozzle is included but off by default and
> not tested on a real printer. See the Documentation tab.

## Tested with

| Printer | Firmware | Mode | Result |
| --- | --- | --- | --- |
| P1S with BMCU 11.00.00.00 (reports as `ams/0` AMS08) | 01.10.00.00 | LAN only, developer mode | Status reports readable. The request topic is not: the printer drops the connection right after the subscription. The printer's answer to `project_file` repeats the whole job (FTP URL, plate, `ams_mapping`, `ams_mapping2`, flags), so retry mode takes the job from there and resends it from the SD card (`file:///sdcard/…`); resending the `ftp://` address made the printer restart its network module. Bambu Studio shows the start error as `0500-409D` ("The firmware of AMS A does not match the printer"). |

Changes against the design notes: the job comes from the printer's answer
instead of the request topic; there is no `notify` mode (the app notifies
when a retry gives up, and the Bambu Lab integration already notifies on
errors); any new job from someone else ends a retry
cycle, so there is no separate `recent_foreign_dispatch_seconds` option.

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
