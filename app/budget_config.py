import json
import os
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator

Rubles = Annotated[int, Field(gt=0, le=1_000_000_000)]
Day = Annotated[int, Field(ge=1, le=31)]
Label = Annotated[str, Field(min_length=1, max_length=50, pattern=r"^\S[^\r\n]*$")]


class Income(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    slug: str = Field(pattern=r"^[a-z][a-z0-9_]{0,39}$")
    name: Label
    day: Day
    until: Day | None = None
    rub: Rubles
    reliable: bool = True

    @model_validator(mode="after")
    def valid_window(self):
        if self.until is not None and self.until < self.day:
            raise ValueError("Invalid income window")
        return self


def _setting(name, schema, default):
    try:
        raw = os.getenv(name, "").strip()
        return TypeAdapter(schema).validate_python(json.loads(raw) if raw else default, strict=True)
    except ValueError:
        raise ValueError(f"Проверьте {name} в .env") from None


def incomes() -> list[Income]:
    rows = _setting(
        "BUDGET_INCOMES",
        list[Income],
        [
            {"slug": "salary", "name": "Зарплата", "day": 10, "rub": 90000},
            {"slug": "bonus", "name": "Премия", "day": 25, "rub": 10000, "reliable": False},
        ],
    )
    if len({item.slug for item in rows}) != len(rows):
        raise ValueError("BUDGET_INCOMES: идентификаторы slug должны быть уникальны")
    return rows


def subscriptions() -> dict[str, int]:
    return _setting("BUDGET_SUBSCRIPTIONS", dict[Label, Rubles], {"Облако": 300, "Кино": 400})


def subscription_plan() -> tuple[int, int]:
    reserve = _setting(
        "BUDGET_ANNUAL_RESERVE_RUB", Annotated[int, Field(ge=0, le=1_000_000_000)], 300
    )
    return sum(subscriptions().values()) + reserve, _setting("BUDGET_SUBSCRIPTIONS_DAY", Day, 1)


def savings_target_minor() -> int:
    return _setting("BUDGET_SAVINGS_TARGET_RUB", Rubles, 20000) * 100
