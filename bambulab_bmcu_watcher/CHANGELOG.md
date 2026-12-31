# Changelog

## 0.12.0

- New, **experimental and off by default**: a guided cold pull for cleaning the nozzle with a piece of PLA (option `cold_pull_enabled`). The page of the app leads through it step by step: the app heats, pushes filament through and cools, you pull. It needs developer mode. **It has not been tried on a real printer yet**; stay at the printer, above all the first time, and read "Cold pull" in the documentation first. Use it at your own risk.
- The heater is switched off on every way out: stop button, time limit, error, lost connection (as soon as the printer answers again), end or restart of the app. While a cold pull runs the app sends nothing else: no retry, no "Send last job again", no load retry, no slot or AMS settings.
- With the option on there are also a sensor and a stop button in Home Assistant and the event `bambulab_bmcu_watcher_cold_pull`. There is no start button in Home Assistant on purpose.
- When the app is stopped it now has up to 10 instead of 3 seconds to finish. It only uses them during a cold pull.

## 0.11.0

- New option `update_spools_on_refresh` (off by default): the spools in the filament library get the nozzle temperatures of their preset every time the presets are read, at start, once a day and on "Reload presets", and not only with **Update profiles**. Name, material, colour and weight stay, the log names every changed spool with the old temperatures, and nothing is sent to the printer. The app does not ask the Bambu Cloud more often than before.

## 0.10.0

- Filament library: the page shows when your filament presets were last read from the Bambu Cloud and has a button **Update profiles** to read them now, for example after you added presets in Bambu Studio. Until now the page did not say why "Take over from" had no presets.
- Updating also gives the spools the nozzle temperatures their preset has now. Name, material, colour and weight stay, and nothing is sent to the printer. The log names every changed spool with the old temperatures.
- Putting a spool into its slot again also writes it to the printer when only the nozzle temperatures differ.
- Bambu Cloud: when the cloud rejects a login that just succeeded, the app tries again after an hour instead of at once and without end. An answer without a preset list no longer clears the saved presets, and a preset whose details cannot be read stays in the list.

## 0.9.0

- Filament library: the app now has its own page (Open web UI) with your spools and an estimate of what is left on each. Put a spool into a slot and every print takes its weight off it, also a stopped print and a print that changes to another spool in the middle.
- The weight of a print comes from the sensor of the Bambu Lab integration (ha-bambulab), so the app loads nothing from the printer. Without that sensor the library works, but nothing is taken off.
- When a slot runs out, its spool is set to empty and the page shows how far off the estimate was. A slot that still reports a spool (a jam) changes nothing.
- Putting a spool into a slot writes its filament and colour to the printer. While printing only slots the print does not use are written.
- New entities: filament left and a spool select per slot. The attributes say what the running print still needs, whether the spool lasts and which slot takes over.
- New event `bambulab_bmcu_watcher_filament_short` when a spool will probably not last for the running print.

## 0.8.0

- The app now waits 90 s after a BMCU start error before it sends the job again, instead of 3 s after the printer is ready. Field data from a P1S (2026-11-30 to 12-02): of 11 resends 5–7 s after a `0500_409D`, 1 printed, 3 got the error again and 7 made the printer restart its network module. Of 8 starts 75–262 s after the error, 4 printed and none restarted anything.
- `retry_countdown_seconds` now counts from the error: default 90, 60 to 300 in Home Assistant. A value below 60 s (such as the old default 3) is raised to 90 s with a warning in the log.
- `max_retries` defaults to 5 on new installations, since each start only has about a 50 % chance. A value set in Home Assistant is kept.
- After the printer restarted its network module the app waits 30 s instead of 10 s before the next attempt.
- "Send last job again" sends right away once 90 s have passed since the last BMCU error.

## 0.7.0

- Retry controls in Home Assistant: numbers for max retries and the wait before a resend (they override the app options until those change), a "Send last job again" button with a "Last job" sensor that says whether and why not, and a "Stop retry" button.
- Filament load retries (off by default): after a failed filament load (`07xx_8005`, `_8006`, `_8010`) during a print the app presses "Retry" for you, up to the set number of times per print. Events `bambulab_bmcu_watcher_load_retry` and `_load_retry_exhausted`.
- Switches for the printer's AMS filament backup and filament tangle detection (the latter only when the printer supports it).
- K profiles: when the printer keeps them, a select offers its profiles for the chosen preset, "Write preset to tray" selects it, and the app selects it again when the tray falls back to the default.
- Print time, prints and feed dropouts per slot as sensors.
- The printer's own log lines about the AMS are logged when it sends them.

## 0.6.1

- Renamed to **Bambu Lab BMCU Helper**; the Home Assistant device is now "BMCU Helper (serial)". Slug, entity IDs (`*.bmcu_watcher_*`), events (`bambulab_bmcu_watcher_*`), MQTT topics and the folder keep the old name, so nothing has to be set up again and automations keep working.

## 0.6.0

- Warning about jams at the BMCU: when the slot in use reports "empty" for a moment while printing, the app logs a warning, counts it in the new sensor "Feed dropouts" and fires `bambulab_bmcu_watcher_feed_warning`. On 2026-12-01 a jammed filament caused three such reports eleven minutes before the printer paused.
- When the printer reports a slot as run out during a print, the app fires `bambulab_bmcu_watcher_runout` and says whether the slot still reports a spool, which points to a jam rather than an empty spool.
- Short texts for the AMS slot HMS codes and the AMS print errors `07xx_8001` to `_8007` in the log, instead of "unknown".

## 0.5.1

- When the printer drops the connection after a resend and comes back idle without an error (the P1S sometimes restarts its network module then), the app waits 10 s and sends the job once more, as the next attempt. Every start right after such a restart has worked so far; on 2026-12-01 07:27 the job had to be restarted by hand instead.

## 0.5.0

- Filament presets from the Bambu Cloud: with the new options `bambu_email` and `bambu_password` the app reads your own filament presets (the ones Bambu Studio syncs) once a day, at start and on "Reload presets". Printing stays on the LAN. A login code from the e-mail goes into the new text entity "Bambu login code".
- Selects tray -> vendor -> product line -> variety and a "Write preset to tray" button, which sends `ams_filament_setting` for the chosen tray and keeps its colour. Only while the printer is idle and no retry runs.
- Sensors "Tray 1-4 filament" with the preset name instead of the raw id, and "Bambu Cloud login" with the login state. Event `bambulab_bmcu_watcher_cloud_login` when that state changes.

## 0.4.0

- Home Assistant device "BMCU Watcher" through MQTT discovery (Mosquitto app): status, last error, retry counters, request topic and connection sensors, and a select to switch between `observe` and `retry` without a restart.
- Events `bambulab_bmcu_watcher_error`, `_retry`, `_success`, `_exhausted` and `_aborted` for automations.
- A notification in Home Assistant when a retry gives up or developer mode is missing; optionally also to a `notify_service`.
- Diagnostic files now live in the app's own folder under `/addon_configs`, so they can be opened with Samba or a file editor. Existing files are moved there.

## 0.3.4

- A new job sent while the printer still showed FINISH (or a cancel code) from the previous print was taken as already finished and never retried ("Not retrying: the job '…' was already handled"). A job now only counts as finished or cancelled after it was seen preparing or printing.
- A BMCU error on a job with a different name than the one the app saw is not retried.
- The log says why a job is no longer resent.

## 0.3.3

- Retry resends the job from the SD card (`file:///sdcard/<file>`) instead of the slicer's `ftp://` upload address, and leaves out the upload's `file` and `md5` fields. A second command with the `ftp://` address restarted the P1S network module twice, with long and with short sequence ids; the same file started from the SD card printed right away.
- After a lost connection following the resend, the app waits up to 90 s for the printer to come back before it gives up on checking the print.

## 0.3.2

- Commands from the app use short sequence ids (10000–19999) like Bambu Studio's. On the first real retry the P1S accepted the resent job with a ten-digit id, sent no status for 54 s, restarted its network module and stayed idle. Studio's command, identical except for the id, had started the print.
- If the connection drops after the resend, the app checks whether the print started once the printer is back, instead of stopping right away. It never sends the job again because of that; if the printer stays idle it reports that it may have restarted.
- The start log no longer says that print jobs will not be visible when the request topic is blocked.

## 0.3.1

- A new print job that reuses the sequence id of an earlier one (slicers restart their counters) is no longer taken for a duplicate, so retry never resends the earlier job instead.
- A job is no longer resent once it printed for a minute, finished, was cancelled, or the printer started another job (for example from the touchscreen). Before, a BMCU error on such a later print could resend the last slicer job.
- The request topic is checked again after 24 hours on the next reconnect, not only after an app restart.
- `printer_host` rejects IPv6 addresses in brackets, which the connection cannot use.
- The log no longer claims that jobs cannot be resent when the request topic is blocked.

## 0.3.0

- Retry mode (`mode: retry`, needs developer mode on the printer): on a BMCU start error the app acknowledges the error, waits until the printer is idle and sends the same job again, up to `max_retries` times. It never sends anything while a print runs and stops on a new job from someone else, a lost connection, a cancelled task, "device busy" or a rejected command. Default stays `observe`.
- The job is taken from the printer's answer to `project_file` when the request topic cannot be read (P1S).
- New options: `mode`, `max_retries`, `retry_countdown_seconds`, `ready_timeout_seconds`.
- HMS codes other than the expected AMS firmware warning are logged with the AMS slot state.
- Firmware versions are logged only once, even when other clients ask for them.

## 0.2.1

- After the short disconnects of the request topic check, the full status and the firmware versions are requested again within a minute instead of after five minutes, and the printer state is only described once it is known (no more `Printer state: ?`).
- Logs which fields the printer's answer to a print job contains, and whether a resend could be rebuilt from it. On the P1S the request topic cannot be read, so this answer is the remaining way to see the job.
- The state change to `PREPARE` names the G-code file.

## 0.2.0

- Observe mode: the app connects to the printer over local MQTT (TLS, port 8883) with its own client ID and logs print errors, HMS codes, printer state changes and print jobs sent by a slicer.
- Detects the BMCU start error `050X_409D` and logs a short diagnosis: was the print job visible, and could it be resent later.
- Checks once whether the printer lets the app read its request topic and remembers the answer.
- Logs the firmware versions the printer reports (printer and AMS/BMCU).
- Writes redacted diagnostic files to `/data/diagnostics` (seven days).
- The app only sends read requests (`pushall` at most every five minutes, `get_version`). It never changes anything on the printer.

## 0.1.0

- First skeleton: the app installs, validates its options and logs `config ok`. It does not talk to the printer yet.
