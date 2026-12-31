"""The cold pull wired into the whole app: main loop, page, entities, notifications."""

import json
import queue
import signal
import socket
import threading
import time
from pathlib import Path

import pytest

from bmcu_watcher import __main__ as app
from bmcu_watcher import config, web
from bmcu_watcher.cold_pull import CONFIRMATIONS, ENTITIES_KEY, STORE_KEY, Phase
from bmcu_watcher.events import EntityCommand
from bmcu_watcher.ha_bridge import COLD_PULL_ALERTS
from bmcu_watcher.printer_mqtt import Connected, Disconnected, Message, PrinterClient, Subscribed
from bmcu_watcher.store import Store
from bmcu_watcher.supervisor import BackgroundCaller, MqttService
from conftest import CODE, REPORT, SERIAL
from test_cold_pull import Rig as ColdRig
from test_filament import Rig as FilamentRig
from test_ha_bridge import make as make_bridge
from test_web import Page

VALID = {"printer_host": "192.0.2.1", "printer_serial": SERIAL, "access_code": CODE}


class Client:
    """The printer connection as main() uses it; the nozzle follows the target at once."""

    made = None

    def __init__(self, _cfg, events):
        Client.made = self
        self.events = events
        self.log = []
        self.target = 0
        self.state = "IDLE"
        self.confirms = True

    def start(self):
        self.events.put(Connected())

    def stop(self):
        self.log.append("stop")

    def subscribe(self, topic):
        self.events.put(Subscribed(topic, topic == REPORT, "x"))
        return True

    def report(self):
        body = {
            "command": "push_status",
            "gcode_state": self.state,
            "nozzle_temper": self.target or 25,
            "nozzle_target_temper": self.target,
        }
        self.events.put(Message(REPORT, {"print": body}, 1))

    def publish(self, payload):
        body = next(iter(payload.values()))
        gcode = body.get("param", "")
        self.log.append(gcode or body["command"])
        if gcode.startswith("M104 S") and (self.confirms or gcode != "M104 S0\n"):
            self.target = int(gcode[6:])
        self.report()
        return True

    def publish_and_wait(self, payload, _timeout):
        return self.publish(payload)

    def set_fast_reconnect(self, fast):
        self.log.append(f"fast {fast}")

    def reconnect(self):
        self.log.append("reconnect")


class App:
    def __init__(self, tmp_path, monkeypatch, **options):
        self.path = tmp_path / "state.json"
        self.signals = {}
        monkeypatch.setattr(app, "setup_logging", lambda *_args: None)
        monkeypatch.setattr(app, "Store", lambda: Store(self.path))
        monkeypatch.setattr(app, "diagnostics_directory", lambda: tmp_path / "diagnostics")
        monkeypatch.setattr(app, "PrinterClient", Client)
        monkeypatch.setattr(app, "HEATER_OFF_SECONDS", 0.5)
        monkeypatch.setattr(app, "TICK_SECONDS", 0.05)
        monkeypatch.setattr(config, "load", lambda: config.from_mapping({**VALID, **options}))
        monkeypatch.setattr(signal, "signal", self.signals.__setitem__)
        monkeypatch.delenv("SUPERVISOR_TOKEN", raising=False)
        Client.made = None
        self.result = None
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()
        self.wait(lambda: Client.made and "pushall" in Client.made.log)

    def run(self):
        self.result = app.main()

    @staticmethod
    def wait(condition, seconds=5.0):
        end = time.monotonic() + seconds
        while not condition():
            assert time.monotonic() < end, Client.made and Client.made.log
            time.sleep(0.01)

    def call(self, path, body=None):
        call = web.WebCall(path, body)
        Client.made.events.put(call)
        assert call.wait()
        return call.status, call.answer

    def start(self):
        view = self.call("/api/cold_pull")[1]
        body = {"step": view["step"], "settings": {}, "confirmed": list(CONFIRMATIONS)}
        return self.call("/api/cold_pull/start", body)

    def end(self):
        self.signals[signal.SIGTERM](signal.SIGTERM, None)
        self.thread.join(5)
        assert not self.thread.is_alive()


def test_stopping_the_app_switches_the_heater_off_first(tmp_path, monkeypatch):
    running = App(tmp_path, monkeypatch, cold_pull_enabled=True)
    status, view = running.start()
    assert (status, view["phase"]) == (200, "heating")
    running.wait(lambda: Client.made.target == 230)
    assert Store(running.path).get(STORE_KEY)["running"] is True
    running.end()
    log = Client.made.log
    assert log.index("M104 S0\n") < log.index("stop")
    assert Client.made.target == 0
    assert running.result == 0
    assert Store(running.path).get(STORE_KEY) is None


def test_no_answer_at_the_end_is_checked_at_the_next_start(tmp_path, monkeypatch):
    running = App(tmp_path, monkeypatch, cold_pull_enabled=True)
    running.start()
    running.wait(lambda: Client.made.target == 230)
    Client.made.confirms = False
    running.end()
    assert Store(running.path).get(STORE_KEY)["running"] is True

    monkeypatch.setattr(Client, "start", start_hot)
    again = App(tmp_path, monkeypatch)  # the option is off by now
    again.wait(lambda: "M104 S0\n" in Client.made.log)
    again.end()


def start_hot(self):
    self.target = 230
    self.events.put(Connected())


def test_an_error_that_ends_the_app_switches_the_heater_off_too(tmp_path, monkeypatch):
    monkeypatch.setattr(threading, "excepthook", lambda _args: None)
    running = App(tmp_path, monkeypatch, cold_pull_enabled=True)
    running.start()
    running.wait(lambda: Client.made.target == 230)

    def broken(_self):
        raise SystemExit(3)

    monkeypatch.setattr(app.ColdPull, "tick", broken)
    running.thread.join(5)
    assert not running.thread.is_alive()
    assert Client.made.target == 0


def test_an_error_elsewhere_does_not_stop_the_watch(tmp_path, monkeypatch):
    running = App(tmp_path, monkeypatch, cold_pull_enabled=True)
    running.start()
    running.wait(lambda: Client.made.target == 230)

    def broken(_self):
        raise RuntimeError("boom")

    monkeypatch.setattr(app.Watcher, "tick", broken)
    Client.made.events.put(EntityCommand("abort_cold_pull", "PRESS"))
    running.wait(lambda: Client.made.target == 0)
    running.end()


def test_switched_off_the_app_sends_what_it_always_sent(tmp_path, monkeypatch):
    running = App(tmp_path, monkeypatch)
    status, answer = running.start()
    assert (status, "switched off" in answer["error"]) == (400, True)
    Client.made.events.put(EntityCommand("abort_cold_pull", "PRESS"))
    time.sleep(0.3)
    running.end()
    assert sorted(set(Client.made.log)) == ["get_version", "pushall", "stop"]
    state = json.loads(running.path.read_text()) if running.path.exists() else {}
    assert not {STORE_KEY, ENTITIES_KEY} & state.keys()


class Broker:
    """The Home Assistant broker connection; remembers what was published."""

    def __init__(self, _service, _bridge, _events):
        Broker.sent = {}

    def start(self):
        return None

    def stop(self):
        return None

    def publish(self, topic, payload, retain=False):
        Broker.sent[topic] = payload


class Supervisor:
    available = True

    def mqtt_service(self):
        return MqttService("broker", 1883, None, None, False)

    def fire_event(self, *_args):
        return None

    call_service = render_template = fire_event


def test_everything_else_waits(tmp_path, monkeypatch):
    """Everything main() hands to the parts that send commands names the cold pull."""
    made, blockers = {}, {}
    wanted = {
        "Filament": ["write_blocker"],
        "LoadRetry": ["can_send"],
        "Controls": ["hold"],
        "PresetUi": ["write_blocker", "request_blocker"],
        "RetryEngine": [],
        "ColdPull": [],
    }
    for name, keys in wanted.items():
        original = getattr(app, name)

        def spy(*args, _name=name, _original=original, _keys=keys, **kwargs):
            blockers.update({f"{_name}.{key}": kwargs[key] for key in _keys})
            made[_name] = _original(*args, **kwargs)
            return made[_name]

        monkeypatch.setattr(app, name, spy)
    monkeypatch.setattr(app, "SupervisorApi", Supervisor)
    monkeypatch.setattr(app, "HaMqtt", Broker)
    monkeypatch.setattr(web, "start", lambda _events: None)
    running = App(tmp_path, monkeypatch, cold_pull_enabled=True)
    running.wait(lambda: running.call("/api/cold_pull")[1]["refusal"] is None)
    blockers["RetryEngine.hold"] = made["RetryEngine"].hold
    assert len(blockers) == 6
    assert {name: blocker() for name, blocker in blockers.items()} == dict.fromkeys(blockers)
    topic = f"bambulab_bmcu_watcher/{SERIAL}/cold_pull"
    assert Broker.sent[topic] == "idle"
    assert made["ColdPull"].publish.__name__ == "refresh"
    running.start()
    assert {blocker() for blocker in blockers.values()} == {"a cold pull is running"}
    running.wait(lambda: Broker.sent[topic] != "idle")
    running.wait(lambda: Client.made.target == 230)
    assert made["RetryEngine"]._last_command_at is not None  # watches for the developer mode HMS
    made["RetryEngine"].developer_mode_required = True
    running.wait(lambda: Client.made.target == 0)
    assert made["ColdPull"]._reason == "developer_mode"
    made["ColdPull"].phase = Phase.IDLE
    assert made["ColdPull"].start_refusal() == "developer mode is off on the printer"
    running.end()


# printer connection ----------------------------------------------------------------------


class Info:
    def __init__(self, rc=0, published=True, error=None):
        self.rc, self.published, self.error = rc, published, error
        self.waited = None

    def wait_for_publish(self, timeout):
        self.waited = timeout
        if self.error:
            raise self.error

    def is_published(self):
        return self.published


@pytest.fixture
def client():
    return PrinterClient(config.from_mapping(VALID), queue.Queue())


@pytest.mark.parametrize(
    ("info", "gone"),
    [
        (Info(), True),
        (Info(published=False), False),
        (Info(error=RuntimeError("lost")), False),
        (Info(rc=4), False),
    ],
)
def test_the_last_command_is_only_sent_when_it_left(client, monkeypatch, info, gone):
    monkeypatch.setattr(client._client, "publish", lambda *_args, **_kwargs: info)
    assert client.publish_and_wait({"print": {"command": "gcode_line"}}, 1.5) is gone
    assert info.waited == (None if info.rc else 1.5)


def test_without_a_connection_nothing_is_sent(client):
    assert client.publish({"print": {}}) is False
    assert client.publish_and_wait({"print": {}}, 0.1) is False
    client.reconnect()  # nothing to drop


def test_reconnect_drops_the_connection(client, monkeypatch):
    here, there = socket.socketpair()
    with here, there:
        monkeypatch.setattr(client._client, "socket", lambda: here)
        client.reconnect()
        there.settimeout(2)
        assert there.recv(1) == b""


def test_faster_reconnects_only_during_a_cold_pull(client):
    delays = client._client
    client.set_fast_reconnect(True)
    assert (delays._reconnect_min_delay, delays._reconnect_max_delay) == (2, 10)
    client.set_fast_reconnect(False)
    assert (delays._reconnect_min_delay, delays._reconnect_max_delay) == (5, 300)


# page -----------------------------------------------------------------------------------


@pytest.fixture
def page(tmp_path):
    rig = ColdRig(tmp_path / "cold")
    rig.online()
    filament = FilamentRig(tmp_path).app
    page = Page(filament)
    page.server._server.submit = lambda call: call.run(filament, rig.cold)
    page.rig = rig
    yield page
    page.server.stop()


def test_the_page_starts_and_stops(page):
    status, view = page.call("/api/cold_pull")
    assert (status, view["phase"], view["refusal"]) == (200, "idle", None)
    body = {"step": view["step"], "settings": view["settings"], "confirmed": []}
    assert page.call("/api/cold_pull/start", body)[0] == 400
    body["confirmed"] = view["confirmations"]
    status, view = page.call("/api/cold_pull/start", body)
    assert (status, view["phase"]) == (200, "heating")
    assert page.call("/api/cold_pull/start", body)[0] == 400  # pressed twice
    status, view = page.call("/api/cold_pull/abort", {})
    assert (status, view["phase"]) == (200, "stopping")
    assert page.call("/api/cold_pull/nothing", {})[0] == 400
    assert page.call("/api/cold_pull", {})[0] == 400
    assert page.call("/api/cold_pullover", {})[0] == 400


def test_a_request_the_page_gave_up_on_does_nothing(page, monkeypatch):
    monkeypatch.setattr(web, "ANSWER_SECONDS", 0.01)
    step = page.call("/api/cold_pull")[1]["step"]
    body = {"step": step, "settings": {}, "confirmed": list(CONFIRMATIONS)}
    late = web.WebCall("/api/cold_pull/start", body)
    assert not late.wait()
    late.run(None, page.rig.cold)
    assert late.answer == {"error": "too late"}
    assert not page.rig.cold.active
    page.rig.start()
    late = web.WebCall("/api/cold_pull/abort", {})
    assert not late.wait()
    late.run(None, page.rig.cold)
    assert page.rig.cold.phase == "stopping"


# Home Assistant ----------------------------------------------------------------------------


def test_alerts_have_their_own_texts(tmp_path):
    bridge, core, _ = make_bridge(tmp_path, notify="notify.mobile_app_phone")
    for alert in COLD_PULL_ALERTS:
        core.services.clear()
        bridge.emit("cold_pull_alert", {"alert": alert})
        (_, notice), (service, push) = core.services
        assert service == "notify.mobile_app_phone"
        assert push["title"] == notice["title"] == COLD_PULL_ALERTS[alert][0]
        assert notice["notification_id"].endswith("_cold_pull")
        assert "eveloper mode" not in push["message"]
    assert core.events == []
    bridge.emit("cold_pull", {"step": "pull", "alert": None})
    ((kind, data),) = core.events
    assert kind == "bambulab_bmcu_watcher_cold_pull"
    assert data["step"] == "pull"


def test_every_alert_has_a_text():
    source = Path(app.__file__).with_name("cold_pull.py").read_text(encoding="utf-8")
    for alert in COLD_PULL_ALERTS:
        assert f'self._alert("{alert}")' in source
    assert source.count('self._alert("') >= len(COLD_PULL_ALERTS)


def test_the_entities_go_away_when_switched_off(tmp_path):
    bridge, _, publisher = make_bridge(tmp_path)
    before = bridge.discovery_messages()
    bridge.retire("button", "abort_cold_pull")
    bridge.publish_discovery()
    gone = [topic for topic, payload in publisher.messages.items() if payload == ""]
    assert gone == [f"homeassistant/button/bambulab_bmcu_watcher_{SERIAL}/abort_cold_pull/config"]
    assert bridge.discovery_messages() == before


def test_the_last_calls_go_out_before_the_end():
    caller = BackgroundCaller()
    caller.start()
    done = []
    caller.submit("slow", lambda: (time.sleep(0.1), done.append(1)))
    caller.stop(2.0)
    assert done == [1]


# option ---------------------------------------------------------------------------------------


def test_the_option(tmp_path):
    assert config.from_mapping(VALID).cold_pull_enabled is False
    assert config.from_mapping({**VALID, "cold_pull_enabled": True}).cold_pull_enabled is True
    with pytest.raises(config.ConfigError, match="cold_pull_enabled"):
        config.from_mapping({**VALID, "cold_pull_enabled": "yes"})
    text = (Path(__file__).parents[1] / "config.yaml").read_text(encoding="utf-8")
    options, schema = text.split("\nschema:\n")
    assert "\n  cold_pull_enabled: false\n" in options
    assert "\n  cold_pull_enabled: bool\n" in schema


def test_the_end_without_a_confirmation(tmp_path, monkeypatch):
    rig = ColdRig(tmp_path)
    rig.online()
    rig.reach(Phase.FLOW)
    events = queue.Queue()
    for event in (Disconnected("x"), None, Message(REPORT, None, 1)):
        events.put(event)
    monkeypatch.setattr(app, "HEATER_OFF_SECONDS", 0.1)
    app.end_cold_pull(rig.cold, rig.watcher, events)
    assert rig.printer.gcodes[-1] == "M104 S0\n"
    assert rig.alerts() == ["not_off"]
    assert rig.marker()
