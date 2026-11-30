"""Bambu Cloud client against a fake HTTP transport (no real account involved)."""

import base64
import json

import pytest

from bmcu_watcher import cloud
from bmcu_watcher.cloud import CloudClient, CloudError, token_expiry

EMAIL = "user@example.com"
PASSWORD = "not-a-real-password"


class FakeHttp:
    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls = []

    def __call__(self, method, url, body, headers):
        self.calls.append((method, url, body, dict(headers)))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        status, payload = answer
        raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        return status, raw


def client(http, password=PASSWORD):
    return CloudClient(EMAIL, password, transport=http, clock=lambda: 1000.0)


def test_password_login_returns_token():
    http = FakeHttp((200, {"accessToken": "tok", "expiresIn": 7200}))
    token = client(http).login()
    assert (token.value, token.expires_at) == ("tok", 8200.0)
    method, url, body, headers = http.calls[0]
    assert (method, url) == ("POST", cloud.API_BASE + cloud.LOGIN_PATH)
    assert body == {"account": EMAIL, "password": PASSWORD, "apiError": ""}
    assert "Authorization" not in headers


def test_verify_code_login_requests_a_code():
    http = FakeHttp((200, {"loginType": "verifyCode"}), (200, {}))
    with pytest.raises(CloudError) as err:
        client(http).login()
    assert err.value.kind == cloud.CODE_REQUIRED
    assert http.calls[1][1].endswith(cloud.EMAIL_CODE_PATH)
    assert http.calls[1][2] == {"email": EMAIL, "type": "codeLogin"}


def test_account_without_password_goes_straight_to_the_code():
    http = FakeHttp((200, {}))
    with pytest.raises(CloudError) as err:
        client(http, password=None).login()
    assert err.value.kind == cloud.CODE_REQUIRED
    assert len(http.calls) == 1


def test_wrong_password_and_tfa():
    http = FakeHttp((400, {"code": 4, "error": "Incorrect password"}))
    with pytest.raises(CloudError) as err:
        client(http).login()
    assert err.value.kind == cloud.WRONG_PASSWORD
    http = FakeHttp((200, {"loginType": "tfa", "tfaKey": "x"}))
    with pytest.raises(CloudError) as err:
        client(http).login()
    assert err.value.kind == cloud.TFA


def test_code_login():
    http = FakeHttp((200, {"accessToken": "tok2"}))
    assert client(http).login_with_code(" 123456 ").value == "tok2"
    assert http.calls[0][2] == {"account": EMAIL, "code": "123456"}


def test_expired_code_asks_for_a_new_one_and_wrong_code_does_not():
    http = FakeHttp((400, {"code": 1}), (200, {}))
    with pytest.raises(CloudError) as err:
        client(http).login_with_code("111111")
    assert err.value.kind == cloud.CODE_EXPIRED
    assert len(http.calls) == 2
    http = FakeHttp((400, {"code": 2}))
    with pytest.raises(CloudError) as err:
        client(http).login_with_code("222222")
    assert err.value.kind == cloud.CODE_INCORRECT
    assert len(http.calls) == 1


def test_settings_use_the_token():
    http = FakeHttp((200, {"filament": {"private": []}}), (200, {"setting": {}}))
    c = client(http)
    assert c.slicer_settings("tok") == {"filament": {"private": []}}
    assert http.calls[0][3]["Authorization"] == "Bearer tok"
    c.setting("tok", "PFUS a/b")
    assert http.calls[1][1].endswith("/slicer/setting/PFUS%20a%2Fb")


@pytest.mark.parametrize(
    ("answer", "kind"),
    [
        ((401, {"message": "unauthorized"}), cloud.AUTH),
        ((403, b"<html>Attention Required! | Cloudflare</html>"), cloud.BLOCKED),
        ((500, {}), cloud.RESPONSE),
        ((200, b"not json"), cloud.RESPONSE),
        (OSError("timed out"), cloud.NETWORK),
    ],
)
def test_failures_have_a_kind(answer, kind):
    with pytest.raises(CloudError) as err:
        client(FakeHttp(answer)).slicer_settings("tok")
    assert err.value.kind == kind


def test_errors_never_contain_the_credentials():
    http = FakeHttp((400, {"code": 9, "error": "something"}))
    with pytest.raises(CloudError) as err:
        client(http).login()
    assert EMAIL not in str(err.value)
    assert PASSWORD not in str(err.value)


def test_token_expiry_from_jwt_and_fallback():
    claims = base64.urlsafe_b64encode(json.dumps({"exp": 5000}).encode()).decode().rstrip("=")
    assert token_expiry({}, f"h.{claims}.s", 1000.0) == 5000.0
    assert token_expiry({}, "opaque", 1000.0) == 1000.0 + cloud.FALLBACK_TOKEN_SECONDS
