# Changelog

## 0.16.2

- A reply that names no request is matched by its sender's domain again for requests sent under an entry that is gone: your own entry the list took over (as with Rohner Direktpartner in 0.15.0) or one you removed from `custom_brokers`. The company on the list with the same address counts, or else the address the request went to. Several requests or a company the app closed a request of stay a guess as before (also when that request has the company's other slug).
- **Send again now** works for such a request too: it goes to the list's entry with the same address.

## 0.16.1

- An answer to an erasure request that keeps name and address for good on the company's blocklist ("dauerhaft" and speichern or sperren in one sentence, Werbesperrliste, Sperrliste or Sperrdatei in it or in the sentence before) now sets the Sperrvermerk too. Only for the erasure request: to an objection or an access request the same text is the usual confirmation. It sets nothing when the mail speaks of a deletion in any way, confirms the objection, says it as a rule, a condition, an offer or a question, is an auto-reply, or does not name the request.
- A reply that does not name its request (no reference, no reply to its mail) never sets a Sperrvermerk by itself, also with only one open request; it gets the note to check.

## 0.16.0

- New **Sperrvermerk** per person and company, for a company that blocks the data instead of deleting it. The app then sends it no erasure request any more: not in a new cycle, not after a list update or **Allow again**, and **Send again now** refuses it. An open one is closed with a note. Objection and access requests go on. Set it on a request's page (with a note), remove it there or on the overview; the event `gdpr_broker_requests_blocked` fires when it is set.
- A reply that says plainly, as a fact, that the data is blocked instead of deleted sets it and closes the erasure request. A reply that only mentions a Sperrvermerk or a restriction of processing, says it with a condition or an offer, or also confirms a deletion, gets a note to check it. An advertising block (Werbesperre, Robinson list) or the usual list of your rights is no Sperrvermerk.

## 0.15.0

- Rohner Direktpartner (Küsnacht, Switzerland) is a new marketing trader: GEMINI DIRECT names it as the source of the address data it keeps. Datenanfragen.de has no record of it, so the app brings its own (address from the Swiss commercial register, `office@rohner.biz` from GEMINI DIRECT's answer); a list update keeps it. It gets erasure and objection with name, e-mail and address, like the other traders. Switched on marketing traders hold it until you release it.
- A company of your own in `custom_brokers` that is on the list now with the same e-mail address gives way to the list's entry: its requests carry on under the list's entry (no second request, nothing held), and the log says you can remove yours.

## 0.14.1

- If `imap_folder` or `imap_sent_folder` does not open at the start, the log lists the folders the server has (with the separator, e.g. `INBOX.Sent`, and the sent folder marked), so the right name can be copied into the option. A name with umlauts also shows how to write it there.

## 0.14.0

- PDF attachments of the companies' mails are kept with the request (in the app's database in `/data` only): listed on the request's page, **Download** and **Delete** for each, deleted with the request too. Up to 10 PDFs per mail of up to 20 MB each, a file on several mails kept once, 300 MB in all; mails of a request are read whole up to 25 MB (was 5 MB).
- The mails kept before as text only are queued by the update and get their PDFs from the mailbox once (by Message-ID, read only, 25 per check, given up after three failed lookups) while the mail is still there.

## 0.13.0

- Growbots Inc. (it only keeps business contact data) and RocketReach (its Datenanfragen.de record named its EU representative VeraSafe, no data broker) are off the list for good: 26 more address brokers instead of 28. Their open requests close themselves with the note "Closed: company removed from the list." (no admonition, no re-send), and no list update brings them back. RocketReach's web form is gone too.
- With it go the options `submit_web_forms` and `open_confirmation_links`, which were only for Growbots' form. A value left in the options does nothing: Home Assistant notes the unknown option in the Supervisor log, and the app's log says you can remove it.
- Your own answers from your mail program count: with `imap_sent_folder` set the app also reads that folder (read only; of mails that belong to no request only the headers), and a copy to yourself in the inbox counts too. A mail in a request's thread or with its reference in the subject is kept as your answer, never as the company's reply, even when it quotes the question. A "Needs ID/action" request is "Sent" again and the deadline rests from the company's question to your answer, as with Send details; its to-do item and "needs you" notification go away. A "Reply received" request is "Sent" again, its deadline stays. The first read of the sent folder goes back to the oldest open request, once. Forwards, away notices and read receipts are no answers; a thread that covers several persons needs the reference in the subject.
- The copy of each mail the app sends goes into `imap_sent_folder` only if your provider did not file one there itself (same Message-ID).
- New **I answered** on a request's page, for an answer the app did not see: the same effect, with the day you answered.
- Mails from your addresses kept as the company's reply before (not forwards) become your answers at the next check, with the same effect if the latest came after the company's mail; a request that only your own mail set to "Needs ID/action" is "Sent" again.
- New **Delete request** on a request's page, after one more question: the request and its mails go for good, and the app does not send this request to that company for that person again (also under a new name with the same address) until you press **Allow again** under **Deleted requests** on the overview. A later mail about it is matched to no other request. New event `gdpr_broker_requests_deleted`.
- The overview shows only the statuses you tick under **Show**; the choice is kept.

## 0.12.0

- New, optional: a local language model reads the companies' mails. With `ollama_url` set to an Ollama server (e.g. the Ollama app, `http://76e18fb5-ollama:11434`) and `ollama_model` (default `qwen2.5:7b`), each mail gets a one-sentence summary, what the company asks for, what it offers, the next step and a category, in `summary_language` (`de` or `en`).
- Shown on the request's page (**Summary of the latest mail**, with **Read again**), under each mail and in the overview's note column. The "needs you" notification waits for the summary (at most 15 minutes) and carries it. Details the company asked for start ticked under **Send details**; nothing is sent without your click.
- Only a hint: the model never sets a status. An ask is only listed with the words of the mail that say so (an invented ask is dropped), and the page points out where the model reads a mail differently from the status.
- Only the company's own text goes to the model, without the quoted request and with names, addresses and e-mail addresses replaced. It reads in the background, one mail at a time, newest first; at the start the mails of open requests once. A mail it cannot read is tried three times; when Ollama is away or lacks the model, the overview says so and notifications go out without a summary.

## 0.11.0

- New **Send details** on a request's page, once the company answered: answer its question for details to identify the person (Art. 12(6) GDPR) in the same thread. Tick birth date, address, previous addresses, other e-mail addresses or phone number, and add your own words if needed. Nothing is ticked beforehand, details the options lack are greyed out, and the values are always those of the request's person (a child's request only gets the child's details).
- **Show the mail** shows the whole mail first (recipient, subject, text); only **Send this mail** sends it, after one more question, and a second click sends nothing. If the options, the day or the company's latest mail changed in between, the app refuses.
- The mail replies to the sender of the company's latest mail (the request's address if that was a no-reply address), with "Re:", the company's subject and the reference, `In-Reply-To` and `References`. It says "wie erbeten, reiche ich zur Identifikation folgende Angaben nach:" with only the ticked details and your text, no request text. Delivery reports do not count as the company's mail; after a bounce nothing is offered.
- It is stored before it goes out and kept as a message of the request. A "Needs ID/action" request is "Sent" again, and its to-do item and "needs you" notification go away. New event `gdpr_broker_requests_details_sent` with the names of the details, not their values.
- The deadline does not start anew: it rests from the company's question to your answer (EDPB Guidelines 01/2022 on the right of access, para. 159) and moves by those days. That applies only to a "Needs ID/action" request whose question came before the deadline: a later question makes it overdue (a sent admonition stays), and further details add nothing. The question's day counts no earlier than the request or your last mail. Setting the status back by hand still starts a new month, as before.
- New per-person option `phone`, only sent when you tick it; logs show `<phone>` instead.

## 0.10.2

- No web search link for a represented person (a child) on the ContactOut profile card: their name goes into no search, not even a link you open yourself. You check it yourself and record it with **Profile found** or **No profile** as before. The to-do item's description no longer mentions a search link.

## 0.10.1

- ContactOut gets a request, by mail, by post or through its form, only once it is known to have a profile of the person. Until then its mails and letters wait, and the overview has a **ContactOut profile** card per person: a web search link you open yourself (the app never reads search pages), a field for the profile link and the buttons **Profile found** and **No profile**. A to-do item "check whether it has a profile" carries no name. A link on contactout.com in the person's `profile_urls` counts as found (and "No profile" is refused then); a link you enter fills the profile URL in the web form box.
- No profile: nothing goes to ContactOut for that person, and the check is due again in the next cycle (`resend_months`). Its open requests to the person are closed with the note "Closed: no ContactOut profile found (checked <day>)": no reminder, admonition, to-do item, re-send or `_done` event. Open requests nobody has checked stay open but wait for the check: no admonition, no web form, and the check as their only to-do item. **Profile found** overrides it at any time; a closed request can then go out with **Send again now**. A mail of a running send that waits for the check is not sent.
- New option `brave_search_api_key` (optional, `send` mode only): with your own key of the Brave Search API the app checks itself, once per person and cycle, right after the mailbox check. A profile link counts if it starts with the person's first name and shares a last name with it (ü, ue and u alike, without titles and a maiden name); it errs towards a profile. A check you make while the search runs wins. The app keeps only found yes/no and the day; the link it found is shown until a restart, and **Use this link** takes it over as your entry. A failed search, or an answer the app cannot read, is tried again a day later; meanwhile the check is yours, and the log names the person's id, not the name. The name of a represented person goes to no search service: their check is always yours.
- With the more address brokers on, a person's first send is 2 mails smaller until the check (ContactOut's objection and erasure); the preview says so.

## 0.10.0

- Web forms: when ContactOut, Dealfront, Growbots, infoscore, RocketReach or ZoomInfo answer with "please use our web form", the request's note says so and its page shows a **Web form** box with the link, what to do, and each field's value from the options with a **Copy** button. The app does not fill in or send these forms: each has a human check (CAPTCHA, Turnstile) or a link sent by mail. A to-do item "fill in the web form" carries the link, no personal data.
- New button **Submitted via the web form**: records the day you sent the form and what it confirmed as a message of the request, and gives the company a new month from that day. Not in dry run, for a paused company or an overdue request.
- Replies now also count as asking for a form when they name an "opt-out form", "privacy form", "Google Form", "privacy center" or "privacy cockpit". A reply that asks you to confirm a link counts as "asks for a confirmation" even when it names the form, as the mail after a submission often does.
- A form takes only some kinds (ContactOut's and Dealfront's only delete, Growbots' only takes the objection). For the others the mailed request stands, and the page says why.
- New per-person option `profile_urls`: links to the person's profile at companies whose form asks for one (ContactOut, LinkedIn). Only shown on the app's page.
- Requests that already need action because a company asked for a form get the box and the to-do item after the update.
- New option `submit_web_forms` (off by default, `send` mode only): Growbots' objection form has no human check, so the app sends it itself once Growbots asks for it, with the e-mail address only. It keeps the time, the HTTP status and the answer page as proof, and Growbots has a new month. If the form changed, got a human check or the answer page does not confirm it, nothing more is sent and the request is left to you with a notification. Without a connection it tries three times, an hour apart. It notes the submission before sending, so it never sends twice, not even after a restart.
- New option `open_confirmation_links` (off by default): after a form the app sent itself, it opens the confirmation link in the company's mail once, only within 14 days, only from and to the company's own domain (Growbots: `growbots.com`), and only if the mail has exactly one such link and only one person's form is waiting for it. Only a page that says the request is confirmed gives the company a new month; the page is kept as proof with the site's name, not the link and its token. A page that asks for more, reports an error or confirms nothing stays with you.
- Mails now keep their https links (plain text and HTML), so a confirmation link is found in HTML-only mails too.
- Regis24 gets the access request (Art. 15) only, like any credit agency, whatever list it is on: on 2026-12-08 it confirmed that it uses no data for advertising and passes none to address traders or advertisers, and it refuses erasure under Art. 6(1)(f) GDPR. The first send is now 27 mails per person; a person with the address traders only gets nothing from Regis24. At the first start of this version the app closes the open objection and erasure requests to Regis24 with the note "Closed: Regis24 is a credit agency, only access requests (no advertising use confirmed 08.12.2026)": no admonition, re-send or `_done` event. Access requests stay as they are. No list update changes it.
- New addresses for two of the more address brokers, from their own privacy notices (checked corrections with source and date): Dealfront now gets mail at `privacy@leadfeeder.com` (its Art. 14 notice names it for all rights) instead of `privacy@dealfront.com`, RocketReach at `privacy@rocketreach.co` (its privacy policy and data protection officer) instead of its EU representative VeraSafe (`article27@verasafe.com`). For a request that went to the old address, press **Send again now** on its page after the update; otherwise the next cycle uses the new address.

## 0.9.3

- Companies are in alphabetical order everywhere: the requests table, the mails due or held (with several persons by company, then person), Companies, By post, the sensor attributes and the notifications. Case does not matter, Ä sorts as A and ß as ss. Before, the requests table put "eGENTIC" after "Regis24".
- The to-do list is kept in alphabetical order (company, then person): new items are moved in among the app's other open items over the Home Assistant WebSocket API (`todo/item/move`). Your own items and ticked-off ones are never moved. A list that cannot reorder items is left as it is; if moving fails, the items are added all the same and the log says why.
- New dependency `websocket-client` for the WebSocket API.
- blueleads GmbH (`4wave`) is out of the marketing traders for good (21 left): `datenschutz@blueleads.online` is unknown and the domain of `complaints@blueleads-service.com` does not exist, both bounce. No update brings it back. At the first start of this version the app closes the open requests to blueleads as "Closed", with the note "Closed: company removed from the list." and the reason: no reminder, admonition, to-do item or re-send for them.

## 0.9.2

- A reply to an erasure request only marks it done when it confirms the deletion or says that no data is stored. A reply that only confirms an advertising block (such as "in unsere Werbesperrliste aufgenommen" or "added to our suppression list"), the objection or an access answer no longer closes it, since nothing was deleted. Its note says "No deletion confirmed (advertising block); read it and set the status." or names what was found instead. Since 0.9.1 every erasure to an address or marketing trader allows a blocklist entry, so such replies are more likely. Objection and access requests are done as before.
- Taking the person off a mailing, newsletter or advertising list ("aus unseren Verteilern entfernt", "removed you from our mailing list") counts as an advertising block, no longer as deleted. "Ihre Daten wurden gelöscht und aus dem Verteiler entfernt" and "aus unseren Adresslisten gelöscht" are still deleted.
- Erasure requests the app already closed this way stay done. Look on their page for the notes "Looks done (advertising block).", "Looks done (objection noted)." and "Looks done (access answered).", and "Looks done (deleted)." where the mail only took the person off a list.

## 0.9.1

- Erasure requests to the address traders (`address-brokers`, `more-address-brokers`) now also let the company keep an entry on its advertising blocklist, like the marketing traders since 0.7.0. Without it a trader deletes the person everywhere and may buy the address again later. The entry is limited to the data the company needs for it (also for the marketing traders). Requests already sent keep their text; the next cycle, **Send again now** and printed letters use the new one, so print a letter by post that is not posted yet again before you mark it as posted. Custom brokers do not get the sentence.
- New addresses for two marketing traders whose privacy addresses did not work: blueleads now gets mail at `complaints@blueleads-service.com` (from the footer of its privacy page, purpose not stated) instead of `datenschutz@blueleads.online`, MyGimi at `privacy@mygimi.com` (its Datenanfragen.de record, not confirmed on its site) instead of `info@hh.mygimi.com`. For a request that went to the old address, press **Send again now** on its page after the update. A mail the server refused right away was never recorded; the app sends it to the new address by itself after the update.

## 0.9.0

- New button **Send again now** on the request page: sends the request once more with the current options, as the next cycle, and closes the old one. For a company that found nothing under the first letter's data, after you added more. Not in dry run, not for a paused company, letters by post or a request a newer one replaced.

## 0.8.0

- New per-person option `other_emails`: more e-mail addresses of the person, for example a work address or an old one. Contact data traders such as Apollo.io search by e-mail address; with only the app's mailbox in the letter they find nothing. The letter lists them as "Weitere E-Mail-Adressen" next to the e-mail the company asks for, else for the address and marketing traders the person wants and for custom brokers. Credit agencies that do not ask for an e-mail do not get them. Logs and notifications hide them like the other personal data.

## 0.7.0

- Optional list "marketing traders" (`marketing-traders`): 22 lead and marketing data traders that keep data of people who are not their customers (sweepstakes, co-registration, sponsor newsletters, own mailing lists, consumer databases, LiveRamp). Each was checked on its own website; the snapshot names the page and the day. Five privacy e-mail addresses and four postal addresses differ from the Datenanfragen.de records. Switch it on per person with `marketing_traders` (off by default); in `send` mode the companies are held until you release them on the page.
- They get erasure and objection like the address traders. The erasure request lets them keep an entry on their advertising blocklist, so they do not take the person into their lists again.
- Every letter to them gives the e-mail address, which they keep leads under; the postal and previous addresses only go to the eight that work with postal data.
- Replies from mail providers anybody can use (`gmail.com`, `web.de`, `email.de` and others) are no longer matched by the sender's domain, only by the reference or as an answer to the request.

## 0.6.1

- The counts in Home Assistant (open, overdue, needing action, done, next deadline) are updated after every mail sent, not only when the whole batch is out. On a first run with about 28 mails 20 s apart they stayed at 0 for about ten minutes.

## 0.6.0

- Optional list "more credit agencies" (`more-credit-agencies`): BFS finance, BFS health finance, DEMDA and Intrum Information Services get an access request (Art. 15) only, like the credit agencies. Switch it on per person with `more_credit_agencies` (off by default); in `send` mode the companies are held until you release them on the page.
- Left out after checking the companies' own pages: CS Connect (company data only), the Creditreform association (no consumer database) and Creditreform Boniversum (merged into infoscore, which is in the credit agencies pack).
- Checked corrections: where a company's own privacy policy names another privacy address than its Datenanfragen.de record, the app writes there (DEMDA: its privacy officer; also its birth date and previous addresses). Each correction names the page and the day it was read, and a broker list update does not undo it.
- `scripts/update_datenanfragen.py` builds the new list and prints what the corrections change, and which are no longer needed.

## 0.5.0

- To-do list: with the new option `todo_entity`, the steps that wait for you go on a Home Assistant to-do list (for example a Local To-do list) and are ticked off when they are resolved: reply to a company, send a request by post, send the admonition, consider a complaint. Items name the person by id only and carry the reference in the description.
- A restart adds nothing twice; an item you delete is not added again for the same step, one you tick off stays ticked. Paused companies and persons no longer in the options get no items. In `dry_run` the list is only checked.
- The status page warns when the to-do list is missing, unavailable or cannot take items.

## 0.4.0

- Letters by post: a **Letter (PDF)** button for requests to companies without e-mail, for requests whose reply asks for a letter by post or whose mail bounced, and for admonitions. Same text as the mail (including writing for someone else), DIN 5008 layout for a DL window envelope, German characters with the bundled Liberation Sans font.
- **Mark as posted** with the day the letter went out: the request is tracked like a mail, with the deadline a month later, the reminder and the admonition; a posted admonition gives two weeks. The page and the events (`by_post`) show what went by post. A company that got the last request by post gets the re-send by post too, and an e-mail answer to a printed letter that was not marked yet records it as posted.
- Replies asking for a letter by post are noted on the request even when they ask for something else too.
- `custom_brokers` take an optional postal `address` for letters.

## 0.3.0

- Optional pack "more address brokers" (`more-address-brokers`): 28 more address and contact data traders from the Datenanfragen.de category "addresses" that are relevant for Germany and take requests by e-mail. Switch it on per person with `more_address_brokers` (off by default); they get erasure and objection like the address traders. Switched on in `send` mode, the companies are held until you release them on the page; in `dry_run` the page shows their mails.
- `scripts/update_datenanfragen.py` picks that pack from the records and leaves out what is no address trader (service providers, a recruiter, a phone book, a debt collector and others; the reasons are in the script), records not checked by a person and companies that want requests in another language.
- Pause a company on the status page (Companies), for everybody or for one person: nothing new goes to it, neither requests nor re-sends nor admonitions, also when you pause it while a batch is being sent. Requests already sent stay open and are still tracked.
- Unknown slugs in `exclude_brokers` show a warning on the page.
- Previous addresses go only to address traders whose record asks for the address (not to contact data brokers that ask for name and e-mail).

## 0.2.0

- Several persons: a `persons` list in the options, each with a short id, name, addresses, birth date, an optional own reply address and the packs that apply. Requests, deadlines, reminders and status run per person and company.
- Writing for someone else: `representation` guardian (minor) or attorney. The letters say "im Namen von …" and are signed by `sender_name` (default: the first person writing for themselves); DOCS has a power of attorney template and the page shows a filled one.
- Sensors per person (open, overdue, action needed, done) next to the totals; the status page filters by person.
- Logs, events, notifications, MQTT topics and entity IDs carry the person's id, never a name.
- Breaking: `full_name`, `address`, `previous_addresses`, `birth_date`, `address_brokers` and `credit_agencies` moved into `persons`. Add yourself as the first person; requests sent before belong to them.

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
