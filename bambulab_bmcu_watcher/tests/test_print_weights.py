"""Weights from the Bambu Lab integration's sensor."""

import json

import pytest

from bmcu_watcher.print_weights import PrintWeights, WeightsResult, parse
from bmcu_watcher.supervisor import SupervisorApi


class Core:
    def __init__(self, states):
        self.states = states
        self.templates = 0

    def render_template(self, template, variables):
        self.templates += 1
        assert variables == {"serial": "01P00A123456789"}
        return json.dumps([*self.states, 5, "light.x"])

    def get_state(self, entity_id):
        return self.states.get(entity_id, {})


def state(**attributes):
    return {"state": "1", "attributes": {"unit_of_measurement": "g", **attributes}}


@pytest.mark.parametrize(
    ("attributes", "expected"),
    [
        ({"AMS 1 Tray 3": 198.5}, {2: 198.5}),
        ({"AMS 1 Tray 1": "10.5", "AMS 1 Tray 4": 2, "AMS 2 Tray 1": 7}, {0: 10.5, 3: 2.0}),
        ({"External Spool": 40}, {}),
        ({"AMS 1 Tray 2": 0}, {}),
        ({"AMS 1 Tray 2": "?"}, None),
        ({}, None),
    ],
)
def test_parse(attributes, expected):
    assert parse(state(**attributes)) == expected


def test_parse_without_attributes():
    assert parse({}) is None


def test_finds_the_sensor_once():
    core = Core({"sensor.a": state(), "sensor.b": state(**{"AMS 1 Tray 1": 5})})
    weights = PrintWeights(core, "01P00A123456789")
    assert weights.read() == WeightsResult("sensor.b", {0: 5.0})
    assert weights.read() == WeightsResult("sensor.b", {0: 5.0})
    assert core.templates == 1
    core.states["sensor.b"] = state()
    assert weights.read() == WeightsResult("sensor.a", None)
    assert core.templates == 2


def test_no_sensor():
    assert PrintWeights(Core({}), "01P00A123456789").read() == WeightsResult(None, None)


def test_supervisor_calls(monkeypatch):
    calls = []
    answers = [b'["sensor.a"]', b'{"state": "1"}', b"[]"]

    def send(method, path, payload=None):
        calls.append((method, path, payload))
        return answers.pop(0)

    api = SupervisorApi("token")
    monkeypatch.setattr(api, "_send", send)
    assert api.render_template("{{ x }}", {"x": 1}) == '["sensor.a"]'
    assert api.get_state("sensor.a") == {"state": "1"}
    assert api.get_state("sensor.a/../x") == {}
    assert calls[0][2] == {"template": "{{ x }}", "variables": {"x": 1}}
    assert calls[1][:2] == ("GET", "/core/api/states/sensor.a")
    assert calls[2][1] == "/core/api/states/sensor.a%2F..%2Fx"
