"""Entry point.

python3 -m broker_requests                 run the app (reads /data/options.json)
python3 -m broker_requests preview OPTIONS render the mails of a dry run as text
"""

from __future__ import annotations

import argparse
import logging
import signal
import sys
import threading
import time
import traceback
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import FrameType
from typing import Any

from . import __version__, config, directory, insights, letters, profiles
from .config import Config
from .directory import Broker, Snapshot, name_key
from .ha import BackgroundCaller, Caller, HaBridge, HaMqtt, SupervisorApi
from .mailbox import ImapReader, SmtpSender
from .store import Store
from .todo import TodoApi, TodoList, TodoSync, tracker_steps
from .tracker import Summary, Tracker
from .web import App, serve

_LOGGER = logging.getLogger("broker_requests")
_LOG_FORMAT = "[%(asctime)s] %(levelname)s: %(message)s"
_DATE_FORMAT = "%H:%M:%S"
TICK_SECONDS = 60
PUBLISH_EVERY = timedelta(minutes=15)
STOP_WAIT_SECONDS = 5
META_SENSOR_PERSONS = "sensor_persons"  # person ids with MQTT sensors (to remove old ones)


def setup_logging(level: str = "info") -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter(_LOG_FORMAT, _DATE_FORMAT))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level.upper())
    logging.getLogger("paho").setLevel(logging.WARNING)


def build_brokers(snapshot: Snapshot, cfg: Config) -> list[Broker]:
    return directory.brokers(
        snapshot, packs=cfg.packs, exclude=cfg.exclude_brokers, custom=cfg.custom_brokers
    )


def option_warnings(snapshot: Snapshot, cfg: Config) -> list[str]:
    """Option problems that need the broker list to see: unknown slugs in exclude_brokers."""
    known = set(snapshot.companies) | {b.slug for b in cfg.custom_brokers} | set(directory.REMOVED)
    unknown = sorted(cfg.exclude_brokers - known)
    out = []
    if unknown:
        out.append(
            f"exclude_brokers: no company with the slug {', '.join(unknown)}. The page lists "
            "the slugs under Companies."
        )
    listed = {
        b.email.lower(): b.name
        for b in directory.brokers(snapshot, packs=directory.PACKS)
        if b.email
    }
    for own in cfg.custom_brokers:
        name = listed.get((own.email or "").lower())
        if name:
            out.append(
                f"custom_brokers: {own.name} ({own.email}) is on the broker list now as "
                f"{name}; the list's entry takes over, you can remove yours."
            )
    return out


def _held_names(held: list[tuple[str, Broker]], cfg: Config) -> str:
    """Held brokers for the update message: each once, with the persons' ids if several."""
    ids: dict[str, list[str]] = {}
    for person, broker in held:
        ids.setdefault(broker.name, []).append(person)
    if len(cfg.persons) <= 1:
        return ", ".join(sorted(ids, key=name_key))
    return ", ".join(
        f"{name} ({', '.join(keys)})"
        for name, keys in sorted(ids.items(), key=lambda item: name_key(item[0]))
    )


def connection_checks(cfg: Config) -> list[str]:
    """Log in to SMTP and IMAP without sending or reading anything."""
    problems = []
    if cfg.smtp is not None:
        try:
            SmtpSender(cfg.smtp).test()
            _LOGGER.info("SMTP login ok (%s)", cfg.smtp.host)
        except Exception as err:
            _LOGGER.warning("SMTP login failed: %s", cfg.redact(err))
            problems.append(f"SMTP login failed: {cfg.redact(err)}")
    if cfg.imap is not None:
        try:
            ImapReader(cfg.imap).test()
            _LOGGER.info("IMAP login ok (%s, folder %s)", cfg.imap.host, cfg.imap.folder)
        except Exception as err:
            _LOGGER.warning("IMAP login failed: %s", cfg.redact(err))
            problems.append(f"IMAP login failed: {cfg.redact(err)}")
    return problems


def mail_reader(cfg: Config, store: Store, bridge: HaBridge) -> insights.Insights | None:
    """The language model that reads the companies' mails, if ``ollama_url`` is set."""
    if not cfg.ollama_url:
        return None
    return insights.Insights(
        cfg,
        store,
        insights.Ollama(cfg.ollama_url, cfg.ollama_model),
        bridge,
        language=cfg.summary_language,
    )


def todo_sync(
    cfg: Config, store: Store, tracker: Tracker, caller: Caller | None
) -> TodoSync | None:
    """The to-do list for the steps you have to take, if ``todo_entity`` is set."""
    if cfg.todo_entity is None:
        return None
    if caller is None:
        _LOGGER.info("todo_entity is set, but Home Assistant cannot be reached: no to-do items")
        return None
    _LOGGER.info(
        "To-do list %s%s", cfg.todo_entity, " (dry run: checked only)" if cfg.dry_run else ""
    )
    return TodoSync(
        TodoList(TodoApi(), store, cfg.todo_entity),
        lambda: tracker_steps(tracker),
        caller,
        active=not cfg.dry_run,
    )


class Loop:
    """One run every minute: the mailbox, deadlines, then sending."""

    def __init__(
        self,
        cfg: Config,
        tracker: Tracker,
        reader: ImapReader | None,
        publish: Callable[[], None],
        now: datetime | None = None,
    ) -> None:
        self.cfg = cfg
        self.tracker = tracker
        self.reader = reader
        self.publish = publish
        self.last_check: datetime | None = None
        self.last_publish = now or datetime.now(UTC)

    def tick(self, now: datetime, *, checking: bool = False) -> None:
        cfg, tracker = self.cfg, self.tracker
        interval = timedelta(minutes=cfg.check_interval_minutes)
        if (
            self.reader is not None
            and not cfg.dry_run
            and (checking or self.last_check is None or now - self.last_check >= interval)
        ):
            # Before the deadlines: a reply that came in meanwhile (or while the app
            # was stopped) counts before a request can turn overdue.
            self.last_check = now
            matched = self._step("Mailbox check", tracker.check_inbox, self.reader)
            _LOGGER.debug("Mailbox checked, %s replies matched", matched)
            if matched is not None and tracker.pdf_backfill_pending():  # the mailbox works
                self._step("PDF attachments of earlier mails", tracker.backfill_pdfs, self.reader)
        if not cfg.dry_run:
            # before sending: a company may only get a request once it has a profile
            self._step("Profile checks", tracker.check_profiles)
        self._step("Deadline check", tracker.check_deadlines)
        if not cfg.dry_run:  # after the mailbox check: see Tracker.send_due
            self._step("Sending", tracker.send_due)
        if now - self.last_publish >= PUBLISH_EVERY:
            self.last_publish = now
            self._step("Publishing", self.publish)

    def _step(self, what: str, func: Callable[..., Any], *args: Any) -> Any:
        """One step of a run; a failure is logged and the other steps still run."""
        try:
            return func(*args)
        except Exception as err:
            _LOGGER.warning(
                "%s failed (%s); trying again in %d s", what, self.cfg.redact(err), TICK_SECONDS
            )
            _LOGGER.debug("%s failed: %s", what, self.cfg.redact(traceback.format_exc()))
            return None


def run(cfg: Config) -> int:
    store = Store()
    snapshot = directory.load()
    holder = {"snapshot": snapshot}
    brokers = build_brokers(snapshot, cfg)

    supervisor = SupervisorApi()
    caller: BackgroundCaller | None = None
    if supervisor.available:
        caller = BackgroundCaller()
        caller.start()
    tracker_ref: list[Tracker] = []

    def summary(person: str | None = None) -> Summary:
        return tracker_ref[0].summary(person)

    first = cfg.persons[0]
    # The dry-run placeholder takes nothing over: that is for the first real person.
    adopted = 0 if first.placeholder else store.adopt(first.key)
    if adopted:
        _LOGGER.info("%d requests from before persons now belong to %s", adopted, first.key)
    persons = [p.key for p in cfg.persons]
    before = [k for k in (store.get_meta(META_SENSOR_PERSONS) or "").split(",") if k]
    retired = [k for k in before if k not in persons]
    # Removed persons stay listed until their sensors are deleted (MQTT may be down now).
    store.set_meta(META_SENSOR_PERSONS, ",".join([*persons, *retired]))
    bridge = HaBridge(
        summary,
        cfg.mode,
        core=supervisor if supervisor.available else None,
        caller=caller,
        notify_service=cfg.notify_service,
        persons=persons,
        retired=retired,
        retired_gone=lambda: store.set_meta(META_SENSOR_PERSONS, ",".join(persons)),
    )
    reader = ImapReader(cfg.imap) if cfg.imap is not None else None
    wake = threading.Event()
    stop = threading.Event()
    tracker = Tracker(
        cfg,
        store,
        brokers,
        snapshot.templates,
        sender=SmtpSender(cfg.smtp) if cfg.smtp is not None else None,
        sent_copy=reader,
        reporter=bridge,
        sleep=stop.wait,  # a stop ends the pause between mails at once
        stopping=stop.is_set,
        search=(
            profiles.BraveSearch(cfg.brave_search_api_key) if cfg.brave_search_api_key else None
        ),
    )
    tracker_ref.append(tracker)
    reader_ai = mail_reader(cfg, store, bridge)
    if reader_ai is not None:
        tracker.notice_hold = reader_ai.hold
        bridge.add_listener(reader_ai.wake)  # a new reply: read it now
        reader_ai.start()
    else:
        # notifications held by an earlier run that had it on
        insights.flush_held(store, bridge)
    tracker.recover_pending()
    tracker.close_removed()  # before the to-do list sees them
    tracker.sync_brokers(hold_new=not cfg.dry_run)  # a new app version may bring new brokers
    todos = todo_sync(cfg, store, tracker, caller)
    if todos is not None:
        bridge.add_listener(todos.wake)
        todos.start()

    mqtt_link: HaMqtt | None = None
    if cfg.ha_mqtt_discovery and supervisor.available:
        service = supervisor.mqtt_service()
        if service is not None:
            mqtt_link = HaMqtt(service, bridge)
            bridge.attach(mqtt_link)
            mqtt_link.start()

    def update_directory() -> list[str]:
        new = directory.fetch()
        directory.save_update(new)
        old = holder["snapshot"]
        holder["snapshot"] = directory.load()
        held = tracker.set_brokers(build_brokers(holder["snapshot"], cfg), hold_new=not cfg.dry_run)
        # against what is in use: a record gone upstream stays as it was in the image
        changes = directory.email_changes(old, holder["snapshot"])
        if held:
            changes.append("held until you release them on this page: " + _held_names(held, cfg))
        _LOGGER.info("Broker list updated to %s: %s", new.ref[:10], changes or "no e-mail changes")
        bridge.changed()
        return changes

    warnings = [*cfg.warnings, *option_warnings(snapshot, cfg), *connection_checks(cfg)]
    app = App(
        tracker=tracker,
        snapshot=lambda: holder["snapshot"],
        update_directory=update_directory,
        wake=wake.set,
        warnings=tuple(warnings),
        problems=lambda: [
            *(todos.problems() if todos is not None else []),
            *(reader_ai.problems() if reader_ai is not None else []),
        ],
        insights=reader_ai,
    )
    server = serve(app)

    def on_signal(signum: int, _frame: FrameType | None) -> None:
        _LOGGER.info("Stopping (signal %d)", signum)
        stop.set()
        wake.set()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)

    due = tracker.due()
    _LOGGER.info(
        "config ok: mode %s, persons %s, %d brokers (%d by e-mail), %d requests due, snapshot %s",
        cfg.mode,
        ", ".join(persons),
        len(tracker.brokers),
        len(tracker.email_brokers()),
        len(due),
        snapshot.ref[:10],
    )
    for warning in (*cfg.warnings, *option_warnings(snapshot, cfg)):
        _LOGGER.warning("%s", warning)
    if cfg.dry_run:
        _LOGGER.info("Dry run: nothing is sent. Open the app page to read the %d mails.", len(due))

    def publish() -> None:
        bridge.publish_states()
        if todos is not None:
            todos.wake()  # also tries again after Home Assistant was away

    loop = Loop(cfg, tracker, reader, publish)
    while not stop.is_set():
        loop.tick(datetime.now(UTC), checking=wake.is_set())
        wake.clear()
        wake.wait(TICK_SECONDS)

    server.shutdown()
    if reader_ai is not None:
        reader_ai.stop()
        reader_ai.join(STOP_WAIT_SECONDS)
    if mqtt_link is not None:
        mqtt_link.stop()
    if caller is not None:
        caller.stop()
        caller.join(STOP_WAIT_SECONDS)  # a to-do list run still uses the store
    store.close()
    return 0


def preview(
    options_path: Path,
    out: Callable[[str], None] = print,
    today: date | None = None,
    with_drafts: bool = True,
) -> int:
    """Render every mail a first send would write, plus one admonition and complaint."""
    cfg = config.load(options_path)
    snapshot = directory.load_bundled()
    tracker = Tracker(
        cfg,
        Store(":memory:"),
        build_brokers(snapshot, cfg),
        snapshot.templates,
        local_today=(lambda: today) if today else None,
    )
    for warning in (*cfg.warnings, *option_warnings(snapshot, cfg)):
        out(f"NOTE: {warning}")
    due = tracker.due()
    out(
        f"Datenanfragen.de snapshot {snapshot.ref[:10]} ({snapshot.ref_date}); "
        f"{len(due)} mails to {len(tracker.email_brokers())} brokers.\n"
    )
    waiting = tracker.profile_waiting()
    if waiting:
        names = ", ".join(sorted({p.broker.name for p in waiting}, key=name_key))
        out(
            f"NOTE: {len(waiting)} more mails wait for the check whether the company has a "
            f"profile of the person ({names}); see the app's page.\n"
        )
    for index, planned in enumerate(due, start=1):
        letter = tracker.preview(planned)
        out(
            f"===== {index}/{len(due)}: {planned.broker.name} ({planned.broker.slug}) "
            f"for {planned.person.key} ====="
        )
        out(f"To: {letter.to}")
        out(f"Subject: {letter.subject}")
        if letter.missing:
            out(f"(missing in the options: {', '.join(letter.missing)})")
        out("")
        out(letter.body)
    for broker in tracker.letter_only():
        out(f"===== letter only, not sent: {broker.name} ({broker.slug}) =====")
        out((broker.postal_address or "-") + "\n")
    if with_drafts and due:
        first = due[0]
        day = today or date.today()
        sent = day - timedelta(days=40)
        reference = f"{day.year}-XXXXXXXX"
        admonition = letters.admonition_letter(
            snapshot.templates,
            first.broker,
            first.person,
            kind=first.kind,
            reference=reference,
            sent=sent,
            replied=False,
            today=day,
        )
        out(f"===== example admonition (overdue {first.broker.name}) =====")
        out(f"To: {admonition.to}\nSubject: {admonition.subject}\n\n{admonition.body}")
        complaint = letters.complaint_draft(
            snapshot.templates,
            first.broker,
            first.person,
            kind=first.kind,
            reference=reference,
            sent=sent,
            admonished=day - timedelta(days=16),
            admonition_deadline=day - timedelta(days=2),
            today=day,
        )
        out("===== example complaint draft (never sent by the app) =====")
        out(f"Subject: {complaint.subject}\n\n{complaint.body}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="broker_requests")
    sub = parser.add_subparsers(dest="command")
    prev = sub.add_parser("preview", help="render the mails of a dry run")
    prev.add_argument("options", type=Path, help="options JSON (like /data/options.json)")
    prev.add_argument("--no-drafts", action="store_true", help="skip admonition/complaint")
    args = parser.parse_args(argv)
    if args.command == "preview":
        return preview(args.options, with_drafts=not args.no_drafts)

    setup_logging()
    _LOGGER.info("GDPR Broker Requests %s", __version__)
    try:
        cfg = config.load()
    except config.ConfigError as err:
        _LOGGER.error("Invalid options: %s", err)
        time.sleep(5)  # keep the message readable in the log before s6 restarts
        return 1
    setup_logging(cfg.log_level)
    return run(cfg)


if __name__ == "__main__":
    sys.exit(main())
