# Home Assistant App: GDPR Data Broker Requests

Sends GDPR requests to German address traders and credit agencies by e-mail,
for you and for people you write for (children as their guardian, adults with
a power of attorney), and keeps track of them until they are answered: erasure (Art. 17) and an
objection to direct marketing (Art. 21(2)) to address traders, an access
request (Art. 15) to credit agencies. Optional lists add 28 more address
and contact data traders, 4 more credit agencies and 21 lead and marketing
data traders. Replies are matched over IMAP by the
reference in the subject; deadlines, reminders, admonition drafts and a
re-send cycle are handled for you. Companies that want a letter get a PDF to
print (DIN 5008, for a window envelope), tracked once you mark it as posted.
Steps that wait for you can go on a Home Assistant to-do list.

The broker list and the letter templates come from the open
[Datenanfragen.de database](https://github.com/datenanfragen/data) (CC0).

> **Status:** experimental. The app starts in `dry_run` mode and only shows
> the mails it would send. See the Documentation tab.

Not in scope: US people-search sites and their opt-out forms, scanning
websites for profiles, CAPTCHAs.

## Development

```bash
cd gdpr_broker_requests
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/pytest
.venv/bin/ruff check . && .venv/bin/ruff format --check . && .venv/bin/mypy
```

Render the mails of a dry run from an options file (placeholder data is used
for empty personal fields):

```bash
echo '{"mode": "dry_run"}' > /tmp/options.json
PYTHONPATH=rootfs/usr/src .venv/bin/python -m broker_requests preview /tmp/options.json
```

Update the bundled broker snapshot (prints e-mail changes, which companies it
picked or left out for the app's own lists and what the checked corrections
change; bump the version and add a CHANGELOG entry afterwards):

```bash
.venv/bin/python scripts/update_datenanfragen.py [--clone DIR] [commit or branch]
```

The tests in `tests/integration` need a real mail server and are skipped
without one. With Docker they run against GreenMail (ports on 127.0.0.1 only;
`GREENMAIL_API_PORT` moves its REST API off 8080):

```bash
scripts/greenmail.sh start /tmp/greenmail
GDPR_IT_MAIL_HOST=localhost SSL_CERT_FILE=/tmp/greenmail/cert.pem .venv/bin/pytest tests/integration
docker build --tag gdpr-requests:dev . && scripts/greenmail.sh image-e2e /tmp/greenmail gdpr-requests:dev
scripts/greenmail.sh stop
```

Tests and fixtures use placeholder data only (Max Mustermann, example.org).

## License

MIT, like the rest of this repository. The bundled snapshot
`rootfs/usr/src/broker_requests/data/datenanfragen.json` (company records
and German templates of Datenanfragen.de) is CC0-1.0.
