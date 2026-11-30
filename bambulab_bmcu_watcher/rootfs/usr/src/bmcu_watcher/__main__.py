"""Entry point: python3 -m bmcu_watcher."""

from __future__ import annotations

import logging
import signal
import sys
import threading
from types import FrameType

from . import __version__, config
from .redact import RedactingFormatter, Redactor, mask_serial

_LOGGER = logging.getLogger("bmcu_watcher")
_LOG_FORMAT = "[%(asctime)s] %(levelname)s: %(message)s"
_DATE_FORMAT = "%H:%M:%S"


def setup_logging(redactor: Redactor, level: str = "info") -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(RedactingFormatter(redactor, _LOG_FORMAT, _DATE_FORMAT))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level.upper())


def main() -> int:
    setup_logging(Redactor())
    try:
        cfg = config.load()
    except config.ConfigError as err:
        _LOGGER.error("Invalid configuration: %s", err)
        return 1

    setup_logging(Redactor([cfg.access_code], [cfg.printer_serial]), cfg.log_level)
    _LOGGER.info(
        "config ok (version %s, printer %s, serial %s)",
        __version__,
        cfg.printer_host,
        mask_serial(cfg.printer_serial),
    )

    stop = threading.Event()

    def _on_signal(signum: int, _frame: FrameType | None) -> None:
        _LOGGER.info("Received %s, stopping", signal.Signals(signum).name)
        stop.set()

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)
    stop.wait()
    return 0


if __name__ == "__main__":
    sys.exit(main())
