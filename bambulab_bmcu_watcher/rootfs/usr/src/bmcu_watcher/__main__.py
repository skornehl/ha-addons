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
from .store import Store
from .watcher import Watcher

_LOGGER = logging.getLogger("bmcu_watcher")
_LOG_FORMAT = "[%(asctime)s] %(levelname)s: %(message)s"
_DATE_FORMAT = "%H:%M:%S"
TICK_SECONDS = 1.0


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
        "config ok (version %s, printer %s, serial %s, mode observe)",
        __version__,
        cfg.printer_host,
        mask_serial(cfg.printer_serial),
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
    watcher = Watcher(cfg, client, diagnostics, RequestTopicProbe(Store()))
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
