"""The guided cold pull against a printer that only exists here."""

import itertools
import json
import re
from dataclasses import asdict
from pathlib import Path

import pytest

from bmcu_watcher import cold_pull as cp
from bmcu_watcher import web
from bmcu_watcher.cold_pull import CONFIRMATIONS, ColdPull, ColdPullError, Phase, Settings
from bmcu_watcher.events import RecordingReporter
from bmcu_watcher.load_retry import LoadRetry
from bmcu_watcher.printer_mqtt import Disconnected
from bmcu_watcher.retry import RetrySettings
from bmcu_watcher.store import Store
from conftest import REPORT, FakeLink
from conftest import Rig as WatcherRig

BASE = "bambulab_bmcu_watcher/01P00A123456789"
MELT, PULL = 230, 70
BMCU = 0x0500409D
HMS_VERIFY = [{"attr": 0x05000500, "code": 0x00010007}]
ALLOWED = re.compile(r"M104 S(\d+)\n|M83\nG0 E(-?\d+\.\d) F\d+\n")


class Printer(FakeLink):
    """A printer with a nozzle that heats and cools; it reports only what changed."""

    def __init__(self):
        super().__init__()
        self.rig = None
        self.nozzle, self.target = 25.0, 0
        self.online = True
        self.accepts = True  # developer mode
        self.takes_heat = True
        self.off_shows = 0
        self.heats = 4.0  # °C per second
        self.cools = 1.5
        self.state = "IDLE"
        self.sent: list[tuple[float, str]] = []
        self.fast: list[bool] = []
        self.reconnects = 0
        self.waited = 0

    def publish(self, payload):
        if not self.online:
            return False
        super().publish(payload)
        body = next(iter(payload.values()))
        if body["command"] == "pushall":
            self.full = True
        if body["command"] == "gcode_line":
            self.sent.append((self.rig.clock.now, body["param"]))
            if self.accepts and self.takes_heat and body["param"].startswith("M104 S"):
                target = int(body["param"][6:])
                self.target = target or self.off_shows
        return True

    def publish_and_wait(self, payload, timeout):
        self.waited += 1
        return self.publish(payload)

    def set_fast_reconnect(self, fast):
        self.fast.append(fast)

    def reconnect(self):
        self.reconnects += 1

    @property
    def gcodes(self):
        return [gcode for _, gcode in self.sent]

    @property
    def feeds(self):
        return [float(g.split("E")[1].split()[0]) for g in self.gcodes if "G0" in g]

    def physics(self, seconds):
        goal = max(self.target, 25)
        if self.nozzle < goal:
            self.nozzle = min(goal, self.nozzle + self.heats * seconds)
        else:
            self.nozzle = max(goal, self.nozzle - self.cools * seconds)


class Rig(WatcherRig):
    def __init__(self, tmp_path, *, enabled=True, retry=True, link=None):
        self.told = RecordingReporter()
        super().__init__(tmp_path, RetrySettings(countdown_seconds=3) if retry else None)
        self.printer = link or Printer()
        self.printer.rig = self
        self.link = self.printer
        self.watcher._link = self.printer
        self.retry._link = self.printer
        self.make(enabled)
        self.silent = False

    def make(self, enabled=True):
        self.cold = ColdPull(
            BASE,
            self.printer,
            self.watcher,
            self.store,
            self.diag,
            enabled=enabled,
            rejected=lambda: self.retry.developer_mode_required,
            on_sent=self.retry.command_sent,
            reporter=self.told,
            clock=self.clock,
        )
        self.watcher.observer = self.cold
        self.retry.hold = self.cold.hold

    def full_report(self, **fields):
        self.report(
            gcode_state=self.printer.state,
            nozzle_temper=self.printer.nozzle,
            nozzle_target_temper=self.printer.target,
            print_error=fields.pop("print_error", 0),
            **fields,
        )

    def online(self):
        self.printer.online = True
        self.connect(request_granted=None)
        self.watcher.tick()
        self.full_report()
        self.cold.tick()

    def offline(self):
        self.printer.online = False
        self.watcher.handle(Disconnected("gone"))
        self.cold.tick()

    def second(self, seconds=1.0):
        """One second of printer and main loop."""
        for _ in range(round(seconds * 2)):
            self.clock.now += 0.5
            self.wall.now += 0.5
            self.printer.physics(0.5)
            if not self.silent and self.printer.online:
                self.report(
                    nozzle_temper=self.printer.nozzle, nozzle_target_temper=self.printer.target
                )
            self.watcher.tick()
            self.cold.tick()

    def until(self, phase, seconds=1200):
        for _ in range(seconds):
            if self.cold.phase is phase:
                return
            self.second()
        raise AssertionError(f"still {self.cold.phase} ({self.cold._reason}), not {phase}")

    def act(self, action, **body):
        self.cold.act(action, {"step": self.cold.step, **body})

    def start(self, **settings):
        settings = {**asdict(self.cold.settings), **settings}
        self.act("start", settings=settings, confirmed=list(CONFIRMATIONS))
        self.cold.tick()

    def reach(self, phase):
        """Go through the steps up to this one."""
        self.start()
        for step, action in (
            (Phase.HEATING, None),
            (Phase.PUSHING, None),
            (Phase.FLOW, "flow_yes"),
            (Phase.COOLING, None),
            (Phase.PULL, "pulled"),
            (Phase.STOPPING, None),
            (Phase.RESULT, None),
        ):
            self.until(step)
            if step is phase:
                return
            if action:
                self.act(action)
                self.cold.tick()

    def marker(self):
        return Store(self.store._path).get(cp.STORE_KEY)

    def alerts(self):
        return [data["alert"] for kind, data in self.told.events if kind == "cold_pull_alert"]

    def check_commands(self):
        """What must hold for everything that was ever sent."""
        for gcode in self.printer.gcodes:
            match = ALLOWED.fullmatch(gcode)
            assert match, gcode
            if match[1]:
                assert int(match[1]) <= 260
            else:
                assert 0 < abs(float(match[2])) <= 10
        times = [at for at, _ in self.printer.sent]
        assert all(b - a >= 2 for a, b in itertools.pairwise(times))


@pytest.fixture
def rig(tmp_path):
    rig = Rig(tmp_path)
    rig.online()
    yield rig
    rig.check_commands()


HEATED = [Phase.HEATING, Phase.PUSHING, Phase.FLOW, Phase.COOLING, Phase.PULL]
RUNNING = [*HEATED, Phase.STOPPING]


# the whole way ------------------------------------------------------------------------


def test_the_whole_way(rig):
    rig.start()
    assert rig.marker() == {"running": True, "targets": [MELT, PULL]}
    assert rig.printer.gcodes == ["M104 S230\n"]
    rig.until(Phase.FLOW)
    assert rig.printer.feeds == [10.0] * 5
    rig.act("flow_yes")
    rig.until(Phase.PULL)
    assert rig.printer.target == PULL
    nudges = rig.printer.feeds[5:]
    assert nudges and set(nudges) == {2.0} and sum(nudges) <= 40
    rig.act("retract")
    rig.second(3)
    assert rig.printer.feeds[-1] == -10.0
    rig.act("pulled")
    rig.until(Phase.RESULT)
    assert rig.printer.target == 0
    assert rig.marker() is None
    rig.act("clean")
    assert (rig.cold.phase, rig.cold.outcome) == (Phase.IDLE, "success")
    assert rig.alerts() == []
    steps = [d["step"] for k, d in rig.told.events if k == "cold_pull"]
    assert steps == ["heating", "pushing", "flow", "cooling", "pull", "stopping", "result", "idle"]
    assert rig.printer.fast == [True, False, False]
    rig.act("close")
    assert (rig.cold.outcome, rig.cold.round) == (None, 1)


def test_nudges_stay_between_200_and_160_degrees(rig):
    seen = []
    rig.printer.on_publish = lambda p: seen.append((p, rig.printer.nozzle))
    rig.reach(Phase.PULL)
    nudged = [n for p, n in seen if p.get("print", {}).get("param", "").startswith("M83\nG0 E2.0")]
    assert nudged and max(nudged) <= 200.5 and min(nudged) >= 159
    pushed = [n for p, n in seen if "E10.0" in p.get("print", {}).get("param", "")]
    assert len(pushed) == 5 and min(pushed) >= 220


def test_the_nudges_have_a_limit_and_a_stop(rig):
    rig.printer.cools = 0.1
    rig.reach(Phase.COOLING)
    rig.second(500)
    assert sum(rig.printer.feeds[5:]) == 40


def test_no_more_filament_comes(rig):
    rig.printer.cools = 0.2
    rig.reach(Phase.COOLING)
    while len(rig.printer.feeds) < 7:
        rig.second()
    rig.act("nudge_stop")
    rig.second(60)
    assert len(rig.printer.feeds) == 7
    assert rig.cold.phase is Phase.COOLING


def test_push_again_only_once(rig):
    rig.reach(Phase.FLOW)
    rig.act("flow_again")
    rig.second()
    rig.until(Phase.FLOW)
    assert rig.printer.feeds == [10.0] * 10
    assert rig.cold.view()["may_push_again"] is False
    with pytest.raises(ColdPullError, match="no more filament"):
        rig.act("flow_again")


def test_retract_needs_a_cold_nozzle_and_has_a_limit(rig):
    rig.reach(Phase.PULL)
    rig.printer.nozzle = 90.0
    rig.printer.cools = 0
    rig.second()
    with pytest.raises(ColdPullError, match="too hot"):
        rig.act("retract")
    rig.printer.nozzle = 74.0
    rig.second()
    rig.act("retract")
    with pytest.raises(ColdPullError, match="last move"):
        rig.act("retract")
    for _ in range(2):
        rig.second(5)
        rig.act("retract")
    rig.second(5)
    assert rig.printer.feeds.count(-10.0) == 3
    with pytest.raises(ColdPullError, match="by hand"):
        rig.act("retract")


def test_a_refused_retract_or_nudge_is_no_reason_to_stop(rig):
    """Firmware may ignore or refuse extruder moves below 170 °C."""
    rig.reach(Phase.PULL)
    rig.act("retract")
    rig.second()
    rig.report_answer("fail")
    rig.second(3)
    assert rig.cold.phase is Phase.PULL


def _report_answer(self, result):
    body = {**self.printer.published[-1]["print"], "result": result, "reason": "x"}
    self.watcher._on_response("gcode_line", body)


Rig.report_answer = _report_answer


def test_rounds(rig):
    for number in range(1, 6):
        assert rig.cold.round == number
        rig.reach(Phase.RESULT)
        if number < 5:
            rig.act("torn" if number == 1 else "again")
            assert rig.cold.phase is Phase.IDLE
            assert rig.cold.settings.pull == 75
    with pytest.raises(ColdPullError, match="five rounds"):
        rig.act("again")
    rig.act("clean")


def test_a_series_is_forgotten_after_a_while(rig):
    rig.reach(Phase.RESULT)
    rig.act("again")
    rig.second(1810)
    assert (rig.cold.round, rig.cold.settings) == (1, Settings())


# starting -----------------------------------------------------------------------------


def test_every_point_must_be_confirmed(rig):
    for missing in CONFIRMATIONS:
        with pytest.raises(ColdPullError, match="confirm"):
            rig.act("start", settings={}, confirmed=[c for c in CONFIRMATIONS if c != missing])
    with pytest.raises(ColdPullError, match="confirm"):
        rig.act("start", settings={})
    assert rig.printer.sent == []


@pytest.mark.parametrize(
    "settings",
    [
        {"melt": 261},
        {"melt": 199},
        {"melt": "230"},
        {"melt": True},
        {"melt": 230.5},
        {"pull": 120},
        {"pull": 40},
        {"retract": 11},
        {"nudge": 4},
        {"push_speed": 500},
        None,
    ],
)
def test_values_out_of_range(rig, settings):
    with pytest.raises(ColdPullError, match="out of range"):
        rig.act("start", settings=settings, confirmed=list(CONFIRMATIONS))
    assert rig.cold.phase is Phase.IDLE
    assert rig.printer.sent == []


def test_260_is_the_end_in_the_code_as_well(rig):
    assert cp.LIMITS["melt"][1] == cp.MAX_NOZZLE == 260
    for target in (-1, 261, 300):
        with pytest.raises(ValueError, match="out of range"):
            cp.heat_gcode(target)
    for length in (0, 10.5, -11, 50):
        with pytest.raises(ValueError, match="out of range"):
            cp.feed_gcode(length, 60)


@pytest.mark.parametrize("state", ["RUNNING", "PREPARE", "PAUSE", "SLICING", "INIT"])
def test_no_start_unless_idle(rig, state):
    rig.report(gcode_state=state)
    with pytest.raises(ColdPullError, match="not idle"):
        rig.start()


def test_no_start_with_an_error_a_retry_or_an_old_report(rig):
    rig.report(print_error=0x07008005)
    with pytest.raises(ColdPullError, match="shows an error"):
        rig.start()
    rig.report(print_error=0)
    rig.cold._start_blocker = lambda: "a retry is in progress"
    with pytest.raises(ColdPullError, match="retry"):
        rig.start()
    rig.cold._start_blocker = lambda: None
    rig.silent = True
    rig.second(25)
    before = rig.printer.commands().count("pushall")
    with pytest.raises(ColdPullError, match="not known yet"):
        rig.start()
    rig.watcher.tick()
    assert rig.printer.commands().count("pushall") == before + 1
    rig.offline()
    with pytest.raises(ColdPullError, match="not connected"):
        rig.start()
    assert rig.printer.sent == []


def test_no_start_right_after_a_print_job_was_sent(rig):
    rig.watcher._on_response("project_file", {"result": "success", "url": "ftp://a.3mf"})
    with pytest.raises(ColdPullError, match="not idle"):
        rig.start()


def test_no_start_when_the_marker_cannot_be_saved(rig, tmp_path):
    rig.store._path = tmp_path / "state.json" / "nowhere" / "state.json"
    (tmp_path / "state.json").write_text("{}")
    with pytest.raises(ColdPullError, match="cannot be saved"):
        rig.start()
    rig.second(3)
    assert rig.printer.sent == []


def test_an_old_page_cannot_press_a_button(rig):
    old = rig.cold.step
    rig.reach(Phase.FLOW)
    with pytest.raises(ColdPullError, match="out of date"):
        rig.cold.act("flow_yes", {"step": old})
    with pytest.raises(ColdPullError, match="out of date"):
        rig.cold.act("flow_yes", {})
    with pytest.raises(ColdPullError, match="not possible in this step"):
        rig.act("start", settings={}, confirmed=list(CONFIRMATIONS))
    rig.cold.act("abort", {})  # stopping works from any page
    assert rig.cold.phase is Phase.STOPPING


# stopping -----------------------------------------------------------------------------


@pytest.mark.parametrize("phase", HEATED)
@pytest.mark.parametrize("way", ["page", "home assistant"])
def test_stop_in_every_step(rig, phase, way):
    rig.reach(phase)
    pressed = rig.clock.now
    if way == "page":
        rig.act("abort")
    else:
        assert rig.cold.handle("abort_cold_pull", "PRESS")
    rig.second(2.5)
    at, gcode = rig.printer.sent[-1]
    assert gcode == "M104 S0\n"
    assert at - pressed <= 2.5
    count = len(rig.printer.sent)
    rig.until(Phase.IDLE)
    assert rig.cold.outcome == "aborted"
    assert rig.printer.target == 0
    assert rig.marker() is None
    assert len(rig.printer.sent) == count


def test_stop_while_switching_off_or_at_the_end(rig):
    rig.reach(Phase.STOPPING)
    rig.act("abort")
    rig.until(Phase.IDLE)
    assert rig.cold.outcome == "aborted"
    rig.act("close")
    rig.reach(Phase.RESULT)
    rig.act("abort")
    assert rig.cold.outcome == "aborted"
    rig.act("abort")  # nothing runs
    assert not rig.cold.handle("another_key", "PRESS")


def test_38_degrees_count_as_off(rig):
    rig.printer.off_shows = 38
    rig.reach(Phase.FLOW)
    rig.act("abort")
    rig.until(Phase.IDLE, 20)
    assert rig.alerts() == []


def test_off_is_repeated_until_the_printer_reports_it(rig):
    rig.reach(Phase.FLOW)
    rig.printer.takes_heat = False
    rig.act("abort")
    rig.second(120)
    assert rig.cold.phase is Phase.STOPPING
    assert rig.marker()["running"] is True
    assert rig.printer.gcodes.count("M104 S0\n") >= 4
    assert rig.alerts() == ["not_off"]
    rig.printer.takes_heat = True
    rig.until(Phase.IDLE, 60)
    assert rig.printer.target == 0


def test_another_temperature_set_at_the_printer_ends_the_fight(rig):
    rig.reach(Phase.FLOW)
    rig.printer.takes_heat = False
    rig.printer.target = 190
    rig.until(Phase.IDLE, 60)
    assert rig.cold.outcome == "not_off"
    assert rig.printer.gcodes.count("M104 S0\n") == 3
    assert rig.alerts() == ["not_off"]


# limits and problems ------------------------------------------------------------------


def stopped(rig, outcome, seconds=20):
    rig.until(Phase.IDLE, seconds)
    assert rig.cold.outcome == outcome
    assert rig.printer.gcodes[-1] == "M104 S0\n"
    assert rig.printer.target == 0
    assert rig.marker() is None


def test_heating_takes_too_long(rig):
    rig.printer.heats = 0.1
    rig.start()
    rig.second(299)
    assert rig.cold.phase is Phase.HEATING
    rig.second(3)
    stopped(rig, "timeout")


def test_pushing_takes_too_long(rig):
    rig.reach(Phase.PUSHING)
    rig.printer.physics = lambda _seconds: None
    rig.printer.nozzle = 160.0
    fed = len(rig.printer.feeds)
    rig.second(179)
    assert rig.cold.phase is Phase.PUSHING
    assert len(rig.printer.feeds) == fed  # too cold to push
    rig.second(3)
    stopped(rig, "timeout")


@pytest.mark.parametrize(
    ("phase", "seconds"), [(Phase.FLOW, 180), (Phase.COOLING, 900), (Phase.PULL, 600)]
)
def test_the_other_steps_take_too_long(rig, phase, seconds):
    rig.reach(phase)
    if phase is Phase.COOLING:
        rig.printer.cools = 0
    rig.second(seconds - 2)
    assert rig.cold.phase is phase
    rig.second(4)
    stopped(rig, "timeout")


def test_nobody_answers_the_last_question(rig):
    rig.reach(Phase.RESULT)
    rig.second(1802)
    assert (rig.cold.phase, rig.cold.outcome) == (Phase.IDLE, "timeout")


def test_ten_minutes_hot_at_most(rig):
    rig.printer.heats = 0.8
    rig.start(push_speed=30)
    rig.until(Phase.FLOW)
    rig.second(170)
    rig.act("flow_again")
    rig.until(Phase.STOPPING)
    assert rig.clock.now - rig.printer.sent[0][0] <= 602
    stopped(rig, "timeout")


def test_the_printer_ignores_the_temperature(rig):
    rig.printer.takes_heat = False
    rig.start()
    rig.second(12)
    assert rig.cold.phase is Phase.STOPPING
    assert rig.printer.gcodes == ["M104 S230\n", "M104 S0\n"]
    rig.until(Phase.IDLE, 20)
    assert rig.cold.outcome == "not_applied"


def test_developer_mode_off(rig):
    rig.printer.takes_heat = False
    rig.start()
    rig.second()
    rig.report(hms=HMS_VERIFY)
    assert rig.retry.developer_mode_required
    rig.until(Phase.IDLE, 20)
    assert rig.cold.outcome == "developer_mode"


@pytest.mark.parametrize("phase", [Phase.HEATING, Phase.PUSHING])
def test_a_refused_command(rig, phase):
    rig.reach(phase)
    if phase is Phase.PUSHING:
        while not rig.printer.feeds:
            rig.second()
    rig.report_answer("fail")
    rig.second(3)
    stopped(rig, "rejected")


def test_answers_to_others_do_not_matter(rig):
    rig.reach(Phase.HEATING)
    rig.watcher._on_response("gcode_line", {"sequence_id": "0", "result": "fail"})
    rig.report_answer("success")
    rig.second(3)
    assert rig.cold.phase is Phase.HEATING


def test_someone_switches_the_heater_off_at_the_printer(rig):
    rig.reach(Phase.FLOW)
    rig.printer.target = 0
    rig.second(3)
    stopped(rig, "switched_off")


def test_someone_else_changes_the_temperature(rig):
    rig.reach(Phase.PULL)
    rig.printer.target = 220
    rig.second(3)
    stopped(rig, "target_changed")


def test_a_printer_error(rig):
    rig.reach(Phase.COOLING)
    rig.report(print_error=0x03008001)
    rig.second(3)
    stopped(rig, "printer_error")


def test_too_hot_and_no_temperature(rig):
    rig.reach(Phase.FLOW)
    rig.printer.nozzle = 290.0
    rig.second(3)
    stopped(rig, "too_hot")
    rig.act("close")
    rig.printer.nozzle = 25.0
    rig.second()
    rig.reach(Phase.FLOW)
    rig.report(nozzle_temper="?")
    rig.cold.tick()
    assert rig.cold.phase is Phase.STOPPING


@pytest.mark.parametrize("phase", RUNNING)
def test_an_error_in_the_app(rig, phase, monkeypatch, caplog):
    rig.reach(phase)

    def broken(*_args):
        raise RuntimeError("boom")

    count = len(rig.printer.sent)
    monkeypatch.setattr(rig.cold, "_problem", broken)
    monkeypatch.setattr(rig.cold, "_tick_stopping", broken)
    rig.second(4)
    assert rig.printer.target == 0
    assert set(rig.printer.gcodes[count:]) <= {"M104 S0\n"}
    assert "boom" in caplog.text
    monkeypatch.undo()
    rig.until(Phase.IDLE, 30)
    assert rig.cold.outcome == "error"


# connection ---------------------------------------------------------------------------


@pytest.mark.parametrize("phase", RUNNING)
@pytest.mark.parametrize("how", ["dropped", "silent"])
def test_connection_lost(rig, phase, how):
    rig.reach(phase)
    count = len(rig.printer.sent)
    if how == "dropped":
        rig.offline()
    else:
        rig.silent = True
        rig.second(21)
        assert rig.printer.reconnects == 1
        count = len(rig.printer.sent)
        rig.offline()
    assert rig.cold.phase is Phase.LOST
    assert rig.alerts() == ["connection_lost"]
    rig.second(60)
    assert len(rig.printer.sent) == count  # nothing without a connection
    rig.silent = True
    pushalls = rig.printer.commands().count("pushall")
    rig.printer.online = True
    rig.connect(request_granted=None)
    rig.watcher.tick()
    rig.cold.tick()
    assert rig.printer.commands().count("pushall") == pushalls + 1  # not five minutes later
    rig.report(nozzle_temper=rig.printer.nozzle)
    rig.second(3)
    assert len(rig.printer.sent) == count  # not before the printer told whether it prints
    rig.silent = False
    rig.full_report()
    rig.second(3)
    assert rig.printer.gcodes[count:] == ["M104 S0\n"]
    rig.until(Phase.IDLE, 60)
    assert rig.cold.outcome == "connection_lost"
    assert rig.printer.target == 0
    assert rig.marker() is None


def test_connection_lost_after_stop_was_pressed(rig):
    rig.reach(Phase.FLOW)
    rig.offline()
    rig.act("abort")
    rig.online()
    rig.until(Phase.IDLE, 60)
    assert rig.cold.outcome == "aborted"


def test_a_command_that_cannot_be_sent_is_a_lost_connection(rig):
    rig.reach(Phase.FLOW)
    rig.printer.online = False
    rig.act("abort")
    rig.second(5)
    assert rig.cold.phase is Phase.LOST
    rig.online()
    rig.until(Phase.IDLE, 60)
    assert rig.printer.target == 0


def test_a_connection_that_stays_silent_is_renewed(rig):
    rig.reach(Phase.FLOW)
    rig.silent = True
    rig.second(21)
    rig.watcher.handle(Disconnected("dropped"))
    rig.connect(request_granted=None)
    rig.second(50)
    assert rig.printer.reconnects == 1
    rig.second(20)
    assert rig.printer.reconnects == 2


def test_the_request_topic_is_left_alone_meanwhile(rig):
    rig.reach(Phase.FLOW)
    rig.offline()
    rig.printer.subscriptions.clear()
    rig.online()
    assert rig.printer.subscriptions == [REPORT]


def test_a_lost_connection_at_the_last_question_does_not_matter(rig):
    rig.reach(Phase.RESULT)
    rig.offline()
    rig.second(30)
    assert rig.cold.phase is Phase.RESULT
    assert rig.alerts() == []


# prints started by someone else -------------------------------------------------------


@pytest.mark.parametrize("phase", RUNNING)
def test_a_print_starts(rig, phase):
    rig.reach(phase)
    count = len(rig.printer.sent)
    rig.printer.state = "PREPARE"
    rig.report(gcode_state="PREPARE")
    rig.second()
    assert rig.alerts() == ["print_started"]
    rig.act("abort")
    rig.printer.target = 220
    rig.second(30)
    rig.report(gcode_state="RUNNING")
    rig.second(120)
    assert len(rig.printer.sent) == count  # not even "heater off"
    assert (rig.cold.phase, rig.cold.outcome) == (Phase.IDLE, "print_started")
    assert rig.marker() is None


def test_a_print_with_our_temperature(rig):
    rig.reach(Phase.FLOW)
    count = len(rig.printer.sent)
    rig.report(gcode_state="RUNNING")
    rig.second(50)
    assert rig.cold.phase is Phase.YIELDED
    rig.second(15)
    assert rig.cold.phase is Phase.IDLE
    assert len(rig.printer.sent) == count


def test_a_print_that_fails_to_start_leaves_no_hot_nozzle(rig):
    """The BMCU start error is why this app exists, so this will happen."""
    rig.reach(Phase.FLOW)
    count = len(rig.printer.sent)
    job = {
        "sequence_id": "20001",
        "result": "success",
        "url": "ftp:///cube.gcode.3mf",
        "param": "Metadata/plate_1.gcode",
        "subtask_name": "cube",
        "ams_mapping": [0],
    }
    rig.watcher._on_response("project_file", job)
    rig.second()
    assert rig.cold.phase is Phase.YIELDED
    rig.report(gcode_state="PREPARE", subtask_name="cube")
    rig.second(3)
    assert len(rig.printer.sent) == count
    published = len(rig.printer.published)
    rig.report(gcode_state="FAILED", print_error=BMCU)
    assert rig.retry.phase == "idle"  # no retry: the tube is off
    rig.second(3)
    assert rig.printer.gcodes[count:] == ["M104 S0\n"]
    rig.until(Phase.IDLE, 20)
    rig.second(300)
    assert rig.printer.target == 0
    assert {p["print"]["command"] for p in rig.printer.published[published:] if "print" in p} == {
        "gcode_line"
    }


def test_a_print_job_that_never_starts(rig):
    rig.reach(Phase.FLOW)
    rig.cold.on_dispatch()
    rig.second(29)
    assert rig.cold.phase is Phase.YIELDED
    rig.second(4)
    assert rig.printer.target == 0


def test_a_print_started_while_the_connection_was_gone(rig):
    rig.reach(Phase.FLOW)
    count = len(rig.printer.sent)
    rig.offline()
    rig.printer.state = "RUNNING"
    rig.printer.target = 215
    rig.online()
    rig.second(30)
    assert rig.cold.outcome == "print_started"
    assert len(rig.printer.sent) == count


def test_a_print_during_the_last_question(rig):
    rig.reach(Phase.RESULT)
    rig.report(gcode_state="PREPARE")
    rig.second()
    assert rig.cold.outcome == "print_started"
    assert rig.alerts() == ["print_started"]


# restart of the app -------------------------------------------------------------------


def restart(rig, enabled=True):
    rig.clock.now += 5
    rig.watcher.connected = False
    rig.told.events.clear()
    rig.make(enabled)
    rig.watcher.observer = rig.cold


@pytest.mark.parametrize("phase", HEATED)
@pytest.mark.parametrize("enabled", [True, False])
def test_after_a_crash_only_switch_off(rig, phase, enabled):
    rig.reach(phase)
    count = len(rig.printer.sent)
    restart(rig, enabled)
    assert rig.cold.phase is Phase.LOST
    assert rig.cold.hold()
    rig.online()
    rig.until(Phase.IDLE, 60)
    assert rig.printer.gcodes[count:] == ["M104 S0\n"]
    assert rig.cold.outcome == "restarted"
    assert rig.alerts() == ["restarted"]
    assert rig.marker() is None


@pytest.mark.parametrize(("state", "target"), [("IDLE", 0), ("IDLE", 200), ("RUNNING", 220)])
def test_after_a_crash_hands_off_what_is_not_ours(rig, state, target):
    rig.reach(Phase.FLOW)
    count = len(rig.printer.sent)
    restart(rig)
    rig.printer.state, rig.printer.target = state, target
    rig.online()
    rig.second(10)
    assert rig.cold.phase is Phase.IDLE
    assert len(rig.printer.sent) == count
    assert rig.marker() is None


def test_after_a_crash_a_running_print_keeps_our_temperature(rig):
    rig.reach(Phase.FLOW)
    count = len(rig.printer.sent)
    restart(rig)
    rig.printer.state = "RUNNING"
    rig.online()
    rig.second(90)
    assert len(rig.printer.sent) == count


def test_a_broken_marker_still_switches_off(rig):
    rig.store.set(cp.STORE_KEY, {"running": True, "targets": "?"})
    rig.printer.target = MELT
    restart(rig)
    rig.online()
    rig.until(Phase.IDLE, 60)
    assert rig.printer.target == 0


@pytest.mark.parametrize("phase", HEATED)
def test_the_app_ends(rig, phase):
    rig.reach(phase)
    rig.second(2)  # the app does not wait for the pause between commands at its end
    assert rig.cold.shutdown() is True
    assert rig.printer.waited == 1
    assert rig.printer.gcodes[-1] == "M104 S0\n"
    assert not rig.cold.shutdown_confirmed()
    assert rig.marker()
    rig.clock.now += 1
    rig.full_report()
    assert rig.cold.shutdown_confirmed()
    assert rig.marker() is None


def test_the_app_ends_without_a_connection_or_during_a_print(rig):
    assert rig.cold.shutdown() is False  # nothing runs
    rig.reach(Phase.FLOW)
    rig.offline()
    assert rig.cold.shutdown() is False
    assert rig.alerts() == ["connection_lost", "not_off"]
    assert rig.marker()
    rig.printer.state = "RUNNING"
    rig.online()
    count = len(rig.printer.sent)
    assert rig.cold.shutdown() is False
    assert len(rig.printer.sent) == count


# the rest of the app ------------------------------------------------------------------


def test_nothing_else_is_sent_meanwhile(rig):
    assert rig.cold.hold() is None
    rig.reach(Phase.FLOW)
    assert rig.cold.hold() == "a cold pull is running"
    rig.retry.dispatch = object()
    assert rig.retry.manual_blocker(rig.watcher.last_snapshot, True) == "a cold pull is running"
    assert rig.retry.resend_now(rig.watcher.last_snapshot, True) == "a cold pull is running"


def test_switched_off_changes_nothing(tmp_path):
    rig = Rig(tmp_path, enabled=False)
    rig.online()
    with pytest.raises(ColdPullError, match="switched off"):
        rig.start()
    rig.second(600)
    assert rig.printer.sent == []
    assert rig.printer.fast == []
    assert rig.told.events == []
    assert rig.cold.hold() is None
    assert not (tmp_path / "state.json").exists() or rig.marker() is None


def test_entities(rig):
    assert [(kind, key) for kind, key, _ in rig.cold.entities()] == [
        ("sensor", "cold_pull"),
        ("button", "abort_cold_pull"),
    ]
    rig.reach(Phase.COOLING)
    states = dict(rig.cold.states())
    assert states[f"{BASE}/cold_pull"] == "cooling"
    assert states[f"{BASE}/cold_pull"] in rig.cold.entities()[0][2]["options"]
    assert json.loads(states[f"{BASE}/cold_pull/attributes"])["round"] == 1


def test_the_page_has_a_text_for_everything(rig):
    www = Path(web.__file__).parent / "www"
    texts = json.loads((www / "lang/en.json").read_text(encoding="utf-8"))
    script = (www / "cold_pull.js").read_text(encoding="utf-8")
    needed = {f"cp_{p}" for p in Phase if p is not Phase.IDLE}
    needed |= {f"cp_reason_{r}" for r in cp.REASONS} | set(cp.REFUSALS)
    needed |= {f"cp_ok_{c}" for c in CONFIRMATIONS} | {f"cp_set_{name}" for name in cp.LIMITS}
    needed |= set(re.findall(r'"(cp_[a-z_]+)"', script))
    assert needed <= texts.keys()
    view = rig.cold.view()
    used = set(re.findall(r"\bcold\.(\w+)", script))
    assert used <= view.keys()
    source = Path(cp.__file__).read_text(encoding="utf-8")
    refused = set(re.findall(r'ColdPullError\(\s*"([^"]+)"', source)) - {"unknown address"}
    assert refused <= set(cp.REFUSALS)
    json.dumps(view)


# found in review ------------------------------------------------------------------------


JOB = {
    "sequence_id": "20001",
    "result": "success",
    "url": "ftp:///cube.gcode.3mf",
    "param": "Metadata/plate_1.gcode",
    "subtask_name": "cube",
    "ams_mapping": [0],
}


@pytest.mark.parametrize("where", [Phase.RESULT, Phase.FLOW, "between rounds", "after stop"])
def test_a_print_sent_meanwhile_is_never_retried(rig, where):
    """The tool head is open until the last page is closed."""
    if where == "between rounds":
        rig.reach(Phase.RESULT)
        rig.act("again")
    elif where == "after stop":
        rig.reach(Phase.FLOW)
        rig.act("abort")
        rig.until(Phase.IDLE)
    else:
        rig.reach(where)
    before = len(rig.printer.published)
    rig.watcher._on_response("project_file", dict(JOB))
    rig.second()
    rig.printer.target = 220  # the print's own temperature
    rig.report(gcode_state="PREPARE", subtask_name="cube", nozzle_target_temper=220)
    rig.second(5)
    rig.printer.target = 0
    rig.report(gcode_state="FAILED", print_error=BMCU)
    rig.second(200)
    sent = [body["command"] for p in rig.printer.published[before:] for body in p.values()]
    assert "project_file" not in sent
    assert "clean_print_error" not in sent


def test_done_gives_the_retry_back(rig):
    rig.reach(Phase.RESULT)
    rig.act("clean")
    assert rig.cold.hold() == "the cold pull is not finished on the page yet"
    rig.act("close")
    assert rig.cold.hold() is None
    rig.watcher._on_response("project_file", dict(JOB))
    rig.report(gcode_state="PREPARE", subtask_name="cube")
    rig.report(gcode_state="FAILED", print_error=BMCU)
    assert rig.retry.phase == "wait_ready"
    rig.printer.published.clear()


def test_a_forgotten_last_page_does_not_block_for_ever(rig):
    rig.reach(Phase.FLOW)
    rig.act("abort")
    rig.until(Phase.IDLE)
    assert rig.cold.hold()
    rig.second(1802)
    assert rig.cold.hold() is None


def test_after_a_crash_someone_is_told_when_the_printer_is_away(rig):
    rig.reach(Phase.FLOW)
    restart(rig)
    rig.offline()
    rig.second(10)
    assert rig.alerts() == []
    rig.second(15)
    assert rig.alerts() == ["connection_lost"]
    rig.online()
    rig.until(Phase.IDLE, 60)
    assert rig.alerts() == ["connection_lost", "restarted"]


def test_a_print_that_neither_runs_nor_ends_with_a_hot_nozzle(rig):
    rig.reach(Phase.FLOW)
    count = len(rig.printer.sent)
    rig.report(gcode_state="PREPARE")
    rig.second(170)
    assert rig.alerts() == ["print_started"]
    rig.second(15)
    assert rig.alerts() == ["print_started", "still_hot"]
    assert len(rig.printer.sent) == count
    rig.report(gcode_state="IDLE")
    rig.until(Phase.IDLE, 30)
    assert rig.printer.target == 0
    assert rig.alerts()[-1] == "off"


def test_every_loss_is_told_and_the_all_clear_too(rig):
    rig.reach(Phase.FLOW)
    rig.printer.takes_heat = False
    rig.offline()
    rig.online()
    assert rig.cold.phase is Phase.STOPPING
    rig.offline()
    assert rig.alerts() == ["connection_lost"] * 2
    rig.printer.takes_heat = True
    rig.online()
    rig.until(Phase.IDLE, 90)
    assert rig.alerts() == ["connection_lost", "connection_lost", "off"]


def test_an_error_that_stays_is_told(rig, monkeypatch):
    rig.reach(Phase.FLOW)
    rig.printer.takes_heat = False

    def broken(*_args):
        raise RuntimeError("boom")

    monkeypatch.setattr(rig.cold, "_problem", broken)
    monkeypatch.setattr(rig.cold, "_tick_stopping", broken)
    rig.second(60)
    assert rig.alerts() == ["not_off"]


def test_a_broken_reporter_changes_nothing(rig, monkeypatch, caplog):
    def broken(*_args):
        raise RuntimeError("boom")

    monkeypatch.setattr(rig.told, "emit", broken)
    rig.reach(Phase.FLOW)
    rig.offline()
    rig.online()
    rig.until(Phase.IDLE, 60)
    assert rig.cold.outcome == "connection_lost"
    assert "Could not report" in caplog.text


def test_start_asks_again_after_a_reconnect(rig):
    rig.offline()
    rig.printer.online = True
    rig.silent = True
    rig.connect(request_granted=None)
    rig.watcher.tick()
    view = rig.cold.view()
    assert (view["may_ask"], view["refusal"]) == (True, cp.UNKNOWN)
    with pytest.raises(ColdPullError, match="not known yet"):
        rig.start()
    before = rig.printer.commands().count("pushall")
    rig.watcher.tick()
    assert rig.printer.commands().count("pushall") == before + 1
    rig.full_report()
    rig.start()
    assert rig.cold.phase is Phase.HEATING


def test_off_needs_a_target_reported_after_it(rig):
    """The printer may still work through older commands."""
    rig.start()
    rig.second(2)
    rig.silent = True
    rig.act("abort")
    rig.second(2)
    assert rig.printer.gcodes[-1] == "M104 S0\n"
    rig.watcher.state.data["nozzle_target_temper"] = 0
    pushalls = rig.printer.commands().count("pushall")
    for _ in range(12):
        rig.second()
        rig.report(nozzle_temper=60.0)  # reports, but not the target
    assert rig.cold.phase is Phase.STOPPING
    assert rig.printer.commands().count("pushall") > pushalls
    rig.full_report()
    rig.cold.tick()
    assert (rig.cold.phase, rig.cold.outcome) == (Phase.IDLE, "aborted")


def test_the_app_ends_while_a_print_may_fail_to_start(rig):
    rig.reach(Phase.FLOW)
    rig.cold.on_dispatch()
    rig.second()
    assert rig.cold.shutdown() is False
    assert rig.alerts() == ["print_started", "still_hot"]


def test_a_failed_start_leaves_no_marker(rig, monkeypatch):
    real = rig.store.set
    monkeypatch.setattr(rig.store, "set", lambda key, value: real(key, value) and False)
    with pytest.raises(ColdPullError, match="cannot be saved"):
        rig.start()
    assert rig.store.get(cp.STORE_KEY) is None


def test_a_late_retract_is_dropped(rig):
    rig.reach(Phase.PULL)
    rig.silent = True
    rig.second(11)
    rig.act("retract")
    rig.second(4)
    rig.silent = False
    rig.second(5)
    assert -10.0 not in rig.printer.feeds
    assert rig.cold.view()["can_retract"] is True


def test_a_quiet_printer_is_asked_before_it_counts_as_lost(rig):
    """At a steady 70 degrees a P1 printer may have nothing to report."""
    rig.reach(Phase.PULL)
    rig.silent = True
    for _ in range(120):
        pushalls = rig.printer.commands().count("pushall")
        rig.second()
        if rig.printer.commands().count("pushall") > pushalls:
            rig.full_report()
    assert rig.cold.phase is Phase.PULL
    assert rig.alerts() == []


def test_no_feeding_without_fresh_reports(rig):
    rig.reach(Phase.PUSHING)
    count = len(rig.printer.feeds)
    rig.cold._move_until = rig.clock.now + 10.5
    rig.silent = True
    rig.second(11.5)
    assert len(rig.printer.feeds) == count
    rig.silent = False
    rig.second(1)
    assert len(rig.printer.feeds) == count + 1


def test_a_job_from_before_the_cold_pull_is_not_retried_either(rig):
    rig.watcher._on_response("project_file", dict(JOB))
    rig.second(31)
    rig.reach(Phase.HEATING)
    rig.second(5)
    rig.act("abort")
    rig.until(Phase.IDLE)
    rig.act("close")
    rig.report(gcode_state="FAILED", print_error=BMCU, subtask_name="cube")
    assert rig.retry.phase == "idle"


@pytest.mark.parametrize("where", [Phase.RESULT, Phase.PULL])
@pytest.mark.parametrize("answer_first", [True, False])
def test_nothing_is_sent_to_a_print_before_done(rig, where, answer_first):
    """Neither the retry nor the load retry, whatever the printer reports first."""
    load = LoadRetry(rig.printer, rig.diag, can_send=rig.cold.hold, clock=rig.clock)
    load.max_tries = 3
    rig.reach(where)
    before = len(rig.printer.published)
    if answer_first:
        rig.watcher._on_response("project_file", dict(JOB))
    rig.printer.target = 220
    rig.report(gcode_state="PREPARE", subtask_name="cube", nozzle_target_temper=220)
    rig.second(2)
    assert rig.cold.outcome == "print_started"
    if not answer_first:
        rig.watcher._on_response("project_file", dict(JOB))
    rig.report(gcode_state="PAUSE", print_error=0x07008005)
    for _ in range(30):
        rig.second()
        load.tick(rig.watcher.last_snapshot)
    rig.printer.target = 0
    rig.report(gcode_state="FAILED", print_error=BMCU)
    rig.second(200)
    sent = {body["command"] for p in rig.printer.published[before:] for body in p.values()}
    assert sent <= {"pushall", "get_version", "gcode_line"}


def test_a_print_before_done_is_told(rig):
    rig.reach(Phase.RESULT)
    rig.act("again")
    rig.report(gcode_state="PREPARE")
    rig.second(3)
    assert rig.alerts() == ["print_started"]


def test_the_all_clear_after_a_restart_when_the_user_switched_it_off(rig):
    rig.reach(Phase.FLOW)
    restart(rig)
    rig.offline()
    rig.second(25)
    rig.printer.target = 0
    rig.online()
    assert (rig.cold.phase, rig.cold.outcome) == (Phase.IDLE, "restarted")
    assert rig.alerts() == ["connection_lost", "off"]


def test_a_full_disk_does_not_swallow_a_warning(rig, monkeypatch):
    rig.reach(Phase.FLOW)

    def broken(*_args, **_kwargs):
        raise OSError("full")

    monkeypatch.setattr(rig.diag, "event", broken)
    rig.act("abort")
    rig.cold.tick()
    rig.cold._lose(rig.clock.now)
    assert rig.alerts() == ["connection_lost"]
    rig.cold._tick_lost(rig.clock.now)
    rig.second(40)
    assert rig.printer.gcodes.count("M104 S0\n") <= 2


def test_a_printer_that_never_confirms_is_told_again_and_again(rig):
    rig.start()
    rig.second(2)
    rig.silent = True
    rig.act("abort")
    rig.second(2)
    rig.watcher.state.data["nozzle_target_temper"] = 0
    for _ in range(130):
        rig.second()
        rig.report(nozzle_temper=60.0)
    assert rig.cold.phase is Phase.STOPPING
    assert rig.printer.gcodes.count("M104 S0\n") >= 4
    assert rig.alerts() == ["not_off"]
