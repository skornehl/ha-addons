"""Updating the filament profiles from the library page (fake cloud, no network)."""

import copy
import logging
from dataclasses import replace

import pytest

import test_cloud_service
from bmcu_watcher import cloud
from bmcu_watcher.cloud import CloudError
from bmcu_watcher.cloud_service import REFRESH_SECONDS, CloudPresets
from bmcu_watcher.filament import Filament
from bmcu_watcher.presets import Catalog
from bmcu_watcher.print_weights import WeightsResult
from bmcu_watcher.spools import LibraryError
from bmcu_watcher.state import Snapshot
from conftest import Clock, FakeLink

SILK = "Pcaf25a4"


class Printer:
    last_snapshot = None

    def __init__(self):
        self.data = {}

    def printer_data(self):
        return self.data


class Rig(test_cloud_service.Rig):
    """The library with the real cloud service; jobs run when run() is called."""

    def __init__(self, tmp_path, email=test_cloud_service.EMAIL, update_on_read=False):
        self.jobs = []
        super().__init__(tmp_path, email)
        self.fake.settings = copy.deepcopy(test_cloud_service.SETTINGS)
        self.mono, self.link, self.printer = Clock(), FakeLink(), Printer()
        self.start(update_on_read)
        self.run()

    def start(self, update_on_read):
        self.app = Filament(
            "base",
            self.store,
            self.printer,
            self.link,
            catalog=lambda: self.service.catalog if self.service else Catalog(),
            cloud=lambda: self.service,
            clock=self.mono,
            wall_clock=self.clock,
            update_on_read=update_on_read,
        )
        self.service.start()

    def make(self, email=test_cloud_service.EMAIL):
        return CloudPresets(
            email,
            "pw",
            self.store,
            submit=self.jobs.append,
            client=self.fake if email else None,
            clock=self.clock,
        )

    def run(self):
        while self.jobs:
            self.service.on_result(self.jobs.pop(0)())
            self.app.tick()

    def preset(self, index=0, **changes):
        self.fake.settings["filament"]["private"][index] |= changes

    def update(self):
        self.mono.now += 61
        self.app.update_profiles()
        self.run()
        return self.profiles()

    def day(self):
        """The daily read, as the main loop starts it."""
        self.clock.now += REFRESH_SECONDS
        self.service.tick()
        assert len(self.jobs) == 1
        self.run()
        return self.profiles()

    def restart(self, update_on_read):
        self.service = self.make()
        self.start(update_on_read)

    def temperatures(self, spool):
        found = self.app.library.get(spool)
        return found.temp_min, found.temp_max

    def profiles(self):
        return self.app.view()["profiles"]

    def spool(self, **values):
        base = {"name": "Silk", "type": "PLA", "filament_id": SILK, "temp_min": 210}
        return self.app.add_spool({**base, "temp_max": 240, **values}).id


@pytest.fixture
def rig(tmp_path):
    return Rig(tmp_path)


@pytest.fixture
def auto(tmp_path):
    """With the option update_spools_on_refresh."""
    return Rig(tmp_path, update_on_read=True)


def test_new_profiles_and_temperatures(rig, caplog):
    caplog.set_level(logging.INFO)
    spool = rig.spool(name="My silk", type="PLA-S", color="#112233", remaining=400, note="shelf")
    other = rig.spool(filament_id="GFL99")
    before, untouched = rig.app.library.get(spool), rig.app.library.get(other)
    rig.preset(nozzle_temperature=[215, 245])
    rig.fake.settings["filament"]["private"].append(
        {"name": f"New PETG @{test_cloud_service.P1S}", "filament_id": "P3333333"}
    )
    profiles = rig.update()
    assert (profiles["count"], profiles["renewed"]) == (3, ["#1 My silk"])
    assert profiles["updating"] is False
    assert "New PETG" in [p["name"] for p in rig.app.view()["presets"]]
    after = rig.app.library.get(spool)
    assert (after.temp_min, after.temp_max) == (215, 245)
    for field in ("name", "type", "color", "remaining", "full", "note", "emptied"):
        assert getattr(after, field) == getattr(before, field)
    assert rig.app.library.get(other) == untouched
    assert rig.link.published == []  # nothing goes to the printer
    assert "215-245 °C from its preset (was 210-240)" in caplog.text
    assert rig.update()["renewed"] == []


def test_the_daily_refresh_leaves_the_spools_alone(rig):
    spool = rig.spool()
    rig.preset(nozzle_temperature=[215, 245])
    rig.day()
    assert rig.temperatures(spool) == (210, 240)
    assert rig.profiles()["renewed"] is None
    assert rig.update()["renewed"] == ["#1 Silk"]
    rig.service.reload()
    rig.run()
    assert rig.profiles()["renewed"] is None  # not the result of this read


@pytest.mark.parametrize(
    "temperatures",
    [[], [50, 60], ["x", "y"], [220], [245, 215]],
    ids=["missing", "out of range", "broken", "single", "swapped"],
)
def test_unusable_temperatures_change_nothing(rig, temperatures):
    spool = rig.spool()
    rig.preset(nozzle_temperature=temperatures)
    assert rig.update()["renewed"] == []
    assert rig.app.library.get(spool).temp_min == 210


def test_presets_that_disagree_or_do_not_fit_change_nothing(rig):
    spool = rig.spool()
    private = rig.fake.settings["filament"]["private"]
    rig.preset(nozzle_temperature=[215, 245])
    private.append({**private[0], "nozzle_temperature": [190, 220]})
    assert rig.update()["renewed"] == []
    del private[-1]
    rig.preset(name="Silk @Bambu Lab X1C 0.4 nozzle", nozzle_temperature=[190, 220])
    assert rig.update()["renewed"] == []
    assert rig.app.library.get(spool).temp_min == 210


def test_a_failed_update_keeps_everything(rig, caplog):
    spool = rig.spool()
    rig.fake.settings_error = CloudError(cloud.NETWORK, "cannot reach the Bambu Cloud")
    profiles = rig.update()
    assert (profiles["status"], profiles["renewed"], profiles["count"]) == ("error", None, 2)
    assert "cannot reach" in profiles["message"]
    assert "were not updated: cannot reach" in caplog.text
    assert rig.app.library.get(spool).temp_min == 210


def test_an_expired_login_is_renewed_on_the_way(rig):
    rig.spool()
    rig.preset(nozzle_temperature=[215, 245])
    rig.mono.now += 61
    rig.app.update_profiles()
    rig.fake.settings_error = CloudError(cloud.AUTH, "rejected")
    job = rig.jobs.pop()
    rig.service.on_result(job())
    rig.fake.settings_error = None
    rig.app.tick()
    assert rig.profiles()["updating"] is True  # logging in again
    rig.run()
    assert rig.profiles()["renewed"] == ["#1 Silk"]


def test_a_login_the_cloud_keeps_rejecting_ends(rig):
    rig.spool()
    rig.fake.calls.clear()
    rig.fake.settings_error = CloudError(cloud.AUTH, "rejected")
    profiles = rig.update()
    assert rig.fake.calls.count("login") == 1
    assert (profiles["status"], profiles["updating"]) == ("error", False)


def test_goes_on_after_the_login_code(rig):
    rig.spool()
    rig.preset(nozzle_temperature=[215, 245])
    rig.fake.settings_error = CloudError(cloud.AUTH, "rejected")
    rig.fake.login_result = CloudError(cloud.CODE_REQUIRED, "a login code was sent")
    profiles = rig.update()
    assert (profiles["status"], profiles["updating"]) == ("code_required", False)
    rig.fake.settings_error = None
    rig.service.submit_code("123456")
    assert rig.profiles()["updating"] is True
    rig.run()
    assert rig.profiles()["renewed"] == ["#1 Silk"]


def test_asks_the_cloud_at_most_once_a_minute(rig):
    rig.fake.calls.clear()
    rig.app.update_profiles()
    rig.app.update_profiles()  # already running
    assert len(rig.jobs) == 1
    rig.run()
    with pytest.raises(LibraryError, match="in a minute"):
        rig.app.update_profiles()
    assert len([c for c in rig.fake.calls if c[0] == "settings"]) == 1
    rig.update()


def test_a_running_request_is_not_repeated(rig):
    rig.spool()
    rig.preset(nozzle_temperature=[215, 245])
    rig.service.reload()
    rig.app.update_profiles()
    assert len(rig.jobs) == 1
    rig.run()
    assert rig.profiles()["renewed"] == ["#1 Silk"]


def test_a_missing_code_sends_no_second_mail(rig):
    rig.service.status = "code_required"
    with pytest.raises(LibraryError, match="login code"):
        rig.app.update_profiles()
    assert rig.jobs == []


def test_without_account_or_broker(tmp_path):
    rig = Rig(tmp_path, email=None)
    assert rig.profiles()["status"] == "not_configured"
    with pytest.raises(LibraryError, match="no Bambu account"):
        rig.app.update_profiles()
    rig.service = None
    assert rig.profiles()["status"] == "unavailable"
    with pytest.raises(LibraryError, match="MQTT broker"):
        rig.app.update_profiles()


# The option update_spools_on_refresh ----------------------------------------------------


def books(app):
    """What the app keeps about the slots and the running print."""
    ledger = None if app.ledger is None else app.ledger.to_json()
    left = [app.remaining(s) for s in app.library.all()]
    return copy.deepcopy((app.slots, app.confirm, ledger, app.weights, app.history, left))


def test_the_daily_read_updates_the_spools(auto, caplog):
    caplog.set_level(logging.INFO)
    spool = auto.spool(name="My silk", type="PLA-S", color="#112233", remaining=400, note="shelf")
    other = auto.spool(filament_id="GFL99")
    before, untouched = auto.app.library.get(spool), auto.app.library.get(other)
    auto.preset(nozzle_temperature=[215, 245])
    auto.fake.calls.clear()
    assert auto.day()["renewed"] == ["#1 My silk"]
    assert auto.app.library.get(spool) == replace(before, temp_min=215, temp_max=245)
    assert auto.app.library.get(other) == untouched  # no such preset
    assert "215-245 °C from its preset (was 210-240)" in caplog.text
    assert [c[0] for c in auto.fake.calls].count("settings") == 1  # no extra request
    assert auto.link.published == []
    assert auto.day()["renewed"] == []


def test_the_read_at_the_start_updates_the_spools(auto):
    spool = auto.spool()
    auto.preset(nozzle_temperature=[215, 245])
    auto.restart(update_on_read=False)
    auto.run()
    assert auto.temperatures(spool) == (210, 240)
    auto.restart(update_on_read=True)
    auto.app.tick()
    assert auto.temperatures(spool) == (210, 240)  # the saved list alone changes nothing
    auto.run()
    assert auto.temperatures(spool) == (215, 245)


def test_each_read_updates_once(auto):
    spool = auto.spool()
    auto.preset(nozzle_temperature=[215, 245])
    auto.day()
    auto.app.update_spool(spool, {"temp_min": 200, "temp_max": 230})
    for _ in range(3):
        auto.app.tick()
    assert auto.temperatures(spool) == (200, 230)


@pytest.mark.parametrize(
    "error",
    [
        CloudError(cloud.NETWORK, "cannot reach the Bambu Cloud"),
        CloudError(cloud.RESPONSE, "unexpected answer"),
    ],
    ids=["network", "response"],
)
def test_a_failed_daily_read_changes_nothing(auto, error):
    spool = auto.spool()
    auto.preset(nozzle_temperature=[215, 245])
    auto.fake.settings_error = error
    profiles = auto.day()
    assert (profiles["status"], profiles["count"], profiles["renewed"]) == ("error", 2, [])
    assert auto.temperatures(spool) == (210, 240)
    auto.fake.settings_error = None
    assert auto.day()["renewed"] == ["#1 Silk"]  # the next read that works


@pytest.mark.parametrize(
    "settings",
    [CloudError(cloud.NETWORK, "cannot reach the Bambu Cloud"), {"filament": {}}, {}],
    ids=["network", "no list", "nothing"],
)
def test_the_saved_list_never_changes_a_spool(auto, settings):
    spool = auto.spool(temp_min=200, temp_max=230)  # the saved list says 210-240
    if isinstance(settings, CloudError):
        auto.fake.settings_error = settings
    else:
        auto.fake.settings = settings
    auto.restart(update_on_read=True)
    auto.run()
    auto.app.tick()
    assert auto.profiles()["status"] == "error"
    assert auto.profiles()["count"] == 2
    assert auto.temperatures(spool) == (200, 230)


@pytest.mark.parametrize(
    ("answer", "status"),
    [({"filament": {"private": []}}, "ok"), ({"filament": {}}, "error"), ({}, "error")],
    ids=["empty list", "no list", "nothing"],
)
def test_a_daily_read_without_presets_changes_nothing(auto, answer, status):
    spool = auto.spool()
    before = auto.app.library.get(spool)
    auto.fake.settings = answer
    assert auto.day()["status"] == status
    assert auto.app.library.get(spool) == before


@pytest.mark.parametrize("button_first", [False, True])
def test_the_button_and_the_daily_read_share_one_request(auto, caplog, button_first):
    caplog.set_level(logging.INFO)
    auto.spool()
    auto.preset(nozzle_temperature=[215, 245])
    auto.fake.calls.clear()
    auto.clock.now += REFRESH_SECONDS
    steps = [auto.service.tick, auto.app.update_profiles]
    for step in reversed(steps) if button_first else steps:
        step()
    assert len(auto.jobs) == 1
    assert auto.profiles()["updating"] is True
    auto.run()
    auto.service.tick()
    auto.app.tick()
    assert auto.jobs == []
    assert [c[0] for c in auto.fake.calls].count("settings") == 1
    assert caplog.text.count("Filament profiles updated, 1 spool(s) changed") == 1
    assert (auto.profiles()["updating"], auto.profiles()["renewed"]) == (False, ["#1 Silk"])


def test_the_daily_read_goes_on_after_the_login_code(auto):
    spool = auto.spool()
    auto.preset(nozzle_temperature=[215, 245])
    auto.fake.settings_error = CloudError(cloud.AUTH, "rejected")
    auto.fake.login_result = CloudError(cloud.CODE_REQUIRED, "a login code was sent")
    assert auto.day()["status"] == "code_required"
    assert auto.temperatures(spool) == (210, 240)
    auto.fake.settings_error = None
    auto.service.submit_code("123456")
    auto.run()
    assert auto.temperatures(spool) == (215, 245)


@pytest.mark.parametrize("state", ["RUNNING", "IDLE"])
def test_the_daily_read_sends_nothing_for_a_spool_in_a_slot(auto, state):
    spool = auto.spool(color="#112233", remaining=400)
    tray = {"id": "0", "tray_info_idx": SILK, "tray_type": "PLA", "tray_color": "112233FF"}
    tray |= {"nozzle_temp_min": "210", "nozzle_temp_max": "240", "state": 3}
    auto.printer.data = {
        "mc_percent": 40,
        "ams": {"tray_now": "0", "ams": [{"id": "0", "tray": [tray]}]},
    }
    auto.printer.last_snapshot = Snapshot(state, 0, (), "0", "0", "Bracket", None)
    auto.app.assign(0, spool, write=False)
    auto.app.tick()
    if state == "RUNNING":
        auto.app.on_weights(WeightsResult("sensor.weight", {0: 100.0}))
        auto.printer.data["mc_percent"] = 60
        auto.app.tick()
        assert auto.app.remaining(auto.app.library.get(spool)) < 400
    before, kept = auto.app.library.get(spool), books(auto.app)
    auto.preset(nozzle_temperature=[215, 245])
    auto.day()
    assert auto.app.library.get(spool) == replace(before, temp_min=215, temp_max=245)
    assert books(auto.app) == kept
    for _ in range(3):
        auto.app.tick()
    assert auto.link.published == []
    # Only choosing the spool again writes it, and never to the slot that prints.
    answer = auto.app.assign(0, spool)
    assert len(auto.link.published) == (0 if state == "RUNNING" else 1), answer
