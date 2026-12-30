"""Entry point: python3 -m bmcu_watcher."""

from __future__ import annotations

import logging
import queue
import shutil
import signal
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from types import FrameType
from typing import Any

from . import __version__, config, web
from .cloud_service import CloudPresets, CloudResult, CloudWorker
from .controls import Controls
from .diagnostics import Diagnostics
from .events import EntityCommand, ModeCommand, TeeReporter
from .filament import Filament
from .ha_bridge import MODES, HaBridge, HaMqtt
from .load_retry import LoadRetry
from .preset_ui import PresetUi
from .presets import Catalog
from .print_weights import PrintWeights, WeightsResult
from .printer_mqtt import Message, PrinterClient
from .redact import RedactingFormatter, Redactor, mask_serial
from .request_probe import RequestTopicProbe
from .retry import Phase, RetryEngine, RetrySettings
from .slot_stats import SlotStats
from .state import READY_STATES
from .store import Store
from .supervisor import BackgroundCaller, SupervisorApi
from .trays import read_trays
from .watcher import Watcher

_LOGGER = logging.getLogger("bmcu_watcher")
_LOG_FORMAT = "[%(asctime)s] %(levelname)s: %(message)s"
_DATE_FORMAT = "%H:%M:%S"
TICK_SECONDS = 0.5
PUBLIC_DIR = Path("/config")  # the app's own folder under /addon_configs
PRIVATE_DIAGNOSTICS = Path("/data/diagnostics")
MODE_KEY = "mode"


def setup_logging(redactor: Redactor, level: str = "info") -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(RedactingFormatter(redactor, _LOG_FORMAT, _DATE_FORMAT))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level.upper())
    # paho is chatty at debug level and logs nothing we need otherwise.
    logging.getLogger("paho").setLevel(logging.WARNING)


def diagnostics_directory(public: Path = PUBLIC_DIR, private: Path = PRIVATE_DIAGNOSTICS) -> Path:
    """Use the app's public config folder when it is mapped; move old files there."""
    if not public.is_dir():
        return private
    target = public / "diagnostics"
    if private.is_dir():
        try:
            target.mkdir(parents=True, exist_ok=True)
            for path in private.glob("*.jsonl"):
                if not (target / path.name).exists():
                    shutil.move(str(path), target / path.name)
        except OSError as err:
            _LOGGER.warning("Could not move old diagnostics: %s", err)
    return target


def resolve_mode(cfg: config.Config, store: Store) -> str:
    """The mode set in Home Assistant wins until the option itself changes.

    A changed option resets the stored choice, so switching the option back
    later never brings an old select value back.
    """
    saved = store.get(MODE_KEY) or {}
    if saved.get("option") == cfg.mode and saved.get("value") in MODES:
        return str(saved["value"])
    if saved:
        store.set(MODE_KEY, {"value": cfg.mode, "option": cfg.mode})
    return cfg.mode


def main() -> int:  # noqa: PLR0915 - wiring
    setup_logging(Redactor())
    try:
        cfg = config.load()
    except config.ConfigError as err:
        _LOGGER.error("Invalid configuration: %s", err)
        return 1

    redactor = Redactor(
        [cfg.access_code, cfg.bambu_email or "", cfg.bambu_password or ""], [cfg.printer_serial]
    )
    setup_logging(redactor, cfg.log_level)
    store = Store()
    mode = resolve_mode(cfg, store)
    _LOGGER.info(
        "config ok (version %s, printer %s, serial %s, mode %s)",
        __version__,
        cfg.printer_host,
        mask_serial(cfg.printer_serial),
        mode,
    )
    if mode != cfg.mode:
        _LOGGER.info("Mode %s was chosen in Home Assistant (the option says %s)", mode, cfg.mode)

    events: queue.Queue[Any] = queue.Queue()
    stop = threading.Event()

    def _on_signal(signum: int, _frame: FrameType | None) -> None:
        _LOGGER.info("Received %s, stopping", signal.Signals(signum).name)
        stop.set()
        events.put(None)

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    diagnostics = Diagnostics(redactor, diagnostics_directory())
    diagnostics.event("start", version=__version__, host=cfg.printer_host, mode=mode)

    api = SupervisorApi()
    caller: BackgroundCaller | None = None
    if api.available:
        caller = BackgroundCaller()
        caller.start()
    bridge = HaBridge(
        cfg.printer_serial,
        mode,
        store,
        core=api if api.available else None,
        caller=caller,
        notify_service=cfg.notify_service,
    )
    ha_mqtt: HaMqtt | None = None
    if cfg.ha_mqtt_discovery and api.available:
        service = api.mqtt_service()
        if service is not None:
            redactor.add_secret(service.password)
            ha_mqtt = HaMqtt(service, bridge, events)
            bridge.attach(ha_mqtt)
            ha_mqtt.start()

    client = PrinterClient(cfg, events)
    retry = RetryEngine(
        RetrySettings(
            max_retries=cfg.max_retries,
            countdown_seconds=cfg.retry_countdown_seconds,
            ready_timeout_seconds=cfg.ready_timeout_seconds,
        ),
        client,
        diagnostics,
        reporter=bridge,
        enabled=mode == "retry",
    )
    watcher = Watcher(cfg, client, diagnostics, RequestTopicProbe(store), retry=retry)
    stats = SlotStats(bridge.base, store, watcher)

    def command_blocker() -> str | None:
        if not watcher.connected:
            return "the printer is not connected"
        if retry.developer_mode_required:
            return "developer mode is off on the printer"
        if retry.phase is not Phase.IDLE:
            return "a retry is in progress"
        return None

    cloud_worker: CloudWorker | None = None
    cloud: CloudPresets | None = None
    request_weights: Callable[[], None] | None = None
    if caller is not None:
        print_weights, weights_caller = PrintWeights(api, cfg.printer_serial), caller

        def request_weights() -> None:
            weights_caller.submit("print weights", lambda: events.put(print_weights.read()))

    filament = Filament(
        bridge.base,
        store,
        watcher,
        client,
        catalog=lambda: cloud.catalog if cloud is not None else Catalog(),
        cloud=lambda: cloud,
        write_blocker=command_blocker,
        on_sent=retry.command_sent,
        request_weights=request_weights,
        reporter=bridge,
        update_on_read=cfg.update_spools_on_refresh,
    )
    watcher.set_reporter(TeeReporter(bridge, stats, filament))

    load_retry = LoadRetry(
        client,
        diagnostics,
        can_send=command_blocker,
        on_sent=retry.command_sent,
        reporter=bridge,
    )

    def apply_mode(new_mode: str) -> None:
        if new_mode == retry_mode():
            bridge.emit("mode", {"mode": new_mode})
            return
        retry.set_enabled(new_mode == "retry")
        store.set(MODE_KEY, {"value": new_mode, "option": cfg.mode})
        bridge.emit("mode", {"mode": new_mode})
        diagnostics.event("mode", mode=new_mode)
        if new_mode == "retry":
            _log_retry_on(retry.max_retries)
        else:
            _LOGGER.info("Mode observe: the app only watches")

    def retry_mode() -> str:
        return "retry" if retry.enabled else "observe"

    def write_blocker() -> str | None:
        snap = watcher.last_snapshot
        if not watcher.connected:
            return "the printer is not connected"
        if retry.developer_mode_required:
            return "developer mode is off on the printer"
        if retry.phase is not Phase.IDLE:
            return "a retry is in progress"
        if snap is None:
            return "the printer state is not known yet"
        if snap.gcode_state not in READY_STATES:
            return f"the printer is {snap.gcode_state or 'busy'}"
        return None

    ui: PresetUi | None = None
    controls: Controls | None = None
    if ha_mqtt is not None:
        controls = Controls(
            bridge.base,
            retry,
            load_retry,
            watcher,
            link=client,
            store=store,
            options={
                "max_retries": cfg.max_retries,
                "retry_countdown": cfg.retry_countdown_seconds,
            },
            publish=lambda discovery: bridge.refresh(discovery=discovery),
        )
        bridge.add_provider(controls)
        bridge.add_provider(stats)
        stats.publish = bridge.refresh
        bridge.add_provider(filament)
        filament.publish = bridge.refresh
        cloud_worker = CloudWorker(events)
        cloud = CloudPresets(
            cfg.bambu_email,
            cfg.bambu_password,
            store,
            submit=cloud_worker.submit,
            reporter=bridge,
            on_secret=redactor.add_secret,
        )
        ui = PresetUi(
            bridge.base,
            cloud,
            client,
            trays=lambda: read_trays(watcher.state.data),
            write_blocker=write_blocker,
            publish=bridge.refresh,
            printer_data=watcher.printer_data,
            request_blocker=command_blocker,
            store=store,
        )
        cloud.on_change = ui.on_catalog_changed
        bridge.add_provider(ui)
        bridge.refresh(discovery=True)
        cloud_worker.start()
        cloud.start()
    elif cfg.bambu_email:
        _LOGGER.info("Bambu Cloud presets need the Home Assistant MQTT broker; not logging in")
    if mode == "retry":
        _log_retry_on(retry.max_retries)

    page = web.start(events) if api.available else None
    client.start()
    try:
        while not stop.is_set():
            try:
                event = events.get(timeout=TICK_SECONDS)
            except queue.Empty:
                event = None
            try:
                if isinstance(event, ModeCommand):
                    apply_mode(event.mode)
                elif isinstance(event, EntityCommand):
                    handled = filament.handle(event.key, event.value) or (
                        controls is not None and controls.handle(event.key, event.value)
                    )
                    if not handled and (ui is None or not ui.handle(event.key, event.value)):
                        _LOGGER.debug("Ignoring a command for %s", event.key)
                elif isinstance(event, CloudResult):
                    if cloud is not None:
                        cloud.on_result(event)
                elif isinstance(event, WeightsResult):
                    filament.on_weights(event)
                elif isinstance(event, web.WebCall):
                    event.run(filament)
                elif event is not None:
                    watcher.handle(event)
                    if ui is not None and isinstance(event, Message):
                        if isinstance(event.payload, dict) and not event.own:
                            ui.on_message(event.payload)
                        ui.on_printer_update()
                watcher.tick()
                load_retry.tick(watcher.last_snapshot)
                stats.tick()
                filament.tick()
                if controls is not None:
                    controls.refresh()
                if cloud is not None:
                    cloud.tick()
            except Exception:
                _LOGGER.exception("Unexpected error while handling %s", type(event).__name__)
    finally:
        client.stop()
        if page is not None:
            page.stop()
        if ha_mqtt is not None:
            ha_mqtt.stop()
        if caller is not None:
            caller.stop()
        if cloud_worker is not None:
            cloud_worker.stop()
        diagnostics.event("stop")
    return 0


def _log_retry_on(max_retries: int) -> None:
    _LOGGER.info(
        "Retry mode: BMCU start errors are acknowledged and the job is sent again "
        "(up to %d times); this needs developer mode on the printer",
        max_retries,
    )


if __name__ == "__main__":
    sys.exit(main())
