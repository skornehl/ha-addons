"""Updating the filament profiles from the library page (fake cloud, no network)."""

import copy
import logging

import pytest

import test_cloud_service
from bmcu_watcher import cloud
from bmcu_watcher.cloud import CloudError
from bmcu_watcher.cloud_service import CloudPresets
from bmcu_watcher.filament import Filament
from bmcu_watcher.presets import Catalog
from bmcu_watcher.spools import LibraryError
from conftest import Clock, FakeLink

SILK = "Pcaf25a4"


class Printer:
    last_snapshot = None

    def printer_data(self):
        return {}


class Rig(test_cloud_service.Rig):
    """The library with the real cloud service; jobs run when run() is called."""

    def __init__(self, tmp_path, email=test_cloud_service.EMAIL):
        self.jobs = []
        super().__init__(tmp_path, email)
        self.fake.settings = copy.deepcopy(test_cloud_service.SETTINGS)
        self.mono, self.link = Clock(), FakeLink()
        self.app = Filament(
            "base",
            self.store,
            Printer(),
            self.link,
            catalog=lambda: self.service.catalog if self.service else Catalog(),
            cloud=lambda: self.service,
            clock=self.mono,
            wall_clock=self.clock,
        )
        self.service.start()
        self.run()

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

    def profiles(self):
        return self.app.view()["profiles"]

    def spool(self, **values):
        base = {"name": "Silk", "type": "PLA", "filament_id": SILK, "temp_min": 210}
        return self.app.add_spool({**base, "temp_max": 240, **values}).id


@pytest.fixture
def rig(tmp_path):
    return Rig(tmp_path)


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
    rig.service.reload()
    rig.run()
    assert rig.app.library.get(spool).temp_min == 210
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
