from __future__ import annotations

import http.client
import urllib.parse
from datetime import date

import pytest

from broker_requests import config, web
from broker_requests.directory import Snapshot
from broker_requests.web import App
from conftest import NAME, Rig, options


def make_app(rig: Rig, snapshot: Snapshot) -> App:
    return App(
        tracker=rig.tracker,
        snapshot=lambda: snapshot,
        update_directory=lambda: ["acxiom: a@x -> b@x"],
        warnings=("no IMAP mailbox set",),
    )


def test_index_in_dry_run_shows_the_mails(snapshot: Snapshot, clock) -> None:  # type: ignore[no-untyped-def]
    rig = Rig(snapshot, config.from_mapping(options(mode="dry_run")), clock)
    page = web.render_index(make_app(rig, snapshot), "/api/hassio_ingress/abc")
    assert "Dry run." in page
    assert "Mails a send would write (28)" in page
    assert "Werbewiderspruch gemäß Art. 21 Abs. 2 DSGVO" in page
    assert "datenschutz@schufa.de" in page
    assert "No request sent yet." in page
    assert "Only by letter" in page and "Ikadis Finance GmbH" in page
    assert "no IMAP mailbox set" in page
    assert snapshot.ref[:10] in page
    assert 'action="/api/hassio_ingress/abc/action"' in page


def test_index_and_detail_after_sending(rig: Rig, snapshot: Snapshot) -> None:
    rig.tracker.send_due()
    app = make_app(rig, snapshot)
    page = web.render_index(app, "")
    assert "Requests (28)" in page
    assert "Mails a send would write" not in page
    reference = rig.store.all()[0].reference
    assert f'href="/?ref={reference}"' in page

    detail = web.render_request(app, "", reference)
    assert detail is not None
    assert reference in detail
    assert "Set status" in detail
    assert NAME in detail  # the sent letter, shown to its owner only
    assert "Admonition" not in detail
    assert web.render_request(app, "", "2026-NOPE2222") is None


def test_overdue_detail_offers_admonition_and_complaint(rig: Rig, snapshot: Snapshot) -> None:
    rig.tracker.send_due()
    rig.clock.set_day(date(2027, 1, 8))
    rig.tracker.check_deadlines()
    app = make_app(rig, snapshot)
    reference = rig.store.all()[0].reference
    detail = web.render_request(app, "", reference)
    assert detail is not None
    assert "Send admonition" in detail
    assert "return confirm(" in detail
    assert "Complaint draft" not in detail  # only after the admonition went out
    rig.tracker.send_admonition(reference)
    detail = web.render_request(app, "", reference)
    assert detail is not None
    assert "Send admonition" not in detail
    assert "answer due by 22.01.2027" in detail
    assert "Beschwerde nach Art. 77 DSGVO" in detail


def test_actions(rig: Rig, snapshot: Snapshot) -> None:
    rig.tracker.send_due()
    app = make_app(rig, snapshot)
    reference = rig.store.all()[0].reference
    assert web.handle_action(app, {"action": "status", "ref": reference, "status": "done"}) == (
        reference
    )
    assert rig.store.by_reference(reference).status == "done"  # type: ignore[union-attr]
    assert web.handle_action(app, {"action": "update"}) == ""
    flash = app.pop_flash()
    assert flash[-1] == "Broker list updated. E-mail changes: acxiom: a@x -> b@x"
    woke: list[bool] = []
    app.wake = lambda: woke.append(True)
    web.handle_action(app, {"action": "check"})
    assert woke == [True]
    with pytest.raises(ValueError):
        web.handle_action(app, {"action": "drop_tables"})


def test_html_is_escaped(rig: Rig, snapshot: Snapshot) -> None:
    rig.tracker.send_due()
    reference = rig.store.all()[0].reference
    rig.tracker.set_status(reference, "action_needed", "<script>alert(1)</script>")
    page = web.render_index(make_app(rig, snapshot), "")
    assert "<script>alert" not in page
    assert "&lt;script&gt;" in page


@pytest.fixture
def server(rig: Rig, snapshot: Snapshot):  # type: ignore[no-untyped-def]
    app = make_app(rig, snapshot)
    srv = web.serve(app, host="127.0.0.1", port=0, allowed=frozenset({"127.0.0.1"}))
    yield app, srv.server_address[1]
    srv.shutdown()


def _request(port: int, method: str, path: str, body: str = "") -> http.client.HTTPResponse:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    headers = {"X-Ingress-Path": "/api/hassio_ingress/tok"}
    if body:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    conn.request(method, path, body=body, headers=headers)
    return conn.getresponse()


def test_http_get_and_post(server, rig: Rig) -> None:  # type: ignore[no-untyped-def]
    app, port = server
    rig.tracker.send_due()
    reference = rig.store.all()[0].reference

    response = _request(port, "GET", "/")
    assert response.status == 200
    assert "GDPR Broker Requests" in response.read().decode()
    assert _request(port, "GET", "/other").status == 404
    assert _request(port, "GET", "/?ref=2026-NOPE2222").status == 404

    form = {"token": "wrong", "action": "status", "ref": reference, "status": "done"}
    assert _request(port, "POST", "/action", urllib.parse.urlencode(form)).status == 403
    assert rig.store.by_reference(reference).status == "sent"  # type: ignore[union-attr]

    form["token"] = app.token
    response = _request(port, "POST", "/action", urllib.parse.urlencode(form))
    assert response.status == 303
    assert response.getheader("Location") == f"/api/hassio_ingress/tok/?ref={reference}"
    assert rig.store.by_reference(reference).status == "done"  # type: ignore[union-attr]

    form["status"] = "nonsense"
    _request(port, "POST", "/action", urllib.parse.urlencode(form))
    assert any("Not done" in m for m in app.flash)


def test_only_the_ingress_proxy_may_connect(rig: Rig, snapshot: Snapshot) -> None:
    srv = web.serve(make_app(rig, snapshot), host="127.0.0.1", port=0, allowed=frozenset())
    try:
        assert _request(srv.server_address[1], "GET", "/").status == 403
    finally:
        srv.shutdown()
