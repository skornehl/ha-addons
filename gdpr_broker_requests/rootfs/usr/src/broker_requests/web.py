"""Status page behind Home Assistant ingress.

Only the Supervisor's ingress proxy may connect. Every form carries a token
that changes with each app start, so other pages cannot post to it.
"""

from __future__ import annotations

import html
import json
import logging
import re
import secrets
import threading
import urllib.parse
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from . import __version__, insights, letters, profiles, replies, webforms
from .config import Config, Identity
from .directory import CLOSED_PREFIX, Broker, Snapshot, name_key
from .mailbox import IncomingMail
from .store import OPEN_STATUSES, STATUSES, Attachment, Request
from .tracker import (
    ADMONITION_DAYS,
    BLOCKED_PREFIX,
    DETAIL_NAMES,
    OWN_ANSWER,
    DetailsNotSent,
    Planned,
    Tracker,
)

_LOGGER = logging.getLogger(__name__)
_TOKEN_RE = re.compile(r"token=[^&\s\"]*")

INGRESS_PROXY = "172.30.32.2"
PORT = 8099
MAX_FORM_BYTES = 65536
_NO_ADDRESS = (
    "<p class=muted>No postal address known for this company: write it on the letter by "
    "hand (for your own companies: <code>address</code> in <code>custom_brokers</code>).</p>"
)
STATUS_LABELS = {
    "sent": "Sent",
    "reply_received": "Reply received",
    "action_needed": "Needs ID/action",
    "overdue": "Overdue",
    "done": "Done",
}
DONE_LABELS = {"erasure": "Deletion confirmed", "objection": "Objection confirmed"}
KIND_LABELS = {
    "erasure": "Erasure (Art. 17)",
    "objection": "Objection to direct marketing (Art. 21(2))",
    "access": "Access (Art. 15)",
}

_CSS = """
:root{color-scheme:light dark;--bg:#fafafa;--fg:#1c1c1c;--muted:#666;--card:#fff;--line:#ddd;
--accent:#03a9f4;--ok:#2e7d32;--warn:#ef6c00;--bad:#c62828;--info:#1565c0}
@media(prefers-color-scheme:dark){:root{--bg:#111;--fg:#e1e1e1;--muted:#9a9a9a;--card:#1c1c1c;
--line:#333}}
body{font-family:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;background:var(--bg);
color:var(--fg);margin:0;padding:16px;line-height:1.45}
main{max-width:1100px;margin:auto}h1{font-size:1.5rem;margin:0 0 4px}
h2{font-size:1.15rem;margin:28px 0 8px}.muted{color:var(--muted)}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px 16px;
margin:12px 0}
.banner{border-left:4px solid var(--warn)}.flash{border-left:4px solid var(--info)}
.counts{display:flex;gap:12px;flex-wrap:wrap}.count{flex:1;min-width:130px}
.count b{display:block;font-size:1.6rem}
table{width:100%;border-collapse:collapse;font-size:.92rem}
th,td{text-align:left;padding:6px 8px;border-bottom:1px solid var(--line);vertical-align:top}
.badge{display:inline-block;border-radius:999px;padding:1px 9px;font-size:.8rem;color:#fff;
white-space:nowrap}
.s-sent{background:var(--info)}.s-reply_received{background:#6a1b9a}
.s-action_needed{background:var(--warn)}.s-overdue{background:var(--bad)}
.s-done{background:var(--ok)}
pre{white-space:pre-wrap;word-wrap:break-word;background:var(--bg);border:1px solid var(--line);
border-radius:8px;padding:10px;font-size:.85rem}
details{margin:6px 0}summary{cursor:pointer}
button{background:var(--accent);color:#fff;border:0;border-radius:6px;padding:6px 12px;
cursor:pointer;font:inherit}
select,input[type=text],input[type=date]{font:inherit;padding:4px;border-radius:6px;
border:1px solid var(--line);background:var(--card);color:var(--fg)}
a{color:var(--accent)}form.inline{display:inline}
a.button{display:inline-block;background:var(--accent);color:#fff;border-radius:6px;
padding:6px 12px;text-decoration:none}
input.copy,textarea{font:inherit;width:100%;box-sizing:border-box;padding:4px;border-radius:6px;
border:1px solid var(--line);background:var(--bg);color:var(--fg)}
div.copy{display:flex;gap:6px;align-items:flex-start}table.form td:first-child{width:30%}
"""
# Copies the field before the button; plain http (ingress on the LAN) has no clipboard API.
_COPY = (
    "var f=this.previousElementSibling;f.select();"
    "if(navigator.clipboard){navigator.clipboard.writeText(f.value)"
    ".catch(function(){document.execCommand('copy')})}"
    "else{document.execCommand('copy')}"
)
# Characters of a pasted confirmation: well inside MAX_FORM_BYTES, umlauts included.
MAX_CONFIRMATION_FIELD = 8000


@dataclass
class App:
    """What the page shows and the actions it can trigger."""

    tracker: Tracker
    snapshot: Callable[[], Snapshot]
    update_directory: Callable[[], list[str]]
    wake: Callable[[], None] = lambda: None
    warnings: tuple[str, ...] = ()
    problems: Callable[[], Iterable[str]] = tuple  # warnings that come and go (to-do list)
    insights: insights.Insights | None = None  # the language model reading company mails
    token: str = field(default_factory=lambda: secrets.token_urlsafe(24))
    flash: list[str] = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock)
    # "Send details" you prepared, by reference: the details and your text, kept
    # here (not in the database) until you send or discard them
    details: dict[str, tuple[frozenset[str], str]] = field(default_factory=dict)

    def details_draft(self, reference: str) -> tuple[frozenset[str], str] | None:
        with self.lock:
            return self.details.get(reference)

    def set_details_draft(self, reference: str, chosen: frozenset[str], text: str) -> None:
        with self.lock:
            self.details[reference] = (chosen, text)

    def drop_details_draft(self, reference: str) -> tuple[frozenset[str], str] | None:
        """Take the prepared answer away (and return it): a second click finds none."""
        with self.lock:
            return self.details.pop(reference, None)

    def pop_flash(self) -> list[str]:
        with self.lock:
            messages, self.flash = self.flash, []
        return messages

    def add_flash(self, message: str) -> None:
        with self.lock:
            self.flash.append(message)


def _e(value: object) -> str:
    return html.escape("" if value is None else str(value))


def _status_badge(request: Request) -> str:
    label = STATUS_LABELS.get(request.status, request.status)
    if request.status == "done":
        # closed by the app (company taken out for good, or a kind it no longer gets):
        # nothing confirmed
        note = request.status_note or ""
        removed = note.startswith(CLOSED_PREFIX)
        label = "Closed" if removed else DONE_LABELS.get(request.kind, "Answered")
        if note.startswith(BLOCKED_PREFIX):
            label = "Sperrvermerk"
    return f'<span class="badge s-{_e(request.status)}">{_e(label)}</span>'


def _page(title: str, body: str) -> str:
    return (
        "<!DOCTYPE html><html lang=en><head><meta charset=utf-8>"
        '<meta name=viewport content="width=device-width,initial-scale=1">'
        f"<title>{_e(title)}</title><style>{_CSS}</style></head><body><main>{body}"
        f"<p class=muted>GDPR Broker Requests {_e(__version__)}</p></main></body></html>"
    )


def _letter_block(letter: letters.Letter, open_: bool = False) -> str:
    missing = ""
    if letter.missing:
        missing = (
            "<p class=muted>Missing in the options, the broker may ask for it: "
            + _e(", ".join(letter.missing))
            + "</p>"
        )
    return (
        f"<details{' open' if open_ else ''}><summary><b>To:</b> {_e(letter.to or '-')} · "
        f"<b>Subject:</b> {_e(letter.subject)}</summary>{missing}<pre>{_e(letter.body)}</pre>"
        "</details>"
    )


def render_index(app: App, base: str, person: str | None = None) -> str:
    """The overview; ``person`` (an id) shows only that person's requests."""
    tracker = app.tracker
    cfg = tracker.cfg
    snap = app.snapshot()
    if person is not None and cfg.person(person) is None:
        person = None
    many = tracker.several_persons()
    summary = tracker.summary(person)
    stay = {"person": person} if person is not None else {}  # keep the filter after a post
    parts = ["<h1>GDPR Broker Requests</h1>"]
    parts.append(
        "<p class=muted>Requests to data brokers under the GDPR, by e-mail. Broker list: "
        '<a href="https://www.datenanfragen.de" target=_blank rel=noopener>Datenanfragen.de</a>'
        " (CC0).</p>"
    )
    for message in app.pop_flash():
        parts.append(f'<div class="card flash">{_e(message)}</div>')
    if cfg.dry_run:
        parts.append(
            '<div class="card banner"><b>Dry run.</b> Nothing is sent. Read the mails below; '
            "when they are right, set <code>mode</code> to <code>send</code> in the app options."
            "</div>"
        )
    for warning in (*app.warnings, *app.problems(), *tracker.send_problems()):
        parts.append(f'<div class="card banner">{_e(warning)}</div>')
    if many:
        parts.append(_person_filter(cfg, base, person))

    parts.append("<div class=counts>")
    for label, value in (
        ("Open", summary.open),
        ("Overdue", summary.overdue),
        ("Needs ID/action", summary.action_needed),
        ("Done", summary.done),
        (
            "Next deadline",
            summary.next_deadline.strftime("%d.%m.%Y") if summary.next_deadline else "-",
        ),
    ):
        parts.append(
            f'<div class="card count"><span class=muted>{_e(label)}</span><b>{_e(value)}</b></div>'
        )
    parts.append("</div>")

    def mine(planned: Planned) -> bool:
        return person is None or planned.person.key == person

    due = [p for p in tracker.due() if mine(p)]
    if due:
        title = "Mails a send would write" if cfg.dry_run else "Due, sent at the next run"
        parts.append(f"<h2>{_e(title)} ({len(due)})</h2>")
        parts.append(_due_list(tracker, due, many))
    waiting = [p for p in tracker.paused_due() if mine(p)]
    if waiting:
        names = sorted({p.broker.name for p in waiting}, key=name_key)
        parts.append(
            f"<p class=muted>{len(waiting)} more mails wait for paused companies "
            f"({_e(', '.join(names))}); see Companies below.</p>"
        )
    held = [p for p in tracker.held_due() if mine(p)]
    if held:
        parts.append(f"<h2>New, held until you release them ({len(held)})</h2>")
        parts.append(
            "<p class=muted>These brokers are new: from a broker list update, a new app "
            "version or a pack switched on, they had no e-mail address before, or the person "
            "was just added. "
            "Nothing goes to them until you have read the mails and release them.</p>"
        )
        parts.append(
            _action_form(
                app,
                base,
                "release",
                "Send these at the next run",
                confirm=f"Send {len(held)} mails to the new brokers?",
                keys=",".join(sorted({p.hold_key for p in held})),
                **stay,
            )
        )
        parts.append(_due_list(tracker, held, many))

    parts.append(_profile_section(app, base, person, many, stay))

    requests = [r for r in tracker.store.all() if person is None or r.person_id == person]
    hidden = tracker.hidden_statuses()
    shown = [r for r in requests if r.status not in hidden]
    count = f"{len(shown)} of {len(requests)}" if len(shown) < len(requests) else len(requests)
    parts.append(f"<h2>Requests ({count})</h2>")
    if requests:
        parts.append(_status_filter(app, base, requests, hidden, stay))
    if shown:
        parts.append(_request_table(shown, base, many, app.insights))
    elif requests:
        parts.append("<p class=muted>All requests are hidden: tick a status above.</p>")
    else:
        parts.append("<p class=muted>No request sent yet.</p>")

    for someone in cfg.persons:
        if someone.representation == "attorney" and person in (None, someone.key):
            parts.append(
                f"<h2>Power of attorney · {_e(someone.key)}</h2><div class=card><p class=muted>"
                "Companies may ask for it before they answer. Print it, let the person sign it "
                "and send a scan when asked.</p><details><summary>Vollmacht</summary><pre>"
                f"{_e(letters.power_of_attorney(someone))}</pre></details></div>"
            )

    parts.append(_deleted_section(app, base, person, stay))
    parts.append(_blocked_section(app, base, person, stay))
    parts.append(_company_section(app, base, person))

    parts.append(_post_section(app, base, person, many))

    parts.append("<h2>Broker list</h2><div class=card>")
    parts.append(
        f"<p>Datenanfragen.de snapshot <code>{_e(snap.ref[:10])}</code> from {_e(snap.ref_date)}"
        f"{' (updated ' + _e(snap.fetched) + ')' if snap.fetched else ''}; "
        f"{len(tracker.brokers)} brokers, {len(tracker.email_brokers())} by e-mail.</p>"
    )
    parts.append(_action_form(app, base, "update", "Update broker list", **stay))
    if cfg.imap is not None and not cfg.dry_run:
        parts.append(" " + _action_form(app, base, "check", "Check mailbox now", **stay))
    parts.append("</div>")
    return _page("GDPR Broker Requests", "".join(parts))


def _profile_section(
    app: App, base: str, person: str | None, many: bool, stay: dict[str, str]
) -> str:
    """Per company of profiles.CHECKS: whether it has a profile of each person, a
    search link (not for a represented person), and the buttons to record what you
    found."""
    tracker = app.tracker
    parts = []
    waiting_all = tracker.profile_waiting()
    for slug in profiles.CHECKS:
        check = tracker.profile_check(slug)
        if check is None:
            continue
        broker = tracker.brokers.get(slug)
        company = broker.name if broker is not None else check.company
        concerned = tracker.profile_persons(slug)
        rows = []
        for someone in concerned:
            if person is not None and someone.key != person:
                continue
            rows.append(_profile_row(app, base, someone, check, stay))
        if not rows:
            continue
        parts.append(f"<h2>{_e(check.company)} profile</h2><div class=card>")
        parts.append(
            f"<p class=muted>{_e(company)} gets a request only once it is known to have a "
            "profile of the person; without one it gets nothing, and the check is due again "
            "in the next cycle. Search yourself with the link (the app never reads search "
            "pages) and record what you found.</p>"
        )
        parts.append(f"<table>{''.join(rows)}</table>")
        waiting = [
            p
            for p in waiting_all
            if p.broker.slug == slug and (person is None or p.person.key == person)
        ]
        if waiting:
            parts.append(
                f"<p class=muted>{len(waiting)} mails wait for this check or were held back "
                "because no profile was found:</p>"
            )
            parts.append(_due_list(tracker, waiting, many))
        parts.append("</div>")
    return "".join(parts)


def _profile_row(
    app: App,
    base: str,
    someone: Identity,
    check: profiles.ProfileCheck,
    stay: dict[str, str],
) -> str:
    tracker = app.tracker
    result = tracker.profile_result(someone.key, check.slug)
    by = {"you": "by you", "search": "by the search", "options": "in the options"}
    if result is None:
        state = "Not checked"
        state += (
            ": the app searches itself in its next run."
            if tracker.profile_by_search(someone)
            else ": nothing goes out until you check it."
        )
    elif result.found:
        state = f"Profile found ({by.get(result.by, result.by)}"
        state += ")" if result.by == "options" else f", {result.checked:%d.%m.%Y})"
    else:
        state = (
            f"No profile found ({by.get(result.by, result.by)}, {result.checked:%d.%m.%Y}): "
            "nothing is sent, open requests are closed."
        )
    if someone.represented and result is not None and result.by == "options":
        search = ""
    elif someone.represented:
        # no search link with the name of a represented person (a child): checking
        # stays entirely yours
        search = (
            "<p class=muted>No search link for a represented person: check it yourself, "
            "then record what you found.</p>"
        )
    else:
        link = profiles.search_link(check, someone.name)
        search = (
            f'<p><a href="{_e(link)}" target=_blank rel="noopener noreferrer">Search the web'
            f"</a> <span class=muted>({_e(check.site)})</span></p>"
        )
    cells = [f"<p>{_e(state)}</p>", search]
    if result is not None and result.by == "options":
        cells.append(
            "<p class=muted>From <code>profile_urls</code> in the options; change it there.</p>"
        )
        return f"<tr><td>{_e(someone.key)}</td><td>{''.join(cells)}</td></tr>"
    found = tracker.found_link(someone.key, check.slug)
    if found is not None:
        cells.append(
            f'<p>The search found <a href="{_e(found)}" target=_blank '
            f'rel="noopener noreferrer">{_e(found)}</a> '
            + _action_form(
                app,
                base,
                "profile",
                "Use this link",
                profile_person=someone.key,
                slug=check.slug,
                found="yes",
                url=found,
                **stay,
            )
            + "</p>"
        )
    hidden = "".join(
        f'<input type=hidden name="{_e(k)}" value="{_e(v)}">'
        for k, v in {**stay, "profile_person": someone.key, "slug": check.slug}.items()
    )
    cells.append(
        f'<form class=inline method=post action="{_e(base)}/action">'
        f'<input type=hidden name=token value="{_e(app.token)}">'
        f"<input type=hidden name=action value=profile><input type=hidden name=found value=yes>"
        f'{hidden}<input type=url name=url maxlength=500 placeholder="https://{_e(check.site)}/…'
        '(optional)"> <button>Profile found</button></form> '
        + _action_form(
            app,
            base,
            "profile",
            "No profile",
            confirm=(
                f"No {check.company} profile of {someone.key}? Nothing is sent to it, and its "
                "open requests for this person are closed."
            ),
            profile_person=someone.key,
            slug=check.slug,
            found="no",
            **stay,
        )
    )
    return f"<tr><td>{_e(someone.key)}</td><td>{''.join(cells)}</td></tr>"


def _person_filter(cfg: Config, base: str, person: str | None) -> str:
    """Links to show one person (by id) or everybody."""
    links = [("", "All")] + [(p.key, p.key) for p in cfg.persons]
    out = []
    for key, label in links:
        if (key or None) == person:
            out.append(f"<b>{_e(label)}</b>")
        else:
            query = f"?person={urllib.parse.quote(key)}" if key else ""
            out.append(f'<a href="{_e(base)}/{_e(query)}">{_e(label)}</a>')
    return "<p class=persons>Person: " + " · ".join(out) + "</p>"


def _post_section(app: App, base: str, person: str | None, many: bool) -> str:
    """Letters due by post, per company, and the companies that take letters only."""
    tracker = app.tracker
    due = [p for p in tracker.post_due() if person is None or p.person.key == person]
    companies = {b.slug: b for b in tracker.letter_only()}
    companies.update({p.broker.slug: p.broker for p in due})
    if not companies:
        return ""
    parts = [
        "<h2>By post</h2><p class=muted>Companies that take requests only by letter, and "
        "re-sends to companies that got the last request by post. Print the letter (it fits "
        "a DL window envelope), sign it, post it and mark it as posted with the day it went "
        "out: from then on it is tracked like a mail, with the deadline a month later.</p>"
    ]
    if due and tracker.cfg.dry_run:
        parts.append(
            "<p class=muted>Dry run: print the letters to check them; set <code>mode</code> to "
            "<code>send</code> to track the ones you post.</p>"
        )
    for broker in sorted(companies.values(), key=lambda b: name_key(b.name)):
        parts.append(
            f"<div class=card><b>{_e(broker.name)}</b><pre>{_e(broker.postal_address or '-')}</pre>"
        )
        if not broker.postal_address:
            parts.append(_NO_ADDRESS)
        for planned in (p for p in due if p.broker.slug == broker.slug):
            cycle = f" (cycle {planned.cycle})" if planned.cycle > 1 else ""
            who = f" · {_e(planned.person.key)}" if many else ""
            fields = {"person_id": planned.person.key, "slug": broker.slug, "kind": planned.kind}
            parts.append(
                f"<p>{_e(KIND_LABELS[planned.kind])}{_e(cycle)}{who}</p>"
                + _letter_block(tracker.preview(planned))
                + _letter_link(app, base, "Letter (PDF)", **fields)
            )
            if not tracker.cfg.dry_run:
                parts.append(
                    " "
                    + _posted_form(
                        app,
                        base,
                        "posted",
                        "Mark as posted",
                        today=tracker.today(),
                        confirm="Mark this letter as posted? The deadline is a month later.",
                        **fields,
                        **({"person": person} if person is not None else {}),
                    )
                )
        parts.append("</div>")
    return "".join(parts)


def _company_section(app: App, base: str, person: str | None) -> str:
    """The companies the persons write to, each with Pause/Resume.

    Without a person filter a pause holds for everybody; with one, for that person.
    """
    tracker = app.tracker
    cfg = tracker.cfg
    paused = tracker.paused()
    persons = [p for p in cfg.persons if person in (None, p.key)]
    rows = []
    count = 0
    for broker in sorted(tracker.email_brokers(), key=lambda b: name_key(b.name)):
        whom = [p for p in persons if letters.plan(broker, p.packs)]
        if not whom:
            continue
        kinds = [k for k in KIND_LABELS if any(k in letters.plan(broker, p.packs) for p in whom)]
        state, buttons = _pause_state(
            app, base, broker, person, paused=paused, keys=[p.key for p in whom]
        )
        count += state != "Active"
        who = "" if person is not None or len(cfg.persons) == 1 else ", ".join(p.key for p in whom)
        rows.append(
            f"<tr><td>{_e(broker.name)}</td><td><code>{_e(broker.slug)}</code></td>"
            f"<td>{_e(', '.join(KIND_LABELS[k].split(' (')[0] for k in kinds))}</td>"
            + (f"<td>{_e(who)}</td>" if person is None and len(cfg.persons) > 1 else "")
            + f"<td>{_e(state)}</td><td>{buttons}</td></tr>"
        )
    if not rows:
        return ""
    scope = f" for {_e(person)}" if person is not None else " for everybody"
    head = (
        "<tr><th>Company</th><th>Slug</th><th>Requests</th>"
        + ("<th>Persons</th>" if person is None and len(cfg.persons) > 1 else "")
        + "<th>State</th><th></th></tr>"
    )
    return (
        f"<h2>Companies ({len(rows)})</h2><details{' open' if count else ''}><summary>"
        f"{count} paused · Pause stops new mails to a company{scope}</summary>"
        "<p class=muted>A paused company gets no new request, re-send or admonition. Requests "
        "already sent stay open: replies are still matched and deadlines still run; set "
        "their status by hand if you are done with them. <code>exclude_brokers</code> in the "
        "options takes a company off the list altogether.</p>"
        f"<table>{head}{''.join(rows)}</table></details>"
    )


def _pause_state(
    app: App,
    base: str,
    broker: Broker,
    person: str | None,
    *,
    paused: set[str],
    keys: list[str],
) -> tuple[str, str]:
    """The pause state of a company in this view and the buttons for it."""
    stay = {"person": person} if person is not None else {}

    def button(action: str, label: str) -> str:
        return _action_form(app, base, action, label, slug=broker.slug, **stay)

    if broker.slug in paused:
        if person is not None:
            return "Paused for everybody", "<span class=muted>Resume under All</span>"
        return "Paused", button("resume", "Resume")
    if person is not None:
        if f"{person}/{broker.slug}" in paused:
            return "Paused", button("resume", "Resume")
        return "Active", button("pause", "Pause")
    some = [k for k in keys if f"{k}/{broker.slug}" in paused]
    if some:
        return "Paused for " + ", ".join(some), button("pause", "Pause") + " " + button(
            "resume", "Resume"
        )
    return "Active", button("pause", "Pause")


def _due_list(tracker: Tracker, due: list[Planned], many: bool = False) -> str:
    """The mails, by company name, then person id (like the requests table)."""
    out = []
    for planned in sorted(due, key=lambda p: (name_key(p.broker.name), p.person.key)):
        letter = tracker.preview(planned)
        cycle = f" (cycle {planned.cycle})" if planned.cycle > 1 else ""
        who = f" · {_e(planned.person.key)}" if many else ""
        out.append(
            f"<div class=card><b>{_e(planned.broker.name)}</b> · "
            f"{_e(KIND_LABELS[planned.kind])}{_e(cycle)}{who}{_letter_block(letter)}</div>"
        )
    return "".join(out)


def _delete_form(app: App, base: str, request: Request) -> str:
    """The button that removes a request for good, after a question."""
    if request.pending:
        return ""
    question = (
        f"This request ({request.kind}, {request.reference}, to {request.broker_name}) and "
        "all its mails go for good; this cannot be undone, and the app will not send this "
        "request again. Go on?"
    )
    return (
        "<p class=muted>Not a data broker, or sent by mistake? Remove the request and its "
        f"mails for good. The app then sends this request to {_e(request.broker_name)} for "
        f"{_e(request.person_id)} no more, until you allow it again on the overview.</p>"
        + _action_form(
            app, base, "delete_request", "Delete request", confirm=question, ref=request.reference
        )
    )


BLOCK_EFFECT = (
    "The company keeps the data blocked instead of deleting it. The app sends it no erasure "
    "request for this person any more, not in a new cycle either, as an erasure would lift "
    "the block and the address could be bought again. Objection and access requests go on "
    "as usual."
)


def _block_card(app: App, base: str, request: Request) -> str:
    """Set or remove the Sperrvermerk of this request's person and company."""
    blocks = app.tracker.blocked()
    key = app.tracker.blocked_key(request.person_id, request.broker_slug, request.recipient, blocks)
    company = request.broker_name
    entry = blocks.get(key) if key is not None else None
    if key is not None and entry is not None:
        how = "from the company's reply" if entry.get("by") == "reply" else "by hand"
        note = f" {entry['note']}" if entry.get("note") else ""
        return (
            f"<div class=card><p><b>Sperrvermerk</b> since {_e(_day(entry.get('on', '')))} "
            f"({_e(how)}).{_e(note)} {_e(BLOCK_EFFECT)}</p>"
            + _action_form(
                app,
                base,
                "unblock",
                "Remove Sperrvermerk",
                confirm=f"Remove the Sperrvermerk for {company}? The erasure request goes "
                "out again when it is due.",
                key=key,
                ref=request.reference,
            )
            + "</div>"
        )
    ask = json.dumps(
        f"Set a Sperrvermerk for {company}? The app then sends it no erasure request "
        "for this person any more; an open one is closed."
    )
    said = (
        "<p><b>Check:</b> a mail of the company may say the data is blocked instead of "
        "deleted. If so, set the Sperrvermerk.</p>"
        if _says_blocked(app, request)
        else ""
    )
    return (
        f"<div class=card>{said}"
        f'<form method=post action="{_e(base)}/action"'
        f' onsubmit="return confirm({_e(ask)})">'
        f'<input type=hidden name=token value="{_e(app.token)}">'
        "<input type=hidden name=action value=block>"
        f'<input type=hidden name=ref value="{_e(request.reference)}">'
        "Blocked instead of deleted? "
        '<input type=text name=note size=40 placeholder="Note (optional)"> '
        "<button>Set Sperrvermerk</button></form>"
        f"<p class=muted>{_e(BLOCK_EFFECT)}</p></div>"
    )


def _says_blocked(app: App, request: Request) -> bool:
    """Whether one of the company's mails to this request may speak of a Sperrvermerk."""
    return any(
        replies.blocked_instead(
            IncomingMail(uid=0, subject=m.subject or "", sender=m.sender or "", text=m.body or ""),
            request.kind,
        )
        is not None
        for m in app.tracker.store.messages(request.id)
        if m.direction == "in"
    )


def _blocked_section(app: App, base: str, person: str | None, stay: dict[str, str]) -> str:
    """Companies with a Sperrvermerk: no erasure request goes there."""
    rows = []
    for key, entry in sorted(app.tracker.blocked().items()):
        who, slug = [*key.split("/", 1), ""][:2]
        if person is not None and who != person:
            continue
        company = entry.get("company") or slug
        how = "reply" if entry.get("by") == "reply" else "by hand"
        rows.append(
            f"<tr><td>{_e(who)}</td><td>{_e(company)}</td>"
            f"<td>{_e(_day(entry.get('on', '')))} ({_e(how)})</td>"
            f"<td>{_e(entry.get('note', ''))}</td>"
            "<td>"
            + _action_form(
                app,
                base,
                "unblock",
                "Remove",
                confirm=f"Remove the Sperrvermerk for {company}? The erasure request goes "
                "out again when it is due.",
                key=key,
                **stay,
            )
            + "</td></tr>"
        )
    if not rows:
        return ""
    return (
        f"<h2>Sperrvermerk ({len(rows)})</h2><div class=card><p class=muted>"
        f"{_e(BLOCK_EFFECT)}</p><table><tr><th>Person</th><th>Company</th><th>Since</th>"
        "<th>Note</th><th></th></tr>" + "".join(rows) + "</table></div>"
    )


def _deleted_section(app: App, base: str, person: str | None, stay: dict[str, str]) -> str:
    """Requests you deleted: the app does not send them again until you allow it."""
    rows = []
    for key, entry in sorted(app.tracker.deleted().items()):
        who, slug, kind = [*key.split("/"), "", ""][:3]
        if person is not None and who != person:
            continue
        company = entry.get("company") or slug
        rows.append(
            f"<tr><td>{_e(who)}</td><td>{_e(company)}</td>"
            f"<td>{_e(KIND_LABELS.get(kind, kind))}</td><td>{_e(_day(entry.get('on', '')))}</td>"
            "<td>"
            + _action_form(
                app,
                base,
                "allow_again",
                "Allow again",
                confirm=f"Let the app send this request to {company} again when it is due?",
                key=key,
                **stay,
            )
            + "</td></tr>"
        )
    if not rows:
        return ""
    return (
        f"<h2>Deleted requests ({len(rows)})</h2><div class=card><p class=muted>You deleted "
        "these; the app does not send them again.</p><table><tr><th>Person</th>"
        "<th>Company</th><th>Request</th><th>Deleted</th><th></th></tr>"
        + "".join(rows)
        + "</table></div>"
    )


def _day(iso: str) -> str:
    try:
        return f"{date.fromisoformat(iso):%d.%m.%Y}"
    except ValueError:
        return iso


def _status_filter(
    app: App, base: str, requests: list[Request], hidden: frozenset[str], stay: dict[str, str]
) -> str:
    """Tick the statuses to show; the choice is kept (also after a restart)."""
    counts = {s: sum(r.status == s for r in requests) for s in STATUSES}
    boxes = "".join(
        f'<label><input type=checkbox name="show_{_e(s)}" value=1'
        f"{'' if s in hidden else ' checked'}> {_e(STATUS_LABELS[s])} ({counts[s]})</label> "
        for s in STATUSES
    )
    keep = "".join(f'<input type=hidden name="{_e(k)}" value="{_e(v)}">' for k, v in stay.items())
    return (
        f'<form class=filter method=post action="{_e(base)}/action">'
        f'<input type=hidden name=token value="{_e(app.token)}">'
        f"<input type=hidden name=action value=status_filter>{keep}"
        f"<span class=muted>Show:</span> {boxes}<button>Show</button></form>"
    )


def _request_table(
    requests: list[Request],
    base: str,
    many: bool = False,
    reader: insights.Insights | None = None,
) -> str:
    rows = [
        "<table><tr>"
        + ("<th>Person</th>" if many else "")
        + "<th>Broker</th><th>Request</th><th>Status</th><th>Sent</th>"
        "<th>Deadline</th><th>Reference</th><th>Note</th></tr>"
    ]
    for r in requests:
        rows.append(
            "<tr>"
            + (f"<td>{_e(r.person_id)}</td>" if many else "")
            + f"<td>{_e(r.broker_name)}</td><td>{_e(KIND_LABELS.get(r.kind, r.kind))}"
            f"{' · cycle ' + str(r.cycle) if r.cycle > 1 else ''}</td>"
            f"<td>{_status_badge(r)}</td><td>{_e(_sent_cell(r))}</td>"
            f"<td>{_e(r.deadline_date.strftime('%d.%m.%Y'))}</td>"
            f'<td><a href="{_e(base)}/?ref={_e(urllib.parse.quote(r.reference))}">'
            f"{_e(r.reference)}</a></td><td>{_e(r.status_note or '')}"
            f"{_summary_line(reader, r)}</td></tr>"
        )
    rows.append("</table>")
    return "".join(rows)


def _summary_line(reader: insights.Insights | None, request: Request) -> str:
    """The model's summary of the company's latest mail, for an open request."""
    if reader is None or not request.is_open:
        return ""
    reading = reader.latest_reading(request)
    if reading is None:
        return ""
    return f"<br><span class=muted>Summary: {_e(reading.line())}</span>"


def _sent_cell(request: Request) -> str:
    sent = request.sent_date.strftime("%d.%m.%Y")
    posted = request.posted_date
    if posted is None:
        return sent
    if posted == request.sent_date:
        return f"{sent} by post"
    return f"{sent}, by post {posted:%d.%m.%Y}"


def _letter_link(app: App, base: str, label: str, **fields: str) -> str:
    """A link that downloads a letter as PDF. It carries the token like the forms; a
    plain GET, so the download also works where a browser fetches the file again."""
    query = urllib.parse.urlencode({"token": app.token, **fields})
    return f'<a class=button href="{_e(base)}/letter?{_e(query)}">{_e(label)}</a>'


def _posted_form(
    app: App, base: str, action: str, label: str, *, today: date, confirm: str, **fields: str
) -> str:
    """Mark a letter as posted on a day (today unless you change it)."""
    hidden = "".join(
        f'<input type=hidden name="{_e(k)}" value="{_e(v)}">' for k, v in fields.items()
    )
    day = today.isoformat()
    return (
        f'<form class=inline method=post action="{_e(base)}/action"'
        f' onsubmit="return confirm({_e(json.dumps(confirm))})">'
        f'<input type=hidden name=token value="{_e(app.token)}">'
        f'<input type=hidden name=action value="{_e(action)}">{hidden}'
        f'posted on <input type=date name=day value="{day}" max="{day}" required> '
        f"<button>{_e(label)}</button></form>"
    )


def _form_card(app: App, base: str, request: Request, *, paused: bool) -> str:
    """The company's web form, once it asked for it: link, the values to copy, and
    "submitted" as proof. Or why the mailed request stands, if its form does not take
    this kind."""
    tracker = app.tracker
    form = tracker.form_offered(request)
    if form is None:
        reason = webforms.by_mail(request)
        if reason is None:
            return ""
        return f"<h2>Web form</h2><div class=card><p class=muted>{_e(reason)}</p></div>"
    person = tracker.cfg.person(request.person_id)
    if person is None:  # checked by form_offered
        return ""
    rows = []
    values = webforms.values(
        form, person, request, tracker.request_text(request), tracker.adopted_profiles(person.key)
    )
    for item, value in values:
        if value == webforms.NOT_IN_OPTIONS:
            box = f"<span class=muted>{_e(value)}</span>"
        else:
            field = (
                f"<textarea readonly rows=6>{_e(value)}</textarea>"
                if "\n" in value
                else f'<input class=copy readonly value="{_e(value)}">'
            )
            box = f'{field}<button type=button onclick="{_e(_COPY)}">Copy</button>'
        hint = f" <span class=muted>({_e(item.hint)})</span>" if item.hint else ""
        rows.append(f"<tr><td>{_e(item.label)}{hint}</td><td><div class=copy>{box}</div></td></tr>")
    parts = [
        "<h2>Web form</h2><div class=card>",
        f"<p>{_e(form.steps)}</p>",
        f'<p><a class=button href="{_e(form.url)}" target=_blank rel="noopener noreferrer">'
        f"Open the form</a> <span class=muted>{_e(form.url)}</span></p>",
        f"<table class=form>{''.join(rows)}</table>",
        "<p class=muted>The app never fills in or sends the form: it has a human check. "
        f"Checked {_e(form.checked)}.</p>",
    ]
    if paused:
        parts.append("<p class=muted>Paused: resume the company to mark it as submitted.</p>")
    elif tracker.cfg.dry_run:
        parts.append("<p class=muted>Dry run: set mode to send to mark it as submitted.</p>")
    else:
        today = tracker.today()
        earliest = min(tracker.form_earliest(request), today)
        ask = json.dumps(
            "Mark the request as submitted via the web form? The deadline starts again from "
            "that day."
        )
        parts.append(
            f'<form method=post action="{_e(base)}/action" onsubmit="return confirm({_e(ask)})">'
            f'<input type=hidden name=token value="{_e(app.token)}">'
            "<input type=hidden name=action value=form_submitted>"
            f'<input type=hidden name=ref value="{_e(request.reference)}">'
            "<p class=muted>Sent it? Paste what the form showed afterwards (a confirmation, "
            "a request number) as proof; it is kept with the request.</p>"
            f"<textarea name=confirmation rows=3 maxlength={MAX_CONFIRMATION_FIELD} "
            'placeholder="Confirmation (optional)"></textarea><p>'
            f'sent on <input type=date name=day value="{today.isoformat()}" '
            f'min="{earliest.isoformat()}" max="{today.isoformat()}" required> '
            "<button>Submitted via the web form</button></p></form>"
        )
    parts.append("</div>")
    return "".join(parts)


def _attachments_card(app: App, base: str, request: Request, files: list[Attachment]) -> str:
    """The PDFs that came with the company's mails: download or delete each."""
    when = {m.id: m for m in app.tracker.store.messages(request.id)}
    rows = []
    for file in files:
        mail = when.get(file.message_id)
        came = f"{_local(mail.at)}, {mail.sender or '?'}" if mail is not None else ""
        query = urllib.parse.urlencode({"id": str(file.id), "token": app.token})
        rows.append(
            f"<tr><td>{_e(file.name)}</td><td>{_e(_size(file.size))}</td><td>{_e(came)}</td>"
            f'<td><a class=button href="{_e(base)}/attachment?{_e(query)}">Download</a> '
            + _action_form(
                app,
                base,
                "delete_attachment",
                "Delete",
                confirm=f"Delete {file.name} from the app for good? The mail stays.",
                ref=request.reference,
                attachment=str(file.id),
            )
            + "</td></tr>"
        )
    return (
        f"<h2>PDF attachments ({len(files)})</h2><div class=card><p class=muted>Kept with the "
        "company's mails, only in the app's data folder.</p><table><tr><th>File</th>"
        "<th>Size</th><th>Came</th><th></th></tr>" + "".join(rows) + "</table></div>"
    )


def _disposition(name: str) -> str:
    """Content-Disposition for a download (RFC 6266): an ASCII name for old browsers,
    the real one encoded."""
    plain = "".join(c if 32 <= ord(c) < 127 and c not in '"\\' else "_" for c in name)
    return f"attachment; filename=\"{plain}\"; filename*=UTF-8''{urllib.parse.quote(name, safe='')}"


def _size(size: int) -> str:
    return f"{size / 1_000_000:.1f} MB" if size >= 1_000_000 else f"{max(1, size // 1000)} kB"


def _answered_card(app: App, base: str, request: Request) -> str:
    """You answered the company from your mail program, and the app did not see it."""
    tracker = app.tracker
    if not tracker.answer_offered(request):
        return ""
    today = tracker.today()
    earliest = min(tracker.answer_earliest(request), today)
    ask = json.dumps(
        "Mark that you answered the company on that day? The request then waits for the "
        "company again."
    )
    return (
        "<div class=card><p class=muted>Answered the company from your mail program, and "
        "the app did not see it (no sent folder set, or your mail is not in its thread)? "
        "Mark it here: the request waits for the company again, and the deadline rests "
        "from the company's mail to your answer.</p>"
        f'<form method=post action="{_e(base)}/action" onsubmit="return confirm({_e(ask)})">'
        f'<input type=hidden name=token value="{_e(app.token)}">'
        "<input type=hidden name=action value=answered>"
        f'<input type=hidden name=ref value="{_e(request.reference)}">'
        f'<p>answered on <input type=date name=day value="{today.isoformat()}" '
        f'min="{earliest.isoformat()}" max="{today.isoformat()}" required> '
        "<button>I answered</button></p></form></div>"
    )


def _post_card(app: App, base: str, request: Request, *, paused: bool) -> str:
    """Print the request as a letter and mark it as posted."""
    tracker = app.tracker
    if not request.recipient:
        why = "This company takes letters only."
    elif request.post_asked or request.status_note == replies.POST_NOTE:
        why = "The company asked for a letter by post."
    elif request.status_note == replies.BOUNCE_NOTE:
        why = "The mail bounced: send the request by post instead."
    else:
        why = ""
    posted = request.posted_date
    done = f"Sent by post on {posted:%d.%m.%Y}." if posted else ""
    parts = [
        "<h2>By post</h2><div class=card>",
        f"<p>{_e(' '.join(t for t in (why, done) if t))}</p>" if why or done else "",
        "<p class=muted>The letter has the same text and reference as the mail and today's "
        "date; it fits a DL window envelope. Sign it before you post it. Marked as posted, the "
        "request waits for the company again, with the deadline a month after that day.</p>",
        "" if tracker.postal_address(request) else _NO_ADDRESS,
        _letter_link(app, base, "Letter (PDF)", ref=request.reference),
    ]
    if paused:
        parts.append("<p class=muted>Paused: resume the company to mark it as posted.</p>")
    elif tracker.can_post_request(request) and not tracker.cfg.dry_run:
        parts.append(
            " "
            + _posted_form(
                app,
                base,
                "request_posted",
                "Mark the request as posted",
                today=tracker.today(),
                confirm="Mark the request as posted? The deadline starts again from that day.",
                ref=request.reference,
            )
        )
    parts.append("</div>")
    return "".join(parts)


def _action_form(
    app: App, base: str, action: str, label: str, confirm: str | None = None, **fields: str
) -> str:
    hidden = "".join(
        f'<input type=hidden name="{_e(k)}" value="{_e(v)}">' for k, v in fields.items()
    )
    ask = f' onsubmit="return confirm({_e(json.dumps(confirm))})"' if confirm else ""
    return (
        f'<form class=inline method=post action="{_e(base)}/action"{ask}>'
        f'<input type=hidden name=token value="{_e(app.token)}">'
        f'<input type=hidden name=action value="{_e(action)}">{hidden}'
        f"<button>{_e(label)}</button></form>"
    )


def render_request(app: App, base: str, reference: str) -> str | None:
    tracker = app.tracker
    request = tracker.store.by_reference(reference)
    if request is None:
        return None
    parts = [f'<p><a href="{_e(base)}/">← All requests</a></p>']
    for message in app.pop_flash():
        parts.append(f'<div class="card flash">{_e(message)}</div>')
    parts.append(
        f"<h1>{_e(request.broker_name)}</h1><p>{_e(KIND_LABELS.get(request.kind, request.kind))}"
        f" · person {_e(request.person_id)}"
        f" · {_status_badge(request)} · reference <code>{_e(request.reference)}</code> · "
        f"{'to ' + _e(request.recipient) if request.recipient else 'by post'}</p>"
        f"<p>Sent {_e(_sent_cell(request))}, deadline "
        f"{_e(request.deadline_date.strftime('%d.%m.%Y'))}"
        f"{', cycle ' + str(request.cycle) if request.cycle > 1 else ''}."
        f"{' ' + _e(request.status_note) if request.status_note else ''}</p>"
    )
    waits = tracker.profile_first(request) if request.status != "done" else None
    if waits is not None:
        parts.append(
            f"<div class=card><p>Waits: {_e(waits)}. Until then the page offers no "
            "admonition or web form for it.</p></div>"
        )

    options = "".join(
        f'<option value="{s}"{" selected" if s == request.status else ""}>'
        f"{_e(STATUS_LABELS[s])}</option>"
        for s in STATUSES
    )
    parts.append(
        f'<div class=card><form method=post action="{_e(base)}/action">'
        f'<input type=hidden name=token value="{_e(app.token)}">'
        "<input type=hidden name=action value=status>"
        f'<input type=hidden name=ref value="{_e(request.reference)}">'
        f"Set status <select name=status>{options}</select> "
        '<input type=text name=note size=40 placeholder="Note (optional)"> '
        "<button>Save</button></form>" + _delete_form(app, base, request) + "</div>"
    )
    parts.append(_block_card(app, base, request))

    if app.insights is not None:
        parts.append(_insight_card(app, base, request))

    removed = tracker.cfg.person(request.person_id) is None
    if removed:
        parts.append(
            '<div class="card banner">This person is no longer in the app options: no '
            "reminders, admonitions or drafts for this request.</div>"
        )
    paused = not removed and tracker.request_paused(request)
    if paused:
        parts.append(
            '<div class="card banner">This company is paused: the app sends it nothing new. '
            "Replies are still matched and the deadline still runs. Resume it on the overview "
            "page under Companies.</div>"
        )
    if not removed:
        parts.append(_details_card(app, base, request))
        parts.append(_answered_card(app, base, request))
        parts.append(_form_card(app, base, request, paused=paused))
    if not removed and tracker.post_offered(request):
        parts.append(_post_card(app, base, request, paused=paused))
    if not removed and tracker.resend_blocker(request) is None:
        parts.append(
            "<div class=card><p class=muted>Found nothing, or you added data to the options "
            "(other e-mail addresses, previous addresses)? Send the request again now with "
            "the current data; this one is closed.</p>"
            + _action_form(
                app,
                base,
                "resend",
                "Send again now",
                confirm=f"Send the request to {request.recipient} again now?",
                ref=request.reference,
            )
            + "</div>"
        )
    if request.status == "overdue" and request.admonition_text and not removed:
        parts.append("<h2>Admonition</h2><div class=card>")
        if request.admonition_sent_at:
            deadline = request.admonition_deadline_date
            sent = deadline - timedelta(days=ADMONITION_DAYS) if deadline else None
            how = " by post" if request.admonition_posted_on else ""
            parts.append(
                f"<p>Sent{how} {_e(sent.strftime('%d.%m.%Y') if sent else '-')}; answer due by "
                f"{_e(deadline.strftime('%d.%m.%Y') if deadline else '-')}.</p>"
            )
        else:
            parts.append(_letter_block(tracker.admonition(request), open_=True))
            letter = _letter_link(
                app, base, "Admonition letter (PDF)", ref=request.reference, letter="admonition"
            )
            if tracker.cfg.dry_run:
                parts.append("<p class=muted>Dry run: the app does not send it.</p> " + letter)
            elif paused:
                parts.append("<p class=muted>Paused: resume the company to send it.</p>")
            elif waits is not None:
                parts.append(f"<p class=muted>Not yet: {_e(waits)}.</p>")
            else:
                buttons = []
                if request.recipient:
                    buttons.append(
                        _action_form(
                            app,
                            base,
                            "admonition",
                            "Send admonition",
                            confirm=f"Send the admonition to {request.recipient} now?",
                            ref=request.reference,
                        )
                    )
                buttons.append(letter)
                buttons.append(
                    _posted_form(
                        app,
                        base,
                        "admonition_posted",
                        "Mark the admonition as posted",
                        today=tracker.today(),
                        confirm="Mark the admonition as posted? The company gets two weeks.",
                        ref=request.reference,
                    )
                )
                parts.append(
                    "<p class=muted>Send it by e-mail, or print it, sign it, post it and mark it "
                    "as posted.</p>"
                    if request.recipient
                    else "<p class=muted>Print it, sign it, post it and mark it as posted.</p>"
                )
                parts.append(" ".join(buttons))
        parts.append("</div>")
        if request.admonition_sent_at:
            parts.append(
                "<h2>Complaint draft</h2><div class=card><p class=muted>For the data protection "
                "authority (the one for the company's seat or for where you live). The app never "
                "sends it.</p>" + _letter_block(tracker.complaint(request)) + "</div>"
            )

    files = tracker.store.attachments_of(request.id)
    if files:
        parts.append(_attachments_card(app, base, request, files))

    parts.append("<h2>Messages</h2>")
    read = app.insights.insights_of(request) if app.insights is not None else {}
    clips: dict[int, int] = {}
    for file in files:
        clips[file.message_id] = clips.get(file.message_id, 0) + 1
    for mail in tracker.store.messages(request.id):
        if mail.classification == OWN_ANSWER:
            who = "Your answer (from your mail program)"
        else:
            who = "Sent" if mail.direction == "out" else f"From {mail.sender or '?'}"
        # a summary only of the company's mails (not of yours read as one before 0.13.0)
        reading = insights.reading_of(read.get(mail.id)) if mail.direction == "in" else None
        line = f"<br><span class=muted>{_e(reading.line())}</span>" if reading else ""
        parts.append(
            f"<div class=card><details><summary><b>{_e(who)}</b> · {_e(_local(mail.at))} · "
            f"{_e(mail.subject or '')} <span class=muted>{_e(mail.classification or '')}"
            f"{f' · {clips[mail.id]} PDF' if mail.id in clips else ''}"
            f"</span>{line}</summary><pre>{_e(mail.body or '')}</pre></details></div>"
        )
    return _page(f"{request.broker_name} · GDPR request", "".join(parts))


def _insight_card(app: App, base: str, request: Request) -> str:
    """What the language model read in the company's latest mail: only a hint."""
    reader = app.insights
    found = reader.latest(request) if reader is not None else None
    if reader is None or found is None:
        return ""
    mail, insight = found
    model = _e(reader.model.model)
    again = _action_form(
        app, base, "insight_again", "Read again", ref=request.reference, message=str(mail.id)
    )
    head = "<h2>Summary of the latest mail</h2><div class=card>"
    if insight is None or insight.state == "queued":
        if reader.busy_with() == mail.id:
            wait = f"{model} is reading it now (up to a few minutes)."
        else:
            ahead = reader.queue_ahead(mail.id)
            wait = f"{model} reads it soon" + (f" ({ahead} mails before it)." if ahead else ".")
        problem = "".join(f"<p class=muted>{_e(p)}</p>" for p in reader.problems())
        tried = (
            f"<p class=muted>Last try: {_e(insight.error)}</p>"
            if insight is not None and insight.error
            else ""
        )
        return f"{head}<p class=muted>{_e(wait)}</p>{tried}{problem}</div>"
    if insight.state == "skipped":
        return ""
    if insight.state == "failed":
        return (
            f"{head}<p class=muted>{model} could not read it: {_e(insight.error or '?')}.</p>"
            f"{again}</div>"
        )
    reading = insights.reading_of(insight)
    if reading is None:
        return ""
    rows = [f"<p><b>{_e(reading.summary)}</b></p>"]
    if reading.asks:
        items = "".join(
            f"<li>{_e(a.label)}: <span class=muted>„{_e(a.quote)}“</span></li>"
            for a in reading.asks
        )
        rows.append(f"<p>Asks for:</p><ul>{items}</ul>")
    else:
        rows.append("<p>Asks for nothing.</p>")
    if reading.offer:
        rows.append(f"<p>Offers: {_e(reading.offer)}</p>")
    if reading.next_step:
        rows.append(f"<p>Next step: {_e(reading.next_step)}</p>")
    note = insights.hint(request, reading)
    if note:
        rows.append(f'<p class="banner" style="padding-left:8px">{_e(note)}</p>')
    rows.append(
        f"<p class=muted>Category: {_e(reading.category_label)} · read by {model} on "
        f"{_e(_local(insight.at))} from {_e(_local(mail.at))}'s mail. A hint only: the status "
        "is set by the app's rules and by you; asks are only listed with the mail's own "
        f"words.</p>{again}"
    )
    return head + "".join(rows) + "</div>"


def _details_card(app: App, base: str, request: Request) -> str:
    """Answer a company's question with details of the request's person: tick them,
    look at the whole mail, then send it."""
    tracker = app.tracker
    if request.status not in OPEN_STATUSES or tracker.company_mail(request) is None:
        return ""
    parts = ["<h2>Send details</h2><div class=card>"]
    blocker = tracker.details_blocker(request)
    if blocker is not None:
        app.drop_details_draft(request.reference)
        return "".join([*parts, f"<p class=muted>Not now: {_e(blocker)}.</p></div>"])
    draft = app.details_draft(request.reference)
    if draft is not None:
        try:
            letter = tracker.details_letter(request.reference, *draft)
        except (KeyError, ValueError) as err:
            app.drop_details_draft(request.reference)
            parts.append(f"<p class=muted>The prepared mail no longer works: {_e(err)}.</p>")
        else:
            parts.append(
                "<p>This mail goes out exactly as shown, nothing else:</p>"
                f"<p>To <code>{_e(letter.to)}</code><br>Subject: {_e(letter.subject)}</p>"
                f"<pre>{_e(letter.body)}</pre>"
                + _action_form(
                    app,
                    base,
                    "details_send",
                    "Send this mail",
                    confirm=f"Send exactly this mail to {letter.to} now?",
                    ref=request.reference,
                    digest=tracker.details_digest(request.reference, letter),
                )
                + " "
                + _action_form(app, base, "details_discard", "Discard", ref=request.reference)
                + "</div>"
            )
            return "".join(parts)
    values = tracker.detail_values(request)
    asked = _asked_details(app, request)
    boxes = []
    for key, name in DETAIL_NAMES.items():
        label = name[:1].upper() + name[1:]
        if values.get(key):
            tick = " checked" if key in asked else ""
            boxes.append(
                f'<label><input type=checkbox name="give_{_e(key)}" value=1{tick}> '
                f"{_e(label)}: <span class=muted>{_e(values[key])}</span></label><br>"
            )
        else:
            boxes.append(
                f"<label class=muted><input type=checkbox disabled> {_e(label)}: "
                "not in the options</label><br>"
            )
    parts.append(
        f'<form method=post action="{_e(base)}/action">'
        f'<input type=hidden name=token value="{_e(app.token)}">'
        "<input type=hidden name=action value=details_preview>"
        f'<input type=hidden name=ref value="{_e(request.reference)}">'
        f"<p class=muted>Did {_e(request.broker_name)} ask for details to identify "
        f"{_e(request.person_id)}? Tick what it asked for: only ticked details of this "
        "person go out, as a reply to its latest mail, and you see the whole mail first. "
        'If it asked within the deadline and the request is "Needs ID/action", the '
        "deadline rests from its question until you send (Art. 12(6) GDPR).</p>"
        + (
            "<p class=muted>Ticked: what the summary found asked for in its latest mail. "
            "Check it against the mail.</p>"
            if asked
            else ""
        )
        + "".join(boxes)
        + f"<textarea name=details_text rows=3 cols=60 maxlength={letters.DETAILS_TEXT_MAX}"
        ' placeholder="Your own words (optional), e.g. the address it wrote to"></textarea>'
        "<br><button>Show the mail</button></form></div>"
    )
    return "".join(parts)


def _asked_details(app: App, request: Request) -> set[str]:
    """The details the model found asked for in the company's latest mail (the one an
    answer replies to); the boxes start ticked with them, nothing is sent."""
    if app.insights is None:
        return set()
    mail = app.tracker.company_mail(request)
    reading = app.insights.reading(mail.id) if mail is not None else None
    return set(reading.details) if reading is not None else set()


def _local(stamp: str) -> str:
    """A stored UTC time as local time (the add-on runs in Home Assistant's time zone)."""
    try:
        return f"{datetime.fromisoformat(stamp).astimezone():%d.%m.%Y %H:%M}"
    except ValueError:
        return stamp[:16]


def handle_action(app: App, form: dict[str, str]) -> str:
    """Run a posted action. Returns the reference to show next ('' for the overview)."""
    action = form.get("action", "")
    reference = form.get("ref", "")
    tracker = app.tracker
    if action == "status":
        status = form.get("status", "")
        note = form.get("note", "").strip() or None
        tracker.set_status(reference, status, note)
        app.add_flash(f"Status set to {STATUS_LABELS.get(status, status)}.")
        return reference
    if action == "delete_request":
        gone = tracker.delete_request(reference)
        app.drop_details_draft(reference)
        app.add_flash(
            f"Deleted the request {gone.reference} to {gone.broker_name}. It is not sent "
            "again; allow it again under Deleted requests."
        )
        return ""
    if action == "block":
        request = tracker.block(reference, form.get("note", "").strip() or None)
        app.add_flash(
            f"Sperrvermerk set for {request.broker_name}: no more erasure requests there."
        )
        return reference
    if action == "unblock":
        company = tracker.unblock(form.get("key", ""))
        app.add_flash(
            f"Sperrvermerk removed for {company}; the erasure request goes out when it is due."
        )
        return reference
    if action == "allow_again":
        company = tracker.allow_again(form.get("key", ""))
        app.add_flash(f"{company} may get this request again; it goes out when it is due.")
        return ""
    if action == "status_filter":
        hidden = tracker.set_hidden_statuses(s for s in STATUSES if not form.get(f"show_{s}"))
        labels = ", ".join(STATUS_LABELS[s] for s in STATUSES if s in hidden)
        app.add_flash(f"Hidden in the overview: {labels}." if hidden else "All requests shown.")
        return ""
    if action == "details_preview":
        chosen = frozenset(d for d in DETAIL_NAMES if form.get(f"give_{d}"))
        text = form.get("details_text", "")
        tracker.details_letter(reference, chosen, text)  # refuses what cannot go out
        app.set_details_draft(reference, chosen, text)
        app.add_flash("Check the mail under Send details; nothing is sent yet.")
        return reference
    if action == "details_send":
        draft = app.drop_details_draft(reference)  # taken first: a second click sends nothing
        if draft is None:
            raise ValueError("nothing prepared: tick the details again")
        try:
            request = tracker.send_details(reference, *draft, form.get("digest", ""))
        except DetailsNotSent:
            app.set_details_draft(reference, *draft)  # nothing went out: try again
            raise
        if request.status == "overdue":
            app.add_flash(
                f"Details sent. The deadline {request.deadline_date:%d.%m.%Y} had passed "
                "already: the request is overdue."
            )
        else:
            app.add_flash(
                f"Details sent. The request waits for {request.broker_name} again; deadline "
                f"{request.deadline_date:%d.%m.%Y}."
            )
        return reference
    if action == "details_discard":
        app.drop_details_draft(reference)
        app.add_flash("Discarded; nothing was sent.")
        return reference
    if action == "insight_again":
        if app.insights is None:
            raise ValueError("no language model set (ollama_url)")
        asked_for = tracker.store.by_reference(reference)
        message = tracker.store.message(int(form.get("message", "0") or 0))
        if asked_for is None or message is None or message.request_id != asked_for.id:
            raise ValueError("no such mail of this request")
        app.insights.again(message.id)
        app.add_flash("The mail is read again; reload in a few minutes.")
        return reference
    if action == "resend":
        new = tracker.resend(reference)
        app.add_flash(f"Sent again as {new.reference}.")
        return new.reference
    if action == "admonition":
        tracker.send_admonition(reference)
        app.add_flash("Admonition sent.")
        return reference
    if action == "update":
        changes = app.update_directory()
        app.add_flash(
            "Broker list updated. "
            + ("E-mail changes: " + "; ".join(changes) if changes else "No e-mail changes.")
        )
        return ""
    if action == "release":
        names = tracker.release(k for k in form.get("keys", "").split(",") if k)
        app.add_flash(
            "Released: " + ", ".join(names) + ". They are sent at the next run."
            if names
            else "Nothing was held."
        )
        return ""
    if action in ("pause", "resume"):
        slug = form.get("slug", "")
        person = form.get("person") or None
        whom = f" for {person}" if person else ""
        if action == "pause":
            name = tracker.pause(slug, person)
            app.add_flash(f"Paused {name}{whom}: the app sends it nothing new.")
        else:
            name = tracker.resume(slug, person)
            app.add_flash(f"Resumed {name}{whom}.")
        return ""
    if action == "profile":
        found = form.get("found") == "yes"
        result = tracker.set_profile(
            form.get("profile_person", ""), form.get("slug", ""), found, form.get("url", "")
        )
        app.add_flash(
            "Recorded: profile found. Due requests go out at the next run; a closed one "
            "goes out with Send again now on its page."
            if result.found
            else "Recorded: no profile. Nothing is sent, and the open requests are closed."
        )
        return ""
    if action == "check":
        app.wake()
        app.add_flash("Mailbox check started; reload in a minute.")
        return ""
    if action == "posted":
        day = _posted_day(form)
        request = tracker.mark_posted(
            form.get("person_id", ""), form.get("slug", ""), form.get("kind", ""), day
        )
        app.add_flash(_posted_flash(day, request.deadline_date))
        return request.reference
    if action == "request_posted":
        day = _posted_day(form)
        request = tracker.mark_request_posted(reference, day)
        app.add_flash(_posted_flash(day, request.deadline_date))
        return reference
    if action == "delete_attachment":
        try:
            attachment = int(form.get("attachment", ""))
        except ValueError:
            raise ValueError("no such attachment") from None
        request = tracker.delete_attachment(attachment)
        app.add_flash("Attachment deleted.")
        return request.reference
    if action == "answered":
        try:
            day = date.fromisoformat(form.get("day", ""))
        except ValueError:
            raise ValueError("enter the day you answered") from None
        request = tracker.mark_answered(reference, day)
        app.add_flash(
            f"Marked as answered on {day:%d.%m.%Y}; "
            + (
                f"the deadline passed on {request.deadline_date:%d.%m.%Y}, the admonition "
                "draft is ready."
                if request.status == "overdue"
                else f"the answer is due by {request.deadline_date:%d.%m.%Y}."
            )
        )
        return reference
    if action == "form_submitted":
        try:
            day = date.fromisoformat(form.get("day", ""))
        except ValueError:
            raise ValueError("enter the day you sent the form") from None
        request = tracker.mark_form_submitted(reference, day, form.get("confirmation", ""))
        app.add_flash(
            f"Marked as submitted via the web form on {day:%d.%m.%Y}; the answer is due by "
            f"{request.deadline_date:%d.%m.%Y}."
        )
        return reference
    if action == "admonition_posted":
        day = _posted_day(form)
        request = tracker.mark_admonition_posted(reference, day)
        deadline = request.admonition_deadline_date
        app.add_flash(_posted_flash(day, deadline) if deadline else "Marked as posted.")
        return reference
    raise ValueError(f"unknown action {action!r}")


def _posted_day(form: dict[str, str]) -> date:
    try:
        return date.fromisoformat(form.get("day", ""))
    except ValueError:
        raise ValueError("enter the day the letter was posted") from None


def _posted_flash(day: date, deadline: date) -> str:
    return f"Marked as posted on {day:%d.%m.%Y}; the answer is due by {deadline:%d.%m.%Y}."


def letter_pdf(app: App, form: dict[str, str]) -> tuple[str, bytes]:
    """File name and PDF of the letter a form asks for."""
    tracker = app.tracker
    reference = form.get("ref", "")
    if reference:
        return tracker.request_pdf(reference, admonition=form.get("letter") == "admonition")
    return tracker.post_pdf(form.get("person_id", ""), form.get("slug", ""), form.get("kind", ""))


def make_handler(app: App, allowed: frozenset[str]) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "gdpr-broker-requests"

        def log_message(self, format: str, *args: Any) -> None:
            if _LOGGER.isEnabledFor(logging.DEBUG):  # the letter links carry the token
                _LOGGER.debug("web: %s", _TOKEN_RE.sub("token=...", format % args))

        def _base(self) -> str:
            return self.headers.get("X-Ingress-Path", "").rstrip("/")

        def _allowed(self) -> bool:
            if self.client_address[0] in allowed:
                return True
            self.send_error(HTTPStatus.FORBIDDEN)
            return False

        def _send_html(self, body: str, status: HTTPStatus = HTTPStatus.OK) -> None:
            data = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "SAMEORIGIN")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:
            if not self._allowed():
                return
            parsed = urllib.parse.urlsplit(self.path)
            if parsed.path == "/letter":
                params = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}
                if self._token_ok(params):
                    self._send_letter(params)
                return
            if parsed.path == "/attachment":
                params = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}
                if self._token_ok(params):
                    self._send_attachment(params)
                return
            if parsed.path not in {"/", ""}:
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            query = urllib.parse.parse_qs(parsed.query)
            reference = (query.get("ref") or [""])[0]
            person = (query.get("person") or [""])[0] or None
            try:
                with app.tracker.lock:
                    if reference:
                        page = render_request(app, self._base(), reference)
                        if page is None:
                            self.send_error(HTTPStatus.NOT_FOUND)
                            return
                    else:
                        page = render_index(app, self._base(), person)
            except Exception:
                _LOGGER.exception("Status page failed")
                self.send_error(HTTPStatus.INTERNAL_SERVER_ERROR)
                return
            self._send_html(page)

        def _token_ok(self, form: dict[str, str]) -> bool:
            token = form.get("token", "").encode("utf-8", errors="replace")
            if secrets.compare_digest(token, app.token.encode()):
                return True
            self.send_error(HTTPStatus.FORBIDDEN, "stale form, reload the page")
            return False

        def _redirect(self, form: dict[str, str], reference: str) -> None:
            target = self._base() + "/"
            if reference:
                target += "?ref=" + urllib.parse.quote(reference)
            elif form.get("person"):
                target += "?person=" + urllib.parse.quote(form["person"])
            self.send_response(HTTPStatus.SEE_OTHER)
            self.send_header("Location", target)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _send_letter(self, form: dict[str, str]) -> None:
            try:
                with app.tracker.lock:
                    name, data = letter_pdf(app, form)
            except (KeyError, ValueError) as err:
                app.add_flash(f"No letter: {err}")
                self._redirect(form, form.get("ref", ""))
                return
            except Exception as err:
                _LOGGER.exception("Letter failed")
                app.add_flash(f"Failed: {err}")
                self._redirect(form, form.get("ref", ""))
                return
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "application/pdf")
            self.send_header("Content-Disposition", f'attachment; filename="{name}"')
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _send_attachment(self, form: dict[str, str]) -> None:
            try:
                found = app.tracker.store.attachment(int(form.get("id", "")))
            except ValueError:
                found = None
            if found is None:
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            attachment, _request_id, data = found
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "application/pdf")
            self.send_header("Content-Disposition", _disposition(attachment.name))
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "sandbox")
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self) -> None:
            if not self._allowed():
                return
            if urllib.parse.urlsplit(self.path).path != "/action":
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = -1
            if not 0 <= length <= MAX_FORM_BYTES:
                self.send_error(HTTPStatus.BAD_REQUEST)
                return
            raw = self.rfile.read(length).decode("utf-8", errors="replace")
            form = {k: v[0] for k, v in urllib.parse.parse_qs(raw).items()}
            if not self._token_ok(form):
                return
            reference = form.get("ref", "")
            try:
                reference = handle_action(app, form)
            except (KeyError, ValueError) as err:
                app.add_flash(f"Not done: {err}")
            except Exception as err:
                _LOGGER.exception("Action %s failed", form.get("action"))
                app.add_flash(f"Failed: {err}")
            self._redirect(form, reference)

    return Handler


def serve(
    app: App,
    host: str = "0.0.0.0",  # noqa: S104 - ingress connects over the add-on network
    port: int = PORT,
    allowed: frozenset[str] = frozenset({INGRESS_PROXY, "127.0.0.1"}),
) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer((host, port), make_handler(app, allowed))
    thread = threading.Thread(target=server.serve_forever, name="web", daemon=True)
    thread.start()
    _LOGGER.info("Status page ready (ingress port %d)", port)
    return server
