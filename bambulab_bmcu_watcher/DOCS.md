# Bambu Lab BMCU Watcher

Printers of the Bambu Lab P1 series with newer firmware often reject a print
start when a BMCU is attached (print error `050X_409D`). Sending the same job
again usually works after one to three tries. This app is meant to spot that
error and, later, to resend the job for you.

**Current state (0.1.x):** the app only checks its options and logs
`config ok`. It does not connect to the printer yet.

## Configuration

| Option | Meaning |
| --- | --- |
| `printer_host` | IP address or host name of the printer. |
| `printer_serial` | Serial number of the printer. |
| `access_code` | LAN access code from the printer display (Settings, WLAN). It is stored by the Supervisor and never written to the log. |
| `log_level` | `debug`, `info`, `warning` or `error`. |

## Coexistence with other Bambu Lab tools

The app has its own slug, uses no host ports and will open exactly one MQTT
connection to the printer with its own client ID, so it does not interfere with
the Bambu Lab integration or BamBuddy.
