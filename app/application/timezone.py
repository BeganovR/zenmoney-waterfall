import os


def configured_timezone() -> str:
    return os.getenv("ZENMONEY_TIMEZONE", "Europe/Moscow")
