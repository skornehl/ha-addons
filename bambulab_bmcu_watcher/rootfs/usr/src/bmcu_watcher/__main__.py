"""Entry point: python3 -m bmcu_watcher."""

from __future__ import annotations

import logging
import queue
import signal
import sys
import threading
from types import FrameType

from . import __version__, config
from .diagnostics import Diagnostics
from .printer_mqtt import Event, PrinterClient
from .redact import RedactingFormatter, Redactor, mask_serial
from .request_probe import RequestTopicProbe
from .retry import RetryEngine, RetrySettings
from .store import Store
from .watcher import Watcher

_LOGGER = logging.getLogger("bmcu_watcher")
_LOG_FORMAT = "[%(asctime)s] %(levelname)s: %(message)s"
_DATE_FORMAT = "%H:%M:%S"
TICK_SECONDS = 0.5


def setup_logging(redactor: Redactor, level: str = "info") -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(RedactingFormatter(redactor, _LOG_FORMAT, _DATE_FORMAT))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level.upper())
    # paho is chatty at debug level and logs nothing we need otherwise.
    logging.getLogger("paho").setLevel(logging.WARNING)


def main() -> int:
    setup_logging(Redactor())
    try:
        cfg = config.load()
    except config.ConfigError as err:
        _LOGGER.error("Invalid configuration: %s", err)
        return 1

    redactor = Redactor([cfg.access_code], [cfg.printer_serial])
    setup_logging(redactor, cfg.log_level)
    _LOGGER.info(
        "config ok (version %s, printer %s, serial %s, mode %s)",
        __version__,
        cfg.printer_host,
        mask_serial(cfg.printer_serial),
        cfg.mode,
    )

    events: queue.Queue[Event | None] = queue.Queue()
    stop = threading.Event()

    def _on_signal(signum: int, _frame: FrameType | None) -> None:
        _LOGGER.info("Received %s, stopping", signal.Signals(signum).name)
        stop.set()
        events.put(None)

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    diagnostics = Diagnostics(redactor)
    diagnostics.event("start", version=__version__, host=cfg.printer_host)
    client = PrinterClient(cfg, events)
    retry = None
    if cfg.mode == "retry":
        retry = RetryEngine(
            RetrySettings(
                max_retries=cfg.max_retries,
                countdown_seconds=cfg.retry_countdown_seconds,
                ready_timeout_seconds=cfg.ready_timeout_seconds,
            ),
            client,
            diagnostics,
        )
        _LOGGER.info(
            "Retry mode: BMCU start errors are acknowledged and the job is sent again "
            "(up to %d times); this needs developer mode on the printer",
            cfg.max_retries,
        )
    watcher = Watcher(cfg, client, diagnostics, RequestTopicProbe(Store()), retry=retry)
    client.start()
    try:
        while not stop.is_set():
            try:
                event = events.get(timeout=TICK_SECONDS)
            except queue.Empty:
                event = None
            try:
                if event is not None:
                    watcher.handle(event)
                watcher.tick()
            except Exception:
                _LOGGER.exception("Unexpected error while handling %s", type(event).__name__)
    finally:
        client.stop()
        diagnostics.event("stop")
    return 0


if __name__ == "__main__":
    sys.exit(main())
