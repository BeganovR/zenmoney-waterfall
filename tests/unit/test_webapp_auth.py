import hashlib
import hmac
import json
from urllib.parse import urlencode

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from app.interfaces.api.auth import WebAppAuth
from app.telegram_config import telegram_allowed_user_ids, telegram_user_names

TOKEN = "12345:test-telegram-token"
NOW = 1_800_000_000
USER = 1_234_567_890


def _signed(fields):
    content = "\n".join(f"{key}={fields[key]}" for key in sorted(fields))
    key = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
    expected = hmac.new(key, content.encode(), hashlib.sha256).hexdigest()
    return urlencode({**fields, "hash": expected})


def test_signed_mini_app_payload_and_whitelist():
    fields = {
        "auth_date": str(NOW),
        "signature": "test-signature-for-third-parties",
        "query_id": "a+b & test",
        "user": json.dumps({"id": USER, "first_name": "Анна + Мария"}, ensure_ascii=False),
    }
    auth = WebAppAuth(TOKEN, USER)
    encoded = _signed(fields)
    assert auth.verify(encoded, now=NOW) == USER
    for bad in (
        encoded.replace("a%2Bb", "something-else"),
        encoded + f"&auth_date={NOW}",
        encoded.replace("signature=", "unrelated="),
        _signed({**fields, "auth_date": str(NOW + 31)}),
        _signed({**fields, "auth_date": str(NOW - 3601)}),
        _signed({**fields, "user": '{"id": true}'}),
        "hash=bad-data",
    ):
        with pytest.raises(ValueError):
            auth.verify(bad, now=NOW)
    with pytest.raises(PermissionError):
        auth.verify(_signed({**fields, "user": '{"id": 42}'}), now=NOW)


def _request(address, headers):
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/plan",
            "client": (address, 1024),
            "headers": headers,
        }
    )


async def test_shared_whitelist_and_verified_names(monkeypatch):
    first, second, stranger = USER, USER + 1, USER + 2
    env = {
        "TELEGRAM_ALLOWED_USER_IDS": f"{first}, {second}",
        "TELEGRAM_ALLOWED_USER_ID": str(stranger),
        "TELEGRAM_USER_NAMES": f"{first}:Иван",
    }
    assert telegram_allowed_user_ids(env) == frozenset({first, second})
    assert telegram_allowed_user_ids({"TELEGRAM_ALLOWED_USER_ID": str(first)}) == frozenset({first})
    with pytest.raises(ValueError, match="positive"):
        telegram_allowed_user_ids({"TELEGRAM_ALLOWED_USER_IDS": f"{first},wrong"})
    auth = WebAppAuth(
        bot_token=TOKEN,
        allowed_user_ids=telegram_allowed_user_ids(env),
        user_names=telegram_user_names(env),
    )
    monkeypatch.setattr("app.interfaces.api.auth.time.time", lambda: NOW)
    for user, name in ((first, "Иван"), (second, "Анна")):
        payload = _signed(
            {"auth_date": str(NOW), "user": json.dumps({"id": user, "first_name": "Анна"})}
        )
        request = _request("127.0.0.1", [(b"x-telegram-init-data", payload.encode())])
        assert await auth.authorize(request) == user
        assert request.state.telegram_user_name == name
    payload = _signed({"auth_date": str(NOW), "user": json.dumps({"id": stranger})})
    with pytest.raises(HTTPException) as error:
        await auth.authorize(_request("127.0.0.1", [(b"x-telegram-init-data", payload.encode())]))
    assert error.value.status_code == 403


async def test_dev_bypass_requires_explicit_environment_and_loopback_and_request_header():
    with pytest.raises(ValueError, match="APP_ENV"):
        WebAppAuth(dev_bypass=True)
    auth = WebAppAuth(allowed_user_id=USER, dev_bypass=True, environment="test")
    header = [(b"x-local-dev-auth", b"1")]
    assert await auth.authorize(_request("127.0.0.1", header)) == USER
    assert await auth.authorize(_request("::1", header)) == USER
    default = WebAppAuth(allowed_user_id=USER)
    for checker, request in (
        (auth, _request("192.0.2.1", header)),
        (auth, _request("127.0.0.1", [])),
        (auth, _request("127.0.0.1", [*header, (b"x-telegram-init-data", b"tampered")])),
        (default, _request("127.0.0.1", header)),
    ):
        with pytest.raises(HTTPException) as error:
            await checker.authorize(request)
        assert error.value.status_code == 401
