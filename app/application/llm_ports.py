from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Protocol


class AiUnavailable(RuntimeError):
    pass


class CodexAuthExpired(AiUnavailable):
    message = "Токен подписки Codex истёк. Запустите codex в терминале для обновления авторизации."

    def __init__(self) -> None:
        super().__init__(self.message)


@dataclass(frozen=True, slots=True)
class ToolCall:
    id: str
    name: str
    arguments: str

    def message_value(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "type": "function",
            "function": {"name": self.name, "arguments": self.arguments},
        }


@dataclass(frozen=True, slots=True)
class Completion:
    text: str = ""
    calls: tuple[ToolCall, ...] = ()
    tokens_in: int | None = None
    tokens_out: int | None = None


class LLM(Protocol):
    model_name: str

    async def complete(
        self,
        messages: Sequence[dict[str, Any]],
        *,
        tools: Sequence[dict[str, Any]] = (),
        response_format: dict[str, Any] | None = None,
    ) -> Completion: ...

    async def aclose(self) -> None: ...


class SpeechToText(Protocol):
    model_name: str

    async def transcribe(self, audio: bytes, filename: str) -> str: ...

    async def aclose(self) -> None: ...
