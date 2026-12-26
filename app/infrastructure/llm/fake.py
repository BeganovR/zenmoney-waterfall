import json
import re
from collections import deque
from collections.abc import Iterable, Sequence
from typing import Any

from app.application.llm_ports import AiUnavailable, Completion, ToolCall


class FakeLLM:
    model_name = "fake-local"

    def __init__(self, completions: Iterable[Completion | AiUnavailable] = ()) -> None:
        self.completions = deque(completions)

    async def complete(
        self,
        messages: Sequence[dict[str, Any]],
        *,
        tools: Sequence[dict[str, Any]] = (),
        response_format: dict[str, Any] | None = None,
    ) -> Completion:
        if self.completions:
            value = self.completions.popleft()
            if isinstance(value, AiUnavailable):
                raise value
            return value
        if response_format:
            return Completion(
                '{"suggested_envelope_slug":null,"top_3_alternatives":[],"confidence":0,'
                '"reason":"Недостаточно данных"}'
            )
        if messages[-1]["role"] == "tool":
            data = json.loads(messages[-1]["content"])
            if data.get("parts"):
                return Completion("Проверьте категорию и подтвердите предложение.")
            if data.get("error"):
                return Completion(data["error"])
        context = json.loads(
            next(item["content"] for item in reversed(messages) if item["role"] == "user")
        )
        request = " ".join(context["request"].casefold().split())
        operation = context.get("operation")
        if operation:
            matches = [
                item["slug"]
                for item in context.get("envelopes", ())
                if request.removeprefix("это ").strip(".! ")
                in (item["slug"], item["name"].casefold())
            ]
            if len(matches) == 1:
                args = {
                    "raw_tx_id": operation["raw_tx_id"],
                    "envelope_slug": matches[0],
                    "split_items": None,
                }
                return Completion(
                    calls=(ToolCall("fake-call", "propose_tx_classification", json.dumps(args)),)
                )
            return Completion("Укажите точное название категории или выберите её на карточке.")
        if re.search(r"\bснимок бюджета\b", request) and messages[-1]["role"] == "user":
            month = re.search(r"\b\d{4}-\d{2}\b", request)
            args = {"year_month": month.group() if month else context["today"][:7]}
            return Completion(
                calls=(ToolCall("fake-call", "get_budget_snapshot", json.dumps(args)),)
            )
        if messages[-1]["role"] == "tool":
            return Completion(
                "Снимок бюджета получен. Подробности доступны в разделе «План и Фонды»."
            )
        return Completion(
            "Помощник в локальном режиме. Доступны снимок бюджета и точные названия категорий в ответе на карточку."
        )

    async def aclose(self) -> None:
        pass


class FakeSTT:
    model_name = "fake-stt-local"

    def __init__(self, transcript: str = "Продукты") -> None:
        self.transcript = transcript

    async def transcribe(self, audio: bytes, filename: str) -> str:
        if not audio:
            raise AiUnavailable("Пустое голосовое сообщение")
        return self.transcript

    async def aclose(self) -> None:
        pass
