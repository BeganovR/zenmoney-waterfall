import hmac
import json
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from ipaddress import ip_address
from urllib.parse import parse_qsl

from fastapi import HTTPException, Request

_FIELDS = re.compile(r"[a-zA-Z0-9_]{1,64}")
_HASH = re.compile(r"[a-f0-9]{64}")
_EPOCH = re.compile(r"[0-9]{1,12}")


@dataclass(frozen=True, slots=True)
class WebAppAuth:
    bot_token: str = field(default="", repr=False)
    allowed_user_id: int | None = None
    max_age_seconds: int = 3600
    environment: str = "production"
    dev_bypass: bool = False
    allowed_user_ids: frozenset[int] = frozenset()
    user_names: Mapping[int, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not 1 <= self.max_age_seconds <= 86400:
            raise ValueError("TELEGRAM_INIT_DATA_MAX_AGE_SECONDS must be between 1 and 86400")
        users = frozenset(self.allowed_user_ids)
        if not users and self.allowed_user_id is not None:
            users = frozenset({self.allowed_user_id})
        if any(type(user) is not int or not 0 < user < 2**63 for user in users):
            raise ValueError("TELEGRAM_ALLOWED_USER_IDS must contain positive user IDs")
        object.__setattr__(self, "allowed_user_ids", users)
        if self.dev_bypass and self.environment not in {"local", "test"}:
            raise ValueError("DEV_AUTH_BYPASS requires APP_ENV=local or APP_ENV=test")

    def verify(self, init_data: str, *, now: int | None = None) -> int:
        return self.verify_identity(init_data, now=now)[0]

    def verify_identity(self, init_data: str, *, now: int | None = None) -> tuple[int, str | None]:
        if not self.bot_token or not self.allowed_user_ids or not 0 < len(init_data) <= 16384:
            raise ValueError("Invalid Telegram authorization")
        pairs = parse_qsl(
            init_data,
            strict_parsing=True,
            keep_blank_values=True,
            errors="strict",
            max_num_fields=32,
        )
        fields = dict(pairs)
        if len(fields) != len(pairs) or any(
            not _FIELDS.fullmatch(key) or "\n" in value or "\r" in value for key, value in pairs
        ):
            raise ValueError("Invalid Telegram authorization")
        signature = fields.pop("hash", "")
        if not _HASH.fullmatch(signature):
            raise ValueError("Invalid Telegram authorization")
        data = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
        signing_key = hmac.digest(b"WebAppData", self.bot_token.encode(), "sha256")
        expected = hmac.digest(signing_key, data.encode(), "sha256").hex()
        if not hmac.compare_digest(signature, expected):
            raise ValueError("Invalid Telegram authorization")

        timestamp = fields.get("auth_date", "")
        if not _EPOCH.fullmatch(timestamp):
            raise ValueError("Invalid Telegram authorization")
        age = (int(time.time()) if now is None else now) - int(timestamp)
        if not -30 <= age <= self.max_age_seconds:
            raise ValueError("Expired Telegram authorization")
        user = json.loads(fields.get("user", "null"))
        if not isinstance(user, dict) or type(user.get("id")) is not int:
            raise ValueError("Telegram user is missing")
        user_id = user["id"]
        if user_id not in self.allowed_user_ids:
            raise PermissionError("Telegram user is not authorized")
        first_name = user.get("first_name")
        name = self.user_names.get(user_id) or (
            first_name.strip() if isinstance(first_name, str) else None
        )
        return user_id, name or None

    async def authorize(self, request: Request) -> int:
        init_data = request.headers.get("x-telegram-init-data")
        if init_data is None and self.dev_bypass and request.headers.get("x-local-dev-auth") == "1":
            try:
                if request.client and ip_address(request.client.host).is_loopback:
                    user_id = min(self.allowed_user_ids, default=1)
                    request.state.telegram_user_name = self.user_names.get(user_id)
                    return user_id
            except ValueError:
                pass
        try:
            user_id, name = self.verify_identity(init_data or "")
            request.state.telegram_user_name = name
            return user_id
        except PermissionError as error:
            raise HTTPException(status_code=403, detail="Доступ к бюджету закрыт") from error
        except (ValueError, RecursionError) as error:
            raise HTTPException(
                status_code=401, detail="Откройте приложение заново в Telegram"
            ) from error
