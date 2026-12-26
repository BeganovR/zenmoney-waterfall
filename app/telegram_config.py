import os
from collections.abc import Mapping
from hashlib import sha256
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit


def versioned_mini_app_url(url: str, static_dir: Path | None = None) -> str:
    if not url:
        return url
    directory = static_dir or Path(os.getenv("FRONTEND_DIST", "frontend/dist"))
    try:
        version = sha256((directory / "index.html").read_bytes()).hexdigest()[:12]
    except FileNotFoundError:
        return url
    parts = urlsplit(url)
    query = [
        (key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True) if key != "v"
    ]
    return parts._replace(query=urlencode([*query, ("v", version)])).geturl()


def _user_id(value: str) -> int:
    if not value.isascii() or not value.isdecimal() or not 0 < int(value) < 2**63:
        raise ValueError("Telegram user IDs must be positive integers")
    return int(value)


def telegram_allowed_user_ids(env: Mapping[str, str] | None = None) -> frozenset[int]:
    env = os.environ if env is None else env
    raw = env.get("TELEGRAM_ALLOWED_USER_IDS", "").strip()
    if raw:
        return frozenset(_user_id(item.strip()) for item in raw.split(","))
    legacy = env.get("TELEGRAM_ALLOWED_USER_ID", "").strip()
    return frozenset({_user_id(legacy)}) if legacy else frozenset()


def telegram_user_names(env: Mapping[str, str] | None = None) -> dict[int, str]:
    env = os.environ if env is None else env
    raw = env.get("TELEGRAM_USER_NAMES", "").strip()
    names = {}
    for entry in raw.split(",") if raw else ():
        user, separator, name = entry.partition(":")
        if not separator or not name.strip():
            raise ValueError("TELEGRAM_USER_NAMES must use ID:Name entries")
        names[_user_id(user.strip())] = name.strip()
    return names
