import asyncio
import json
import os
import sys
from base64 import urlsafe_b64encode
from datetime import UTC, datetime

import pytest
from structlog.testing import capture_logs

from app.application.ai_service import MAX_TOOL_ROUNDS, ClassifierOutput, create_ai_service
from app.application.ai_tools import AiToolRegistry, closed_schema
from app.application.llm_ports import AiUnavailable, CodexAuthExpired
from app.infrastructure.llm import codex


def test_codex_token_expiration_reads_access_claim_in_codex_mode(tmp_path, monkeypatch):
    path = tmp_path / "auth.json"
    expires = datetime(2026, 12, 19, 17, 21, tzinfo=UTC)
    payload = urlsafe_b64encode(json.dumps({"exp": int(expires.timestamp())}).encode())
    auth = {
        "auth_mode": "chatgpt",
        "tokens": {"access_token": f"header.{payload.decode().rstrip('=')}.sig", "id_token": "id"},
    }
    path.write_text(json.dumps(auth))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setenv("LLM_MODE", "fake")
    assert codex.codex_token_expires_at() is None
    assert codex.codex_token_expires_at(path) == expires
    monkeypatch.setenv("LLM_MODE", "codex")
    with capture_logs() as logs:
        assert codex.codex_token_expires_at() == expires
        auth["tokens"]["access_token"] = "header.bad.sig"
        path.write_text(json.dumps(auth))
        assert codex.codex_token_expires_at() is None
        assert codex.codex_token_expires_at(tmp_path / "missing") is None
    assert logs == []


def test_inference_mounts_only_subscription_and_required_runtime_files(tmp_path):
    scratch = tmp_path / "scratch"
    command = codex._command("/bin/bwrap", "/bin/codex", 34, scratch, "model")
    mounts = {
        command[index + 2]: command[index + 1]
        for index, item in enumerate(command)
        if item == "--ro-bind"
    }
    assert mounts == {
        "/opt/codex": "/bin/codex",
        "/workspace": str(scratch / "workspace"),
        "/etc/resolv.conf": "/etc/resolv.conf",
        "/etc/ssl/certs/ca-certificates.crt": "/etc/ssl/certs/ca-certificates.crt",
        "/schema.json": str(scratch / "schema.json"),
        "/instructions.txt": str(scratch / "instructions.txt"),
        "/catalog.json": str(scratch / "catalog.json"),
    }
    assert "--clearenv" in command
    fd_option = command.index("--ro-bind-data")
    assert command[fd_option - 2 : fd_option + 3] == [
        "--perms",
        "0600",
        "--ro-bind-data",
        "34",
        "/home/codex/.codex/auth.json",
    ]
    assert "--bind" not in command
    assert "--disable-userns" in command
    assert "--die-with-parent" in command
    assert "--share-net" in command
    assert "approval_policy=never" in command
    assert "mcp_servers={}" in command
    assert "analytics.enabled=false" in command
    assert "feedback.enabled=false" in command
    assert 'web_search="disabled"' in command
    assert "tools.update_plan.enabled=false" in command
    assert "tools.experimental_request_user_input.enabled=false" in command
    assert command[command.index("--sandbox") + 1] == "read-only"
    assert {"--ephemeral", "--ignore-user-config", "--ignore-rules"} <= set(command)
    disabled = {command[i + 1] for i, arg in enumerate(command) if arg == "--disable"}
    assert {
        "apps",
        "plugins",
        "remote_plugin",
        "hooks",
        "shell_tool",
        "unified_exec",
        "code_mode",
        "code_mode_host",
        "multi_agent",
        "browser_use",
        "computer_use",
    } <= disabled
    catalog_command = codex._sandbox_command("/bin/bwrap", "/bin/codex", scratch)
    assert "--share-net" not in catalog_command
    assert "--ro-bind-data" not in catalog_command


def test_subscription_credentials_remove_refresh_token_and_use_sealed_memory(tmp_path):
    auth = tmp_path / "auth.json"
    original = json.dumps(
        {
            "auth_mode": "chatgpt",
            "OPENAI_API_KEY": None,
            "last_refresh": "2026-11-29T14:00:00Z",
            "tokens": {
                "access_token": "fake-short-lived",
                "id_token": "fake-identity",
                "refresh_token": "fake-must-stay-private",
                "account_id": "fake-account",
                "other_secret": "fake-must-stay-private",
            },
        }
    )
    auth.write_text(original)
    credentials = codex._subscription_credentials(auth)
    assert json.loads(credentials) == {
        "auth_mode": "chatgpt",
        "OPENAI_API_KEY": None,
        "last_refresh": "2026-11-29T14:00:00Z",
        "tokens": {
            "access_token": "fake-short-lived",
            "id_token": "fake-identity",
            "refresh_token": "",
            "account_id": "fake-account",
        },
    }
    with codex._credential_descriptor(credentials) as descriptor:
        assert os.pread(descriptor, len(credentials) + 1, 0) == credentials
        with pytest.raises(PermissionError):
            os.pwrite(descriptor, b"rewrite", 0)
    assert auth.read_text() == original


def test_restricted_catalog_removes_native_shell_patch_and_auxiliary_tools():
    catalog = {
        "models": [
            {
                "slug": "bundled-model",
                "shell_type": "unified_exec",
                "tool_mode": "code_mode_only",
                "apply_patch_tool_type": "freeform",
                "experimental_supported_tools": ["clock", "request_user_input"],
                "supports_search_tool": True,
                "node_repl_disabled": False,
            }
        ]
    }
    assert codex._restricted_catalog(json.dumps(catalog).encode()) == {
        "models": [
            {
                "slug": "bundled-model",
                "shell_type": "disabled",
                "tool_mode": "direct",
                "apply_patch_tool_type": None,
                "experimental_supported_tools": [],
                "supports_search_tool": False,
                "node_repl_disabled": True,
            }
        ]
    }


async def test_spawn_passes_empty_env_and_workdir_even_if_host_has_secrets(monkeypatch):
    for name in (
        "DATABASE_URL",
        "POSTGRES_PASSWORD",
        "TELEGRAM_BOT_TOKEN",
        "ZENMONEY_MCP_BEARER_TOKEN",
        "LLM_API_KEY",
        "OPENAI_API_KEY",
        "BASH_ENV",
        "HOME",
        "CODEX_HOME",
    ):
        monkeypatch.setenv(name, "fake-value")

    class Exited:
        returncode = 0
        stderr = _stream()
        stdout = None

        async def wait(self):
            return self.returncode

    async def fake_spawn(*args, **kwargs):
        assert args == ("/bin/bwrap",)
        assert kwargs["cwd"] == "/"
        assert kwargs["env"] == {}
        assert kwargs["pass_fds"] == (34,)
        assert kwargs["stderr"] == asyncio.subprocess.PIPE
        return Exited()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_spawn)
    async with codex._subprocess(["/bin/bwrap"], 34):
        pass


@pytest.mark.parametrize(
    ("stderr", "reason", "error_type"),
    [
        ("HTTP 401 Unauthorized, token expired", "auth_expired", CodexAuthExpired),
        ("OAuth invalid_token", "auth_expired", CodexAuthExpired),
        ("Login required", "auth_expired", CodexAuthExpired),
        ("HTTP 429 Too Many Requests", "rate_limited", AiUnavailable),
        ("CLI startup failed", "other", AiUnavailable),
    ],
)
async def test_subprocess_classifies_only_stderr_tail_without_logging_raw_data(
    stderr, reason, error_type
):
    secret = "synthetic-private-value"
    content = f"{'401 ' if reason != 'auth_expired' else ''}{'x' * 100_000} {stderr} {secret}"
    command = [
        sys.executable,
        "-c",
        "import sys; sys.stderr.write(sys.argv[1]); sys.exit(1)",
        content,
    ]
    with capture_logs() as logs, pytest.raises(error_type) as caught:
        async with codex._subprocess(command) as process:
            assert process.stdout is not None
            await process.stdout.read()
            raise AiUnavailable("Codex output was incomplete")
    assert logs == [
        {"event": "codex_llm_exit_failed", "exit_code": 1, "reason": reason, "log_level": "warning"}
    ]
    assert secret not in str(caught.value)
    if error_type is CodexAuthExpired:
        assert str(caught.value) == CodexAuthExpired.message


@pytest.mark.parametrize(("setting", "expected"), [(None, 75), ("15", 15), ("180", 180)])
async def test_codex_timeout_is_distinct_from_openai_timeout(monkeypatch, setting, expected):
    monkeypatch.setenv("LLM_MODE", "codex")
    monkeypatch.setenv("LLM_READ_TIMEOUT_SECONDS", "180")
    monkeypatch.setattr(codex.CodexLLM, "available", staticmethod(lambda: True))
    if setting is None:
        monkeypatch.delenv("CODEX_LLM_TIMEOUT_SECONDS", raising=False)
    else:
        monkeypatch.setenv("CODEX_LLM_TIMEOUT_SECONDS", setting)
    ai = create_ai_service(None)
    try:
        assert ai.llm._timeout == expected
        turn = expected + codex.CodexLLM.setup_timeout_seconds
        assert ai.answer_timeout >= turn * MAX_TOOL_ROUNDS
        assert ai.classification_timeout > turn
    finally:
        await ai.aclose()


@pytest.mark.parametrize("value", ["14", "181"])
def test_rejects_invalid_codex_timeouts(monkeypatch, value):
    monkeypatch.setenv("LLM_MODE", "codex")
    monkeypatch.setenv("CODEX_LLM_TIMEOUT_SECONDS", value)
    with pytest.raises(ValueError, match="between 15 and 180"):
        create_ai_service(None)


async def test_codex_turn_starts_distinct_slot_catalog_and_generation_deadlines(
    monkeypatch, tmp_path
):
    timeout = asyncio.timeout
    deadlines = []

    def tracked_timeout(seconds):
        deadlines.append(seconds)
        return timeout(seconds)

    async def load_catalog(*_):
        assert deadlines == [45, 20]
        return {"models": [{"slug": "synthetic"}]}

    async def run_command(*_):
        assert deadlines == [45, 20, 75]
        return "{}", 1, 1

    monkeypatch.setattr(codex.asyncio, "timeout", tracked_timeout)
    monkeypatch.setattr(codex, "_private_runtime_directory", lambda: tmp_path)
    monkeypatch.setattr(codex.shutil, "which", lambda _: "/bin/true")
    monkeypatch.setattr(codex, "_subscription_credentials", lambda _: b"synthetic")
    monkeypatch.setattr(codex, "_load_catalog", load_catalog)
    monkeypatch.setattr(codex, "_run", run_command)
    assert await codex.CodexLLM()._complete(b"{}", "", {}) == ("{}", 1, 1)


def _stream(*events):
    stream = asyncio.StreamReader()
    stream.feed_data(b"".join(json.dumps(event).encode() + b"\n" for event in events))
    stream.feed_eof()
    return stream


@pytest.mark.parametrize(
    "item_type",
    ["mcp_tool_call", "command_execution", "file_change", "web_search", "collab_tool_call"],
)
async def test_native_codex_tool_event_fails_closed(item_type):
    with pytest.raises(AiUnavailable, match="недопустимое событие"):
        await codex._read_output(
            _stream(
                {"type": "turn.started"},
                {"type": "item.started", "item": {"type": item_type}},
            )
        )


async def test_event_reader_returns_structured_final_and_usage():
    assert await codex._read_output(
        _stream(
            {"type": "thread.started"},
            {"type": "turn.started"},
            {"type": "item.completed", "item": {"type": "reasoning", "text": "hidden"}},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "{}"}},
            {"type": "turn.completed", "usage": {"input_tokens": 12, "output_tokens": 3}},
        )
    ) == ("{}", 12, 3)


async def test_event_reader_recognizes_expired_auth_before_codex_exits():
    with pytest.raises(CodexAuthExpired):
        await codex._read_output(
            _stream(
                {"type": "thread.started"},
                {"type": "turn.started"},
                {"type": "error", "message": "Reconnecting… HTTP 401 Unauthorized"},
            )
        )


async def test_event_reader_allows_a_recovered_connection():
    assert await codex._read_output(
        _stream(
            {"type": "turn.started"},
            {"type": "error", "message": "Reconnecting… connection timed out"},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "{}"}},
            {"type": "turn.completed"},
        )
    ) == ("{}", None, None)


async def test_codex_routes_json_tool_calls_only_to_application_registry(monkeypatch):
    llm = codex.CodexLLM()
    registered = AiToolRegistry(None, None).tool_definitions()

    async def complete(prompt, instructions, schema):
        assert json.loads(prompt)["tools"] == list(registered)
        assert json.loads(prompt)["dialogue"] == [{"role": "user", "content": "Бюджет"}]
        assert "Системная политика" in instructions
        assert set(schema["$defs"]["_ProtocolCall"]["properties"]["name"]["enum"]) == {
            tool["function"]["name"] for tool in registered
        }
        return (
            json.dumps(
                {
                    "kind": "tool_calls",
                    "text": "",
                    "calls": [
                        {
                            "name": "get_budget_snapshot",
                            "arguments": '{"year_month":"2026-12"}',
                        }
                    ],
                }
            ),
            15,
            9,
        )

    monkeypatch.setattr(llm, "_complete", complete)
    response = await llm.complete(
        [
            {"role": "system", "content": "Системная политика"},
            {"role": "user", "content": "Бюджет"},
        ],
        tools=registered,
    )
    assert response.text == ""
    assert (response.tokens_in, response.tokens_out) == (15, 9)
    assert response.calls[0].name == "get_budget_snapshot"
    assert json.loads(response.calls[0].arguments) == {"year_month": "2026-12"}


@pytest.mark.parametrize(
    ("name", "arguments"),
    [("exec", "{}"), ("get_budget_snapshot", "[]"), ("get_budget_snapshot", "{...")],
)
async def test_codex_rejects_unregistered_tools_and_invalid_json_arguments(
    monkeypatch, name, arguments
):
    llm = codex.CodexLLM()

    async def complete(*args):
        return (
            json.dumps(
                {
                    "kind": "tool_calls",
                    "text": "",
                    "calls": [{"name": name, "arguments": arguments}],
                }
            ),
            None,
            None,
        )

    monkeypatch.setattr(llm, "_complete", complete)
    with pytest.raises(AiUnavailable):
        await llm.complete([], tools=AiToolRegistry(None, None).tool_definitions())


@pytest.mark.parametrize("confidence", [85, "85", 101])
async def test_codex_classifier_enforces_supplied_schema(monkeypatch, confidence):
    llm = codex.CodexLLM()
    response_format = {
        "type": "json_schema",
        "json_schema": {
            "name": "classification",
            "strict": True,
            "schema": closed_schema(ClassifierOutput),
        },
    }

    async def complete(_, instructions, schema):
        assert 'kind="tool_calls"' not in instructions
        assert schema == response_format["json_schema"]["schema"]
        return (
            json.dumps(
                {
                    "suggested_envelope_slug": "food",
                    "top_3_alternatives": [],
                    "confidence": confidence,
                    "reason": "Магазин продуктов",
                }
            ),
            20,
            10,
        )

    monkeypatch.setattr(llm, "_complete", complete)
    if confidence == 85:
        result = await llm.complete([], response_format=response_format)
        assert ClassifierOutput.model_validate_json(result.text).confidence == 85
    else:
        with pytest.raises(AiUnavailable):
            await llm.complete([], response_format=response_format)


async def test_subscription_slot_waits_without_blocking_other_async_work(monkeypatch, tmp_path):
    monkeypatch.setattr(codex, "_private_runtime_directory", lambda: tmp_path)
    second_entered = asyncio.Event()

    async def second_request():
        async with codex._subscription_slot():
            second_entered.set()

    async with codex._subscription_slot():
        pending = asyncio.create_task(second_request())
        await asyncio.sleep(0)
        assert not second_entered.is_set()
    await asyncio.wait_for(pending, timeout=1)
    assert second_entered.is_set()
