from bmcu_watcher import request_probe as rp
from bmcu_watcher.store import Store


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def make(tmp_path, clock=None, wall=None):
    store = Store(tmp_path / "state.json")
    return rp.RequestTopicProbe(store, clock or Clock(), wall or Clock()), store


def test_suback_ok_then_stable_becomes_active(tmp_path):
    clock = Clock()
    probe, store = make(tmp_path, clock)
    assert probe.should_subscribe
    probe.requested()
    assert probe.subscribed(True, "Granted QoS 0") is None
    clock.now += 5
    assert probe.tick() is None
    clock.now += 6
    assert probe.tick() == rp.ACTIVE
    assert probe.active
    assert store.get(rp.STORE_KEY)["status"] == rp.ACTIVE


def test_suback_failure_rejects_and_is_cached(tmp_path):
    probe, _ = make(tmp_path)
    probe.requested()
    assert probe.subscribed(False, "Unspecified error") == rp.REJECTED
    assert not probe.should_subscribe
    again, _ = make(tmp_path)
    assert again.status == rp.REJECTED
    assert not again.should_subscribe


def test_three_quick_disconnects_reject(tmp_path):
    clock = Clock()
    probe, _ = make(tmp_path, clock)
    for attempt in range(3):
        probe.requested()
        probe.subscribed(True, "ok")
        clock.now += 2
        result = probe.disconnected()
        assert result == (rp.REJECTED if attempt == 2 else None)
    assert not probe.should_subscribe
    assert "3x" in probe.reason


def test_disconnect_after_probe_window_is_not_a_strike(tmp_path):
    clock = Clock()
    probe, _ = make(tmp_path, clock)
    probe.requested()
    probe.subscribed(True, "ok")
    clock.now += 30
    assert probe.disconnected() is None
    assert probe.should_subscribe


def test_rejection_expires_after_a_day(tmp_path):
    wall = Clock()
    probe, _ = make(tmp_path, wall=wall)
    probe.subscribed(False, "refused")
    wall.now += rp.RECHECK_AFTER_SECONDS + 1
    again, _ = make(tmp_path, wall=wall)
    assert again.should_subscribe
    assert again.status == rp.UNKNOWN


def test_rejection_expires_without_a_restart(tmp_path):
    wall = Clock()
    probe, _ = make(tmp_path, wall=wall)
    probe.requested()
    probe.subscribed(False, "refused")
    wall.now += 3600
    assert not probe.should_subscribe
    wall.now += rp.RECHECK_AFTER_SECONDS
    assert probe.should_subscribe


def test_disconnect_before_suback_counts_as_strike(tmp_path):
    clock = Clock()
    probe, store = make(tmp_path, clock)
    probe.requested()
    clock.now += 1
    assert probe.disconnected() is None
    assert store.get(rp.STORE_KEY)["failures"] == 1


def test_no_suback_never_becomes_active(tmp_path):
    clock = Clock()
    probe, _ = make(tmp_path, clock)
    probe.requested()
    clock.now += 60
    assert probe.tick() is None
    assert probe.status == rp.UNKNOWN
