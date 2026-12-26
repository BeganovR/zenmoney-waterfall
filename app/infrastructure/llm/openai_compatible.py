import asyncio
import mimetypes
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import httpx
import structlog

from app.application.llm_ports import AiUnavailable, Completion, ToolCall

RETRYABLE = {429, 502, 503, 504}
MAX_OUTPUT_CHARS = 24_000
log = structlog.get_logger(__name__)


class _OpenAIEndpoint:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str,
        *,
        read_timeout_seconds: int = 18,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        url = httpx.URL(base_url)
        if url.scheme not in {"http", "https"} or not url.host or url.userinfo or url.query:
            raise ValueError("Expected an HTTP(S) OpenAI-compatible base URL")
        self.model_name = model
        self._client = httpx.AsyncClient(
            base_url=str(url).rstrip("/") + "/",
            headers={"Authorization": f"Bearer {api_key}"} if api_key else None,
            follow_redirects=False,
            timeout=httpx.Timeout(read_timeout_seconds, connect=4),
            transport=transport,
        )

    async def _post(self, path: str, **kwargs: Any) -> Any:
        for attempt in (1, 2):
            try:
                response = await self._client.post(path, **kwargs)
            except (httpx.NetworkError, httpx.RemoteProtocolError) as error:
                log.warning(
                    "llm_connection_failed",
                    endpoint=path,
                    attempt=attempt,
                    error_type=type(error).__name__,
                    will_retry=attempt == 1,
                )
            except httpx.HTTPError as error:
                log.warning(
                    "llm_connection_failed",
                    endpoint=path,
                    attempt=attempt,
                    error_type=type(error).__name__,
                    will_retry=False,
                )
                raise AiUnavailable("Ошибка подключения к ИИ") from None
            else:
                if response.is_success:
                    try:
                        return response.json()
                    except ValueError:
                        log.warning(
                            "llm_invalid_json", endpoint=path, status_code=response.status_code
                        )
                        raise AiUnavailable("Некорректный ответ ИИ") from None
                retryable = response.status_code in RETRYABLE
                log.warning(
                    "llm_http_failed",
                    endpoint=path,
                    status_code=response.status_code,
                    attempt=attempt,
                    will_retry=retryable and attempt == 1,
                )
                if not retryable:
                    raise AiUnavailable("ИИ отклонил запрос")
            if attempt == 1:
                await asyncio.sleep(0.25)
        raise AiUnavailable("ИИ временно недоступен")

    async def aclose(self) -> None:
        await self._client.aclose()


def _token_count(value: Any) -> int | None:
    return value if type(value) is int and 0 <= value <= 100_000_000 else None


class OpenAICompatibleLLM(_OpenAIEndpoint):
    async def complete(
        self,
        messages: Sequence[dict[str, Any]],
        *,
        tools: Sequence[dict[str, Any]] = (),
        response_format: dict[str, Any] | None = None,
    ) -> Completion:
        payload: dict[str, Any] = {"model": self.model_name, "messages": list(messages)}
        if tools:
            payload.update(tools=list(tools), tool_choice="auto", parallel_tool_calls=False)
        if response_format:
            payload["response_format"] = response_format
        result = await self._post("chat/completions", json=payload)
        try:
            message = result["choices"][0]["message"]
            text = message.get("content") or ""
            entries = message.get("tool_calls") or []
            if not isinstance(text, str) or len(text) > MAX_OUTPUT_CHARS:
                raise ValueError
            if not isinstance(entries, list) or len(entries) > 8:
                raise ValueError
            calls = []
            for item in entries:
                name, arguments = item["function"]["name"], item["function"]["arguments"]
                call_id = item["id"]
                if item["type"] != "function" or not all(
                    isinstance(value, str) and 0 < len(value) <= bound
                    for value, bound in ((call_id, 120), (name, 120), (arguments, MAX_OUTPUT_CHARS))
                ):
                    raise ValueError
                calls.append(ToolCall(call_id, name, arguments))
            if len({call.id for call in calls}) != len(calls):
                raise ValueError
            usage = result.get("usage") or {}
            return Completion(
                text,
                tuple(calls),
                _token_count(usage.get("prompt_tokens")),
                _token_count(usage.get("completion_tokens")),
            )
        except (AttributeError, IndexError, KeyError, TypeError, ValueError):
            raise AiUnavailable("Некорректный ответ ИИ") from None


class OpenAICompatibleSTT(_OpenAIEndpoint):
    async def transcribe(self, audio: bytes, filename: str) -> str:
        if not audio or len(audio) > 25_000_000:
            raise AiUnavailable("Размер записи должен быть до 25 МБ")
        name = Path(filename).name
        content_type = mimetypes.guess_type(name)[0] or "application/octet-stream"
        result = await self._post(
            "audio/transcriptions",
            data={"model": self.model_name, "language": "ru", "response_format": "json"},
            files={"file": (name, audio, content_type)},
        )
        text = result.get("text") if isinstance(result, dict) else None
        if not isinstance(text, str) or not text.strip() or len(text) > MAX_OUTPUT_CHARS:
            raise AiUnavailable("Не удалось распознать речь")
        return text.strip()
