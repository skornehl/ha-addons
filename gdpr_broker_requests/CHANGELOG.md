# Changelog

## 0.1.1

- Tests against a real mail server (GreenMail) in CI: sending over SSL and STARTTLS, reply matching, bounces, large mails, and the image in send mode. No change to the app.

## 0.1.0

- First version: GDPR requests by e-mail to the Datenanfragen.de packs "address-brokers" (erasure and objection to direct marketing) and "credit-agencies" (access), plus your own brokers.
- Bundled Datenanfragen.de snapshot `19bf3b5` (2026-11-29) with the German templates; "Update broker list" fetches newer company records.
- SMTP sending, IMAP reply matching by reference, keyword guess of the answer (done, needs ID/action, reply).
- Deadline of one month with a reminder, overdue status with an admonition draft, "Send admonition" button, complaint draft, re-send cycle (default 6 months).
- MQTT sensors (open, overdue, needing action, done, next deadline, mode), events `gdpr_broker_requests_*`, notifications, status page in the sidebar.
- `dry_run` mode (default) that only shows the mails.
- Safe sending: each mail is stored before it goes out and never sent twice, also when the connection breaks while the server confirms it. Sending pauses with growing waits when the server refuses the login or your sender address, refused company addresses are not retried in a loop, and the first mailbox check runs before the first mail so bounces are read. Your address is kept out of the log.
- Companies that can be mailed now but could not before (list update, new app version, new e-mail address) are held until you release them on the page.
