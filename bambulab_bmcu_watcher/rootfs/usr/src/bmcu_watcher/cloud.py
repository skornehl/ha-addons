"""Bambu Cloud login and the account's slicer presets (unofficial API).

The cloud is only used to read the filament presets that Bambu Studio syncs;
printing stays on the LAN. Endpoints and request shapes follow pybambu from
ha-bambulab (MIT, https://github.com/greghesp/ha-bambulab). The e-mail address,
password, login code and token are never logged.
"""

from __future__ import annotations

import base64
import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from . import __version__

_LOGGER = logging.getLogger(__name__)

API_BASE = "https://api.bambulab.com"
LOGIN_PATH = "/v1/user-service/user/login"
EMAIL_CODE_PATH = "/v1/user-service/user/sendemail/code"
SETTINGS_PATH = "/v1/iot-service/api/slicer/setting?version=1.10.0.89&public=false"
SETTING_PATH = "/v1/iot-service/api/slicer/setting/{setting_id}"
TIMEOUT_SECONDS = 15
# Used when neither the answer nor the token says how long the token lasts.
FALLBACK_TOKEN_SECONDS = 30 * 24 * 3600

# Error kinds
CODE_REQUIRED = "code_required"
CODE_INCORRECT = "code_incorrect"
CODE_EXPIRED = "code_expired"
WRONG_PASSWORD = "wrong_password"  # noqa: S105 - an error kind, not a password
TFA = "tfa"
AUTH = "auth"
BLOCKED = "blocked"
NETWORK = "network"
RESPONSE = "response"

# (status, body) for a request
Transport = Callable[[str, str, Mapping[str, Any] | None, Mapping[str, str]], tuple[int, bytes]]


class CloudError(Exception):
    """A cloud request failed; kind says how, the message is safe to log."""

    def __init__(self, kind: str, message: str) -> None:
        super().__init__(message)
        self.kind = kind


@dataclass(frozen=True)
class Token:
    value: str
    expires_at: float


def urllib_transport(
    method: str, url: str, body: Mapping[str, Any] | None, headers: Mapping[str, str]
) -> tuple[int, bytes]:
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(url, data=data, method=method, headers=dict(headers))  # noqa: S310 - fixed https URL
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:  # noqa: S310
            return int(response.status), response.read()
    except urllib.error.HTTPError as err:
        return int(err.code), err.read()


def _headers(token: str | None = None) -> dict[str, str]:
    headers = {
        "User-Agent": f"bambulab-bmcu-watcher/{__version__}",
        "X-BBL-Client-Name": "bambulab-bmcu-watcher",
        "X-BBL-Client-Type": "homeautomation",
        "X-BBL-Client-Version": "01.00.00.00",
        "X-BBL-Language": "en-US",
        "X-BBL-OS-Type": "linux",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def token_expiry(answer: Mapping[str, Any], token: str, now: float) -> float:
    """When the token runs out: from the answer, else from the JWT, else a month."""
    expires_in = answer.get("expiresIn")
    if isinstance(expires_in, (int, float)) and expires_in > 0:
        return now + float(expires_in)
    parts = token.split(".")
    if len(parts) == 3:
        try:
            padded = parts[1] + "=" * (-len(parts[1]) % 4)
            claims = json.loads(base64.urlsafe_b64decode(padded))
            if isinstance(claims, dict) and isinstance(claims.get("exp"), (int, float)):
                return float(claims["exp"])
        except (ValueError, TypeError):
            pass
    return now + FALLBACK_TOKEN_SECONDS


class CloudClient:
    """Login (password, then e-mail code if asked) and preset requests."""

    def __init__(
        self,
        email: str,
        password: str | None,
        *,
        transport: Transport = urllib_transport,
        base_url: str = API_BASE,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._email = email
        self._password = password
        self._transport = transport
        self._base = base_url
        self._clock = clock

    # login ----------------------------------------------------------------------

    def login(self) -> Token:
        """Log in with the password. Raises CloudError(CODE_REQUIRED) after asking for a code."""
        if not self._password:
            self.request_code()
            raise CloudError(CODE_REQUIRED, "a login code was sent to the account's e-mail")
        status, answer = self._call(
            "POST",
            LOGIN_PATH,
            {"account": self._email, "password": self._password, "apiError": ""},
            allow_400=True,
        )
        if status == 400:
            if "incorrect password" in json.dumps(answer).lower():
                raise CloudError(WRONG_PASSWORD, "the Bambu account rejected the password")
            raise CloudError(RESPONSE, f"login refused ({_code_of(answer)})")
        token = str(answer.get("accessToken") or "")
        if token:
            return Token(token, token_expiry(answer, token, self._clock()))
        login_type = answer.get("loginType")
        if login_type == "verifyCode":
            self.request_code()
            raise CloudError(CODE_REQUIRED, "a login code was sent to the account's e-mail")
        if login_type == "tfa":
            raise CloudError(
                TFA, "the account uses two-factor authentication, which the app does not support"
            )
        raise CloudError(RESPONSE, f"unexpected login answer (loginType {login_type!r})")

    def request_code(self) -> None:
        self._call("POST", EMAIL_CODE_PATH, {"email": self._email, "type": "codeLogin"})

    def login_with_code(self, code: str) -> Token:
        status, answer = self._call(
            "POST", LOGIN_PATH, {"account": self._email, "code": code.strip()}, allow_400=True
        )
        if status == 400:
            error_code = answer.get("code")
            if error_code == 1:
                self.request_code()
                raise CloudError(CODE_EXPIRED, "the code had expired; a new one was sent")
            if error_code == 2:
                raise CloudError(CODE_INCORRECT, "the code was not accepted")
            raise CloudError(RESPONSE, f"code login refused ({_code_of(answer)})")
        token = str(answer.get("accessToken") or "")
        if not token:
            raise CloudError(RESPONSE, "the code login returned no token")
        return Token(token, token_expiry(answer, token, self._clock()))

    # presets ----------------------------------------------------------------------

    def slicer_settings(self, token: str) -> dict[str, Any]:
        _status, answer = self._call("GET", SETTINGS_PATH, None, token=token)
        return answer

    def setting(self, token: str, setting_id: str) -> dict[str, Any]:
        path = SETTING_PATH.format(setting_id=urllib.parse.quote(setting_id, safe=""))
        _status, answer = self._call("GET", path, None, token=token)
        return answer

    # transport ----------------------------------------------------------------------

    def _call(
        self,
        method: str,
        path: str,
        body: Mapping[str, Any] | None,
        *,
        token: str | None = None,
        allow_400: bool = False,
    ) -> tuple[int, dict[str, Any]]:
        try:
            status, raw = self._transport(method, self._base + path, body, _headers(token))
        except OSError as err:
            raise CloudError(
                NETWORK, f"cannot reach the Bambu Cloud ({type(err).__name__})"
            ) from err
        text = raw.decode(errors="replace")
        if status in (403, 429) and "cloudflare" in text.lower():
            raise CloudError(BLOCKED, f"the Bambu Cloud blocked the request (HTTP {status})")
        if status in (401, 403):
            raise CloudError(AUTH, f"the Bambu Cloud rejected the token (HTTP {status})")
        if status >= 400 and not (allow_400 and status == 400):
            raise CloudError(RESPONSE, f"the Bambu Cloud answered HTTP {status}")
        try:
            answer = json.loads(text) if text.strip() else {}
        except json.JSONDecodeError as err:
            raise CloudError(
                RESPONSE, "the Bambu Cloud answered something that is not JSON"
            ) from err
        if not isinstance(answer, dict):
            raise CloudError(RESPONSE, "the Bambu Cloud answered with an unexpected format")
        return status, answer


def _code_of(answer: Mapping[str, Any]) -> str:
    return str(answer.get("code", answer.get("error", "-")))
