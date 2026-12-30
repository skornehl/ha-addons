"""Keeps the Bambu Cloud login and the preset catalog up to date.

Every network call runs in one worker thread. Its result comes back through the
main loop's event queue as a CloudResult, so the state below only changes on the
main loop and the retry never waits for the cloud.
"""

from __future__ import annotations

import hashlib
import logging
import queue
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from . import cloud
from .cloud import CloudClient, CloudError, Token
from .events import NullReporter, Reporter
from .presets import Catalog, Preset, details_fit, needs_details, parse
from .store import Store

_LOGGER = logging.getLogger(__name__)

STATUSES = ["not_configured", "logging_in", "code_required", "ok", "expired", "error"]
TOKEN_KEY = "cloud_token"  # noqa: S105 - a store key, not a token
CATALOG_KEY = "presets"
REFRESH_SECONDS = 24 * 3600
RENEW_BEFORE_SECONDS = 3600
ERROR_RETRY_SECONDS = 3600
MAX_DETAILS = 40

Job = Callable[[], "CloudResult"]


@dataclass(frozen=True)
class CloudResult:
    """What a cloud job brings back to the main loop."""

    job: str
    token: Token | None = None
    presets: tuple[Preset, ...] | None = None
    error: CloudError | None = None


class CloudWorker:
    """Runs cloud jobs one after another and posts their results to the event queue."""

    def __init__(self, events: queue.Queue[Any]) -> None:
        self._events = events
        self._jobs: queue.Queue[Job | None] = queue.Queue()
        self._thread = threading.Thread(target=self._run, name="bambu-cloud", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._jobs.put(None)

    def submit(self, job: Job) -> None:
        self._jobs.put(job)

    def _run(self) -> None:
        while True:
            job = self._jobs.get()
            if job is None:
                return
            try:
                result = job()
            except Exception as err:  # a cloud bug must never take the app down
                result = CloudResult(
                    "unknown", error=CloudError(cloud.RESPONSE, f"unexpected {type(err).__name__}")
                )
            self._events.put(result)


def account_key(email: str) -> str:
    return hashlib.sha256(email.strip().lower().encode()).hexdigest()[:16]


class CloudPresets:
    """Login state, token and preset catalog for one Bambu account."""

    def __init__(
        self,
        email: str | None,
        password: str | None,
        store: Store,
        *,
        submit: Callable[[Job], None],
        client: CloudClient | None = None,
        reporter: Reporter | None = None,
        on_change: Callable[[], None] = lambda: None,
        on_secret: Callable[[str], None] = lambda _secret: None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._email = (email or "").strip()
        self._store = store
        self._submit = submit
        self._client = client or (CloudClient(self._email, password) if self._email else None)
        self._reporter = reporter or NullReporter()
        self.on_change = on_change
        self._on_secret = on_secret
        self._clock = clock
        self.status = "not_configured"
        self.message = "no Bambu account in the app options"
        self.catalog = Catalog.from_json(store.get(CATALOG_KEY))
        self.reads = 0  # successful reads since the start; the saved list is none
        self._token = self._saved_token()
        self._busy = False
        self._next_refresh = 0.0
        self._retry_at: float | None = None

    @property
    def configured(self) -> bool:
        return self._client is not None

    @property
    def busy(self) -> bool:
        """A login or a request is on its way."""
        return self._busy

    # main loop --------------------------------------------------------------------

    def start(self) -> None:
        if len(self.catalog):
            _LOGGER.info(
                "Bambu Cloud: %d saved filament presets (%d for the %s)",
                len(self.catalog),
                self.catalog.fitting,
                "P1S with 0.4 mm nozzle",
            )
        if not self.configured:
            self._set_status("not_configured", "no Bambu account in the app options")
            return
        if self._token is not None and self._token_valid():
            self._set_status("ok", "logged in")
            self.refresh()
        else:
            self.login()

    def tick(self) -> None:
        if not self.configured or self._busy:
            return
        now = self._clock()
        if self.status == "ok":
            if not self._token_valid():
                _LOGGER.info("Bambu Cloud: the login runs out soon, logging in again")
                self.login()
            elif now >= self._next_refresh:
                self.refresh()
        elif self.status == "error" and self._retry_at is not None and now >= self._retry_at:
            self._retry_at = None
            if self._token is not None and self._token_valid():
                self.refresh()
            else:
                self.login()

    def login(self) -> None:
        client = self._client
        if client is None or self._busy:
            return
        self._busy = True
        self._set_status("logging_in", "logging in")
        known = self._known_fitting()

        def job() -> CloudResult:
            try:
                token = client.login()
            except CloudError as err:
                return CloudResult("login", error=err)
            return self._fetch("login", client, token, known)

        self._submit(job)

    def submit_code(self, code: str) -> None:
        client = self._client
        code = code.strip()
        if client is None or not code:
            return
        if self._busy:
            _LOGGER.info("Bambu Cloud: busy, enter the code again in a moment")
            return
        self._busy = True
        self._set_status("logging_in", "checking the code")
        known = self._known_fitting()

        def job() -> CloudResult:
            try:
                token = client.login_with_code(code)
            except CloudError as err:
                return CloudResult("code", error=err)
            return self._fetch("code", client, token, known)

        self._submit(job)

    def reload(self) -> None:
        if not self.configured:
            _LOGGER.info("Bambu Cloud: no account in the app options, nothing to reload")
            return
        if self._token is not None and self._token_valid():
            self.refresh()
        else:
            self.login()

    def refresh(self) -> None:
        client, token = self._client, self._token
        if client is None or token is None or self._busy:
            return
        self._busy = True
        known = self._known_fitting()
        self._submit(lambda: self._fetch("refresh", client, token, known, new_token=False))

    def on_result(self, result: CloudResult) -> None:
        self._busy = False
        if result.token is not None:
            self._token = result.token
            self._on_secret(result.token.value)
            self._store.set(
                TOKEN_KEY,
                {
                    "account": account_key(self._email),
                    "token": result.token.value,
                    "expires_at": result.token.expires_at,
                },
            )
        if result.error is not None:
            self._on_error(result.error, result.job)
        elif result.presets is not None:
            self._on_presets(result.presets)

    # worker side ----------------------------------------------------------------------

    @staticmethod
    def _fetch(
        job: str,
        client: CloudClient,
        token: Token,
        known_fitting: frozenset[str],
        *,
        new_token: bool = True,
    ) -> CloudResult:
        kept = token if new_token else None
        try:
            settings = client.slicer_settings(token.value)
            fitting: list[str] = []
            unread = 0
            private = _private_presets(settings)
            todo = [item for item in private if isinstance(item, dict) and needs_details(item)]
            for item in todo[:MAX_DETAILS]:
                setting_id = str(item.get("setting_id") or "")
                if not setting_id:
                    continue
                try:
                    if details_fit(client.setting(token.value, setting_id)):
                        fitting.append(setting_id)
                except CloudError as err:
                    if err.kind == cloud.AUTH:
                        raise
                    _LOGGER.debug("Bambu Cloud: no details for one preset (%s)", err)
                    if setting_id in known_fitting:
                        fitting.append(setting_id)
                    else:
                        unread += 1
            if unread:
                _LOGGER.warning(
                    "Bambu Cloud: %d preset(s) left out, their details could not be read", unread
                )
            return CloudResult(job, token=kept, presets=tuple(parse(settings, fitting)))
        except CloudError as err:
            return CloudResult(job, token=kept, error=err)

    # results ----------------------------------------------------------------------

    def _on_presets(self, presets: tuple[Preset, ...]) -> None:
        now = self._clock()
        self.catalog = Catalog(presets, now)
        self.reads += 1
        self._store.set(CATALOG_KEY, self.catalog.to_json())
        self._next_refresh = now + REFRESH_SECONDS
        _LOGGER.info(
            "Bambu Cloud: %d filament presets loaded, %d for the P1S with 0.4 mm nozzle",
            len(self.catalog),
            self.catalog.fitting,
        )
        self._set_status("ok", f"{self.catalog.fitting} presets for the P1S 0.4 mm")
        self.on_change()

    def _on_error(self, err: CloudError, job: str) -> None:
        kind = err.kind
        if kind in (cloud.CODE_REQUIRED, cloud.CODE_EXPIRED, cloud.CODE_INCORRECT):
            self._set_status(
                "code_required", f"{err}; enter the code from the e-mail in Home Assistant"
            )
        elif kind == cloud.AUTH:
            self._token = None
            self._store.set(TOKEN_KEY, None)
            if job == "refresh":
                self._set_status("expired", "the Bambu login expired")
                self.login()
            else:  # rejected right after a login: another one now would only loop
                self._retry_at = self._clock() + ERROR_RETRY_SECONDS
                self._set_status("error", f"{err}; trying again in an hour")
        elif kind in (cloud.WRONG_PASSWORD, cloud.TFA):
            self._set_status("error", f"{err}; fix the app options and restart the app")
        else:
            self._retry_at = self._clock() + ERROR_RETRY_SECONDS
            self._set_status("error", f"{err}; trying again in an hour")

    # helpers ----------------------------------------------------------------------

    def _known_fitting(self) -> frozenset[str]:
        """Presets whose details said they fit, for when the details cannot be read."""
        return frozenset(p.setting_id for p in self.catalog.presets if p.fits and not p.printer)

    def _saved_token(self) -> Token | None:
        saved = self._store.get(TOKEN_KEY)
        if not isinstance(saved, dict) or not self._email:
            return None
        if saved.get("account") != account_key(self._email):
            return None
        value, expires_at = saved.get("token"), saved.get("expires_at")
        if not isinstance(value, str) or not isinstance(expires_at, (int, float)):
            return None
        self._on_secret(value)
        return Token(value, float(expires_at))

    def _token_valid(self) -> bool:
        token = self._token
        return token is not None and token.expires_at - self._clock() > RENEW_BEFORE_SECONDS

    def _set_status(self, status: str, message: str) -> None:
        if (status, message) == (self.status, self.message):
            return
        changed = status != self.status
        self.status, self.message = status, message
        log = _LOGGER.warning if status in ("error", "expired") else _LOGGER.info
        log("Bambu Cloud: %s (%s)", status.replace("_", " "), message)
        if changed:
            self._reporter.emit("cloud_login", {"status": status, "message": message})
        self.on_change()


def _private_presets(settings: Mapping[str, Any]) -> list[Any]:
    """The account's own presets. An answer without that list must not clear the saved one."""
    filament = settings.get("filament")
    if isinstance(filament, Mapping) and "private" in filament:
        private = filament["private"]
        if private is None:
            return []
        if isinstance(private, list):
            return private
    raise CloudError(cloud.RESPONSE, "the Bambu Cloud answered without a preset list")
