"""Login state machine, token handling and preset refresh (fake cloud, no network)."""

import copy
import logging
import queue

import pytest

from bmcu_watcher import cloud
from bmcu_watcher.cloud import CloudError, Token
from bmcu_watcher.cloud_service import (
    CATALOG_KEY,
    REFRESH_SECONDS,
    TOKEN_KEY,
    CloudPresets,
    CloudResult,
    CloudWorker,
    account_key,
)
from bmcu_watcher.events import RecordingReporter
from bmcu_watcher.store import Store
from conftest import Clock

EMAIL = "user@example.com"
P1S = "Bambu Lab P1S 0.4 nozzle"
SETTINGS = {
    "filament": {
        "private": [
            {
                "setting_id": "PFUS1",
                "name": f"Sunlu PLA 2.0 Silk @{P1S}",
                "filament_vendor": "Sunlu",
                "filament_id": "Pcaf25a4",
                "filament_type": "PLA",
                "nozzle_temperature": [210, 240],
            },
            {
                "setting_id": "PFUS2",
                "name": "Generic TPU",
                "filament_vendor": "Generic",
                "filament_id": "P2222222",
                "filament_type": "TPU",
                "nozzle_temperature": [220, 240],
            },
        ]
    }
}


class FakeCloud:
    def __init__(self):
        self.login_result = Token("tok-1", 10_000_000.0)
        self.code_result = Token("tok-2", 10_000_000.0)
        self.settings = SETTINGS
        self.settings_error = None
        self.calls = []

    def login(self):
        self.calls.append("login")
        if isinstance(self.login_result, Exception):
            raise self.login_result
        return self.login_result

    def login_with_code(self, code):
        self.calls.append(("code", code))
        if isinstance(self.code_result, Exception):
            raise self.code_result
        return self.code_result

    def slicer_settings(self, token):
        self.calls.append(("settings", token))
        if self.settings_error is not None:
            raise self.settings_error
        return self.settings

    def setting(self, token, setting_id):
        self.calls.append(("setting", setting_id))
        return {"setting": {"compatible_printers": [P1S]}}


class Rig:
    def __init__(self, tmp_path, email=EMAIL):
        self.clock = Clock(1_000_000.0)
        self.store = Store(tmp_path / "state.json")
        self.fake = FakeCloud()
        self.reporter = RecordingReporter()
        self.secrets = []
        self.changes = 0
        self.service = self.make(email)

    def make(self, email=EMAIL):
        def on_change():
            self.changes += 1

        return CloudPresets(
            email,
            "pw",
            self.store,
            submit=lambda job: self.service.on_result(job()),
            client=self.fake if email else None,
            reporter=self.reporter,
            on_change=on_change,
            on_secret=self.secrets.append,
            clock=self.clock,
        )

    def statuses(self):
        return [data["status"] for kind, data in self.reporter.events if kind == "cloud_login"]


@pytest.fixture
def rig(tmp_path):
    return Rig(tmp_path)


def test_not_configured_does_nothing(tmp_path):
    rig = Rig(tmp_path, email=None)
    rig.service.start()
    rig.service.tick()
    rig.service.reload()
    rig.service.submit_code("123456")
    assert rig.fake.calls == []
    assert rig.service.status == "not_configured"


def test_password_login_loads_presets_and_saves_the_token(rig, caplog):
    caplog.set_level(logging.INFO)
    rig.service.start()
    assert rig.service.status == "ok"
    assert rig.statuses() == ["logging_in", "ok"]
    assert rig.service.catalog.fitting == 2  # the TPU fits by its details
    saved = rig.store.get(TOKEN_KEY)
    assert saved["token"] == "tok-1" and saved["account"] == account_key(EMAIL)
    assert rig.store.get(CATALOG_KEY)["presets"]
    assert "tok-1" in rig.secrets
    assert "2 filament presets loaded, 2 for the P1S" in caplog.text
    assert EMAIL not in caplog.text


def test_saved_token_skips_the_login(rig, tmp_path):
    rig.service.start()
    again = Rig(tmp_path)
    again.service.start()
    assert again.fake.calls[0] == ("settings", "tok-1")
    assert "login" not in again.fake.calls


def test_token_of_another_account_is_not_used(rig, tmp_path):
    rig.service.start()
    other = Rig(tmp_path, email="other@example.com")
    other.service.start()
    assert other.fake.calls[0] == "login"


def test_code_flow(rig):
    rig.fake.login_result = CloudError(cloud.CODE_REQUIRED, "a login code was sent")
    rig.service.start()
    assert rig.service.status == "code_required"
    assert "enter the code" in rig.service.message
    rig.fake.code_result = CloudError(cloud.CODE_INCORRECT, "the code was not accepted")
    rig.service.submit_code("000000")
    assert rig.service.status == "code_required"
    assert "not accepted" in rig.service.message
    rig.fake.code_result = Token("tok-2", 10_000_000.0)
    rig.service.submit_code(" 123456 ")
    assert rig.service.status == "ok"
    assert ("code", "123456") in rig.fake.calls
    assert rig.store.get(TOKEN_KEY)["token"] == "tok-2"


def test_rejected_token_means_expired_then_new_login(rig):
    rig.service.start()
    rig.fake.settings_error = CloudError(cloud.AUTH, "rejected")
    rig.fake.login_result = CloudError(cloud.CODE_REQUIRED, "a login code was sent")
    rig.service.reload()
    assert "expired" in rig.statuses()
    assert rig.service.status == "code_required"
    assert rig.store.get(TOKEN_KEY) is None
    assert rig.service.catalog.fitting == 2  # the cached presets stay


def test_network_error_keeps_the_presets_and_retries_later(rig):
    rig.service.start()
    rig.fake.settings_error = CloudError(cloud.NETWORK, "cannot reach")
    rig.service.reload()
    assert rig.service.status == "error"
    assert rig.service.catalog.fitting == 2
    calls = len(rig.fake.calls)
    rig.service.tick()
    assert len(rig.fake.calls) == calls
    rig.fake.settings_error = None
    rig.clock.now += 3601
    rig.service.tick()
    assert rig.service.status == "ok"


def test_a_rejected_login_waits_an_hour(rig):
    rig.fake.settings_error = CloudError(cloud.AUTH, "rejected")
    rig.service.start()
    rig.service.tick()
    assert rig.fake.calls.count("login") == 1
    assert rig.service.status == "error"
    rig.fake.settings_error = None
    rig.clock.now += 3601
    rig.service.tick()
    assert rig.service.status == "ok"


@pytest.mark.parametrize("answer", [{}, {"filament": None}, {"filament": {"private": "x"}}])
def test_an_answer_without_a_list_keeps_the_presets(rig, answer):
    rig.service.start()
    rig.fake.settings = answer
    rig.service.reload()
    assert rig.service.status == "error"
    assert len(rig.store.get(CATALOG_KEY)["presets"]) == 2


@pytest.mark.parametrize("private", [[], None])
def test_an_account_without_presets(rig, private):
    rig.fake.settings = {"filament": {"private": private}}
    rig.service.start()
    assert (rig.service.status, len(rig.service.catalog)) == ("ok", 0)


def test_a_preset_stays_when_its_details_cannot_be_read(rig, monkeypatch, caplog):
    rig.service.start()

    def fail(_token, _setting_id):
        raise CloudError(cloud.NETWORK, "cannot reach")

    monkeypatch.setattr(rig.fake, "setting", fail)
    rig.service.reload()
    assert rig.service.catalog.fitting == 2
    assert "left out" not in caplog.text
    rig.fake.settings = copy.deepcopy(SETTINGS)
    rig.fake.settings["filament"]["private"][1]["setting_id"] = "PFUS3"
    rig.service.reload()
    assert "1 preset(s) left out" in caplog.text


def test_wrong_password_stops_until_restart(rig):
    rig.fake.login_result = CloudError(cloud.WRONG_PASSWORD, "rejected the password")
    rig.service.start()
    assert rig.service.status == "error"
    rig.clock.now += 10 * 3600
    rig.service.tick()
    assert rig.fake.calls == ["login"]


def test_daily_refresh_and_renewal_before_expiry(rig):
    rig.service.start()
    rig.fake.calls.clear()
    rig.clock.now += REFRESH_SECONDS - 10
    rig.service.tick()
    assert rig.fake.calls == []
    rig.clock.now += 20
    rig.service.tick()
    assert rig.fake.calls[0] == ("settings", "tok-1")
    rig.fake.calls.clear()
    rig.clock.now = 10_000_000.0 - 100  # token about to run out
    rig.service.tick()
    assert rig.fake.calls[0] == "login"


def test_one_job_at_a_time(tmp_path):
    jobs = []
    rig = Rig(tmp_path)
    rig.service = CloudPresets(
        EMAIL, "pw", rig.store, submit=jobs.append, client=rig.fake, clock=rig.clock
    )
    rig.service.start()
    rig.service.reload()
    rig.service.submit_code("1")
    rig.service.tick()
    assert len(jobs) == 1
    rig.service.on_result(jobs[0]())
    assert rig.service.status == "ok"


def test_worker_reports_results_and_survives_crashing_jobs():
    events = queue.Queue()
    worker = CloudWorker(events)
    worker.start()

    def boom():
        raise RuntimeError("bug")

    worker.submit(boom)
    worker.submit(lambda: CloudResult("refresh", presets=()))
    worker.stop()
    first, second = events.get(timeout=2), events.get(timeout=2)
    assert first.error is not None and first.error.kind == cloud.RESPONSE
    assert second.presets == ()
