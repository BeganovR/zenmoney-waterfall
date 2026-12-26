import re

_SECRET_VALUES = re.compile(
    r"\b(?:[0-9]{6,12}:[A-Za-z0-9_-]{25,}|sk-[A-Za-z0-9_-]{20,}|"
    r"github_pat_[A-Za-z0-9_]{20,}|gh[opusr]_[A-Za-z0-9]{20,}|"
    r"AIza[A-Za-z0-9_-]{30,}|xox[baprs]-[A-Za-z0-9-]{15,}|"
    r"Bearer\s+[A-Za-z0-9._~+/=-]{12,})",
    re.IGNORECASE,
)
_SECRET_FIELDS = frozenset(
    {
        "authorization",
        "proxyauthorization",
        "token",
        "password",
        "apikey",
        "bottoken",
        "accesstoken",
        "refreshtoken",
        "initdata",
        "secret",
        "clientsecret",
        "credential",
    }
)


def is_secret_field(key: object) -> bool:
    return isinstance(key, str) and re.sub(r"[^a-z]", "", key.casefold()) in _SECRET_FIELDS


def redact_text(value: str, secrets: tuple[str, ...] = ()) -> str:
    for secret in secrets:
        value = value.replace(secret, "[скрыто]")
    return _SECRET_VALUES.sub("[скрыто]", value).replace("\x00", "")
