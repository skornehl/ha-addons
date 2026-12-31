# Bambu Lab BMCU Helper

Printers of the Bambu Lab P1 series with newer firmware often reject a print
start when a BMCU is attached. Bambu Studio then shows "The firmware of AMS A
does not match the printer" with the code `0500-409D`. Sending the same job
again usually works after one to three tries. This app spots that error and,
in retry mode, sends the job again for you.

## Modes

- **observe** (default): the app only reads. It logs print jobs, printer state
  changes, print errors and HMS codes, and explains each BMCU start error.
- **retry**: on a BMCU start error the app acknowledges the error, waits until
  the printer is idle and 90 s have passed since the error, and sends the same
  job again, up to `max_retries` times. A resend a few seconds after the error
  almost never prints and often makes a P1S restart its network module; after
  a minute or more about every second start works. This needs **developer mode** on the printer (Settings,
  LAN only, Developer Mode), because the printer ignores unsigned commands
  otherwise. Bambu Handy and cloud printing do not work in developer mode.

What retry mode never does:

- send anything while the printer prints, pauses or prepares a print,
- react to any error other than the codes in `error_codes`,
- retry a job after a cycle ended (success, gave up or stopped),
- resend a job that came with a cloud download link (only local files),
- continue after a lost connection, a cancelled task, "device busy", a
  rejected command, or when someone else sends a new job in the meantime.
  If the connection drops after the resend, the app waits for the printer to
  come back. Is it idle again without an error (the P1S sometimes restarts
  its network module after a resend), the app sends the job once more as the
  next attempt, at least 30 seconds later.

If the printer answers a command with "MQTT command verification failed",
developer mode is off: the app stops sending commands until it restarts.

## How the app sees the print job

On a P1S with firmware 01.10.00.00 the printer closes the connection as soon
as a client subscribes to its request topic, so the slicer's command cannot be
read there. At the first start you therefore see three
`Disconnected from the printer` lines within a few seconds, followed by
`The printer does not let the app read its request topic`. That is expected:
the app remembers it and tries again only after 24 hours, on the next
reconnect.

The printer answers every print job on its status topic and repeats the whole
command in that answer (file, plate, AMS mapping, calibration flags). The app
takes the job from there (`Print job sent to the printer (printer answered)`).

Bambu Studio uploads the file over FTP and starts it with an `ftp://` address.
The app resends it from the SD card instead (`file:///sdcard/…`, log line
`Resent '…' from the SD card`), the way ha-bambulab starts files on P1
printers. On the P1S a second command with the upload's `ftp://` address made
the printer restart its network module and stay idle; the same file from the
SD card started right away.

## In Home Assistant

With the Mosquitto app and the MQTT integration set up, the app creates the
device **BMCU Helper (serial)** with these entities:

| Entity | Meaning |
| --- | --- |
| `sensor.bmcu_watcher_status` | `disconnected`, `watching`, `retrying`, `exhausted` or `developer_mode_required` |
| `sensor.bmcu_watcher_last_error` | Last BMCU error code, with time, job and attempt as attributes |
| `sensor.bmcu_watcher_retries_total` | Resends so far |
| `sensor.bmcu_watcher_retries_success_total` | Retry cycles that ended with a running print |
| `sensor.bmcu_watcher_feed_dropouts` | Short "empty" reports of the slot in use during the current print, see below |
| `select.bmcu_watcher_mode` | `observe` or `retry`, switchable at any time without a restart |
| `binary_sensor.bmcu_watcher_request_topic_available` | Whether the printer lets the app read its request topic |
| `binary_sensor.bmcu_watcher_printer_connected` | Connection to the printer |

A mode chosen with the select is kept across restarts until you change the
`mode` option itself.

Until 0.6.1 the app was called BMCU Watcher. Entity IDs, events and MQTT
topics keep that name, so existing automations keep working.

The app also fires these events: `bambulab_bmcu_watcher_error`,
`bambulab_bmcu_watcher_retry`, `bambulab_bmcu_watcher_success`,
`bambulab_bmcu_watcher_exhausted` and `bambulab_bmcu_watcher_aborted`, plus
`bambulab_bmcu_watcher_feed_warning` and `bambulab_bmcu_watcher_runout` (see
"Jams at the BMCU"). When a
retry gives up or developer mode is missing, it creates a notification in Home
Assistant and, if `notify_service` is set, sends it there too.

To be told only when the automatic retry could not help, trigger on the
exhausted event instead of the printer's error:

```yaml
triggers:
  - trigger: event
    event_type: bambulab_bmcu_watcher_exhausted
actions:
  - action: notify.mobile_app_phone
    data:
      title: BMCU Helper
      message: "{{ trigger.event.data.job }} still failed after {{ trigger.event.data.attempts }} resends"
```

Without the Mosquitto app everything else works; there are just no entities.

## Retry and AMS controls

These entities belong to the same device and need the Mosquitto app:

| Entity | Meaning |
| --- | --- |
| `number.bmcu_watcher_max_retries` | How often one job is sent again (1 to 10). Overrides `max_retries` until that option changes. |
| `number.bmcu_watcher_retry_countdown` | Seconds between the BMCU error and the resend (60 to 300). Overrides `retry_countdown_seconds` the same way. |
| `button.bmcu_watcher_resend_job` | Send the last job again by hand, also after the retry gave up or in `observe` mode. |
| `button.bmcu_watcher_abort_retry` | Stop a running retry. |
| `sensor.bmcu_watcher_last_job` | The job "Send last job again" would send. Attributes: `can_send_again`, `why_not`, `seen`, `file` and `last_result` (what the last button did). |
| `number.bmcu_watcher_load_retries` | Filament load retries (0 to 5, default 0 = off), see below. |
| `switch.bmcu_watcher_ams_backup` | AMS filament backup: when a slot runs out, the printer continues with the same filament from another slot. Appears once the printer reported its settings. |
| `switch.bmcu_watcher_tangle_detect` | The printer's filament tangle detection. Only appears when the printer says it supports it. |
| `sensor.bmcu_watcher_slot_1_print_time` … `_slot_4_` | Hours each slot fed a running print, with `prints` and `dropouts` as attributes. Kept across restarts. |

**Send last job again** uses the same rules as the automatic retry: the
printer is idle (not printing, preparing or paused), no retry runs, developer
mode is on, the job came over the LAN and is sent from the SD card. It never
sends a job that already printed or one that another job followed; the sensor
says why in `why_not`. A pending BMCU error is acknowledged first. In `retry`
mode a BMCU error after this resend is retried as usual.

**Filament load retries**: when the AMS cannot load filament (`07xx_8005`
filament not fed out, `_8006` not fed into the extruder, `_8010` assist motor
overloaded) during a print, the printer stops and offers "Retry". With load
retries above 0 the app presses it for you 5 s after the error appears, at
most that many times per print, and fires `bambulab_bmcu_watcher_load_retry`
(and `_load_retry_exhausted` when it gives up). This works in both modes. It
is off by default: pushing again against a real jam can grind the filament.

The switches send `print_option` to the printer and show what the printer
reports back. Everything here needs developer mode.

**Not offered on purpose**: the BMCU reports a fixed temperature of 22 °C and
20 % humidity (it has no sensor), cannot dry filament and has no RFID reader,
and reports no remaining filament. Loading and unloading a slot, re-reading
RFID and the AMS sensors are already part of the Bambu Lab integration. The
filament left on a spool is an estimate of this app, see the next section.

The app also logs the printer's own log lines about the AMS (`Printer log:
[AMS] …`), when the printer sends them, at most 20 a minute.

## Filament library

**Open web UI** shows the spools you own and an estimate of the filament left
on each. The page is only reachable through Home Assistant.

1. Add the spools that are in the slots. "Take over from slot" fills in name,
   material, colour and preset. A new spool usually holds 1000 g. For an opened
   one use **Weigh**: the weight on the scale minus the empty spool.
2. Put each spool into its slot, on the page or with the select in Home
   Assistant. Do the same whenever you change a spool.

From then on every print takes its weight off the spools it used:

- The weight per slot comes from the weight sensor of the Bambu Lab
  integration ([ha-bambulab](https://github.com/greghesp/ha-bambulab)), which
  reads it from the print file. The app finds the sensor by the printer's
  serial number and loads nothing from the printer itself. Without the sensor
  nothing is taken off, and the page says so.
- While a print runs, its weight is split by the printer's progress in percent.
  That follows the print time, so the number is rough until the print ends. A
  finished print counts with its full weight, a stopped one up to its progress.
- Purging at the start is not in the slicer's weight. The app adds 1 g per print
  and spool; the page has a setting for it.
- When a slot runs out during a print, its spool is set to empty and the slot
  the printer changes to goes on. The page shows what the estimate still said at
  that moment, which tells you how good it is. If the slot still reports a spool,
  it is more likely a jam and nothing changes.
- When a slot was empty while the printer was idle, the page asks whether it is
  still the same spool.

**Update profiles** reads your own filament presets from the Bambu Cloud again,
for example after you added presets in Bambu Studio and it synced them. "Take
over from" then offers them. Spools made from a preset also get the nozzle
temperatures the preset has now; name, material, colour and weight stay. The
printer gets new temperatures only when you put the spool into its slot again.
The button works once a minute and only reads from the cloud. It needs the
Bambu account in the app options, see "Filament presets from the Bambu Cloud".
Without the button the preset list is read at start and once a day, and the
spools stay as they are. With the option `update_spools_on_refresh` each of
these reads also updates the spools, in the same way as the button. That may
happen during a print: it only changes the library and sends nothing to the
printer. A failed read changes no spool. The page shows the result of the last
read only; the log names every spool that changed. Choose a changed spool in its
slot again to write the new temperatures to the printer.

Putting a spool into a slot also writes its filament and colour to the printer
with `ams_filament_setting`. That needs developer mode. During a print it only
works for slots the print does not use.

The printer only changes to another slot on its own when **AMS filament backup**
is on and both slots have the same filament **and the same colour**: `#161616`
and `#000000` count as different. `backup_slots` shows what the printer would
do.

| Entity | Meaning |
| --- | --- |
| `sensor.bmcu_watcher_slot_1_remaining` … `_slot_4_` | Estimated grams on the spool in the slot, `unknown` without a spool. Attributes: `spool`, `type`, `color`, `percent`, `print_needs` (grams the running print still needs from this slot), `lasts`, `backup_slots` and `confirm_spool`. |
| `select.bmcu_watcher_slot_1_spool` … `_slot_4_` | The spool in the slot. Choosing one also writes it to the printer. |

A few minutes after the start of a print, or later when it becomes clear, the
app fires `bambulab_bmcu_watcher_filament_short` once per slot if the spool will
probably not last. Data: `slot`, `spool`, `left_g`, `needed_g`, `backup_slot`
(empty when no slot takes over) and `job`.

```yaml
triggers:
  - trigger: event
    event_type: bambulab_bmcu_watcher_filament_short
actions:
  - action: notify.mobile_app_phone
    data:
      title: P1S
      message: >-
        Slot {{ trigger.event.data.slot }}: about {{ trigger.event.data.left_g }} g left,
        the print needs {{ trigger.event.data.needed_g }} g.
        {{ 'Slot %s takes over.' % trigger.event.data.backup_slot
           if trigger.event.data.backup_slot else 'No slot takes over.' }}
```

The library is kept in the app's private storage and is part of its backup.

## Cold pull (experimental)

> **At your own risk, and only while you stand at the printer.** This part heats
> the nozzle to 230 °C and moves the extruder. It is experimental, off by
> default and **has not been tested on real hardware**, only against a simulated
> printer. Stay at the printer the whole time, above all the first time, with
> the temperature on its display in view and the way to switch the heater off
> in mind.
>
> - Wear heat-resistant gloves and keep your face away from the nozzle.
> - Pull slowly, never hard.
> - If the connection is lost, switch the heater off **on the printer**. The app
>   cannot reach it then and only does so once the printer answers again.
> - It does not cure every clog. If nothing comes out of the hot nozzle at all,
>   a cold pull will hardly help.

Switch on `cold_pull_enabled`, restart the app and choose **Open web UI**. The
printer needs developer mode and must be idle without an error.

The filament is **not** pulled back through the BMCU: unload it in the normal
way first, then detach the PTFE tube at the tool head and use a loose piece of
PLA.

| Step | What the app does | What you do | Filament |
| --- | --- | --- | --- |
| 1. Prepare | Asks you to confirm a list | Unload, take off the cover and the PTFE tube, push the piece in up to the stop, lower the bed | One straight, loose piece without kinks, 20 to 30 cm, better 30 |
| 2. Heat up | Heats to 230 °C, at most 5 min | Hold the filament lightly | |
| 3. Push through | Feeds 5 × 10 mm at 60 mm/min and asks whether filament comes out | Push along lightly, answer: continue, once more, stop | Uses 5 cm; at least 10 cm should stick out afterwards. "Push again" takes another 5 cm, so at least 15 cm must stick out |
| 4. Cool down | Sets 70 °C and feeds 2 mm every 3 s between 200 and 160 °C | Press "No more filament comes out" when it stops | Uses at most 4 cm; at least 6 cm must be left to hold |
| 5. Pull | Waits at 70 °C for at most 10 min; on a button press the extruder pulls back 10 mm, at most three times | Pull straight up, slowly and steadily | At least 5 cm in your hand |
| 6. Result | Switches the heater off, then asks | Clean: finished. Dirty: another round, at most five. Torn off: another round, 5 °C warmer | Cut the used tip off, or take a new piece when it is shorter than 20 cm |
| 7. Finish | Has checked that the printer reports the heater as off | Take out the filament, put the PTFE tube and the cover back on | |

**Stop, heater off** is there in every step.

The defaults are for PLA. 230 °C and 70 °C are the values Bambu Lab names for a
cold pull with PLA; 70 to 100 °C is the usual range for pulling, and 70 °C is
the safe start because warmer filament tears or smears. 60 mm/min is about
2.4 mm³/s, far below what a clean 0.4 mm nozzle can melt, so a half clogged one
is not forced. You can change the temperatures (200 to 260 °C and 50 to
110 °C), the feed speed (30 to 200 mm/min), the step while cooling (1 to 3 mm)
and the way back (5 to 10 mm). 260 °C is a fixed limit.

**Below 170 °C many printers ignore the extruder.** Then the last small steps
and the pull back do nothing, and you pull by hand only. The app sends no
command to lift that protection.

What the app does to keep the heater from staying on:

- It only starts when the printer is idle, shows no error and has just
  reported its state, and when no retry is running.
- It stops when the printer does not take over the temperature within 10 s
  (developer mode is off), refuses a command, reports an error, or when someone
  changes the temperature.
- Every step has a time limit; the nozzle is at melting temperature for at most
  10 minutes per round.
- After switching off it checks that the printer reports the target as off (some
  show 38 instead of 0), repeats the command if not, and warns you.
- 20 s without a report count as a lost connection: you get a notification at
  once, and when the printer answers again the app only switches off.
- "A cold pull is running" is saved. After a crash or a restart the app switches
  off if the printer is idle and still has the temperature of the cold pull.
- If someone starts a print, the app sends nothing more, not even "heater off",
  and warns you because the PTFE tube is still off, and again if the printer neither
  prints nor drops the temperature of the cold pull. If that print does not start
  (the BMCU start error), the app switches the heater off and does not retry it.
- While a cold pull runs, the app sends nothing else to the printer. That goes on
  until you press **Done** on the last page (for half an hour at most), because the
  tool head is open until then. A print job from that time is never retried.

What remains: while the connection is gone or the app is not running, nobody but
you can switch the heater off. That is why you have to stay.

With the option on, the device gets two more entities:

| Entity | Meaning |
| --- | --- |
| `sensor.bmcu_watcher_cold_pull` | `idle`, `heating`, `pushing`, `flow` (waits for your answer), `cooling`, `pull` (pull now), `stopping`, `result`, `connection_lost` or `print_started`; attributes `round` and `last_outcome` |
| `button.bmcu_watcher_abort_cold_pull` | Stop and switch the heater off. There is no start button on purpose. |

Every step fires `bambulab_bmcu_watcher_cold_pull` with `step`, `round`,
`nozzle`, `outcome` and `alert` (`connection_lost`, `not_off`, `print_started`,
`still_hot`, `restarted`, `off` or empty). The alerts also create a notification and go to
`notify_service`. A push when it is time to pull:

```yaml
triggers:
  - trigger: event
    event_type: bambulab_bmcu_watcher_cold_pull
    event_data:
      step: pull
conditions:
  - condition: template
    value_template: "{{ not trigger.event.data.alert }}"
actions:
  - action: notify.mobile_app_phone
    data:
      title: Cold pull
      message: The nozzle is cold enough, pull now.
```

## Jams at the BMCU

With a BMCU a jammed filament can look like an empty spool to the printer. The
slot in use reports "empty" for a second or two, a few times, and minutes later
the printer starts its run-out handling: it uses up the filament in the tube,
fails to pull the rest out of the extruder (`0700_8003`) and pauses. On
2026-12-01 the first short report came eleven minutes before the pause.

The app watches for both signs. It never sends anything to the printer for
them.

- **Dropout**: while printing, the slot in use reports empty for up to 30 s
  and then reports its spool again. The app logs a warning, counts it in
  `sensor.bmcu_watcher_feed_dropouts` (reset when the next print starts; the
  attribute `total` counts all of them) and fires
  `bambulab_bmcu_watcher_feed_warning` with `slot`, `duration_s`, `dropouts`
  (in this print), `job` and `layer`. Other slots, and slots that come and go
  while the AMS changes filament, are only logged.
- **Run-out**: the printer reports a slot as run out (HMS
  `07xx_2y00_0003_0001` or `_0002_0001`) while printing. The app logs a
  warning and fires `bambulab_bmcu_watcher_runout` with `slot`, `code`,
  `dropouts`, `job`, `layer` and `slot_reports_spool`. When the slot still
  reports a spool at that moment, the filament is most likely stuck rather
  than used up.

A push for the first dropout of a print:

```yaml
triggers:
  - trigger: event
    event_type: bambulab_bmcu_watcher_feed_warning
conditions:
  - condition: template
    value_template: "{{ trigger.event.data.dropouts == 1 }}"
actions:
  - action: notify.mobile_app_phone
    data:
      title: P1S
      message: >-
        Slot {{ trigger.event.data.slot }} briefly reported empty
        (layer {{ trigger.event.data.layer }}). Check whether the filament is stuck.
```

## Filament presets from the Bambu Cloud

The printer only knows a tray's preset id (`tray_info_idx`, for your own
presets `P` plus seven characters). The names live in the presets that Bambu
Studio syncs to the Bambu Cloud. With `bambu_email` and `bambu_password` set,
the app logs in to the cloud only to read those presets; printing stays on the
LAN and ha-bambulab can stay in LAN mode.

1. Enter the e-mail address and the password of the Bambu account in the app
   options and restart the app. Accounts without a password (Google, Apple)
   leave the password empty.
2. If Bambu asks for a code, `sensor.bmcu_watcher_cloud_login` shows
   `code_required` and a code arrives by e-mail. Type it into
   `text.bmcu_watcher_bambu_code`.
3. The login is kept in the app's private storage. When it runs out the
   sensor shows `expired`; the app logs in again and asks for a new code if
   Bambu wants one.

The presets are read at start, once a day, with
`button.bmcu_watcher_reload_presets` and with **Update profiles** on the page of
the filament library. The last list is kept, so the names stay
when the cloud cannot be reached. `update_spools_on_refresh` also updates the
spools of the library with every read.

| Entity | Meaning |
| --- | --- |
| `sensor.bmcu_watcher_cloud_login` | `not_configured`, `logging_in`, `code_required`, `ok`, `expired` or `error`; the attribute `message` says why |
| `text.bmcu_watcher_bambu_code` | Login code from the e-mail |
| `button.bmcu_watcher_reload_presets` | Read the presets again |
| `select.bmcu_watcher_preset_tray` | Tray 1 to 4 of the BMCU |
| `select.bmcu_watcher_preset_vendor`, `_preset_line`, `_preset_variety` | Preset to write, e.g. Sunlu / PLA 2.0 / Silk. Each list fills once the one above is chosen; a list with one entry chooses itself |
| `sensor.bmcu_watcher_selected_preset` | The chosen preset, with filament id, type, temperatures and the result of the last write |
| `button.bmcu_watcher_write_preset` | Write the chosen preset to the chosen tray |
| `sensor.bmcu_watcher_tray_1_filament` … `_tray_4_filament` | Preset name of the tray, `Unknown (<id>)` for an id that is not one of your presets, `not set` for an empty tray |

Only presets for the P1S with 0.4 mm nozzle appear in the selects; the tray
sensors know the names of all your presets.

On printers that keep K (flow dynamics) profiles, a select
`select.bmcu_watcher_preset_k_profile` lists the printer's profiles for the
chosen preset (`Default` = no profile). Writing also selects that profile for
the tray. When the tray later reports the default profile again for the same
filament, for example after a printer restart, the app selects the written
profile once more while the printer is idle. Choosing a tray shows its current
preset. Writing sends `ams_filament_setting` with the preset's id, type and
nozzle temperatures and keeps the tray's colour. It needs developer mode and is
refused while the printer prints, prepares or pauses and while a retry runs.

Product line and variety are split from the preset name: the vendor is cut
off, the line is the first word plus a version or suffix (`PLA 2.0`, `PLA+`,
`PETG Pro`), the rest is the variety (`Silk`). When a name does not fit that
pattern the variety is simply the rest of the name.

The cloud API is not official. Errors show up in the login sensor and the log,
and the app tries again an hour later; the retry is never affected.
Two-factor authentication and the China region are not supported. The event
`bambulab_bmcu_watcher_cloud_login` (data: `status`, `message`) is fired on
every change of the login state, for example to send a push when it is
`expired` or `code_required`. The request shapes follow pybambu from
[ha-bambulab](https://github.com/greghesp/ha-bambulab) (MIT).

## Reading the log

- `BMCU start error 0500_409D (print_error 83902621, AMS 0)`: the printer
  rejected the start because of the BMCU.
- `Diagnosis: ...`: whether the app saw the job and could resend it.
- `Retrying ... (attempt 1 of 3)`, `Resent ...`, `Retry succeeded ...`,
  `Retry gave up ...` or `Retry stopped ...`: what retry mode did.
- HMS codes other than the expected AMS firmware warning are logged with the
  AMS state (active and target slot, AMS status), which helps with feeding
  problems. The app knows short texts for the AMS slot codes (`07xx_2y00_...`)
  and the AMS print errors `07xx_8001` to `_8007`; other codes show as
  `unknown`.
- `Slot 1 reported empty for 2.1 s while printing ...` and
  `AMS A slot 1 ran out of filament while printing ...`: see "Jams at the BMCU".

If the printer reports a different code than `050X_409D`, the line starts with
`Print error` instead. Add that code to `error_codes`.

## Configuration

| Option | Meaning |
| --- | --- |
| `printer_host` | IP address or host name of the printer. |
| `printer_serial` | Serial number of the printer. |
| `access_code` | LAN access code from the printer display (Settings, WLAN). It is stored by the Supervisor and never written to the log. |
| `mode` | `observe` (default) or `retry`. |
| `max_retries` | How often one job is sent again before the app gives up (1 to 10, default 5). |
| `retry_countdown_seconds` | Seconds between the BMCU error and the resend (default 90; values below 60 are raised to 90). |
| `ready_timeout_seconds` | Seconds the app waits for the printer to clear the error (default 20). |
| `error_codes` | print_error values that mean "rejected because of the BMCU". Defaults: `0500409D` to `0503409D` (AMS unit 0 to 3). |
| `suppress_hms_codes` | HMS warnings a BMCU always causes (`050X_0400_0001_0044`, "AMS firmware does not match"). They are logged as expected. |
| `ha_mqtt_discovery` | Create the device and entities through the MQTT broker (default on). |
| `notify_service` | Optional, e.g. `notify.mobile_app_phone`: also send the "gave up" and "developer mode" notifications there. |
| `bambu_email`, `bambu_password` | Optional Bambu account for reading your filament presets from the cloud (see above). Never logged. |
| `update_spools_on_refresh` | Give the spools of the filament library the nozzle temperatures of their preset with every read of the presets, not only with **Update profiles** (default off). Needs the Bambu account and `ha_mqtt_discovery`. |
| `cold_pull_enabled` | Show the guided cold pull on the app's page (default off, experimental). Heats the nozzle and moves the extruder; read "Cold pull" first. Needs developer mode. |
| `log_level` | `debug`, `info`, `warning` or `error`. |

## Diagnostic files

Besides the log, the app writes JSON lines to `diagnostics/YYYY-MM-DD.jsonl`
in its own folder under `/addon_configs` (for example
`/addon_configs/6dc2c37d_bambulab_bmcu_watcher/diagnostics`, reachable with
the Samba share or a file editor app): events, the full printer state after
connecting and the raw messages around a print start, an error or an
unexpected HMS code. Files older than seven days are deleted, and a file stops
taking raw messages at 10 MB.

## Privacy

- The access code never appears in logs or files.
- The Bambu e-mail address, password, login code and cloud token never appear
  in the log or in the diagnostic files. The token is kept in the app's private
  storage (`/data`).
- The serial number is shown with its last four characters only.
- Download URLs in print jobs are cut down to the scheme and the file name.

## Coexistence with other Bambu Lab tools

The app uses its own slug, opens no host ports and keeps exactly one MQTT
connection to the printer with its own client ID (`bmcu-watcher-<uuid>`). It
reconnects with a growing delay (5 seconds up to 5 minutes) so it does not take
connection slots from the Bambu Lab integration or your slicer.
