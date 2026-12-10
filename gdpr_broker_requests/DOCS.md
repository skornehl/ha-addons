# GDPR Data Broker Requests

Address traders and credit agencies collect and sell addresses. Under the
GDPR you can ask them what they store (Art. 15), have it erased (Art. 17)
and object to its use for advertising (Art. 21(2)). This app writes those
requests by e-mail, for you and for people you write for (your children, or
adults who gave you a power of attorney), follows the answers and reminds you
when a company does not answer in time.

It writes to companies in Germany and the EU: by e-mail, or as a letter you
print and post where a company takes letters only. It does not fill in web
forms, scan websites for profiles or solve CAPTCHAs.

## Which companies get what

The list comes from the open [Datenanfragen.de](https://www.datenanfragen.de)
database (CC0, see [Data source](#data-source)). The app ships a pinned
snapshot and uses two of its company packs, plus three optional lists of its
own:

| Pack | Companies (snapshot 2026-11-29) | Requests |
| --- | --- | --- |
| Address traders (`address-brokers`) | ABIS, Acxiom, adpublisher, AZ Direct, Capaneo (Schober), CRIF, Deutsche Post Adress, Deutsche Post Direkt, eGENTIC, EURO-PRO, Ikadis Finance (Universum), QUADRESS, Regis24 | Erasure (Art. 17, keeping a blocklist entry) and objection to direct marketing (Art. 21(2)), as two mails |
| Credit agencies (`credit-agencies`) | Besurance HIS, CRIF, EURO-PRO, IHD, infoscore, Regis24, SCHUFA | Access (Art. 15) only: valid credit entries cannot be erased |
| More address brokers (`more-address-brokers`, off by default) | 28 companies, see [below](#more-address-brokers) | Erasure and objection to direct marketing, like the address traders |
| More credit agencies (`more-credit-agencies`, off by default) | BFS finance, BFS health finance, DEMDA, Intrum Information Services, see [below](#more-credit-agencies) | Access (Art. 15) only, like the credit agencies |
| Marketing traders (`marketing-traders`, off by default) | 22 lead and marketing data traders, see [below](#marketing-traders) | Erasure and objection to direct marketing, like the address traders |

A company in both packs (CRIF, EURO-PRO) gets the access request and the
objection to direct marketing, but no erasure request. Regis24 is in both
packs too, but gets the access request only, as a credit agency: on
2026-12-08 it confirmed that it uses no data for advertising and passes none
to address traders or advertisers, and it refuses erasure under Art. 6(1)(f)
GDPR. So a person with the address traders only gets nothing from it. Ikadis
Finance has no e-mail address in the database: the page has its letters to
print and post (see [Letters by post](#letters-by-post)). With both packs on (the default), the
first send is 27 mails to 16 companies per person; `more_address_brokers`
adds 52 mails to 26 more companies, `more_credit_agencies` 4 mails to 4 more,
`marketing_traders` 44 mails to 22 more.

### More address brokers

`more_address_brokers` (per person, off by default) adds the companies of the
Datenanfragen.de category "addresses" that are relevant for Germany, take
requests by e-mail and are in neither pack: Add Conti, Adresskontor
(FirmenListe), AmazingHiring, Apollo.io, Arnold, Demmerer & Partner, B2B
Monster, b2b-datenbank.de, beDirect, Contactout, Dealfront, Dun & Bradstreet
Deutschland, E2Ma, Fabian Wolf – Data Services (adressbar), Geno Media Circle,
Global Group TDA, KASPR, Media Information Systems, N.F.O ("Me" app),
Nexiga, panadress, RB Information Services, Sales.Rocks, SAZ Services,
useArtemis, WINDATEN and ZoomInfo. That is 52 more mails per person; ContactOut's two go out only once it is known to have a profile of
the person (see [ContactOut profile check](#contactout-profile-check)).
Dealfront gets mail at the address its own privacy notice names
(`privacy@leadfeeder.com`), not the one of its Datenanfragen.de record.
Growbots and RocketReach were on this list until 0.12.0 and are out for good
(see [Broker list updates](#broker-list-updates)).

Many of them trade business contact data (name, work e-mail and phone of
people in companies) rather than home addresses, so they matter most if you
are self-employed or appear as a contact person of a company. Left out are
companies of that category that are no address traders (service providers
working on their customers' data, a recruiter, a phone book, a debt collector,
market research, a face search engine, a US people-search site, a defunct
one) and Lusha, which wants requests in English. The app writes German
letters only. `scripts/update_datenanfragen.py` lists them with the reasons.

### More credit agencies

`more_credit_agencies` (per person, off by default) asks four more companies
what they store about the person (access only, nothing is erased):

| Company | What it keeps |
| --- | --- |
| BFS finance | Factoring: buys the invoices of companies and keeps data of the customers who owe them |
| BFS health finance | Buys and collects the bills of doctors and dentists: data of their patients |
| DEMDA | Tenant database that landlords query |
| Intrum Information Services | Credit agency of the Intrum group |

The answers show whether a company keeps wrong or old entries; have those
corrected (Art. 16) or erased where they are no longer allowed. Left out are
CS Connect (it keeps company and officer data only and sends private persons
to SCHUFA), the Creditreform association (an umbrella body without a consumer
database) and Creditreform Boniversum, which merged into infoscore Consumer
Data; infoscore is in the credit agencies pack already.

DEMDA's Datenanfragen.de record names its product address. The app writes to
the privacy officer that DEMDA's own privacy policy names for access requests
and adds the birth date and the previous addresses it asks for. Such corrections come with the page they were read from and the day;
they are part of the app (`checked` in the bundled snapshot) and an update of
the broker list does not undo them.

### Marketing traders

`marketing_traders` (per person, off by default) writes to companies that
keep data of people who are not their customers and pass it on for
advertising: lead pools from sweepstakes, co-registration ("I agree to
receive offers from these sponsors") and sponsor newsletters, own mailing
lists, and two that build consumer databases or identity graphs. Each of
them was checked on its own website and privacy policy; the snapshot names
that page for every company. Rohner Direktpartner has no Datenanfragen.de
record: the app keeps its own (address from the Swiss commercial register,
e-mail from GEMINI DIRECT's answer).

| Company | What it does | Gets |
| --- | --- | --- |
| ARENA Direkt | Lead generation, own mailing lists | name, e-mail |
| Aventura Post | E-mail contact programme fed by partner sites | name, e-mail |
| Best Relations Digital | Own pool of interested people | name, e-mail |
| Better Mail Media | Lead generation | name, e-mail |
| complead (Skyline Performance) | Lead generation | name, e-mail |
| Digital Dialog Lab | Sweepstakes, passes postal and e-mail data to sponsors | name, e-mail, address |
| einsAperformance | Lead generation, co-registration | name, e-mail |
| GEMINI DIRECT | Consumer database for direct marketing | name, e-mail, address |
| Green Heads | Own recipient database | name, e-mail |
| HCC | Prize draws by post and phone, mailings for partners | name, e-mail, address |
| Inside Lead | Co-sponsoring; sponsors advertise by post and e-mail | name, e-mail, address |
| Lead Spot Media | Co-sponsoring, co-registration | name, e-mail |
| LiveRamp | Identity graph from names, postal and e-mail addresses | name, e-mail, address |
| MyGimi | E-mail contact programme fed by partner sites | name, e-mail |
| Performance Lead | Sells double opt-in leads | name, e-mail |
| Performance Profis | Sponsor newsletters, sweepstakes | name, e-mail, address |
| Rohner Direktpartner (Switzerland) | Rents out addresses; GEMINI DIRECT names it as the source of its data | name, e-mail, address |
| Supreme Media | Leads, direct mail to German households | name, e-mail, address |
| Traffego | Own sweepstakes, leads for clients | name, e-mail |
| Trusted Traffic | Own pool of interested people | name, e-mail |
| vitalox | Newsletter pools, sweepstakes | name, e-mail |
| Zarenga | Own mailing lists from its portals | name, e-mail, address |

- These companies keep leads under the e-mail address, so every letter gives
  the address requests come from (the person's `reply_to` or the shared
  mailbox). If the person signed up somewhere with another address, the
  company may answer that it has no data; reply to it with that address.
- The postal address and previous addresses only go by mail to the companies
  that work with postal data, so that a mail does not hand a trader an
  address it did not have. A printed letter always shows your address as the
  sender.
- Several of them belong together and may answer for each other: Performance
  Profis, Zarenga, vitalox and Trusted Traffic are linked (a shared address in
  Bonn, the same management), Green Heads, Best Relations Digital and Digital
  Dialog Lab use the same privacy policy text, and Aventura Post and MyGimi
  answer through Talk2 GmbH. Aventura Post, MyGimi and Traffego may also
  answer from another domain than their privacy address. Such answers are
  matched by the reference or as a reply to the request; one that comes from
  the domain of another company in the list may be added to that company's
  request instead. Check those and set the status by hand.
- HCC only has an address at a mail provider anybody can use (`email.de`),
  so its replies only count with the reference or as a reply to the request
  (see [After sending](#after-sending)).
- MyGimi did not take mail at the privacy address its site names. It gets it
  at `privacy@mygimi.com` from its Datenanfragen.de record, which its own site
  does not confirm.
- blueleads was in the list until 0.9.2 and is out for good: both its privacy
  address and the one from its privacy page bounce, the second domain does not
  exist (see [Broker list updates](#broker-list-updates)).

Left out: shops, publishers, comparison sites and loyalty programmes such as
PAYBACK and DeutschlandCard (an erasure would end your account there), ad
tech that only knows cookie IDs (a letter would give it your name and
address), agencies that only work on their clients' data, and companies
that are gone or could not be checked.

All letters are the German Datenanfragen.de templates `erasure-default`,
`objection-default` and `access-default`; overdue requests use `admonition`
and `complaint`. Erasure letters to the address traders, more address brokers
and marketing traders add a sentence that lets the company keep an entry on its
advertising blocklist, limited to the data it needs for that.
Otherwise it would delete the person everywhere, the blocklist included, and
could buy or take the same data from a partner again. Custom brokers do not get
it.

### What the letters contain about a person

Each letter only carries what that company's database record asks for:

- the name always, and the current address unless the record asks only for
  name and e-mail (AmazingHiring, Geno Media Circle, KASPR and most
  marketing traders),
- the e-mail address where the record asks for it (and for every marketing
  trader): the person's `reply_to` or the shared mailbox. A company that knows the person under another
  address (e.g. at work) may answer that it has no data,
- previous addresses for address traders that ask for the address (if the
  person wants that pack) and
  for companies whose record asks for them (AZ Direct, infoscore, Besurance HIS,
  DEMDA); SCHUFA only wants them after
  a move in the last 12 months and does not get them,
- the birth date only where the record asks for it (Regis24, infoscore,
  Besurance HIS, DEMDA). Without a birth date those companies may ask back;
  the preview says so.

Personal data stays in the app options and in the app's `/data` folder
(which is part of Home Assistant backups). It is never logged. Logs, events,
notifications, MQTT topics and entity IDs carry the person's `id`, company
names, request types and references, never a name, address or birth date.

## Getting started

1. Install the app and open its options. Leave `mode` at `dry_run`.
2. Fill in `email` (the mailbox the requests go out from and replies come
   back to) and add yourself under `persons`: an `id` you choose, name,
   current address, previous addresses and (optional) birth date. More
   persons: see [Several persons](#several-persons).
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

Leave a company out for everybody with `exclude_brokers` (its slug, e.g.
`schufa`; the page lists the slugs under **Companies** and warns about a slug
it does not know). To stop writing to a company for a while, or for one
person only, pause it instead: see [Pausing a company](#pausing-a-company).
Add companies with `custom_brokers`, each with `name`, `email` and optionally
`requests` (e.g. `erasure,objection` or `access`) and `address`, the postal
address for a letter (one line with commas, e.g. `Postfach 1, 10115 Berlin`).
When a company of yours comes onto the list with the same e-mail address, the
list's entry takes over: its requests carry on (no second request, not held),
and the log says you can remove your entry.

### Pausing a company

The **Companies** section of the page lists every company the persons write
to, with its slug and a **Pause** button. On the overview a pause holds for
everybody; with a person picked at the top, for that person only. The pause
is stored in the app's `/data` folder and survives restarts and updates.

A paused company gets nothing new: no first request, no re-send and no
admonition (the **Send admonition** and **Mark as posted** buttons are gone
while it is paused). The
mails that wait for it are counted on the page. Requests already sent stay as
they are: replies are still matched, the deadline still runs and an overdue
request still gets its admonition draft and reminder. If you are done with
such a request, set its status by hand. **Resume** sends what is due at the
next run; a company that was held stays held until you release it.

## Several persons

Each entry in `persons` is one person the app writes for. Example with
invented data:

```yaml
email: familie@example.org
persons:
  - id: max
    full_name: Max Mustermann
    address: Musterstraße 1, 12345 Musterstadt
    previous_addresses:
      - Altweg 2, 54321 Altstadt
    other_emails:
      - max@firma.example
    birth_date: "1970-01-01"
    representation: self
  - id: kind1
    full_name: Erika Mustermann
    address: Musterstraße 1, 12345 Musterstadt
    birth_date: "2015-05-05"
    representation: guardian
    credit_agencies: false
```

- `id` is a short name you choose (a–z, 0–9 and `_`, up to 24 characters).
  Logs, events, notifications, MQTT topics and entity IDs use it instead of
  the name, so pick one that does not give the name away (`kind1`, not a
  child's first name). Keep it once requests are out: the requests belong to
  the id, so a new id counts as a new person and all mails would go out again.
- Requests, deadlines, reminders and status run per person and company. Every
  mail has its own reference, so a reply that quotes it belongs to exactly
  one person. A reply without the reference is matched by the company's
  domain. With several persons such a reply never closes a request: the app
  adds it as "reply received" and you set the status. If the company has open
  requests for several persons, it looks for one person's full name in the
  reply to pick where to add it; the name of whoever writes for others counts
  for all of them. If it finds none or more than one, the reply goes to all.
- `address_brokers` and `credit_agencies` choose the packs for each person
  (default: both), `more_address_brokers`, `more_credit_agencies` and
  `marketing_traders` the optional lists (default: off). `custom_brokers` get requests for every person.
- All mails go out from the shared mailbox and replies come back to it.
  `reply_to` gives one person a different reply address. The app does not
  read that mailbox, so forward the replies to the shared one or set the
  status by hand.
- A person added later is held like a new company: the page shows their
  mails, and nothing goes out for them until you press **Send these at the
  next run**. That includes your `custom_brokers`. If you remove a person,
  their requests stay on the page without reminders or drafts, no longer count
  in the totals, and their sensors are deleted.

### Writing for someone else

With `representation: guardian` (a parent for a minor) or `attorney` (an
adult who gave you a power of attorney), the mails come from `sender_name`
(default: the first person with `representation: self`). Requests,
admonitions and complaint drafts say so right after the greeting:

> dieses Schreiben richte ich als Elternteil und gesetzliche Vertretung im
> Namen von Erika Mustermann an Sie. Einen Nachweis der Vertretung reiche ich
> auf Anfrage nach. Angaben in der ersten Person beziehen sich im Folgenden
> auf Erika Mustermann.

With `attorney` it starts "dieses Schreiben richte ich mit Vollmacht im Namen
von … an Sie. Die Vollmacht reiche ich auf Anfrage nach." The writer signs,
with "(gesetzliche Vertretung von …)" or "(mit Vollmacht für …)" below the
name. Name, address and birth date in the letter are the represented
person's.

Companies may ask for proof before they answer: a power of attorney signed by
the person, or for a child, proof that you have custody (for example the
birth certificate). The request then shows "Needs ID/action"; send the proof
and set the status back. For `attorney` persons the app's page has a
filled-in power of attorney to print and sign. The app does not know your
own address, so fill in that line by hand. The general text:

```text
Vollmacht

Ich, <Vorname Nachname>,
geboren am <TT.MM.JJJJ>,
wohnhaft <Anschrift>,

bevollmächtige hiermit

<Name der bevollmächtigten Person>,
wohnhaft ______________________________,

mich gegenüber Unternehmen und Behörden in Angelegenheiten nach der
Datenschutz-Grundverordnung (DSGVO) zu vertreten.

Die bevollmächtigte Person darf in meinem Namen insbesondere Auskunft
(Art. 15 DSGVO) und Löschung (Art. 17 DSGVO) verlangen, Widerspruch gegen
Werbung (Art. 21 DSGVO) einlegen, Antworten und Auskünfte entgegennehmen,
Mahnungen schreiben und Beschwerden bei einer Aufsichtsbehörde
(Art. 77 DSGVO) einreichen.

Die Vollmacht gilt bis auf Widerruf.


Ort, Datum: ______________________________


Unterschrift von <Vorname Nachname>: ______________________________
```

### Upgrading from 0.1.0

0.2.0 moves `full_name`, `address`, `previous_addresses`, `birth_date`,
`address_brokers` and `credit_agencies` into `persons`. Home Assistant drops
the old fields when the app updates, so add yourself as the first entry of
`persons` before you start it again. Requests sent with 0.1.0 belong to that
first person.

## After sending

Each mail has a reference ("Mein Zeichen", e.g. `2026-K7M2QX9P`) in the
subject and at the top of the text. The app reads new mail in the IMAP
folder (read only: nothing is marked as read or moved) and assigns a reply
to a request by:

1. the reference in subject or text,
2. the `In-Reply-To`/`References` headers,
3. the sender's domain (all open requests to that company, also those sent
   under an entry that is gone since: your own entry the list took over or
   that you removed; then the company with the same address counts, or else
   the address the request went to). If it matches several requests, a reply that looks done closes none of them: it is
   added to each, and you set the status. Addresses at mail providers anybody
   can use (such as `gmail.com`, `web.de` or `email.de`) are never matched by
   their domain.

It then guesses what the answer means from its wording, without the quoted
original below it:

| Status | When |
| --- | --- |
| Sent | Mail sent, no answer yet |
| Reply received | An answer that is neither of the two below, or an acknowledgement or auto-reply |
| Needs ID/action | The company asks for an ID, a form, a signature, more data or a letter by post, or the mail bounced |
| Done | "deleted", "advertising block", "objection noted", "no data stored", or for access requests an answer with an attachment; an erasure request only with "deleted" or "no data stored". Shown as "Deletion confirmed", "Objection confirmed" or "Answered" |
| Overdue | No final answer one month after sending |

The guess can be wrong. Read the answers and correct the status on the
request's page; a note field is there for what you did. An answer that asks
for something counts as "Needs ID/action" even when it also says the request
is done (e.g. "deleted; please send future requests by post"): then set it to
done yourself. A reply the app cannot process or the mail
server does not hand out, even after three tries, is skipped; the page and a
notification name its sender's domain so you can set the status by hand.

An erasure request is only done when the company confirms the deletion or
says it has no data. The letter may let it keep an entry on its advertising
blocklist, so a reply that only confirms such a block, the objection or an
access answer does not close the request: its note says "No deletion
confirmed (advertising block)" or names what was found. Read it and set the
status. Taking the person off a mailing, newsletter or advertising list
("aus unseren Verteilern entfernt") counts as an advertising block, not as
deleted.

### Sending details

A company may ask for more details to identify the person (Art. 12(6)): the
birth date, a phone number, the address it wrote to. Once a request has an
answer, its page has a **Send details** box:

- Tick what the company asked for: birth date, address, previous addresses,
  other e-mail addresses, phone number (the per-person option `phone`), and
  write your own words if needed. Nothing is ticked beforehand; a detail the
  options lack is greyed out. The values are always those of the request's
  person: a child's request only gets the child's details.
- **Show the mail** shows the whole mail as it goes out: to whom, the subject
  and the text. Only **Send this mail** sends it (after one more question);
  **Discard** drops it. If anything changed in between (the options, the day,
  a newer mail from the company), the app refuses: tick and look again.
- The mail is a reply to the company's latest mail: to its sender (to the
  request's address if that was a no-reply address), with "Re:" and the
  company's subject plus the reference, and `In-Reply-To`/`References` set. It
  says "wie erbeten, reiche ich zur Identifikation folgende Angaben nach:", then
  only the ticked details and your text; no request text. For a represented
  person it says who writes for whom. Delivery reports are no company mail, and
  after a bounce there is no answer.
- It is kept as a message of the request (stored before it goes out, so it is
  never sent twice). A "Needs ID/action" request is "Sent" again (waiting for
  the company), its to-do item and the "needs you" notification on the HA page
  go away (a push to `notify_service` stays on your phone), and the event
  `gdpr_broker_requests_details_sent` names the details (not their values).

**The deadline** does not start anew, it rests: from the company's question
(its latest mail) until you send the details, the month stands still (Art.
12(6); EDPB Guidelines 01/2022 on the right of access, para. 159: "a
suspension in time until the controller has obtained the information needed",
if it asked without undue delay). So the deadline moves by those days; the
request's note says how many. Answered the same day, it stays. In detail:

- It rests only for a request that is "Needs ID/action", the company's question.
  If the app took the question for an ordinary reply, set that status first.
  Further details to the same question, or details nobody asked for, do not
  move the deadline.
- A company that asked only after the deadline gets no rest: the request is
  overdue (with an admonition draft), and an admonition that went out stays with
  its two weeks.
- The question's day comes from the company's mail (its `Date`), but counts no
  earlier than the request or your last mail to it, and no later than today.
- The rest only holds if the company asked promptly and only for what it needs
  to identify the person (EDPB para. 68, 70); the app does not judge that.

Not offered in `dry_run`, for a paused company, while a mail is on its way or
before ContactOut's profile check.

### Your own answers

You may also answer a company from your own mail program. The app sees your
answer in two ways:

- **In the sent folder.** With `imap_sent_folder` set (as the server names
  it, e.g. `Sent` or `INBOX.Sent`), the app reads that folder too, read only like the inbox. A mail
  there that answers in a request's thread (its `In-Reply-To` or `References`
  name the company's mail or one the app sent) or names the request's
  reference in its subject belongs to that request. The app reads only the
  headers of the other mails there, never their text, and keeps nothing of
  them. The first read goes back to the day of the oldest open request, once,
  so answers you sent before this version count too.
- **In the inbox.** A mail from one of your addresses (the mailbox's `email`,
  and each person's `email`, `other_emails` and `reply_to`) found the same way,
  or by the one reference its text names, e.g. a copy to yourself in CC or BCC.

Such a mail is your answer, never the company's, even if it quotes the
company's question. It shows as "Your answer (from your mail program)" among
the messages, and the request waits for the company again ("Sent"):

- **"Needs ID/action":** the deadline rests from the company's question (its
  last mail that asked something; an acknowledgement after it does not count)
  to the day of your answer, as with [Sending details](#sending-details) (the
  same rules). The to-do item and "needs you" notification go away.
- **"Reply received":** the company asked for nothing, so the deadline stays.

The answer is only kept, and changes nothing, if the company asked again after
it (an answer read only later, from the sent folder), if the request has
another status, or if the company's mail it answers covered several persons'
requests (a mail without a reference) and your subject names none of them. A
forward (subject `WG:`/`Fwd:` or a "forwarded message" block), an away notice
and a read receipt are no answers; a company's reply you forwarded from another
mailbox of yours (see `reply_to`) stays the company's reply.

**I answered.** The app did not see your answer (no sent folder set, or your
mail is not in the thread)? Press **I answered** on the request's page with
the day you answered (not before the company's mail): it has the same effect
as an answer found in the sent folder.

Mails from your addresses that earlier versions kept as the company's reply
become yours at the next check (forwards stay as they are). A "Needs
ID/action" or "Reply received" request changes as above if the latest of them
came after the company's mail, and goes back to "Sent" if there is no company
mail at all; anything else such a mail set before stays, so check those
requests. This runs once, and again when you add an address to the options.

### Deleting a request

**Delete request** on a request's page, after one more question, removes the
request and its mails from the app for good, for example when it went to a
company that is no data broker. The app then does not send this kind of
request to this company for this person again: not at the next run, not in a
new cycle, not after a list update (not even under a new name with the same
address). A later mail that names the deleted request or answers one of its
mails is matched to no request. The overview lists such requests under
**Deleted requests**; **Allow again** lets the app send it when it is due
(at once, if there is no other request of that kind). Requests of earlier
cycles and of other persons stay. The event `gdpr_broker_requests_deleted`
names the request.

### Sperrvermerk (blocked instead of deleted)

Some companies do not delete the data but block it (a Sperrvermerk, or a
restriction of processing). Then a later erasure request would lift the block,
and the address could be bought again. A **Sperrvermerk** is kept per person
and company, not per request:

- The app sends that company no erasure request for that person any more: not
  in a new cycle after `resend_months`, not after a list update (not even under
  a new name with the same address), not after **Allow again**. **Send again
  now** refuses it. An open erasure request is closed with a note.
- Objection and access requests go on as usual.

**Set Sperrvermerk** on any request's page of that person and company sets it,
after one more question and with a note if you like. The overview lists all of
them under **Sperrvermerk**; **Remove** there or on the request's page lifts it,
and the erasure request goes out again when it is due. The event
`gdpr_broker_requests_blocked` names the request it was set on.

The app sets it by itself only when a company's reply says it plainly: in one
sentence, as a fact about your data (not negated, no condition, no offer), that
the data is blocked (Sperrvermerk, restriction of processing) instead of
deleted, and the reply asks for nothing and confirms no deletion. The same goes
for an answer to the erasure request (only that one) that keeps name and
address for good on the company's blocklist: "dauerhaft" and stored or blocked
(speichern, sperren) in one sentence, Werbesperrliste, Sperrliste or Sperrdatei
in it or in the sentence before. Such a mail must speak of no deletion in any
way (naming your request is fine), confirm no objection, and name the request
(its reference, or a reply to its mail): to an objection the same text is the
usual confirmation.
The erasure request is then done. A reply that only mentions a Sperrvermerk or a
restriction of processing, says it with a condition or an offer, also confirms
a deletion, or is matched to a company only by its domain gets a note to check
it, nothing more (a reply that asks you for something keeps its own note; the
request's page shows the check either way). An
advertising block (Werbesperre, Robinson list, blocklist) and the usual list of
your rights are no Sperrvermerk. The summaries of a language model never set
it.

### PDF attachments

A PDF that comes with a company's mail (an access answer, a form, a letter as a
file) is kept with the request: on the request's page under **PDF attachments**
with its size and the mail it came with, and the mail in the list is marked
"PDF". **Download** gives the file as it came; **Delete** removes it from the
app after one more question (the mail and its text stay; a Home Assistant
backup made before still holds the file). Deleting a request deletes its PDFs
too. They are kept only in the app's database in `/data`, never in the logs.

The app keeps up to 10 PDFs per mail of up to 20 MB each, and reads mails that
belong to a request up to 25 MB whole. A file only counts if it is a PDF (by
its type or name, and its first bytes); a PDF in a forwarded mail counts too.
The same file on several mails is kept once. All PDFs together take at most
300 MB; after that new ones stay in the mailbox only, and the log says so once.
One mailbox check reads at most about 100 MB of PDFs; the mails after that
follow at the next check.

Mails that came before 0.14.0 were kept as text only. The update queues them,
and the app looks each of them up in the mailbox once (by its Message-ID, read
only, 25 per mailbox check, only when the mailbox check itself worked) and
keeps its PDFs while the mail is still there. A mail you deleted or moved out
of `imap_folder` meanwhile keeps only its text; so does one the server does not
hand out, one over 25 MB, and one whose lookup broke off three times. A PDF you
delete is not looked up again.

### The overview

Above the requests, **Show** lets you tick the statuses whose requests the
overview lists, e.g. without "Done". The choice is kept (in `/data`, also
after a restart) until you change it; the heading counts what is shown and
what there is.

### Summaries by a local language model

Optional: with `ollama_url` set to an [Ollama](https://ollama.com) server (the
Ollama app, e.g. `http://76e18fb5-ollama:11434`), a language model on your own
hardware reads every company mail and writes:

- a one-sentence summary,
- what the company asks for (birth date, address, ID document, a letter by
  post, a web form, a confirmation link ...), each with the words of the mail
  that say so,
- what it offers (e.g. a blocking list against advertising),
- the next step, and a category (data deleted, no data stored, asks for
  something, acknowledgement ...).

It is shown on the request's page under **Summary of the latest mail**, as a
line under each mail and in the overview's note column, and the "needs you"
notification waits for it (at most 15 minutes) so it says what the company
wants. Details it found asked for start ticked under **Send details**; nothing
is sent before you look at the mail and press the button.

The summary is only a hint. The status of a request stays with the app's rules
and with you: the model never sets it. Where it reads a mail differently (the
request is done, but the model sees a question), the page says so. An ask is
only listed if its quote is really in the mail, so an invented "please send
your e-mail address" never shows.

Only the company's own text goes to the model, without the quoted request (it
has the birth date and the address) and with names, addresses and e-mail
addresses replaced as in the log. On a CPU a mail takes half a minute to two
minutes, so the model reads in the background, one mail at a time, newest
first; at the start it reads the mails of the open requests once. A mail it
cannot read is tried three times (10 and 30 minutes later); **Read again** on
the page reads it once more. If Ollama cannot be reached or lacks the model,
the overview says so and notifications go out without a summary.

`ollama_model` is the model (default `qwen2.5:7b`, about 5 GB of RAM while it
reads; download it in Ollama first), `summary_language` the language of the
summaries (`de` or `en`).

### Deadlines

Companies have one month to answer (Art. 12(3)). On the deadline day the app
sends a reminder; the day after, requests that are still "Sent" or "Reply
received" become **Overdue**, and the request page shows an admonition draft
with a **Send admonition** button (and a letter to print, see
[Letters by post](#letters-by-post)). The admonition gives the company two more
weeks. If those pass too, the app tells you again and the page shows a
complaint draft for the data protection authority. The app never sends the
complaint.

"Needs ID/action" stops the clock. With **Send details**, your own answer
from your mail program or **I answered** it rests until you answer (see
[Sending details](#sending-details) and [Your own answers](#your-own-answers)). If you sent what was asked
another way and set the status back to "Sent" or "Reply received" by hand, a
new month starts. The same
happens when you set an overdue request back (the company asked for the
extension of Art. 12(3)) or reopen a done one: a new month from that day, and
a new admonition draft if that one passes too.

**Send again now** on a request page sends the same request once more with the
current options, as the next cycle, and closes the old one ("Sent again as
…"). Use it when a company found nothing under the data of the first letter
and you added more, for example `other_emails`. It is not offered in dry run,
for a paused company, for letters by post or for a request a newer one
replaced.

### Letters by post

Some companies take requests only by letter, others answer a mail with
"please write to us by post". The page has a **Letter (PDF)** button for:

- every request due to a company without an e-mail address, and the re-send
  to a company that got the last request by post, under **By post** on the
  overview,
- a request whose reply asks for a letter by post, or whose mail bounced, on
  the request's page,
- an admonition, next to **Send admonition** (in `dry_run` mode too).

The letter has the same text as the mail, including the paragraph and the
two-line signature when you write for someone else, with the reference
("Mein Zeichen") and today's date at the top right. The layout is DIN 5008
form B: folded twice, it fits a DL envelope with a window (return address
and recipient show through it). Sign it and post it.

Then press **Mark as posted** with the day it went out (today unless you
change it; not in the future, at most 60 days back). A letter to a company
without e-mail becomes a request like a mail; a request that went by post
after a mail waits for the company again. A printed letter keeps its
reference until it is marked as posted; if the company answers it by e-mail
first, the app takes it as posted on the day it was last printed.
Either way the deadline is a month after that day, with the reminder, the
overdue status and the admonition draft as usual; a posted admonition gives
the company two weeks. Replies by e-mail are matched by the reference. Answers
that come by post you enter yourself: set the status on the request's page.
In `dry_run` mode the letters can be printed but not marked as posted.

### Web forms

Some companies answer a mail with "please use our web form". For these the
app knows the form; it was checked by hand (read only, nothing was sent) on
2026-12-08:

| Company | Form | Takes | What it needs |
| --- | --- | --- | --- |
| ContactOut | [contactout.com/optout](https://contactout.com/optout) | erasure | e-mail, then a link by mail; name and profile URL; human checks |
| Dealfront | [privacycockpit.leadfeeder.com](https://privacycockpit.leadfeeder.com/?locale=de-DE) | erasure | e-mail, then a link by mail; you delete each record; hidden check |
| infoscore | [selbstauskunft.experian.de](https://selbstauskunft.experian.de/) | access | name, birth date, addresses; image code; no ID document |
| ZoomInfo | [privacy request](https://www.zoominfo.com/trust-center/privacy-request) | all three | e-mail, country, the right; human check |

All have a human check (CAPTCHA, Turnstile), a link sent by mail or both, so
the app never fills them in or sends them. When such a company
asks for its form ("Formular", "web form", "opt-out form", "privacy form",
"Google Form", "privacy center" or "privacy cockpit"), the request needs
action with the note "The company asks for its web form", and only then the
request's page shows a **Web form** box: what to
do, the link, and each field with the value from the options and a **Copy**
button (the request text for a description field). A profile URL comes from
the person's `profile_urls`, else from the link you entered at the
[ContactOut profile check](#contactout-profile-check). A to-do item "fill in the web form" has the
link but no personal data.

Sent it? Paste what the form showed (a confirmation, a request number) into
the box and press **Submitted via the web form** with the day you sent it
(not before the request went out by mail or post, at most 60 days back). The
app keeps that as a message of the request, as proof, and the company has a
month from that day again, like after a letter by post. The box stays on the
page, so a second submission can be recorded too. Not in `dry_run`, not for
a paused company, and not for an overdue request: there the admonition comes
next. A mail that then asks you to confirm a link needs action with the note
"asks for a confirmation": click the link in that mail.

A form takes only the kinds listed. ContactOut's and Dealfront's forms only
delete: for the other kinds the mailed
request stands, as the company's own privacy notice names the e-mail address
for them, and the page says so. infoscore's auto-reply says it handles the
mailed request too, so its form is only needed if it does not.

Until 0.12.0 the app could send Growbots' form itself and open the
confirmation link of its mail (`submit_web_forms`, `open_confirmation_links`).
Growbots is off the list since 0.13.0, so both options are gone. A value left
in the options does nothing: Home Assistant notes in the Supervisor log that
the option no longer exists, and the app's log says you can remove it.

### ContactOut profile check

ContactOut (one of the [more address brokers](#more-address-brokers)) sells
contact data of people it has a profile of. A request to it for someone it
has no profile of would only hand it a name and an e-mail address. So the app
writes to ContactOut, by mail or through its form, only once it is known to
have a profile of the person.

Until then its mails and letters wait. The overview has a **ContactOut profile** card
with a line per person: the state, a **Search the web** link (a Google search
for the name and contactout.com that you open yourself; the app never reads
search pages), a field for the profile link and the buttons **Profile found**
and **No profile**. A represented person (a child) gets no search link: their
name goes into no search, and you check it yourself. Below it are the mails
that wait. A to-do item "check whether it has a profile" says so too; it
carries the person's id, no name.

- **Profile found**, with or without the link: the mails go out at the next
  run. A link you enter (https on contactout.com) fills the profile URL in the
  [web form](#web-forms) box. A link on contactout.com in the person's
  `profile_urls` counts as found by itself; "No profile" is refused then
  (remove the link from the options first).
- **No profile**: nothing goes to ContactOut for that person. Requests to it
  that went out before and are still open are closed with the note "Closed:
  no ContactOut profile found (checked <day>)": no reminder, admonition, to-do
  item or re-send, and no `_done` event, since ContactOut confirmed nothing.
  Open requests nobody has checked stay open, but they wait for the check
  too: until then their page offers no admonition and no web form, and their
  only to-do item is the check.

A check counts for one cycle (`resend_months`); then it is due again (with
`resend_months: 0` it counts for good). You can override it at any time:
**Profile found** after "no profile" lets the mails go out, and a closed
request can go out with **Send again now** on its page.

**Searched by the app (optional).** With `brave_search_api_key`, your own key
of the [Brave Search API](https://brave.com/search/api/) (a free monthly
credit covers about 1000 searches; a card is needed), the app searches for
`"<name>" site:contactout.com` itself in `send` mode, right after the mailbox
check, once per person and cycle. A link like
`contactout.com/<first>-<last>-email-<digits>` counts as a profile if it
starts with the person's first name and shares a last name with it; ü, ue
and u count as the same, titles ("Dr.") and a maiden name ("geb. …") do not
count. It errs towards a profile, since "no profile" closes requests.
Anything else counts as no profile. The app
keeps only found yes/no and the day, as Brave's terms allow search results to
be stored only transiently: the link it found is shown on the card until the
app restarts, and **Use this link** takes it over as your entry. If the search
fails (a refused key, no connection), the log says why with the person's id,
the check is yours meanwhile (to-do item), and the app tries again a day
later. The name of a represented person (a child) goes to no search service:
their check is always yours. A search index can miss a profile; if you know
better, press **Profile found**. In `dry_run` nothing is searched.

### Re-send cycle

Address traders buy data again. A request that is done goes out again after
`resend_months` (default 6, 0 turns it off) with a new reference. Requests
that are still open are never re-sent, and an erasure request never to a
company with a [Sperrvermerk](#sperrvermerk-blocked-instead-of-deleted).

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
| `sensor.gdpr_broker_requests_<id>_open`, `_overdue`, `_action_needed`, `_done` | The same counts for one person |

Counts follow the latest cycle per person, company and request type. The
totals list each request with the person's id in brackets. The status page
filters by person.

Companies are in alphabetical order everywhere: on the page, in the sensor
attributes, in notifications and on the to-do list. Case does not matter, an
umlaut sorts like its base letter (Ä as A) and ß as ss. With several persons
the page lists the mails by company and then by person.

Events: `gdpr_broker_requests_sent`, `_reply`, `_action_needed`, `_done`,
`_deadline` (deadline day), `_overdue`, `_admonition_sent`,
`_admonition_expired`, `_details_sent` (with `details`, the names of the
details sent), `_deleted` (a request you deleted) and `_blocked` (a
Sperrvermerk set, with `by`: `hand` or `reply`), each with `person` (the id), `broker`, `broker_slug`,
`kind`, `reference`, `deadline` and `status` (an `_action_needed` for a
letter-only company has `person`, `broker`, `broker_slug` and `reason`; a
letter marked as posted fires `_sent` or `_admonition_sent` with `by_post:
true`, a request marked as submitted via a web form `_sent` with `web_form:
true`). Needing action, deadlines and the
letter-only companies also create a notification in Home Assistant, and with
`notify_service` (e.g. `notify.mobile_app_phone`) a push message.

### To-do list

With `todo_entity` set, each step that waits for you goes on that to-do list,
and the app ticks it off once the step is resolved:

| Item | When | Ticked off when |
| --- | --- | --- |
| `<id>: <company> – reply needed (<kind>)` | The company asked something (an ID document, more data) | The request no longer needs action: a new reply came, you sent details, answered from your mail program or pressed I answered, you deleted the request, or you set the status on the page |
| `… – send the request by post (<kind>)` | The company takes letters only, asked for a letter, got the last request by post, or the mail bounced | You mark the letter as posted |
| `… – send the admonition (<kind>)` | The deadline passed | The admonition went out or is marked as posted |
| `… – consider a complaint (<kind>)` | The two weeks of the admonition passed too | The request is done or you set another status |
| `… – fill in the web form (<kind>)` | The company asked for its [web form](#web-forms) | You mark the request as submitted via the web form, or set another status |
| `… – check whether it has a profile` | ContactOut's mails or letters wait for its [profile check](#contactout-profile-check), or a request to it is open, and nobody checked this cycle; not while the app searches itself | You press **Profile found** or **No profile**, or the search answered |

`<id>` is the person's id; items never carry a name, an address or a birth
date. The description has the reference; the drafts and letters are on the
app's page. An item you delete is not added again for the same step, one you
tick off yourself stays ticked; if the company asks again later, a new item
comes. A paused company gets no items: pausing ticks its items off, resuming
brings them back. In `dry_run` the app only checks the list and adds nothing.

The app keeps its open items in alphabetical order (company, then person) on
the places they hold on the list: new items are moved in among the others.
Items you added yourself and ticked-off items are never moved. Moving goes
through the Home Assistant WebSocket API (`todo/item/move`, with the same
Supervisor access as the other calls); Local To-do supports it. A list that
cannot reorder items stays in the order the items came; if moving fails, the
items are added all the same, the log says why, and the next run tries again.

To create a list: **Settings** → **Devices & services** → **Add
integration** → **Local To-do**, and give it a name such as "GDPR requests".
Its entity ID (e.g. `todo.gdpr_requests`) is shown on the integration's
entity; put it into `todo_entity`. Any to-do list that can add and update
items works; descriptions only go on lists that support them. If the list is
missing or cannot take items, the app's page says so.

## Broker list updates

**Update broker list** on the app's page fetches the current company records
of the packs from GitHub and stores them in `/data`; the page lists changed
e-mail addresses. Which companies belong to the app's own lists, the checked
corrections and the letter templates always come from the app itself, so they
only change with an app update.

In `send` mode, companies that can be mailed now but could not before are
held: new in a list update or a new app version, from a pack you switched
on, or with an e-mail address they did not have before. The page shows their
mails, and nothing goes to them until you press **Send these at the next
run**. Your own `custom_brokers` are not held. A company that only got a new
slug but kept its address gets no second request; two companies that share a
privacy mailbox each get their own.

A company that cannot be reached, or should get no request, is taken out for
good: blueleads GmbH (`4wave`), whose addresses both bounce, and since 0.13.0
Growbots Inc. (`growbots`), which only keeps business contact data, and
RocketReach (`rocketreach`), taken off on 2026-12-09 (its Datenanfragen.de
record named VeraSafe, its EU representative, which is no data broker). No
update brings them back. When the app starts with such a version, it closes the
open requests to that company ("Closed" on the page) with the note "Closed: company removed
from the list." and the reason; they get no reminder, admonition, to-do item
or re-send, and no `_done` event. One you set back to an open status is closed
again at the next check. A company of your own in `custom_brokers` is not
affected, and `exclude_brokers` may still name a removed slug without a
warning.

The same way the app closes the open requests a company no longer gets: so
far the objection and erasure requests to Regis24, which gets access requests
only (see [Which companies get what](#which-companies-get-what)). Their note
is "Closed: Regis24 is a credit agency, only access requests (no advertising
use confirmed 08.12.2026)". Its access requests stay as they are, and no update
changes it.

## Options

| Option | Default | Meaning |
| --- | --- | --- |
| `mode` | `dry_run` | `dry_run` shows the mails, `send` sends them |
| `email` | | The mailbox requests go out from and replies come to; needed for `send` |
| `sender_name` | first `self` person | Who writes and signs for represented persons |
| `persons` | | One entry per person, at least one for `send`; the preview uses a placeholder person while it is empty |
| `persons` → `id` | | Short name you choose, used instead of the name in logs, events, topics and entity IDs |
| `persons` → `full_name`, `address` | | Needed |
| `persons` → `previous_addresses` | | Older addresses, one per entry |
| `persons` → `other_emails` | | More e-mail addresses of the person (work, old ones), one per entry. They go to companies whose record asks for an e-mail, to the address and marketing traders the person wants and to custom brokers, not to credit agencies |
| `persons` → `birth_date` | | `1970-01-31` or `31.01.1970` |
| `persons` → `phone` | | Phone number, only sent when you tick it under [Send details](#sending-details) |
| `persons` → `profile_urls` | | Links to the person's profile at companies whose [web form](#web-forms) asks for one (ContactOut, LinkedIn), one per entry; only shown on the app's page. A contactout.com link also counts for the [profile check](#contactout-profile-check) |
| `persons` → `reply_to` | the mailbox | Own reply address (not read by the app) |
| `persons` → `representation` | `self` | `self`, `guardian` (minor) or `attorney` (power of attorney) |
| `persons` → `address_brokers`, `credit_agencies` | on | Which packs apply to this person |
| `persons` → `more_address_brokers` | off | The 26 more address brokers for this person |
| `persons` → `more_credit_agencies` | off | The 4 more credit agencies for this person |
| `persons` → `marketing_traders` | off | The 21 lead and marketing data traders for this person |
| `exclude_brokers` | | Slugs to leave out for everybody (pausing is on the page) |
| `custom_brokers` | | Own companies: `name`, `email`, `requests`, `address` (for letters) |
| `smtp_host`, `smtp_port`, `smtp_security`, `smtp_username`, `smtp_password` | port 587, `starttls` | Outgoing mail |
| `from_address` | your e-mail | Sender address, if it differs |
| `imap_host`, `imap_port`, `imap_security`, `imap_username`, `imap_password` | port 993, `ssl` | Incoming mail; login defaults to the SMTP login |
| `imap_folder` | `INBOX` | Folder the replies arrive in |
| `imap_sent_folder` | | Your sent folder, e.g. `Sent`: the app reads your own answers to the companies from it (see [Your own answers](#your-own-answers)) and puts a copy of each mail it sends there, unless your provider filed one there itself (same Message-ID). Write it as the server does, e.g. `INBOX.Sent`; if a folder does not open, the log at the start lists the server's folders |
| `resend_months` | 6 | Re-send cycle, 0 = off |
| `check_interval_minutes` | 30 | Mailbox check |
| `send_pause_seconds` | 20 | Pause between two mails |
| `ha_mqtt_discovery` | on | Sensors through MQTT |
| `notify_service` | | Optional push notification service |
| `todo_entity` | | Optional to-do list for the steps that wait for you, e.g. `todo.gdpr_requests` |
| `brave_search_api_key` | | Optional key of the Brave Search API: the app checks itself whether ContactOut has a profile of a person who writes for themselves, in `send` mode only; see [ContactOut profile check](#contactout-profile-check) |
| `ollama_url` | | Optional Ollama server, e.g. `http://76e18fb5-ollama:11434`: a local language model summarizes the companies' mails; see [Summaries](#summaries-by-a-local-language-model) |
| `ollama_model` | `qwen2.5:7b` | The model that reads the mails |
| `summary_language` | `de` | Language of the summaries, `de` or `en` |
| `log_level` | `info` | Log detail |

## Data source

Company records and letter templates: [Datenanfragen.de](https://www.datenanfragen.de),
repository [datenanfragen/data](https://github.com/datenanfragen/data), released
under [CC0 1.0](https://creativecommons.org/publicdomain/zero/1.0/). The app
ships snapshot `19bf3b5` of 2026-11-29. The `more-address-brokers`,
`more-credit-agencies` and `marketing-traders` lists are the app's own
selection from that data, not Datenanfragen.de packs. Where a company's own privacy policy names a different
privacy address, the app uses that one; the snapshot records the page and the
day it was read. MyGimi is an exception: its privacy address did not work
(see [Marketing traders](#marketing-traders)). blueleads, Growbots and
RocketReach are out of every list for good. Rohner Direktpartner is not in
the Datenanfragen.de data; its record is the app's own.
