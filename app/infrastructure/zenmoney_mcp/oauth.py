import asyncio
import fcntl
import json
import os
import secrets
import tempfile
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
from mcp.client.auth.oauth2 import PKCEParameters

ISSUER = "https://api.zenmoney.app"
RESOURCE = ISSUER + "/mcp"
LOOPBACK = "127.0.0.1:8765"
REDIRECT = f"http://{LOOPBACK}/callback"


def _directory():
    return Path(os.getenv("ZENMONEY_AUTH_DIR") or ".secrets/zenmoney")


def signed_in():
    return (_directory() / "oauth.json").is_file()


@contextmanager
def _locked():
    directory = _directory()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (directory / "refresh.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield directory / "oauth.json"


def _exchange(path, client_id, grant, refresh=None):
    response = httpx.post(
        ISSUER + "/oauth2/token/",
        data={"client_id": client_id, "resource": RESOURCE, **grant},
        timeout=20,
    )
    response.raise_for_status()
    data = response.json()
    if not data.get("access_token") or data.get("token_type", "").lower() != "bearer":
        raise ValueError("Invalid OAuth response")
    saved = {
        "client_id": client_id,
        "access_token": data["access_token"],
        "refresh_token": data.get("refresh_token") or refresh,
        "expires_at": time.time() + int(data.get("expires_in", 3600)),
    }
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as tmp:
        json.dump(saved, tmp)
    os.replace(tmp.name, path)
    return saved["access_token"]


def _access_token():
    with _locked() as path:
        data = json.loads(path.read_text())
        if data["expires_at"] > time.time() + 60:
            return data["access_token"]
        refresh = data["refresh_token"]
        if not refresh:
            raise ValueError("Refresh unavailable")
        return _exchange(
            path,
            data["client_id"],
            {"grant_type": "refresh_token", "refresh_token": refresh},
            refresh,
        )


async def access_token(url):
    if url != RESOURCE:
        raise ValueError("Для своего адреса MCP задайте отдельный ZENMONEY_MCP_BEARER_TOKEN")
    try:
        return await asyncio.to_thread(_access_token)
    except (OSError, ValueError, TypeError, KeyError, httpx.HTTPError):
        raise ValueError("Нет действующей авторизации Дзен-мани. Выполните login.") from None


def _authorize(client_id, bind):
    pkce = PKCEParameters.generate()
    state = secrets.token_urlsafe(32)
    authorize = (
        ISSUER
        + "/oauth2/authorize/?"
        + urlencode(
            {
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": REDIRECT,
                "code_challenge": pkce.code_challenge,
                "code_challenge_method": "S256",
                "state": state,
                "resource": RESOURCE,
                "scope": "all",
            }
        )
    )
    code = None

    class Callback(BaseHTTPRequestHandler):
        def setup(self):
            self.request.settimeout(8)
            super().setup()

        def log_message(self, *_):
            pass

        def do_GET(self):
            nonlocal code
            if self.headers.get("Host") != LOOPBACK:
                self.send_error(400)
                return
            if self.path == "/":
                self.send_response(302)
                self.send_header("Location", authorize)
            else:
                parts = urlsplit(self.path)
                query = parse_qs(parts.query)
                if (
                    parts.path != "/callback"
                    or query.get("state") != [state]
                    or query.get("iss", [ISSUER]) != [ISSUER]
                    or len(query.get("code", [])) != 1
                ):
                    self.send_error(400)
                    return
                code = query["code"][0]
                self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write("Вернитесь в терминал и проверьте результат входа.".encode())

    with HTTPServer((bind, 8765), Callback) as server:
        server.timeout = 1
        print(f"Откройте http://{LOOPBACK}/ в браузере на этом компьютере (5 минут)", flush=True)
        deadline = time.monotonic() + 300
        while not code and time.monotonic() < deadline:
            server.handle_request()
    if not code:
        raise ValueError("Authorization timeout")
    return {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": REDIRECT,
        "code_verifier": pkce.code_verifier,
    }


def login():
    if (
        os.getenv("ZENMONEY_MCP_BEARER_TOKEN")
        or os.getenv("ZENMONEY_MCP_URL", RESOURCE) != RESOURCE
    ):
        raise ValueError("Для входа нужен стандартный MCP URL и пустой ZENMONEY_MCP_BEARER_TOKEN")
    try:
        response = httpx.post(
            ISSUER + "/oauth2/register/",
            json={
                "client_name": "Waterfall Budget",
                "redirect_uris": [REDIRECT],
                "token_endpoint_auth_method": "none",
                "response_types": ["code"],
                "grant_types": ["authorization_code", "refresh_token"],
                "scope": "all",
            },
            timeout=20,
        )
        response.raise_for_status()
        client_id = response.json()["client_id"]
        grant = _authorize(client_id, os.getenv("ZENMONEY_LOGIN_BIND", "127.0.0.1"))
        with _locked() as path:
            _exchange(path, client_id, grant)
    except (OSError, ValueError, TypeError, KeyError, httpx.HTTPError):
        raise ValueError(
            "Вход не выполнен. Проверьте сеть, порт 8765 и разрешение в Дзен-мани."
        ) from None
