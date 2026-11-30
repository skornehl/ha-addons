# Changelog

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
