# Bambu Lab BMCU Watcher

Printers of the Bambu Lab P1 series with newer firmware often reject a print
start when a BMCU is attached (print error `050X_409D`). Sending the same job
again usually works after one to three tries. This app is meant to spot that
error and, in a later version, to resend the job for you.

## What this version does

Version 0.2 only **observes**. It connects to the printer over the local MQTT
interface and writes to its log:

- when a slicer sends a print job (name, plate, AMS mapping),
- printer state changes (`IDLE`, `PREPARE`, `RUNNING`, `FAILED`, ...),
- print errors and HMS codes,
- the firmware versions the printer reports, once after start.

It sends only two read requests to the printer: `pushall` (full status, after
connecting and at most every five minutes) and `get_version` (once). It never
acknowledges errors, never starts or stops prints and changes no settings.

Developer mode on the printer should not be needed for this.

## Diagnosis run

1. Fill in the options and start the app. The log should show
   `Connected to the printer` and `Receiving status reports from the printer`.
2. Print as you normally do until the BMCU error appears on the printer.
3. Open the app log. Look for these lines:
   - `BMCU start error 0500_409D (print_error 83902621, AMS 0)`: the exact
     error code your printer reports.
   - `Diagnosis: ...`: whether the app saw the print job before the error,
     and whether it could resend it later.
   - `The printer accepted the request topic subscription` or
     `The printer does not let the app read its request topic`.

If the printer reports a different code than `050X_409D`, the line starts with
`Print error` instead. Add that code to `error_codes`.

### Request topic on the P1S

On a P1S with firmware 01.10.00.00 the printer closes the connection as soon
as a client subscribes to its request topic. At the first start you therefore
see three `Disconnected from the printer` lines within a few seconds, followed
by `The printer does not let the app read its request topic`. That is
expected: the app stops trying for 24 hours and keeps reading the status
reports. It then learns about a print job from the printer's answer to it
(`The project_file answer contains ...`).

## Configuration

| Option | Meaning |
| --- | --- |
| `printer_host` | IP address or host name of the printer. |
| `printer_serial` | Serial number of the printer. |
| `access_code` | LAN access code from the printer display (Settings, WLAN). It is stored by the Supervisor and never written to the log. |
| `error_codes` | print_error values that mean "rejected because of the BMCU". Defaults: `0500409D` to `0503409D` (AMS unit 0 to 3). |
| `suppress_hms_codes` | HMS warnings a BMCU always causes (`050X_0400_0001_0044`, "AMS firmware does not match"). They are logged as expected. |
| `log_level` | `debug`, `info`, `warning` or `error`. |

## Diagnostic files

Besides the log, the app writes JSON lines to `/data/diagnostics/YYYY-MM-DD.jsonl`
inside its own data folder: events, the full printer state after connecting
and the raw messages around a print start or error. Files older than seven
days are deleted, and a file stops taking raw messages at 10 MB. The folder is
part of a backup of this app.

## Privacy

- The access code never appears in logs or files.
- The serial number is shown with its last four characters only.
- Download URLs in print jobs are cut down to the scheme and the file name,
  because cloud prints carry signed links.

## Coexistence with other Bambu Lab tools

The app uses its own slug, opens no host ports and keeps exactly one MQTT
connection to the printer with its own client ID (`bmcu-watcher-<uuid>`). It
reconnects with a growing delay (5 seconds up to 5 minutes) so it does not take
connection slots from the Bambu Lab integration, BamBuddy or your slicer.
