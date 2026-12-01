import json
import queue

from bmcu_watcher.events import ModeCommand
from bmcu_watcher.ha_bridge import STATUS_OPTIONS, HaBridge, HaMqtt
from bmcu_watcher.store import Store
from bmcu_watcher.supervisor import MqttService

SERIAL = "01P00A123456789"


class SyncCaller:
    def submit(self, label, call):
        call()


class FakeCore:
    def __init__(self):
        self.events = []
        self.services = []

    def fire_event(self, event_type, data):
        self.events.append((event_type, dict(data)))

    def call_service(self, domain, service, data):
        self.services.append((f"{domain}.{service}", dict(data)))


class FakePublisher:
    def __init__(self):
        self.messages = {}

    def publish(self, topic, payload, retain=False):
        assert retain
        self.messages[topic] = payload


def make(tmp_path, notify=None, mode="observe"):
    core = FakeCore()
    bridge = HaBridge(
        SERIAL,
        mode,
        Store(tmp_path / "state.json"),
        core=core,
        caller=SyncCaller(),
        notify_service=notify,
        wall_clock=lambda: 1_796_036_000.0,
    )
    publisher = FakePublisher()
    bridge.attach(publisher)
    return bridge, core, publisher


def state(publisher, key):
    return publisher.messages[f"bambulab_bmcu_watcher/{SERIAL}/{key}"]


def test_discovery_uses_own_namespace(tmp_path):
    bridge, _, _ = make(tmp_path)
    messages = bridge.discovery_messages()
    assert len(messages) == 8
    ids = []
    for topic, payload in messages:
        assert topic.startswith(f"homeassistant/{topic.split('/')[1]}/bambulab_bmcu_watcher_")
        assert payload["unique_id"].startswith(f"bambulab_bmcu_watcher_{SERIAL}_")
        assert payload["default_entity_id"].split(".", 1)[1].startswith("bmcu_watcher_")
        assert payload["device"]["name"] == f"BMCU Watcher ({SERIAL})"
        assert payload["availability_topic"] == f"bambulab_bmcu_watcher/{SERIAL}/availability"
        assert "via_device" not in payload["device"]
        ids.append(payload["default_entity_id"])
    assert "sensor.bmcu_watcher_status" in ids
    assert "select.bmcu_watcher_mode" in ids
    assert not any("bambu_lab" in i or "bambuddy" in i for i in ids)
    status = dict(messages)[
        "homeassistant/sensor/bambulab_bmcu_watcher_01P00A123456789/status/config"
    ]
    assert status["options"] == STATUS_OPTIONS
    retries = next(p for _, p in messages if p["default_entity_id"].endswith("retries_total"))
    assert retries["state_class"] == "total_increasing"


def test_status_follows_events(tmp_path):
    bridge, _, publisher = make(tmp_path, mode="retry")
    bridge.emit("connected", {})
    assert state(publisher, "status") == "watching"
    assert state(publisher, "connected") == "ON"
    bridge.emit("request_topic", {"status": "rejected"})
    assert state(publisher, "request_topic") == "OFF"
    bridge.emit("error", {"code": "0500_409D", "print_error": 83902621, "job": "Cube"})
    assert state(publisher, "last_error") == "0500_409D"
    attributes = json.loads(state(publisher, "last_error/attributes"))
    assert attributes["job"] == "Cube"
    assert attributes["time"].startswith("2026-11-30")
    bridge.emit("retry", {"job": "Cube", "attempt": 1, "max_retries": 3})
    assert state(publisher, "status") == "retrying"
    bridge.emit("resend", {"job": "Cube", "attempt": 1})
    assert state(publisher, "retries_total") == "1"
    bridge.emit("success", {"job": "Cube", "attempts": 1, "reason": "running"})
    assert state(publisher, "status") == "watching"
    assert state(publisher, "retries_success_total") == "1"
    bridge.emit("exhausted", {"job": "Cube", "attempts": 3, "reason": "x"})
    assert state(publisher, "status") == "exhausted"
    bridge.emit("dispatch", {"job": "Next"})
    assert state(publisher, "status") == "watching"
    bridge.emit("developer_mode_required", {})
    bridge.emit("disconnected", {"reason": "lost"})
    assert state(publisher, "status") == "developer_mode_required"
    assert state(publisher, "connected") == "OFF"
    assert state(publisher, "mode") == "retry"


def test_counters_survive_restart(tmp_path):
    bridge, _, _ = make(tmp_path)
    bridge.emit("resend", {})
    bridge.emit("resend", {})
    bridge.emit("success", {})
    again, _, publisher = make(tmp_path)
    again.publish_states()
    assert state(publisher, "retries_total") == "2"
    assert state(publisher, "retries_success_total") == "1"


def test_ha_events_are_fired(tmp_path):
    bridge, core, _ = make(tmp_path)
    bridge.emit("error", {"code": "0500_409D", "job": "Cube", "nested": {"x": 1}})
    bridge.emit("retry", {"attempt": 1})
    bridge.emit("resend", {"attempt": 1})
    bridge.emit("success", {"attempts": 1})
    bridge.emit("aborted", {"reason": "x"})
    types = [t for t, _ in core.events]
    assert types == [
        "bambulab_bmcu_watcher_error",
        "bambulab_bmcu_watcher_retry",
        "bambulab_bmcu_watcher_success",
        "bambulab_bmcu_watcher_aborted",
    ]
    assert core.events[0][1] == {"serial": SERIAL, "code": "0500_409D", "job": "Cube"}


def test_notifications_on_exhausted_and_developer_mode(tmp_path):
    bridge, core, _ = make(tmp_path, notify="notify.mobile_app_phone")
    bridge.emit("exhausted", {"job": "Cube", "attempts": 3, "reason": "still failing"})
    bridge.emit("developer_mode_required", {})
    services = [s for s, _ in core.services]
    assert services == [
        "persistent_notification.create",
        "notify.mobile_app_phone",
        "persistent_notification.create",
        "notify.mobile_app_phone",
    ]
    assert "retry for 'Cube' gave up: still failing" in core.services[0][1]["message"]
    assert "developer mode" in core.services[2][1]["message"]


def test_no_core_means_no_calls(tmp_path):
    bridge = HaBridge(SERIAL, "observe", Store(tmp_path / "s.json"), core=None, caller=None)
    bridge.emit("exhausted", {"job": "Cube"})  # must not raise
    bridge.publish_states()  # no publisher attached: no-op


class FakeMessage:
    def __init__(self, topic, payload):
        self.topic = topic
        self.payload = payload.encode()


def test_mode_select_command_goes_to_the_main_loop(tmp_path):
    bridge, _, _ = make(tmp_path)
    events = queue.Queue()
    ha = HaMqtt(MqttService("localhost", 1883, None, None, False), bridge, events)
    ha._on_message(None, None, FakeMessage(f"bambulab_bmcu_watcher/{SERIAL}/mode/set", "retry"))
    ha._on_message(None, None, FakeMessage(f"bambulab_bmcu_watcher/{SERIAL}/mode/set", "bogus"))
    assert events.get_nowait() == ModeCommand("retry")
    assert events.empty()


def test_exhausted_survives_a_reconnect(tmp_path):
    bridge, _, publisher = make(tmp_path)
    bridge.emit("connected", {})
    bridge.emit("exhausted", {"job": "Cube", "attempts": 3, "reason": "x"})
    bridge.emit("disconnected", {"reason": "lost"})
    assert state(publisher, "status") == "disconnected"
    bridge.emit("connected", {})
    assert state(publisher, "status") == "exhausted"


def test_timeout_notification_does_not_count_resends(tmp_path):
    bridge, core, _ = make(tmp_path)
    reason = "the printer did not become ready within 20 s"
    bridge.emit("exhausted", {"job": "Cube", "attempts": 0, "reason": reason})
    message = core.services[0][1]["message"]
    assert reason in message
    assert "0 resends" not in message


def test_stop_without_connection_does_not_raise(tmp_path):
    bridge, _, _ = make(tmp_path)
    ha = HaMqtt(MqttService("localhost", 1883, None, None, False), bridge, queue.Queue())
    ha.stop()


def test_feed_dropouts_sensor_and_events(tmp_path):
    bridge, core, publisher = make(tmp_path)
    bridge.emit("connected", {})
    bridge.emit("feed_reset", {"job": "Zaunklemme"})
    warning = {"ams": "A", "slot": 1, "duration_s": 2.1, "dropouts": 1, "job": "Zaunklemme"}
    bridge.emit("feed_warning", {**warning, "layer": 126})
    bridge.emit("feed_warning", {**warning, "dropouts": 2, "duration_s": 1.7})
    assert state(publisher, "feed_dropouts") == "2"
    attributes = json.loads(state(publisher, "feed_dropouts/attributes"))
    assert attributes["job"] == "Zaunklemme"
    assert attributes["last_slot"] == 1
    assert attributes["last_duration_s"] == 1.7
    assert attributes["total"] == 2
    assert attributes["last_dropout"].endswith("+00:00")

    bridge.emit("runout", {"slot": 1, "slot_reports_spool": True, "job": "Zaunklemme"})
    attributes = json.loads(state(publisher, "feed_dropouts/attributes"))
    assert attributes["runout_slot"] == 1
    assert attributes["runout_slot_reports_spool"] is True

    bridge.emit("feed_reset", {"job": "Deckel"})
    assert state(publisher, "feed_dropouts") == "0"
    assert json.loads(state(publisher, "feed_dropouts/attributes")) == {"job": "Deckel", "total": 2}

    types = [t for t, _ in core.events]
    assert types == [
        "bambulab_bmcu_watcher_feed_warning",
        "bambulab_bmcu_watcher_feed_warning",
        "bambulab_bmcu_watcher_runout",
    ]
    assert core.events[0][1]["serial"] == SERIAL
    assert core.services == []

    again, _, _ = make(tmp_path)
    assert again.state["feed_dropouts_total"] == 2
    assert again.state["retries_total"] == 0
