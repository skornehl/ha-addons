# GDPR Data Broker Requests

Address traders and credit agencies collect and sell addresses. Under the
GDPR you can ask them what they store (Art. 15), have it erased (Art. 17)
and object to its use for advertising (Art. 21(2)). This app writes those
requests by e-mail, follows the answers and reminds you when a company does
not answer in time.

It only handles e-mail requests to companies in Germany and the EU. It does
not fill in web forms, scan websites for profiles or solve CAPTCHAs.

## Which companies get what

The list comes from the open [Datenanfragen.de](https://www.datenanfragen.de)
database (CC0). The app ships a pinned snapshot and uses two of its company
packs:

| Pack | Companies (snapshot 2026-11-29) | Requests |
| --- | --- | --- |
| Address traders (`address-brokers`) | ABIS, Acxiom, adpublisher, AZ Direct, Capaneo (Schober), CRIF, Deutsche Post Adress, Deutsche Post Direkt, eGENTIC, EURO-PRO, Ikadis Finance (Universum), QUADRESS, Regis24 | Erasure (Art. 17) and objection to direct marketing (Art. 21(2)), as two mails |
| Credit agencies (`credit-agencies`) | Besurance HIS, CRIF, EURO-PRO, IHD, infoscore, Regis24, SCHUFA | Access (Art. 15) only: valid credit entries cannot be erased |

A company in both packs (CRIF, EURO-PRO, Regis24) gets the access request
and the objection to direct marketing, but no erasure request. Ikadis
Finance has no e-mail address in the database; the app lists its postal
address and does not write to it. With all options on, the first send is
28 mails to 16 companies.

The letters are the German Datenanfragen.de templates `erasure-default`,
`objection-default` and `access-default`; overdue requests use `admonition`
and `complaint`.

### What the letters contain about you

Each letter only carries what that company's database record asks for:

- name and current address always,
- previous addresses for address traders and for companies whose record asks
  for them (AZ Direct, infoscore, Besurance HIS); SCHUFA only wants them after
  a move in the last 12 months and does not get them,
- the birth date only where the record asks for it (Regis24, infoscore,
  Besurance HIS). Without a birth date those companies may ask back; the
  preview says so.

Your personal data stays in the app options and in the app's `/data` folder
(which is part of Home Assistant backups). It is never logged, and events and
sensors only carry company names, request types and references.

## Getting started

1. Install the app and open its options. Leave `mode` at `dry_run`.
2. Fill in name, e-mail address, current address, previous addresses and
   (optional) birth date.
3. Fill in the mailbox: SMTP server, port, security, user name and password
   (an app password is best), and the IMAP server for replies. The IMAP login
   defaults to the SMTP login. On start the app logs in to both once, sends
   nothing, and shows a warning on its page if a login fails.
4. Start the app and open **GDPR requests** in the sidebar. In dry-run mode the
   page shows every mail it would send, with recipient, subject and text.
5. When the mails are right, set `mode` to `send` and restart. The app first
   checks the mailbox once (replies, bounces and auto-replies are read from
   that point on), then sends all mails, one every 20 seconds, and from then
   on checks the mailbox every 30 minutes. If the IMAP login fails, nothing is
   sent until it works; the page says so.

If the mail server refuses the login, refuses your sender address or cannot
be reached, the app stops and tries again after 5 minutes, then 10, 20 and so
on up to every 6 hours, so a wrong password does not lock your account. The
same happens when three different company addresses in a row are refused and
no mail went through in the last 24 hours: then it is unclear whether the
server refuses you or them, so those companies go last next time and the
others first. Once a mail goes through, refusals count as the company's. A
single company address the server refuses for good (5xx) is not tried again
until a restart or a broker list update; you get a notification. The page
shows what is paused and why.

A mail is stored before it goes out, so nothing is sent twice. If the
connection breaks while the server confirms a mail, or the app stops in the
middle of sending one, the request stays as sent with a note on its page: it
most likely went out, and if the company never answers, the admonition
follows as usual.

Picking `ssl` for SMTP with port 587 left in the form uses 465 (and the other
way round; IMAP: 993 and 143). Other ports stay as they are.

Leave a company out with `exclude_brokers` (its slug, e.g. `schufa`; the
slugs are in the preview). Add companies with `custom_brokers`, each with
`name`, `email` and optionally `requests` (e.g. `erasure,objection` or
`access`).

## After sending

Each mail has a reference ("Mein Zeichen", e.g. `2026-K7M2QX9P`) in the
subject and at the top of the text. The app reads new mail in the IMAP
folder (read only: nothing is marked as read or moved) and assigns a reply
to a request by:

1. the reference in subject or text,
2. the `In-Reply-To`/`References` headers,
3. the sender's domain (all open requests to that company). If it matches
   several requests, a reply that looks done closes none of them: it is
   added to each, and you set the status.

It then guesses what the answer means from its wording, without the quoted
original below it:

| Status | When |
| --- | --- |
| Sent | Mail sent, no answer yet |
| Reply received | An answer that is neither of the two below, or an acknowledgement or auto-reply |
| Needs ID/action | The company asks for an ID, a form, a signature or more data, or the mail bounced |
| Done | "deleted", "advertising block", "objection noted", "no data stored", or for access requests an answer with an attachment. Shown as "Deletion confirmed", "Objection confirmed" or "Answered" |
| Overdue | No final answer one month after sending |

The guess can be wrong. Read the answers and correct the status on the
request's page; a note field is there for what you did. Wording like "please
write to us by post" only counts as "Needs ID/action" when the answer does
not also say the request is done. A reply the app cannot process or the mail
server does not hand out, even after three tries, is skipped; the page and a
notification name its sender's domain so you can set the status by hand.

### Deadlines

Companies have one month to answer (Art. 12(3)). On the deadline day the app
sends a reminder; the day after, requests that are still "Sent" or "Reply
received" become **Overdue**, and the request page shows an admonition draft
with a **Send admonition** button. The admonition gives the company two more
weeks. If those pass too, the app tells you again and the page shows a
complaint draft for the data protection authority. The app never sends the
complaint.

"Needs ID/action" stops the clock: once you sent what was asked and set the
status back to "Sent" or "Reply received", a new month starts. The same
happens when you set an overdue request back (the company asked for the
extension of Art. 12(3)) or reopen a done one: a new month from that day, and
a new admonition draft if that one passes too.

### Re-send cycle

Address traders buy data again. A request that is done goes out again after
`resend_months` (default 6, 0 turns it off) with a new reference. Requests
that are still open are never re-sent.

## In Home Assistant

With the Mosquitto app and the MQTT integration, the app creates the device
**GDPR Broker Requests**:

| Entity | Meaning |
| --- | --- |
| `sensor.gdpr_broker_requests_open` | Requests not done yet (attribute `requests`) |
| `sensor.gdpr_broker_requests_overdue` | Requests past the deadline |
| `sensor.gdpr_broker_requests_action_needed` | Requests waiting for you |
| `sensor.gdpr_broker_requests_done` | Done requests |
| `sensor.gdpr_broker_requests_next_deadline` | Earliest deadline of the requests waiting for an answer |
| `sensor.gdpr_broker_requests_mode` | `dry_run` or `send` |

Counts follow the latest cycle per company and request type.

Events: `gdpr_broker_requests_sent`, `_reply`, `_action_needed`, `_done`,
`_deadline` (deadline day), `_overdue`, `_admonition_sent` and
`_admonition_expired`, each with `broker`, `broker_slug`, `kind`,
`reference`, `deadline` and `status`. Needing action, deadlines and the
letter-only companies also create a notification in Home Assistant, and with
`notify_service` (e.g. `notify.mobile_app_phone`) a push message.

## Broker list updates

**Update broker list** on the app's page fetches the current company records
of both packs from GitHub and stores them in `/data`; the page lists changed
e-mail addresses. The letter templates always come from the app itself, so
their wording only changes with an app update.

In `send` mode, companies that can be mailed now but could not before are
held: new in a list update or a new app version, from a pack you switched
on, or with an e-mail address they did not have before. The page shows their
mails, and nothing goes to them until you press **Send these at the next
run**. Your own `custom_brokers` are not held. A company that only got a new
slug but kept its address gets no second request; two companies that share a
privacy mailbox each get their own.

## Options

| Option | Default | Meaning |
| --- | --- | --- |
| `mode` | `dry_run` | `dry_run` shows the mails, `send` sends them |
| `full_name`, `email`, `address` | | Needed for `send`; the preview uses placeholders while they are empty |
| `previous_addresses` | | Older addresses, one per entry |
| `birth_date` | | `1970-01-31` or `31.01.1970` |
| `address_brokers`, `credit_agencies` | on | Which packs to use |
| `exclude_brokers` | | Slugs to leave out |
| `custom_brokers` | | Own companies: `name`, `email`, `requests` |
| `smtp_host`, `smtp_port`, `smtp_security`, `smtp_username`, `smtp_password` | port 587, `starttls` | Outgoing mail |
| `from_address` | your e-mail | Sender address, if it differs |
| `imap_host`, `imap_port`, `imap_security`, `imap_username`, `imap_password` | port 993, `ssl` | Incoming mail; login defaults to the SMTP login |
| `imap_folder` | `INBOX` | Folder the replies arrive in |
| `imap_sent_folder` | | Folder for a copy of each sent mail, e.g. `Sent` (leave empty if your provider stores sent mail itself) |
| `resend_months` | 6 | Re-send cycle, 0 = off |
| `check_interval_minutes` | 30 | Mailbox check |
| `send_pause_seconds` | 20 | Pause between two mails |
| `ha_mqtt_discovery` | on | Sensors through MQTT |
| `notify_service` | | Optional push notification service |
| `log_level` | `info` | Log detail |
