import asyncio
import json
import os
import re
import shlex
import tomllib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any, Protocol

import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client

from .oauth import RESOURCE, access_token


class McpReadError(RuntimeError):
    pass


class ToolClient(Protocol):
    async def read(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]: ...


def _payload(result: dict[str, Any], name: str) -> dict[str, Any]:
    if result.get("isError"):
        raise McpReadError(f"Zenmoney MCP rejected {name}")
    payload = result.get("structuredContent")
    if payload is None:
        content = result.get("content", [])
        if len(content) != 1 or content[0].get("type") != "text":
            raise McpReadError(f"Unexpected Zenmoney MCP response to {name}")
        try:
            payload = json.loads(content[0]["text"])
        except (ValueError, KeyError):
            raise McpReadError(f"Invalid Zenmoney MCP response to {name}") from None
    if not isinstance(payload, dict) or payload.get("error"):
        raise McpReadError(f"Zenmoney MCP returned an error for {name}")
    return payload


class SdkClient:
    def __init__(self, session: ClientSession):
        self._session = session

    async def read(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        result = await self._session.call_tool(name, arguments=arguments)
        return _payload(result.model_dump(), name)


class CodexClient:
    def __init__(self, process: asyncio.subprocess.Process):
        self._process = process
        self._sequence = 0
        self._thread: str | None = None
        self._lock = asyncio.Lock()

    async def _write(self, message: dict[str, Any]) -> None:
        stream = self._process.stdin
        assert stream is not None
        stream.write((json.dumps(message) + "\n").encode())
        await stream.drain()

    async def _call(self, method: str, parameters: dict[str, Any]) -> dict[str, Any]:
        async with self._lock, asyncio.timeout(90):
            self._sequence += 1
            request_id = self._sequence
            await self._write({"id": request_id, "method": method, "params": parameters})
            stream = self._process.stdout
            assert stream is not None
            while line := await stream.readline():
                response = json.loads(line)
                if response.get("id") != request_id or "method" in response:
                    continue
                if "error" in response:
                    raise McpReadError(f"Codex MCP bridge failed at {method}")
                return response["result"]
            raise McpReadError("Codex MCP bridge closed its connection")

    async def initialize(self) -> None:
        await self._call(
            "initialize",
            {
                "clientInfo": {"name": "zenmoney-waterfall", "version": "0.1.0"},
                "capabilities": {"experimentalApi": True},
            },
        )
        await self._write({"method": "initialized"})
        reply = await self._call("thread/start", {"ephemeral": True})
        self._thread = reply["thread"]["id"]

    async def read(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        result = await self._call(
            "mcpServer/tool/call",
            {
                "threadId": self._thread,
                "server": "zenmoney",
                "tool": name,
                "arguments": arguments,
            },
        )
        return _payload(result, name)


@asynccontextmanager
async def _codex_transport() -> AsyncIterator[CodexClient]:
    config = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")) / "config.toml"
    command = [os.environ.get("CODEX_BIN", "codex"), "app-server"]
    if config.is_file():
        with config.open("rb") as stream:
            servers = tomllib.load(stream).get("mcp_servers", {})
        for name in servers:
            if name != "zenmoney" and re.fullmatch(r"[A-Za-z0-9_-]+", name):
                command.extend(("-c", f"mcp_servers.{name}.enabled=false"))
    excluded = {
        "DATABASE_URL",
        "TEST_DATABASE_URL",
        "CONTAINER_DATABASE_URL",
        "POSTGRES_PASSWORD",
        "OPENAI_API_KEY",
        "LLM_API_KEY",
        "TELEGRAM_BOT_TOKEN",
        "ZENMONEY_MCP_BEARER_TOKEN",
    }
    environment = {key: value for key, value in os.environ.items() if key not in excluded}
    process = await asyncio.create_subprocess_exec(
        *command,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        limit=8 * 1024 * 1024,
        env=environment,
    )
    try:
        client = CodexClient(process)
        await client.initialize()
        yield client
    finally:
        if process.stdin is not None:
            process.stdin.close()
        if process.returncode is None:
            try:
                await asyncio.wait_for(process.wait(), timeout=4)
            except TimeoutError:
                if process.returncode is None:
                    process.kill()
                await process.wait()


@asynccontextmanager
async def open_tool_client() -> AsyncIterator[ToolClient]:
    transport = os.environ.get("ZENMONEY_MCP_TRANSPORT", "http")
    if transport == "codex":
        async with _codex_transport() as client:
            yield client
        return

    timeout = timedelta(seconds=90)
    if transport == "http":
        url = os.environ.get("ZENMONEY_MCP_URL", RESOURCE)
        token = os.environ.get("ZENMONEY_MCP_BEARER_TOKEN")
        if not url.startswith("https://"):
            raise McpReadError("ZENMONEY_MCP_URL должен использовать HTTPS")
        if not token:
            token = await access_token(url)
        headers = {"Authorization": f"Bearer {token}"}
        async with (
            httpx.AsyncClient(headers=headers, timeout=90) as http,
            streamable_http_client(url, http_client=http) as (read, write, _),
            ClientSession(read, write, read_timeout_seconds=timeout) as session,
        ):
            await session.initialize()
            yield SdkClient(session)
    elif transport == "stdio":
        parameters = StdioServerParameters(
            command=os.environ["ZENMONEY_MCP_COMMAND"],
            args=shlex.split(os.environ.get("ZENMONEY_MCP_ARGS", "")),
        )
        async with (
            stdio_client(parameters) as (read, write),
            ClientSession(read, write, read_timeout_seconds=timeout) as session,
        ):
            await session.initialize()
            yield SdkClient(session)
    else:
        raise ValueError("ZENMONEY_MCP_TRANSPORT must be codex, http, or stdio")
