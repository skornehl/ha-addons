"""The page behind ingress."""

import json
import re
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from bmcu_watcher import web
from test_filament import Rig

JSON = {"Content-Type": "application/json"}


class Page:
    def __init__(self, filament, **options):
        self.server = web.WebServer(
            lambda call: threading.Thread(target=call.run, args=(filament,)).start(),
            host="127.0.0.1",
            port=0,
            **options,
        )
        self.server.start()

    def open(self, path, body=None, headers=None):
        data = body if body is None or isinstance(body, bytes) else json.dumps(body).encode()
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.server.port}{path}", data=data, headers=headers or JSON
        )
        try:
            with urllib.request.urlopen(request, timeout=5) as response:  # noqa: S310
                return response.status, response.read(), response.headers
        except urllib.error.HTTPError as err:
            return err.code, err.read(), err.headers

    def call(self, path, body=None):
        status, raw, _ = self.open(path, body)
        return status, json.loads(raw)


@pytest.fixture
def rig(tmp_path):
    rig = Rig(tmp_path)
    rig.printer("IDLE", percent=0)
    return rig


@pytest.fixture
def page(rig):
    page = Page(rig.app)
    yield page
    page.server.stop()


def test_static_files(page):
    for path in web.FILES:
        status, raw, headers = page.open(path)
        assert (status, headers["X-Content-Type-Options"]) == (200, "nosniff")
        assert raw
    assert b"BMCU Helper" in page.open("//")[1]
    assert page.open("/../options.json")[0] == 404


def test_add_assign_change_and_remove(rig, page):
    status, view = page.call(
        "/api/spool/add",
        {
            "values": {
                "name": "<b>Acme</b>",
                "type": "PLA",
                "color": "#445566",
                "filament_id": "Pabc1234",
                "temp_min": 200,
                "temp_max": 230,
                "remaining": 300,
            },
            "slot": 2,
        },
    )
    assert status == 200
    assert view["slots"][1]["spool"] == "<b>Acme</b>"
    assert rig.link.published == []  # taken over from the slot, nothing to write
    _, view = page.call("/api/slot", {"slot": 2, "spool_id": "1"})
    assert view["message"] == "written to the printer"
    _, view = page.call("/api/spool/update", {"id": "1", "values": {"remaining": 120.5}})
    assert view["spools"][0]["remaining"] == 120.5
    _, view = page.call("/api/settings", {"purge": 2})
    assert view["purge"] == 2
    _, view = page.call("/api/slot", {"slot": 2, "spool_id": None})
    assert view["slots"][1]["spool_id"] is None
    _, view = page.call("/api/spool/remove", {"id": "1"})
    assert view["spools"] == []


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/api/spool/add", {}),
        ("/api/spool/add", {"values": {"name": ""}}),
        ("/api/slot", {"slot": "1"}),
        ("/api/slot", {"slot": 9}),
        ("/api/profiles/update", {}),  # no cloud
        ("/api/nothing", {}),
    ],
)
def test_bad_requests(page, path, body):
    status, answer = page.call(path, body)
    assert status == 400
    assert answer["error"]


def test_only_json(page):
    assert page.open("/api/slot", b"slot=1", {"Content-Type": "text/plain"})[0] == 415
    assert page.open("/api/slot", b"{")[0] == 400
    assert page.open("/api/slot", b"[]")[0] == 400
    assert page.open("/api/slot", b" " * 30_000)[0] == 413


def test_only_the_ingress_proxy(rig):
    page = Page(rig.app, allowed=frozenset({"172.30.32.2"}))
    assert page.open("/")[0] == 403
    assert page.open("/api/slot", {"slot": 1})[0] == 403
    page.server.stop()


def test_errors_in_the_app_are_not_shown(page, rig, monkeypatch):
    monkeypatch.setattr(rig.app, "view", lambda: 1 / 0)
    status, answer = page.call("/api/state")
    assert status == 500
    assert "division" not in answer["error"]


def test_a_busy_app_answers(monkeypatch, rig):
    monkeypatch.setattr(web, "ANSWER_SECONDS", 0.01)
    server = web.WebServer(lambda _call: None, host="127.0.0.1", port=0)
    server.start()
    page = object.__new__(Page)
    page.server = server
    assert page.open("/api/state")[0] == 503
    server.stop()


def test_both_languages_have_every_text():
    www = Path(web.__file__).parent / "www"
    english = json.loads((www / "lang/en.json").read_text(encoding="utf-8"))
    german = json.loads((www / "lang/de.json").read_text(encoding="utf-8"))
    assert english.keys() == german.keys()
    for key, text in english.items():
        assert set(re.findall(r"\{\w+\}", text)) == set(re.findall(r"\{\w+\}", german[key])), key
    used = set(re.findall(r'data-t="(\w+)"', (www / "index.html").read_text(encoding="utf-8")))
    used |= set(re.findall(r'\bt\("([\w ]+)"', (www / "app.js").read_text(encoding="utf-8")))
    assert used <= english.keys()
