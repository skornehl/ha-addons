"""Follow the printer and log what matters for the BMCU start error.

Runs entirely in the main thread. The watcher itself only publishes the
read-only pushall and get_version requests; in retry mode it hands BMCU start
errors to the RetryEngine, which is the only part that sends commands.
"""

from __future__ import annotations

import copy
import itertools
import logging
import time
from collections.abc import Callable, Mapping
from typing import Any, Protocol

from . import codes, request_probe
from .config import Config
from .diagnostics import Diagnostics
from .dispatch import SOURCE_ANSWER, SOURCE_REQUEST, Dispatch
from .events import NullReporter, Reporter
from .feed import FeedMonitor
from .printer_mqtt import (
    Connected,
    ConnectFailed,
    Disconnected,
    Event,
    Link,
    Message,
    Subscribed,
)
from .retry import RetryEngine
from .state import PrinterState, Snapshot

_LOGGER = logging.getLogger(__name__)

PUSHALL_MIN_INTERVAL = 300.0
# A pushall that got no full report back (the connection dropped, e.g. during
# the request topic probe) may be repeated sooner, a few times.
PUSHALL_UNANSWERED_RETRY = 30.0
PUSHALL_UNANSWERED_MAX = 3
VERSION_RETRY_INTERVAL = 60.0
VERSION_MAX_REQUESTS = 5
PRUNE_INTERVAL = 3600.0
DISPATCH_RELEVANT_SECONDS = 600.0
# Printer log lines about the AMS ([AMS] tag): log each distinct line at most
# once per this many seconds, and at most this many lines per minute.
PRINTER_LOG_REPEAT_SECONDS = 60.0
PRINTER_LOG_PER_MINUTE = 20

# Commands from other clients and printer answers worth an INFO line.
NOTABLE_COMMANDS = frozenset(
    {
        "project_file",
        "ams_filament_setting",
        "ams_control",
        "print_option",
        "extrusion_cali_sel",
        "clean_print_error",
        "ignore",
        "uiop",
        "stop",
        "pause",
        "resume",
        "print_error",
        "gcode_file",
    }
)


class Observer(Protocol):
    """Sees everything the printer says as it arrives (the cold pull)."""

    @property
    def active(self) -> bool: ...

    def on_connect(self) -> None: ...

    def on_disconnect(self) -> None: ...

    def on_report(self, section: Mapping[str, Any]) -> None: ...

    def on_answer(self, body: Mapping[str, Any]) -> None: ...

    def on_dispatch(self) -> None: ...


class Watcher:
    def __init__(
        self,
        cfg: Config,
        link: Link,
        diagnostics: Diagnostics,
        probe: request_probe.RequestTopicProbe,
        *,
        clock: Callable[[], float] = time.monotonic,
        retry: RetryEngine | None = None,
        reporter: Reporter | None = None,
    ) -> None:
        self._cfg = cfg
        self._retry = retry
        self._reporter: Reporter = reporter or NullReporter()
        self._link = link
        self._diag = diagnostics
        self._probe = probe
        self._clock = clock
        self.feed = FeedMonitor(diagnostics, reporter=self._reporter, clock=clock)
        self._seq = itertools.count(1)

        self.state = PrinterState()
        self._prev: Snapshot | None = None
        self.last_dispatch: Dispatch | None = None
        self._baseline_logged = False
        self.bmcu_errors = 0

        self.observer: Observer | None = None
        self.connected = False
        self._report_subscribed = False
        self._reading_confirmed = False
        self._pushall_due = False
        self._last_pushall: float | None = None
        self._pushall_pending = False
        self._unanswered_pushalls = 0
        self._versions_logged = False
        self._versions_text: str | None = None
        self._version_requests = 0
        self._last_version_request: float | None = None
        self._last_prune: float | None = None
        self._connect_failures = 0
        self._log_seen: dict[str, float] = {}
        self._log_times: list[float] = []

    def set_reporter(self, reporter: Reporter) -> None:
        """Replace the reporter (it may need the watcher itself, so it comes later)."""
        self._reporter = reporter
        self.feed.set_reporter(reporter)

    @property
    def last_snapshot(self) -> Snapshot | None:
        """The printer state once it is known (after the first report with a state)."""
        return self._prev if self._baseline_logged else None

    def printer_data(self) -> dict[str, Any]:
        """The merged print section of all reports so far."""
        return self.state.data

    def request_full_report(self) -> None:
        """Ask for a full status report at the next tick, whenever the last one was."""
        self._pushall_due = True
        self._last_pushall = None

    # events -------------------------------------------------------------------

    def handle(self, event: Event) -> None:
        if isinstance(event, Message):
            self._on_message(event)
        elif isinstance(event, Connected):
            self._on_connected()
        elif isinstance(event, Subscribed):
            self._on_subscribed(event)
        elif isinstance(event, Disconnected):
            self._on_disconnected(event)
        elif isinstance(event, ConnectFailed):
            self._on_connect_failed(event)

    def tick(self) -> None:
        now = self._clock()
        if self._probe.tick() == request_probe.ACTIVE:
            _LOGGER.info(
                "The printer accepted the request topic subscription; print jobs sent over LAN "
                "should show up in this log"
            )
            self._diag.event("request_topic", status=request_probe.ACTIVE)
            self._reporter.emit("request_topic", {"status": request_probe.ACTIVE})

        if self.connected and self._report_subscribed:
            self._maybe_pushall(now)
            self._maybe_get_version(now)

        if self._retry is not None:
            self._retry.tick(self._prev if self._baseline_logged else None)

        if self._last_prune is None or now - self._last_prune >= PRUNE_INTERVAL:
            self._last_prune = now
            self._diag.prune()

    # connection ---------------------------------------------------------------

    def _on_connected(self) -> None:
        self.connected = True
        self._connect_failures = 0
        self._report_subscribed = False
        self._reading_confirmed = False
        self._pushall_due = True
        _LOGGER.info("Connected to the printer")
        self._diag.event("connected")
        self._reporter.emit("connected", {})
        self._link.subscribe(self._cfg.report_topic)
        if self._retry is not None:
            self._retry.on_connect()
        if self.observer is not None:
            self.observer.on_connect()
            if self.observer.active:
                return  # the printer may drop the connection over the request topic
        if self._probe.should_subscribe:
            if self._link.subscribe(self._cfg.request_topic):
                self._probe.requested()
        else:
            _LOGGER.info(
                "Not reading the request topic (%s); print jobs come from the printer's answers",
                self._probe.reason or "rejected earlier",
            )
            self._reporter.emit("request_topic", {"status": request_probe.REJECTED})

    def _on_connect_failed(self, event: ConnectFailed) -> None:
        self.connected = False
        self._connect_failures += 1
        self._diag.event("connect_failed", reason=event.reason, attempt=self._connect_failures)
        if event.auth_error:
            _LOGGER.error(
                "The printer refused the login (%s). Check the access code; "
                "it changes when LAN mode or the printer is reset",
                event.reason,
            )
        elif self._connect_failures <= 3 or self._connect_failures % 10 == 0:
            _LOGGER.warning(
                "Cannot connect to the printer (%s), attempt %d; retrying with backoff up to 5 min",
                event.reason,
                self._connect_failures,
            )

    def _on_disconnected(self, event: Disconnected) -> None:
        was_connected = self.connected
        self.connected = False
        self._report_subscribed = False
        if was_connected:
            _LOGGER.warning("Disconnected from the printer (%s)", event.reason)
            self._diag.event("disconnected", reason=event.reason)
            self._reporter.emit("disconnected", {"reason": event.reason})
        if self.observer is not None:
            self.observer.on_disconnect()
        if self._probe.disconnected() == request_probe.REJECTED:
            self._log_request_topic_rejected()
        if self._retry is not None:
            self._retry.on_disconnect()

    def _on_subscribed(self, event: Subscribed) -> None:
        if event.topic == self._cfg.report_topic:
            if event.granted:
                self._report_subscribed = True
                _LOGGER.debug("Subscribed to the report topic")
                self._maybe_pushall(self._clock())
                self._maybe_get_version(self._clock())
            else:
                _LOGGER.error(
                    "The printer refused the report subscription (%s). Is the serial number right?",
                    event.reason,
                )
            self._diag.event(
                "subscribe", topic="report", granted=event.granted, reason=event.reason
            )
        elif event.topic == self._cfg.request_topic:
            self._diag.event(
                "subscribe", topic="request", granted=event.granted, reason=event.reason
            )
            if self._probe.subscribed(event.granted, event.reason) == request_probe.REJECTED:
                self._log_request_topic_rejected()
            elif event.granted and not self._probe.active:
                _LOGGER.info("Subscribed to the request topic, checking that the printer keeps it")

    def _log_request_topic_rejected(self) -> None:
        _LOGGER.warning(
            "The printer does not let the app read its request topic (%s). Print jobs are taken "
            "from the printer's answers instead",
            self._probe.reason,
        )
        self._diag.event("request_topic", status=request_probe.REJECTED, reason=self._probe.reason)
        self._reporter.emit("request_topic", {"status": request_probe.REJECTED})

    # requests we send (read-only) --------------------------------------------

    def _next_seq(self) -> str:
        return str(next(self._seq))

    def _maybe_pushall(self, now: float) -> None:
        missing = not self._baseline_logged
        if not (self._pushall_due or missing):
            return
        if self._last_pushall is not None:
            quick_retry = (
                self._pushall_pending and self._unanswered_pushalls < PUSHALL_UNANSWERED_MAX
            )
            wait = PUSHALL_UNANSWERED_RETRY if quick_retry else PUSHALL_MIN_INTERVAL
            if now - self._last_pushall < wait:
                return
        payload = {
            "pushing": {
                "sequence_id": self._next_seq(),
                "command": "pushall",
                "version": 1,
                "push_target": 1,
            }
        }
        if self._link.publish(payload):
            if self._pushall_pending:
                self._unanswered_pushalls += 1
            self._last_pushall = now
            self._pushall_due = False
            self._pushall_pending = True
            _LOGGER.debug("Requested a full status report (pushall)")

    def _maybe_get_version(self, now: float) -> None:
        if self._versions_logged or self._version_requests >= VERSION_MAX_REQUESTS:
            return
        last = self._last_version_request
        if last is not None and now - last < VERSION_RETRY_INTERVAL:
            return
        payload = {"info": {"sequence_id": self._next_seq(), "command": "get_version"}}
        if self._link.publish(payload):
            self._version_requests += 1
            self._last_version_request = now

    # messages -----------------------------------------------------------------

    def _on_message(self, event: Message) -> None:
        if event.own:
            return
        payload = event.payload
        topic = "report" if event.topic == self._cfg.report_topic else "request"
        self._diag.message(topic, payload)
        if not isinstance(payload, Mapping):
            _LOGGER.debug(
                "Ignoring a non-JSON message on the %s topic (%d bytes)", topic, event.size
            )
            return
        if topic == "report":
            self._on_report(payload)
        else:
            self._on_request(payload)

    def _on_report(self, payload: Mapping[str, Any]) -> None:
        if not self._reading_confirmed:
            self._reading_confirmed = True
            _LOGGER.info("Receiving status reports from the printer (reading works)")
            self._diag.event("reading_ok")

        section = payload.get("print")
        if isinstance(section, Mapping):
            command = section.get("command")
            if command == "push_status":
                self._on_push_status(section)
            elif isinstance(command, str):
                self._on_response(command, section)

        info = payload.get("info")
        if isinstance(info, Mapping) and info.get("command") == "get_version":
            self._on_versions(info)

        system = payload.get("system")
        if isinstance(system, Mapping) and isinstance(system.get("command"), str):
            self._on_response(system["command"], system)

        mc_print = payload.get("mc_print")
        if isinstance(mc_print, Mapping) and mc_print.get("command") == "push_info":
            self._on_printer_log(str(mc_print.get("param", "")))

    def _on_printer_log(self, line: str) -> None:
        """Log lines the printer pushes; the AMS ones help with feeding problems."""
        line = line.strip()
        # [AMS][TASK] lines carry temperature and humidity, which the BMCU fakes.
        if not line or "[AMS]" not in line or line.startswith("[AMS][TASK]"):
            _LOGGER.debug("Printer log: %s", line)
            return
        now = self._clock()
        self._log_times = [t for t in self._log_times if now - t < 60.0]
        last = self._log_seen.get(line)
        if last is not None and now - last < PRINTER_LOG_REPEAT_SECONDS:
            return
        if len(self._log_times) >= PRINTER_LOG_PER_MINUTE:
            return
        self._log_seen[line] = now
        if len(self._log_seen) > 200:
            self._log_seen = {k: v for k, v in self._log_seen.items() if now - v < 600.0}
        self._log_times.append(now)
        _LOGGER.info("Printer log: %s", line)
        self._diag.event("printer_log", line=line)

    def _on_push_status(self, section: Mapping[str, Any]) -> None:
        if self._pushall_pending and ("gcode_state" in section or len(section) >= 20):
            self._pushall_pending = False
            self._unanswered_pushalls = 0
        snap = self.state.merge(section)
        if self.observer is not None:
            self.observer.on_report(section)
        prev, self._prev = self._prev, snap
        if not self._baseline_logged:
            # P1 printers send only changed fields; wait for a report that
            # carries the printer state before describing it.
            if snap.gcode_state is not None:
                self._baseline_logged = True
                self._log_baseline(snap)
            return
        if prev is not None:
            self._compare(prev, snap)
        if self._retry is not None:
            self._retry.on_snapshot(snap)
        try:
            self.feed.on_report(self.state.data, snap, prev)
        except Exception:
            # The jam warning must never get in the way of the retry.
            _LOGGER.exception("Checking the AMS slots failed")

    def _log_baseline(self, snap: Snapshot) -> None:
        _LOGGER.info(
            "Printer state: %s, print_error %s, HMS %s",
            snap.gcode_state or "?",
            codes.format_print_error(snap.print_error) if snap.print_error else "none",
            ", ".join(codes.format_hms(c) for c in snap.hms) or "none",
        )
        self._diag.event(
            "baseline",
            gcode_state=snap.gcode_state,
            print_error=snap.print_error,
            hms=list(snap.hms),
            state=copy.deepcopy(self.state.data),
        )
        if codes.is_bmcu_start_error(snap.print_error, self._cfg.error_codes):
            self._on_bmcu_error(snap)

    def _compare(self, prev: Snapshot, snap: Snapshot) -> None:
        if snap.gcode_state != prev.gcode_state:
            job = f" ('{snap.subtask_name}')" if snap.subtask_name else ""
            if snap.gcode_state == "PREPARE" and snap.gcode_file:
                job += f", file {snap.gcode_file}"
            _LOGGER.info("Printer state %s -> %s%s", prev.gcode_state, snap.gcode_state, job)
            self._diag.event(
                "gcode_state", old=prev.gcode_state, new=snap.gcode_state, job=snap.subtask_name
            )
            if snap.gcode_state == "PREPARE":
                self._diag.capture("print preparing")

        if snap.print_error != prev.print_error:
            self._on_print_error_change(prev.print_error, snap)

        if snap.hms != prev.hms:
            self._on_hms_change(prev.hms, snap.hms)

        if (snap.subtask_id, snap.job_id) != (prev.subtask_id, prev.job_id):
            _LOGGER.debug("Job ids changed: subtask_id %s, job_id %s", snap.subtask_id, snap.job_id)

    def _on_print_error_change(self, old: int, snap: Snapshot) -> None:
        new = snap.print_error
        self._diag.event(
            "print_error",
            old=old,
            new=new,
            code=codes.format_print_error(new),
            description=codes.describe_print_error(new),
            gcode_state=snap.gcode_state,
            job=snap.subtask_name,
        )
        if new == 0:
            _LOGGER.info("Print error %s cleared", codes.format_print_error(old))
            return
        self._diag.capture(f"print_error {codes.format_print_error(new)}")
        if codes.is_bmcu_start_error(new, self._cfg.error_codes):
            self._on_bmcu_error(snap)
        elif new == codes.PRINT_ERROR_DEVICE_BUSY:
            _LOGGER.warning(
                "Print error %s: %s", codes.format_print_error(new), codes.describe_print_error(new)
            )
        else:
            _LOGGER.info(
                "Print error %s (%d): %s",
                codes.format_print_error(new),
                new,
                codes.describe_print_error(new),
            )

    def _on_bmcu_error(self, snap: Snapshot) -> None:
        self.bmcu_errors += 1
        code = snap.print_error
        _LOGGER.warning(
            "BMCU start error %s (print_error %d, AMS %s) for job '%s'",
            codes.format_print_error(code),
            code,
            codes.ams_index(code),
            snap.subtask_name or "?",
        )
        dispatch = self.last_dispatch
        age = None if dispatch is None else self._clock() - dispatch.seen_at
        recent = dispatch is not None and age is not None and age <= DISPATCH_RELEVANT_SECONDS
        _LOGGER.info("Diagnosis: request topic subscription %s", self._probe.status)
        if recent and dispatch is not None and age is not None:
            _LOGGER.info(
                "Diagnosis: print job seen %.0f s earlier (%s): %s",
                age,
                "printer's answer" if dispatch.source == SOURCE_ANSWER else "request topic",
                dispatch.summary(),
            )
            if dispatch.resendable and dispatch.ams_mapping is not None:
                _LOGGER.info("Diagnosis: this job could be resent automatically")
            else:
                _LOGGER.info(
                    "Diagnosis: this job could not be resent automatically (url scheme %s, "
                    "ams_mapping %s)",
                    dispatch.scheme,
                    "present" if dispatch.ams_mapping is not None else "missing",
                )
        else:
            _LOGGER.info(
                "Diagnosis: no print job was seen before this error; "
                "it could not be resent automatically"
            )
        self._diag.event(
            "bmcu_error",
            print_error=code,
            code=codes.format_print_error(code),
            ams=codes.ams_index(code),
            gcode_state=snap.gcode_state,
            job=snap.subtask_name,
            subtask_id=snap.subtask_id,
            job_id=snap.job_id,
            hms=list(snap.hms),
            request_topic=self._probe.status,
            dispatch_age_s=None if age is None else round(age, 1),
            dispatch=dispatch.body if recent and dispatch is not None else None,
        )
        self._reporter.emit(
            "error",
            {
                "code": codes.format_print_error(code),
                "print_error": code,
                "job": snap.subtask_name,
                "attempt": self._retry.attempts if self._retry is not None else 0,
            },
        )
        if self._retry is not None:
            self._retry.on_bmcu_error(snap)

    def _on_hms_change(self, old: tuple[str, ...], new: tuple[str, ...]) -> None:
        added = [c for c in new if c not in old]
        removed = [c for c in old if c not in new]
        self._diag.event("hms", added=added, removed=removed)
        for code in added:
            text = f"HMS {codes.format_hms(code)}: {codes.describe_hms(code)}"
            if code == codes.HMS_MQTT_VERIFY_FAILED:
                _LOGGER.warning("%s. Developer mode looks off; commands would be ignored", text)
            elif code in self._cfg.suppress_hms_codes:
                _LOGGER.info("%s (expected with a BMCU)", text)
            else:
                _LOGGER.info("%s; AMS state: %s", text, self._ams_context())
                self._diag.capture(f"HMS {codes.format_hms(code)}")
        for code in removed:
            _LOGGER.debug("HMS %s cleared", codes.format_hms(code))
        if self._retry is not None and added:
            self._retry.on_hms(added)

    def _ams_context(self) -> str:
        """Slot and AMS status fields, to make sense of feeding problems later."""
        data = self.state.data
        raw_ams = data.get("ams")
        ams: Mapping[str, Any] = raw_ams if isinstance(raw_ams, Mapping) else {}
        fields = {
            "tray_now": ams.get("tray_now"),
            "tray_tar": ams.get("tray_tar"),
            "tray_pre": ams.get("tray_pre"),
            "ams_status": data.get("ams_status"),
            "gcode_state": data.get("gcode_state"),
            "layer": data.get("layer_num"),
        }
        return (
            ", ".join(f"{key} {value}" for key, value in fields.items() if value is not None) or "-"
        )

    def _on_response(self, command: str, body: Mapping[str, Any]) -> None:
        if self.observer is not None and command == "gcode_line":
            self.observer.on_answer(body)
        if command not in NOTABLE_COMMANDS:
            _LOGGER.debug("Printer answered %s", command)
            return
        _LOGGER.info(
            "Printer answered %s: result %s, reason %s",
            command,
            body.get("result", "-"),
            body.get("reason", "-"),
        )
        self._diag.event("response", command=command, body=dict(body))
        if command == "project_file":
            self._diag.capture("printer answered project_file")
            sequence_id = body.get("sequence_id")
            if self._retry is not None and self._retry.is_own(
                None if sequence_id is None else str(sequence_id)
            ):
                self._retry.on_own_answer(body)
                return
            if str(body.get("result", "")).lower() == "success":
                self._on_dispatch(body, SOURCE_ANSWER)

    def _on_versions(self, info: Mapping[str, Any]) -> None:
        modules = info.get("module")
        if not isinstance(modules, list):
            return
        self._versions_logged = True
        parts: list[str] = []
        for module in modules:
            if not isinstance(module, Mapping):
                continue
            hw = module.get("hw_ver")
            part = f"{module.get('name', '?')} {module.get('sw_ver', '?')}"
            parts.append(f"{part} ({hw})" if hw else part)
        text = "; ".join(parts) or "none reported"
        if text == self._versions_text:
            return  # another client asked; nothing new
        self._versions_text = text
        _LOGGER.info("Firmware versions: %s", text)
        self._diag.event("versions", modules=modules)

    def _on_request(self, payload: Mapping[str, Any]) -> None:
        for section, body in payload.items():
            if not isinstance(body, Mapping):
                continue
            command = body.get("command")
            if not isinstance(command, str):
                continue
            if section == "print" and command == "project_file":
                self._on_dispatch(body, SOURCE_REQUEST)
            elif command in NOTABLE_COMMANDS:
                _LOGGER.info("Another client sent %s.%s to the printer", section, command)
                self._diag.event("foreign_command", section=section, body=dict(body))
            else:
                _LOGGER.debug("Another client sent %s.%s", section, command)

    def _on_dispatch(self, body: Mapping[str, Any], source: str) -> None:
        dispatch = Dispatch(body=copy.deepcopy(dict(body)), seen_at=self._clock(), source=source)
        previous = self.last_dispatch
        if previous is None or not dispatch.is_same_command(previous):
            self.last_dispatch = dispatch
            how = "printer answered" if source == SOURCE_ANSWER else "seen on the request topic"
            _LOGGER.info("Print job sent to the printer (%s): %s", how, dispatch.summary())
            if source == SOURCE_ANSWER:
                _LOGGER.info(
                    "The project_file answer contains %s",
                    ", ".join(sorted(str(key) for key in body)),
                )
            self._diag.event(
                "dispatch", source=source, body=dispatch.body, url_scheme=dispatch.scheme
            )
            self._diag.capture("print job sent")
            self._reporter.emit("dispatch", {"job": dispatch.name, "source": source})
        if self.observer is not None:
            self.observer.on_dispatch()
        if self._retry is not None:
            self._retry.on_dispatch(dispatch)
