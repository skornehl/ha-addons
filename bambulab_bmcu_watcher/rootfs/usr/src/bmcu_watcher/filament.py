"""Filament library in use: which spool sits in which slot and what is left.

Takes the grams of every print off the assigned spools (usage.py), empties a
spool when its slot runs out, warns when a spool will not last and writes a
spool's filament and colour to its slot. Everything runs in the main thread.
"""

from __future__ import annotations

import itertools
import json
import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import asdict
from typing import Any, Protocol

from .cloud_service import CloudPresets
from .events import NullReporter, Reporter
from .presets import Catalog
from .print_weights import WeightsResult
from .printer_mqtt import Link
from .spools import LibraryError, Spool, SpoolLibrary, clean_grams
from .state import FLAG_AMS_BACKUP, READY_STATES, Snapshot, flag, home_flag
from .store import Store
from .trays import AMS_ID, SLOTS, Tray, active_slot, read_trays
from .usage import Ledger

_LOGGER = logging.getLogger(__name__)

STATE_KEY = "filament"
NONE = "none"
SEQUENCE_IDS = range(80_000, 90_000)
DEFAULT_COLOR = "000000FF"
DEFAULT_PURGE_GRAMS = 1.0
HISTORY = 30
WEIGHTS_SECONDS = 60.0
# The integration still shows the last print's weight until it has loaded the new file.
WEIGHTS_SETTLE_SECONDS = 150.0
# A slot that was empty this long while nothing printed may hold another spool now.
EMPTY_SECONDS = 20.0
# The button on the page must not be a way to flood the Bambu Cloud.
PROFILES_SECONDS = 60.0

Entity = tuple[str, str, dict[str, Any]]


class PrinterView(Protocol):
    @property
    def last_snapshot(self) -> Snapshot | None: ...

    def printer_data(self) -> dict[str, Any]: ...


class Filament:
    def __init__(
        self,
        base: str,
        store: Store,
        printer: PrinterView,
        link: Link,
        *,
        catalog: Callable[[], Catalog] = Catalog,
        cloud: Callable[[], CloudPresets | None] = lambda: None,
        write_blocker: Callable[[], str | None] = lambda: None,
        on_sent: Callable[[], None] = lambda: None,
        request_weights: Callable[[], None] | None = None,
        reporter: Reporter | None = None,
        update_on_read: bool = False,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        self._base = base
        self._store = store
        self._printer = printer
        self._link = link
        self._catalog = catalog
        self._cloud = cloud
        self._write_blocker = write_blocker
        self._on_sent = on_sent
        self._request_weights = request_weights
        self._reporter: Reporter = reporter or NullReporter()
        self._clock = clock
        self._wall = wall_clock
        self.publish: Callable[[bool], None] = lambda _discovery: None
        self._seq = itertools.cycle(SEQUENCE_IDS)
        self.library = SpoolLibrary(store, wall_clock=wall_clock)

        saved = store.get(STATE_KEY)
        saved = saved if isinstance(saved, Mapping) else {}
        slots = saved.get("slots")
        slots = slots if isinstance(slots, list) and len(slots) == SLOTS else [None] * SLOTS
        self.slots: list[str | None] = [s if self.library.get(s) else None for s in slots]
        confirm = saved.get("confirm")
        self.confirm: list[bool] = (
            [bool(c) for c in confirm]
            if isinstance(confirm, list) and len(confirm) == SLOTS
            else [False] * SLOTS
        )
        purge = saved.get("purge")
        self.purge = float(purge) if isinstance(purge, (int, float)) else DEFAULT_PURGE_GRAMS
        self.history: list[dict[str, Any]] = [
            dict(h) for h in saved.get("history") or [] if isinstance(h, Mapping)
        ][:HISTORY]
        self.ledger = Ledger.from_json(saved.get("ledger"))
        self.weights = _weights(saved.get("weights"))

        self.weight_entity: str | None = None
        self.last_write = ""
        self._was_ready = False
        self._job_since = clock()
        self._weights_due = 0.0
        self._short_told: set[int] = set()
        self._empty_since: dict[int, float] = {}
        self._view: tuple[Any, ...] = ()
        self._labels: tuple[str, ...] = ()
        self._update_on_read = update_on_read  # every read updates the spools, not only the page
        self._reads_seen = 0
        self._profiles_asked: float | None = None
        self._old_catalog: Catalog | None = None  # set while an update from the page runs
        self._renewed: list[str] = []  # spools the last update changed
        self._renewed_from: Catalog | None = None  # the presets that update brought

    # Reporter: a slot ran out ----------------------------------------------------------

    def emit(self, kind: str, data: Mapping[str, Any]) -> None:
        if kind != "runout" or data.get("ams") != "A":
            return
        slot = data.get("slot")
        if not isinstance(slot, int) or not 1 <= slot <= SLOTS:
            return
        if data.get("slot_reports_spool"):
            return  # more likely a jam than an empty spool
        self._ran_out(slot - 1)

    def _ran_out(self, index: int) -> None:
        if self.ledger is not None:
            self.ledger.runout = index
        spool = self.library.get(self.slots[index])
        if spool is not None:
            estimate = self.remaining(spool)
            used = self._used().get(spool.id, 0.0)
            self.library.ran_out(spool.id, estimate)
            if self.ledger is not None:
                self.ledger.forget(spool.id)
            self.slots[index] = None
            self.confirm[index] = False
            _LOGGER.info(
                "Spool %s in slot %d is empty; the estimate still said %.0f g",
                spool.label,
                index + 1,
                estimate,
            )
            self._remember(
                "ran_out", {spool.id: used}, slot=index + 1, left_at_runout=round(estimate, 1)
            )
        self._save()

    # main loop -------------------------------------------------------------------------

    def on_weights(self, result: WeightsResult) -> None:
        if result.entity_id != self.weight_entity:
            self.weight_entity = result.entity_id
            _LOGGER.info("Print weights come from %s", result.entity_id or "nowhere yet")
        if self.ledger is not None and result.weights is not None:
            if result.weights != self.weights:
                self.weights = result.weights
                self._save()
            self._check_short()

    def tick(self) -> None:
        now = self._clock()
        snap = self._printer.last_snapshot
        if snap is not None and snap.gcode_state is not None:
            data = self._printer.printer_data()
            self._follow_job(snap, data, now)
            self._follow_slots(snap, data, now)
            if (
                self.ledger is not None
                and self._request_weights is not None
                and now >= self._weights_due
            ):
                self._weights_due = now + WEIGHTS_SECONDS
                self._request_weights()
        self._follow_profiles()
        self.refresh()

    def _follow_job(self, snap: Snapshot, data: Mapping[str, Any], now: float) -> None:
        percent = _percent(data)
        state = snap.gcode_state
        ledger = self.ledger
        if ledger is not None:
            if state in READY_STATES:
                self._end(finished=state == "FINISH" and snap.subtask_name == ledger.job)
                ledger = None
            elif snap.subtask_name != ledger.job or ledger.restarted(percent):
                self._end(finished=False)
                ledger = None
                self._was_ready = True  # the start of the new print cannot be long ago
        if state in READY_STATES:
            self._was_ready = True
            return
        if ledger is None and snap.busy:
            ledger = Ledger(snap.subtask_name, percent=percent, fresh=self._was_ready)
            self.ledger = ledger
            self.weights = None
            self._job_since = now
            self._weights_due = now
            self._short_told.clear()
            self._save()
        self._was_ready = False
        if ledger is None or state != "RUNNING":
            return
        ledger.active(active_slot(data), self.weights)
        if ledger.advance(percent, self._spool_of):
            self._save()
            self._check_short()

    def _end(self, finished: bool) -> None:
        ledger = self.ledger
        if ledger is None:
            return
        if finished:
            ledger.finish(self._spool_of)
        if ledger.started:
            used = self._used()
            for spool_id, grams in used.items():
                self.library.use(spool_id, grams)
            if self.weights is None:
                _LOGGER.warning(
                    "The weight of '%s' is unknown, so nothing was taken off the spools",
                    ledger.job or "?",
                )
            elif used:
                _LOGGER.info(
                    "'%s' used %s",
                    ledger.job or "?",
                    ", ".join(f"{g:.0f} g of {self._name(s)}" for s, g in used.items()),
                )
            self._remember("finished" if finished else "stopped", used)
        self.ledger = None
        self.weights = None
        self._save()

    def _follow_slots(self, snap: Snapshot, data: Mapping[str, Any], now: float) -> None:
        """Ask again which spool it is when a slot was empty for a while."""
        for tray in read_trays(data):
            index = tray.index
            if snap.busy or not tray.empty:
                self._empty_since.pop(index, None)
                continue
            since = self._empty_since.setdefault(index, now)
            if self.slots[index] and not self.confirm[index] and now - since >= EMPTY_SECONDS:
                self.confirm[index] = True
                self._save()

    # estimates ---------------------------------------------------------------------------

    def _spool_of(self, slot: int) -> str | None:
        return self.slots[slot]

    def _name(self, spool_id: str) -> str:
        spool = self.library.get(spool_id)
        return spool.label if spool is not None else f"#{spool_id}"

    def _used(self) -> dict[str, float]:
        return {} if self.ledger is None else self.ledger.used(self.weights, self.purge)

    def remaining(self, spool: Spool) -> float:
        """Estimated grams on the spool, including what the running print took."""
        return max(0.0, spool.remaining - self._used().get(spool.id, 0.0))

    def needs(self, index: int) -> float | None:
        """Grams the running print still needs from this slot."""
        return None if self.ledger is None else self.ledger.needs(index, self.weights)

    def backups(self, index: int) -> list[int]:
        """Slots the printer would continue with when this one runs out."""
        data = self._printer.printer_data()
        flags = home_flag(data)
        if flags is None or not flag(flags, FLAG_AMS_BACKUP):
            return []
        trays = {t.index: t for t in read_trays(data)}
        groups = data.get("filam_bak")
        if isinstance(groups, list):
            # The printer's own list: one bit field per group of equal filaments.
            partners = {
                other
                for group in groups
                if isinstance(group, int) and group >> index & 1
                for other in range(SLOTS)
                if group >> other & 1
            }
        else:
            tray = trays.get(index)
            partners = {
                t.index
                for t in trays.values()
                if tray is not None and tray.filament_id and _same_filament(t, tray)
            }
        return sorted(p for p in partners if p != index and p in trays and not trays[p].empty)

    def _check_short(self) -> None:
        if self.ledger is None or self.ledger.last is None or self.ledger.stale is not None:
            return
        if self._clock() - self._job_since < WEIGHTS_SETTLE_SECONDS:
            return
        for index in range(SLOTS):
            spool = self.library.get(self.slots[index])
            needed = self.needs(index)
            if index in self._short_told or spool is None or not needed:
                continue
            left = self.remaining(spool)
            if needed <= left:
                continue
            self._short_told.add(index)
            backups = self.backups(index)
            _LOGGER.warning(
                "Slot %d (%s) probably runs out: about %.0f g left, %.0f g needed; %s",
                index + 1,
                spool.label,
                left,
                needed,
                f"slot {backups[0] + 1} takes over" if backups else "no slot takes over",
            )
            self._reporter.emit(
                "filament_short",
                {
                    "slot": index + 1,
                    "spool": spool.name,
                    "left_g": round(left),
                    "needed_g": round(needed),
                    "backup_slot": backups[0] + 1 if backups else None,
                    "job": self.ledger.job,
                },
            )

    # changes from the page and Home Assistant ----------------------------------------------

    def handle(self, key: str, value: str) -> bool:
        """A command for one of the slot selects; False when the key is not ours."""
        for index in range(SLOTS):
            if key != f"slot_{index + 1}_spool":
                continue
            spool = self.library.by_label(value)
            if value == NONE:
                self.assign(index, None)
            elif spool is not None:
                self.assign(index, spool.id)
            self.refresh(force=True)
            return True
        return False

    def assign(self, index: int, spool_id: str | None, write: bool = True) -> str:
        """Put a spool into a slot; the answer says what happened at the printer."""
        if not 0 <= index < SLOTS:
            raise LibraryError("there is no such slot")
        spool = self.library.get(spool_id)
        if spool_id and spool is None:
            raise LibraryError("this spool does not exist")
        for other in range(SLOTS):
            if spool is not None and other != index and self.slots[other] == spool.id:
                self.slots[other] = None
                self.confirm[other] = False
        self.slots[index] = spool.id if spool is not None else None
        self.confirm[index] = False
        self._empty_since.pop(index, None)
        self._short_told.discard(index)
        self._save()
        self.last_write = self._write(index, spool) if spool is not None and write else ""
        return self.last_write

    def _write(self, index: int, spool: Spool) -> str:
        """Write the spool's filament and colour to the slot when they differ."""
        number = index + 1
        data = self._printer.printer_data()
        tray = next((t for t in read_trays(data) if t.index == index), None)
        if not spool.filament_id or not spool.type:
            return "not written: the spool has no filament preset"
        if tray is None:
            return f"not written: the printer does not report slot {number}"
        color = spool.color or tray.color or DEFAULT_COLOR
        if (tray.filament_id, tray.color.upper(), tray.type) == (
            spool.filament_id,
            color,
            spool.type,
        ) and _same_temperatures(spool, tray):
            return "already set at the printer"
        reason = self._write_blocker() or self._slot_in_use(index, data)
        if reason is not None:
            _LOGGER.warning("Filament not written to slot %d: %s", number, reason)
            return f"not written: {reason}"
        same = tray.filament_id == spool.filament_id
        payload = {
            "print": {
                "sequence_id": str(next(self._seq)),
                "command": "ams_filament_setting",
                "ams_id": AMS_ID,
                "tray_id": index,
                "tray_info_idx": spool.filament_id,
                "tray_color": color,
                "nozzle_temp_min": spool.temp_min or (tray.temp_min if same else None) or 0,
                "nozzle_temp_max": spool.temp_max or (tray.temp_max if same else None) or 0,
                "tray_type": spool.type,
            }
        }
        if not payload["print"]["nozzle_temp_min"] or not payload["print"]["nozzle_temp_max"]:
            return "not written: the spool has no nozzle temperatures"
        if not self._link.publish(payload):
            return "not written: could not send to the printer"
        self._on_sent()
        _LOGGER.info("Wrote %s (%s, #%s) to slot %d", spool.label, spool.type, color[:6], number)
        return "written to the printer"

    def _slot_in_use(self, index: int, data: Mapping[str, Any]) -> str | None:
        """While printing only slots the printer does not feed from may change."""
        snap = self._printer.last_snapshot
        if snap is None:
            return "the printer state is not known yet"
        if not snap.busy:
            return None
        if snap.gcode_state not in ("RUNNING", "PAUSE"):
            return f"the printer is {snap.gcode_state or 'busy'}"
        ams = data.get("ams")
        ams = ams if isinstance(ams, Mapping) else {}
        targets = {str(ams.get(k)) for k in ("tray_now", "tray_tar", "tray_pre")}
        if str(index) in targets or (self.needs(index) or 0) > 0:
            return "the running print uses this slot"
        return None

    def add_spool(self, values: Mapping[str, Any]) -> Spool:
        return self.library.add(values)

    def update_spool(self, spool_id: str, values: Mapping[str, Any]) -> Spool:
        """Change a spool. ``remaining`` is what is on it now, also during a print."""
        if "remaining" in values and self.ledger is not None:
            left = clean_grams(values["remaining"], "remaining")
            spool = self.library.update(spool_id, {**values, "remaining": left})
            self.ledger.forget(spool_id)
            self._short_told.difference_update(i for i in range(SLOTS) if self.slots[i] == spool_id)
            self._save()
            return spool
        return self.library.update(spool_id, values)

    def remove_spool(self, spool_id: str) -> None:
        for index in range(SLOTS):
            if self.slots[index] == spool_id:
                self.slots[index] = None
                self.confirm[index] = False
        self.library.remove(spool_id)
        self._save()

    def set_purge(self, value: Any) -> None:
        self.purge = min(50.0, clean_grams(value, "purge"))
        self._save()

    # filament profiles -----------------------------------------------------------------------

    def update_profiles(self) -> None:
        """Read the account's presets again; tick() then updates the spools."""
        cloud = self._cloud()
        if cloud is None:
            raise LibraryError("the filament profiles need the MQTT broker of Home Assistant")
        if not cloud.configured:
            raise LibraryError("there is no Bambu account in the app options")
        if cloud.status == "code_required":
            # Another login would only send another e-mail.
            raise LibraryError("enter the login code from the e-mail in Home Assistant first")
        if self._old_catalog is not None:
            return
        now = self._clock()
        if self._profiles_asked is not None and now - self._profiles_asked < PROFILES_SECONDS:
            raise LibraryError("the profiles were just requested, try again in a minute")
        self._profiles_asked = now
        self._old_catalog = cloud.catalog
        _LOGGER.info("Updating the filament profiles for the library")
        cloud.reload()  # does nothing when a request is already on its way

    def _follow_profiles(self) -> None:
        cloud = self._cloud()
        if cloud is None or cloud.busy:
            return
        if self._old_catalog is not None and cloud.status == "code_required":
            return  # goes on once the code was entered
        read, self._reads_seen = cloud.reads != self._reads_seen, cloud.reads
        old, self._old_catalog = self._old_catalog, None
        if old is None and not (read and self._update_on_read):
            return
        if cloud.catalog is old:
            _LOGGER.warning("The filament profiles were not updated: %s", cloud.message)
            return
        self._renewed = self._renew_spools(cloud.catalog)
        self._renewed_from = cloud.catalog
        _LOGGER.info("Filament profiles updated, %d spool(s) changed", len(self._renewed))

    def _renew_spools(self, catalog: Catalog) -> list[str]:
        """Give spools the nozzle temperatures their preset has now.

        Name, material and colour can be changed on the page, so they stay. This only
        changes the library: it also runs during a print and must not write to a slot.
        """
        temperatures: dict[str, set[tuple[int | None, int | None]]] = {}
        for preset in catalog.presets:
            if preset.fits:
                found = temperatures.setdefault(preset.filament_id, set())
                found.add((preset.temp_min, preset.temp_max))
        renewed = []
        for spool in self.library.all():
            found = temperatures.get(spool.filament_id, set())
            if len(found) != 1:
                continue  # not one of the presets, or they disagree
            low, high = next(iter(found))
            if low is None or high is None or low >= high:
                continue
            if (low, high) == (spool.temp_min, spool.temp_max):
                continue
            try:
                self.library.update(spool.id, {"temp_min": low, "temp_max": high})
            except LibraryError as err:
                _LOGGER.warning("Spool %s keeps its temperatures: %s", spool.label, err)
                continue
            _LOGGER.info(
                "Spool %s: nozzle %d-%d °C from its preset (was %s-%s)",
                spool.label,
                low,
                high,
                spool.temp_min,
                spool.temp_max,
            )
            renewed.append(spool.label)
        return renewed

    def _profiles_view(self, catalog: Catalog) -> dict[str, Any]:
        cloud = self._cloud()
        return {
            "status": "unavailable" if cloud is None else cloud.status,
            "message": "" if cloud is None else cloud.message,
            "count": catalog.fitting,
            "read": catalog.fetched_at,
            "updating": self._old_catalog is not None
            and cloud is not None
            and cloud.status != "code_required",
            # Only next to the presets it belongs to, not after the next daily read.
            "renewed": self._renewed if catalog is self._renewed_from else None,
        }

    # storage -------------------------------------------------------------------------------

    def _remember(self, result: str, used: Mapping[str, float], **extra: Any) -> None:
        job = self.ledger.job if self.ledger is not None else None
        entry = {
            "time": self._wall(),
            "job": job,
            "result": result,
            "weights_known": self.weights is not None,
            "used": [{"spool": self._name(s), "grams": round(g, 1)} for s, g in used.items()],
            **extra,
        }
        self.history = [entry, *self.history][:HISTORY]

    def _save(self) -> None:
        weights = self.weights
        self._store.set(
            STATE_KEY,
            {
                "slots": self.slots,
                "confirm": self.confirm,
                "purge": self.purge,
                "history": self.history,
                "ledger": self.ledger.to_json() if self.ledger is not None else None,
                "weights": None if weights is None else {str(i): g for i, g in weights.items()},
            },
        )

    # entities --------------------------------------------------------------------------------

    def refresh(self, force: bool = False) -> None:
        """Publish again when something changed (called every tick)."""
        labels = tuple(self._options())
        discovery = labels != self._labels
        self._labels = labels
        view = tuple(self.states())
        if force or discovery or view != self._view:
            self._view = view
            self.publish(discovery)

    def _options(self) -> list[str]:
        return [NONE, *(s.label for s in self.library.all())]

    def entities(self) -> list[Entity]:
        base = self._base
        entities: list[Entity] = []
        for number in range(1, SLOTS + 1):
            entities.append(
                (
                    "sensor",
                    f"slot_{number}_remaining",
                    {
                        "name": f"Slot {number} filament left",
                        "state_topic": f"{base}/slot_{number}_remaining",
                        "json_attributes_topic": f"{base}/slot_{number}_remaining/attributes",
                        "unit_of_measurement": "g",
                        "device_class": "weight",
                        "state_class": "measurement",
                        "suggested_display_precision": 0,
                        "icon": "mdi:printer-3d-nozzle-outline",
                    },
                )
            )
            entities.append(
                (
                    "select",
                    f"slot_{number}_spool",
                    {
                        "name": f"Slot {number} spool",
                        "state_topic": f"{base}/slot_{number}_spool",
                        "command_topic": f"{base}/slot_{number}_spool/set",
                        "options": self._options(),
                        "icon": "mdi:tape-drive",
                    },
                )
            )
        return entities

    def states(self) -> list[tuple[str, str]]:
        base = self._base
        messages = []
        for index in range(SLOTS):
            number = index + 1
            spool = self.library.get(self.slots[index])
            left = None if spool is None else round(self.remaining(spool))
            messages += [
                # "None" makes a Home Assistant MQTT sensor unknown.
                (f"{base}/slot_{number}_remaining", "None" if left is None else str(left)),
                (
                    f"{base}/slot_{number}_remaining/attributes",
                    json.dumps(self._slot_attributes(index, spool)),
                ),
                (f"{base}/slot_{number}_spool", NONE if spool is None else spool.label),
            ]
        return messages

    def _slot_attributes(self, index: int, spool: Spool | None) -> dict[str, Any]:
        needed = self.needs(index)
        attributes: dict[str, Any] = {
            "spool": None if spool is None else spool.name,
            "type": None if spool is None else spool.type,
            "color": None if spool is None or not spool.color else f"#{spool.color[:6]}",
            "percent": None,
            "print_needs": None if needed is None else round(needed),
            "lasts": None,
            "backup_slots": [b + 1 for b in self.backups(index)],
            "confirm_spool": self.confirm[index],
        }
        if spool is not None:
            left = self.remaining(spool)
            attributes["percent"] = min(100, round(100 * left / spool.full))
            attributes["lasts"] = None if needed is None else needed <= left
        return attributes

    # the page ----------------------------------------------------------------------------------

    def view(self) -> dict[str, Any]:
        """Everything the page shows."""
        trays = {t.index: t for t in read_trays(self._printer.printer_data())}
        snap = self._printer.last_snapshot
        used = self._used()
        catalog = self._catalog()
        ledger = self.ledger
        return {
            "printer": None if snap is None else snap.gcode_state,
            "job": None
            if ledger is None
            else {
                "name": ledger.job,
                "percent": ledger.last,
                "weights": None if self.weights is None else round(sum(self.weights.values()), 1),
            },
            "weight_entity": self.weight_entity,
            "purge": self.purge,
            "slots": [
                {
                    "number": index + 1,
                    "active": ledger is not None and ledger.slot == index,
                    "spool_id": self.slots[index],
                    "tray": self._tray_view(trays.get(index), catalog),
                    **self._slot_attributes(index, self.library.get(self.slots[index])),
                }
                for index in range(SLOTS)
            ],
            "spools": [
                {
                    **asdict(spool),
                    "remaining": round(max(0.0, spool.remaining - used.get(spool.id, 0.0)), 1),
                    "slot": self.slots.index(spool.id) + 1 if spool.id in self.slots else None,
                }
                for spool in self.library.all()
            ],
            "presets": [
                {
                    "name": p.name,
                    "filament_id": p.filament_id,
                    "type": p.type,
                    "temp_min": p.temp_min,
                    "temp_max": p.temp_max,
                }
                for p in sorted(catalog.presets, key=lambda p: p.name.lower())
                if p.fits
            ],
            "profiles": self._profiles_view(catalog),
            "history": self.history,
        }

    @staticmethod
    def _tray_view(tray: Tray | None, catalog: Catalog) -> dict[str, Any] | None:
        if tray is None:
            return None
        preset = catalog.get(tray.filament_id)
        return {
            "empty": tray.empty,
            "name": preset.name if preset is not None else tray.type,
            "type": tray.type,
            "color": tray.color,
            "filament_id": tray.filament_id,
            "temp_min": tray.temp_min,
            "temp_max": tray.temp_max,
        }


def _same_filament(a: Tray, b: Tray) -> bool:
    return (a.filament_id, a.color.upper(), a.type) == (b.filament_id, b.color.upper(), b.type)


def _same_temperatures(spool: Spool, tray: Tray) -> bool:
    """Whether the slot has the spool's temperatures, as far as both are known."""
    return all(
        ours is None or theirs is None or ours == theirs
        for ours, theirs in ((spool.temp_min, tray.temp_min), (spool.temp_max, tray.temp_max))
    )


def _percent(data: Mapping[str, Any]) -> float | None:
    value = data.get("mc_percent")
    if isinstance(value, bool):
        return None
    try:
        percent = float(str(value))
    except ValueError:
        return None
    return percent if 0 <= percent <= 100 else None


def _weights(value: Any) -> dict[int, float] | None:
    if not isinstance(value, Mapping):
        return None
    try:
        return {int(k): float(v) for k, v in value.items()}
    except (TypeError, ValueError):
        return None
