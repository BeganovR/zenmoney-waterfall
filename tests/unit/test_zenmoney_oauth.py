import asyncio
import json
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from app.infrastructure.zenmoney_mcp import oauth


async def test_oauth_round_trip_and_serialized_refresh(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("ZENMONEY_AUTH_DIR", str(tmp_path))
    monkeypatch.delenv("ZENMONEY_MCP_URL", raising=False)
    monkeypatch.delenv("ZENMONEY_LOGIN_BIND", raising=False)
    calls = []

    def respond(url, **kwargs):
        calls.append(url)
        if url.endswith("register/"):
            assert kwargs["json"]["token_endpoint_auth_method"] == "none"
            payload = {"client_id": "client"}
        else:
            data = kwargs["data"]
            first = data["grant_type"] == "authorization_code"
            if first:
                assert data["code"] == "test-only" and len(data["code_verifier"]) >= 43
            else:
                assert data["refresh_token"] == "rotating-example"
            payload = {
                "token_type": "Bearer",
                "access_token": "example" if first else "renewed",
                "expires_in": 1 if first else 3600,
                "refresh_token": "rotating-example" if first else "new-example",
            }
        return httpx.Response(200, json=payload, request=httpx.Request("POST", url))

    monkeypatch.setattr(oauth.httpx, "post", respond)
    original = oauth.HTTPServer
    ready = asyncio.Event()
    loop = asyncio.get_running_loop()

    def local(addr, handler):
        server = original(("127.0.0.1", 0), handler)
        monkeypatch.setattr(oauth, "LOOPBACK", f"127.0.0.1:{server.server_port}")
        loop.call_soon_threadsafe(ready.set)
        return server

    monkeypatch.setattr(oauth, "HTTPServer", local)
    task = asyncio.create_task(asyncio.to_thread(oauth.login))
    await asyncio.wait_for(ready.wait(), timeout=5)
    async with httpx.AsyncClient(base_url="http://" + oauth.LOOPBACK, trust_env=False) as browser:
        start = await browser.get("/")
        query = parse_qs(urlsplit(start.headers["location"]).query)
        assert query["code_challenge_method"] == ["S256"]
        assert (await browser.get("/callback?code=example&state=wrong")).status_code == 400
        result = await browser.get(
            "/callback", params={"code": "test-only", "state": query["state"][0]}
        )
        assert result.status_code == 200
    await task
    assert oauth.signed_in()
    results = await asyncio.gather(*(oauth.access_token(oauth.RESOURCE) for _ in range(3)))
    assert results == ["renewed"] * 3 and len(calls) == 3
    path = tmp_path / "oauth.json"
    assert path.stat().st_mode & 0o777 == 0o600
    assert json.loads(path.read_text())["refresh_token"] == "new-example"
    assert "test-only" not in str(capsys.readouterr())


async def test_oauth_never_sends_managed_credentials_to_another_host():
    with pytest.raises(ValueError, match="MCP"):
        await oauth.access_token("https://example.invalid/mcp")
