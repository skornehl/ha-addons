"""The app's page in Home Assistant (ingress): the filament library.

Requests are answered by the main loop (WebCall), so nothing here touches the
app's state from another thread. Only the Supervisor's ingress proxy may
connect; it has already checked the Home Assistant login.
"""

from __future__ import annotations

import json
import logging
import queue
import threading
from collections.abc import Callable, Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .cold_pull import ColdPull
from .filament import Filament
from .spools import LibraryError

_LOGGER = logging.getLogger(__name__)

PORT = 8099  # the Supervisor's default ingress port
INGRESS_PROXY = frozenset({"172.30.32.2", "127.0.0.1"})
MAX_BODY = 20_000
ANSWER_SECONDS = 10.0
COLD_PULL = "/api/cold_pull"
STATIC = Path(__file__).parent / "www"
FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/cold_pull.js": ("cold_pull.js", "text/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/lang/en.json": ("lang/en.json", "application/json"),
    "/lang/de.json": ("lang/de.json", "application/json"),
}


class WebCall:
    """A request waiting for the main loop."""

    def __init__(self, path: str, body: Mapping[str, Any] | None) -> None:
        self.path = path
        self.body = body  # None: read only
        self.status = 500
        self.answer: dict[str, Any] = {"error": "no answer"}
        self._done = threading.Event()
        self._given_up = False

    def run(self, filament: Filament, cold_pull: ColdPull | None = None) -> None:
        """Called by the main loop."""
        try:
            if self.path == COLD_PULL or self.path.startswith(COLD_PULL + "/"):
                self.answer = self._cold_pull(cold_pull)
            else:
                self.answer = handle(filament, self.path, self.body)
            self.status = 200
        except LibraryError as err:
            self.status, self.answer = 400, {"error": str(err)}
        except Exception:
            _LOGGER.exception("The page request %s failed", self.path)
            self.answer = {"error": "internal error, see the app log"}
        finally:
            self._done.set()

    def wait(self) -> bool:
        if self._done.wait(ANSWER_SECONDS):
            return True
        self._given_up = True
        return False

    def _cold_pull(self, cold_pull: ColdPull | None) -> dict[str, Any]:
        if cold_pull is None:
            raise LibraryError("unknown address")
        action = self.path.removeprefix(COLD_PULL).lstrip("/")
        if self.body is None:
            if action:
                raise LibraryError("unknown address")
        elif self._given_up and action != "abort":
            # The page was told that this failed; do not heat or move anything later.
            raise LibraryError("too late")
        else:
            cold_pull.act(action, self.body)
        return cold_pull.view()


def handle(filament: Filament, path: str, body: Mapping[str, Any] | None) -> dict[str, Any]:
    if body is None:
        if path != "/api/state":
            raise LibraryError("unknown address")
        return filament.view()
    message = ""
    if path == "/api/spool/add":
        values = _values(body)
        spool = filament.add_spool(values)
        slot = body.get("slot")
        if slot is not None:
            message = filament.assign(_index(slot), spool.id, write=False)
    elif path == "/api/spool/update":
        filament.update_spool(str(body.get("id") or ""), _values(body))
    elif path == "/api/spool/remove":
        filament.remove_spool(str(body.get("id") or ""))
    elif path == "/api/slot":
        spool_id = body.get("spool_id")
        message = filament.assign(
            _index(body.get("slot")),
            None if spool_id is None else str(spool_id),
            write=body.get("write") is not False,
        )
    elif path == "/api/profiles/update":
        filament.update_profiles()
    elif path == "/api/settings":
        filament.set_purge(body.get("purge"))
    else:
        raise LibraryError("unknown address")
    filament.refresh(force=True)
    return {**filament.view(), "message": message}


def _values(body: Mapping[str, Any]) -> Mapping[str, Any]:
    values = body.get("values")
    if not isinstance(values, Mapping):
        raise LibraryError("values are missing")
    return values


def _index(slot: Any) -> int:
    if isinstance(slot, bool) or not isinstance(slot, int):
        raise LibraryError("there is no such slot")
    return slot - 1


class WebServer:
    def __init__(
        self,
        submit: Callable[[WebCall], None],
        *,
        host: str = "0.0.0.0",  # noqa: S104 - the container's network; see INGRESS_PROXY
        port: int = PORT,
        allowed: frozenset[str] = INGRESS_PROXY,
    ) -> None:
        self._server = _Server((host, port), _Handler)
        self._server.submit = submit
        self._server.allowed = allowed
        self._thread = threading.Thread(target=self._server.serve_forever, name="web", daemon=True)

    @property
    def port(self) -> int:
        return int(self._server.server_address[1])

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()


def start(events: queue.Queue[Any]) -> WebServer | None:
    """The page must never keep the app from watching the printer."""
    try:
        server = WebServer(events.put)
    except OSError as err:
        _LOGGER.warning("The filament page is not available: %s", err)
        return None
    server.start()
    return server


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    submit: Callable[[WebCall], None]
    allowed: frozenset[str]


class _Handler(BaseHTTPRequestHandler):
    server: _Server
    timeout = 30
    server_version = "bmcu-helper"
    sys_version = ""

    def do_GET(self) -> None:
        if not self._allowed():
            return
        path = self._path()
        if path in FILES:
            name, kind = FILES[path]
            self._send(200, (STATIC / name).read_bytes(), kind)
        elif path in ("/api/state", COLD_PULL):
            self._call(WebCall(path, None))
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self) -> None:
        if not self._allowed():
            return
        # Another site cannot send this content type without asking first (CORS).
        if self.headers.get_content_type() != "application/json":
            self._json(415, {"error": "send JSON"})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if not 0 <= length <= MAX_BODY:
            self._json(413, {"error": "too much data"})
            return
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            body = None
        if not isinstance(body, dict):
            self._json(400, {"error": "send a JSON object"})
            return
        self._call(WebCall(self._path(), body))

    def _call(self, call: WebCall) -> None:
        self.server.submit(call)
        if call.wait():
            self._json(call.status, call.answer)
        else:
            self._json(503, {"error": "the app is busy, try again"})

    def _allowed(self) -> bool:
        if self.client_address[0] in self.server.allowed:
            return True
        self._json(403, {"error": "open this page through Home Assistant"})
        return False

    def _path(self) -> str:
        # The ingress proxy may pass "//" for the start page.
        return "/" + self.path.split("?", 1)[0].lstrip("/")

    def _json(self, status: int, body: Mapping[str, Any]) -> None:
        self._send(status, json.dumps(body).encode(), "application/json")

    def _send(self, status: int, body: bytes, kind: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header(
            "Content-Security-Policy", "default-src 'self'; style-src 'self' 'unsafe-inline'"
        )
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:
        _LOGGER.debug("Page: " + format, *args)
