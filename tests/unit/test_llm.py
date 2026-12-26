import json
from datetime import date

import httpx
import pytest
from structlog.testing import capture_logs

from app.application.ai_service import create_ai_service
from app.application.ai_tools import AiToolRegistry, ToolContext
from app.application.llm_ports import AiUnavailable, ToolCall
from app.infrastructure.llm.openai_compatible import OpenAICompatibleLLM, OpenAICompatibleSTT


async def test_missing_credentials_use_offline_adapter_and_scrub_database_password(monkeypatch):
    monkeypatch.setenv("LLM_MODE", "auto")
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.setenv("LLM_BASE_URL", "https://api.openai.com/v1")
    monkeypatch.setenv("LLM_MODEL", "remote-model")
    monkeypatch.setenv(
        "DATABASE_URL", "postgresql://owner:offline%20password@db.example.invalid/db"
    )
    ai = create_ai_service(None)
    try:
        assert ai.llm.model_name == "fake-local"
        assert not ai.classification_enabled and ai.stt is None
        assert ai.scrub("offline password") == "[скрыто]"
        assert ai.scrub({"accessToken": "supersecret"}) == {"accessToken": "[скрыто]"}
    finally:
        await ai.aclose()


def _assert_closed(schema):
    if isinstance(schema, dict):
        if schema.get("type") == "object":
            assert schema["additionalProperties"] is False
            assert set(schema["properties"]) == set(schema["required"])
        for value in schema.values():
            _assert_closed(value)
    elif isinstance(schema, list):
        for value in schema:
            _assert_closed(value)


async def test_local_llm_timeout_applies_to_http_and_tool_rounds(monkeypatch):
    monkeypatch.setenv("LLM_MODE", "auto")
    monkeypatch.setenv("LLM_API_KEY", "")
    monkeypatch.setenv("LLM_BASE_URL", "http://127.0.0.1:18766/v1")
    monkeypatch.setenv("LLM_MODEL", "local-model")
    monkeypatch.setenv("LLM_READ_TIMEOUT_SECONDS", "70")
    ai = create_ai_service(None)
    try:
        assert isinstance(ai.llm, OpenAICompatibleLLM)
        assert "authorization" not in ai.llm._client.headers
        assert ai.llm._client.timeout.read == 70
        assert ai.answer_timeout == 225
        assert ai.classification_timeout == 85
        assert ai.classification_concurrency == 1
    finally:
        await ai.aclose()


@pytest.mark.parametrize(
    ("mode", "base_url", "is_live"),
    [
        ("auto", "http://localhost:11434/v1", True),
        ("auto", "http://[::1]:11434/v1", True),
        ("auto", "http://10.1.0.2:11434/v1", True),
        ("fake", "http://localhost:11434/v1", False),
        ("live", "https://llm.example.invalid/v1", True),
    ],
)
async def test_llm_without_key_uses_requested_mode(monkeypatch, mode, base_url, is_live):
    monkeypatch.setenv("LLM_MODE", mode)
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.setenv("LLM_BASE_URL", base_url)
    monkeypatch.setenv("LLM_MODEL", "configured-model")
    ai = create_ai_service(None)
    try:
        assert isinstance(ai.llm, OpenAICompatibleLLM) is is_live
        assert ai.classification_enabled is is_live
    finally:
        await ai.aclose()


async def test_exact_strict_registry_rejects_wrong_types_fields_and_unknown_tool():
    registry = AiToolRegistry(None, None)
    definitions = registry.tool_definitions()
    assert {item["function"]["name"] for item in definitions} == {
        "get_budget_snapshot",
        "get_cashflow_timeline",
        "search_transactions",
        "simulate_expense",
        "simulate_income_change",
        "propose_one_off_goal",
        "propose_scheduled_expense",
        "propose_tx_classification",
    }
    for item in definitions:
        assert item["function"]["strict"] is True
        _assert_closed(item["function"]["parameters"])

    invalid = (
        (
            "simulate_expense",
            '{"amount_minor":12.5,"date":"2026-12-01","target_envelope_slug":"food"}',
        ),
        (
            "simulate_expense",
            '{"amount_minor":"1200","date":"2026-12-01","target_envelope_slug":"food"}',
        ),
        (
            "simulate_expense",
            '{"amount_minor":true,"date":"2026-12-01","target_envelope_slug":"food"}',
        ),
        ("get_budget_snapshot", '{"year_month":"2026-13"}'),
        ("get_cashflow_timeline", '{"days":45,"sql":"delete from ledger_entries"}'),
        ("get_cashflow_timeline", '{"days":46}'),
        ("search_transactions", '{"date_from":"2026-12-30","date_to":"2026-12-01"}'),
        ("propose_scheduled_expense", '{"name":"Кафе","amount_minor":0,"date":"2026-12-20"}'),
        ("propose_tx_classification", '{"raw_tx_id":2,"envelope_slug":"food","split_items":[]}'),
        ("propose_tx_classification", '{"raw_tx_id":2,"envelope_slug":null,"split_items":null}'),
        ("write_ledger", "{}"),
    )
    for name, arguments in invalid:
        result = await registry.invoke(ToolCall("bad", name, arguments), ToolContext(None, 2))
        assert "error" in result.data
        assert result.draft_kind is None
    result = await registry.invoke(
        ToolCall(
            "other",
            "propose_tx_classification",
            '{"raw_tx_id":3,"envelope_slug":"food","split_items":null}',
        ),
        ToolContext(None, 2),
    )
    assert "error" in result.data


async def test_scheduled_expense_draft_uses_calendar_horizon():
    registry = AiToolRegistry(None, None)
    ctx = ToolContext(None, None, today=date(2026, 12, 5))
    for when in ("2026-12-04", "2027-01-20"):
        call = ToolCall(
            "expense",
            "propose_scheduled_expense",
            json.dumps({"name": "Кафе", "amount_minor": 500_000, "date": when}),
        )
        result = await registry.invoke(call, ctx)
        assert result.draft_kind is None
        assert result.data == {"error": "Выберите дату в ближайшие 45 дней"}
    call = ToolCall(
        "expense",
        "propose_scheduled_expense",
        '{"name":"Кафе","amount_minor":500000,"date":"2027-01-19"}',
    )
    result = await registry.invoke(call, ctx)
    assert result.draft_kind == "scheduled_expense"
    assert result.data == {"name": "Кафе", "amount_minor": 500_000, "date": "2027-01-19"}


async def test_openai_compatible_chat_and_voice_with_mock_http_transport():
    seen = []

    async def upstream(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        assert request.headers["authorization"] == "Bearer fake-only-key"
        if request.url.path.endswith("chat/completions"):
            body = json.loads(request.content)
            assert body["tool_choice"] == "auto"
            assert body["parallel_tool_calls"] is False
            assert body["model"] == "local-model"
            assert len(body["tools"]) == 8
            if len(seen) == 1:
                return httpx.Response(503, json={"detail": "temporary upstream failure"})
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "tool_calls": [
                                    {
                                        "type": "function",
                                        "id": "call_1",
                                        "function": {
                                            "name": "get_budget_snapshot",
                                            "arguments": '{"year_month":"2026-12"}',
                                        },
                                    }
                                ]
                            }
                        }
                    ],
                    "usage": {"prompt_tokens": 17, "completion_tokens": 9},
                },
            )
        assert request.url.path == "/v1/audio/transcriptions"
        assert b'filename="voice.ogg"' in request.content
        assert b"audio-for-local-test" in request.content
        assert b"whisper-1" in request.content
        return httpx.Response(200, json={"text": "Продукты"})

    transport = httpx.MockTransport(upstream)
    llm = OpenAICompatibleLLM(
        "https://example.invalid/v1", "fake-only-key", "local-model", transport=transport
    )
    stt = OpenAICompatibleSTT(
        "https://example.invalid/v1", "fake-only-key", "whisper-1", transport=transport
    )
    try:
        complete = await llm.complete(
            [{"role": "user", "content": "Бюджет"}],
            tools=AiToolRegistry(None, None).tool_definitions(),
        )
        assert complete.calls[0].name == "get_budget_snapshot"
        assert (complete.tokens_in, complete.tokens_out) == (17, 9)
        assert await stt.transcribe(b"audio-for-local-test", "folder/voice.ogg") == "Продукты"
    finally:
        await llm.aclose()
        await stt.aclose()
    assert seen == ["/v1/chat/completions", "/v1/chat/completions", "/v1/audio/transcriptions"]


async def test_provider_timeout_is_not_retried():
    count = 0

    async def upstream(request):
        nonlocal count
        count += 1
        raise httpx.ReadTimeout("timed out", request=request)

    llm = OpenAICompatibleLLM(
        "https://example.invalid", "", "model", transport=httpx.MockTransport(upstream)
    )
    try:
        with pytest.raises(AiUnavailable):
            await llm.complete([{"role": "user", "content": "Бюджет"}])
    finally:
        await llm.aclose()
    assert count == 1


async def test_non_retryable_provider_error_does_not_include_response_or_api_key():
    count = 0

    async def upstream(request):
        nonlocal count
        count += 1
        return httpx.Response(401, json={"detail": "secret response must not propagate"})

    llm = OpenAICompatibleLLM(
        "https://example.invalid/v1",
        "fake-only-key",
        "local-model",
        transport=httpx.MockTransport(upstream),
    )
    with capture_logs() as logs:
        try:
            with pytest.raises(AiUnavailable, match="^ИИ отклонил запрос$"):
                await llm.complete([{"role": "user", "content": "private input"}])
        finally:
            await llm.aclose()
    assert count == 1
    assert logs == [
        {
            "event": "llm_http_failed",
            "endpoint": "chat/completions",
            "status_code": 401,
            "attempt": 1,
            "will_retry": False,
            "log_level": "warning",
        }
    ]


async def test_local_voice_works_without_cloud_credentials(monkeypatch):
    monkeypatch.setenv("LLM_MODE", "auto")
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.setenv("LLM_MODEL", "")
    monkeypatch.setenv("WHISPER_CLI", "/not/installed")
    monkeypatch.setenv("WHISPER_MODEL_PATH", "/missing/model")
    ai = create_ai_service(None)
    try:
        assert ai.stt.model_name == "whisper.cpp-ru"
        with pytest.raises(AiUnavailable):
            await ai.transcribe(b"not audio", "telegram.ogg")
    finally:
        await ai.aclose()
