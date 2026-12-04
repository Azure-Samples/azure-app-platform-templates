from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
from types import SimpleNamespace

import pytest

from config import load_config
from gateway import GatewayAgentService


def valid_env() -> dict[str, str]:
    return {
        "APP_PUBLIC_HOST": "sample-agent.app.westus2.builderapps.dev",
        "SAMPLE_EXPIRES_AT": "2026-04-20T01:30:00Z",
        "AZURE_CLIENT_ID": "11111111-2222-3333-4444-555555555555",
        "AZURE_AI_GATEWAY_HOST": "sample-gw.ai.gateway.azure.com",
    }


def fixed_now() -> datetime:
    return datetime(2026, 4, 20, 0, 0, tzinfo=timezone.utc)


def test_load_config_builds_gateway_url_and_origin() -> None:
    config = load_config(valid_env(), now=fixed_now())
    assert config.origin == "https://sample-agent.app.westus2.builderapps.dev"
    assert (
        config.model_url
        == "https://sample-gw.ai.gateway.azure.com/default/models/openai/v1/"
    )
    assert config.model == "appservice-chat"
    assert config.is_expired(fixed_now()) is False


def test_load_config_supports_local_ai_gateway_env() -> None:
    config = load_config(
        {
            "AI_GATEWAY_BASE_URL": "https://my-gw.ai.gateway.azure.com/default/models/openai/v1",
            "AI_GATEWAY_API_KEY": "secret-key",
            "AI_GATEWAY_MODEL": "gpt-5.4",
            "SKILL_TEXT_INSIGHTS_PORT": "7099",
        },
        now=fixed_now(),
    )
    assert config.gateway_host == "my-gw.ai.gateway.azure.com"
    assert config.model_url == "https://my-gw.ai.gateway.azure.com/default/models/openai/v1/"
    assert config.model == "gpt-5.4"
    assert config.api_key == "secret-key"
    assert config.mcp_skill_url == "http://127.0.0.1:7099/runtime/webhooks/mcp"
    assert config.is_expired(fixed_now()) is False
    assert config.allowed_origin("http://127.0.0.1:8080") is True
    assert config.allowed_origin("http://localhost:8080") is True


@pytest.mark.parametrize(
    ("overrides", "expected_message"),
    [
        ({"APP_PUBLIC_HOST": "localhost"}, "APP_PUBLIC_HOST"),
        ({"AZURE_AI_GATEWAY_HOST": "example.com"}, "AZURE_AI_GATEWAY_HOST"),
        ({"AZURE_CLIENT_ID": "00000000-0000-0000-0000-000000000000"}, "AZURE_CLIENT_ID"),
        ({"SAMPLE_EXPIRES_AT": "2026-04-19T23:59:00Z"}, "future"),
        ({"SAMPLE_EXPIRES_AT": "2026-04-20T03:00:00Z"}, "2 hours"),
    ],
)
def test_load_config_rejects_invalid_settings(
    overrides: dict[str, str],
    expected_message: str,
) -> None:
    env = valid_env() | overrides
    with pytest.raises(ValueError, match=expected_message):
        load_config(env, now=fixed_now())


def test_gateway_agent_service_streams_non_empty_updates() -> None:
    from agent_framework import ChatResponseUpdate, Content, ResponseStream

    config = load_config(valid_env(), now=fixed_now())
    seen_messages = []

    class FakeChatClient:
        def get_response(self, messages, *, stream: bool = False, options=None, **kwargs):
            assert stream is True
            seen_messages.extend(messages)

            async def generator():
                yield ChatResponseUpdate(contents=[Content.from_text("Hello")])
                yield ChatResponseUpdate(contents=[Content.from_text("")])
                yield ChatResponseUpdate(contents=[Content.from_text(" from gateway")])
                yield ChatResponseUpdate(
                    contents=[Content.from_text("Hello from gateway")],
                    raw_representation=SimpleNamespace(type="response.output_text.done"),
                )

            return ResponseStream(generator())

    class StubMcpTool:
        def __init__(self) -> None:
            self.is_connected = False
            self.connect_calls = 0
            self.closed = False
            self.functions = [SimpleNamespace(name="analyze_text")]

        async def connect(self, *, reset: bool = False) -> None:
            self.connect_calls += 1
            self.is_connected = True

        async def call_tool(self, name: str, **kwargs):
            assert name == "analyze_text"
            text = kwargs["text"]
            return [Content.from_text(f'{{"characters": {len(text)}, "words": {len(text.split())}, "lines": 1, "markdownHeadings": 0, "questions": 0, "estimatedTokens": 4}}')]

        async def close(self) -> None:
            self.closed = True
            self.is_connected = False

    stub_mcp = StubMcpTool()

    async def collect() -> tuple[list[str], dict[str, int]]:
        service = GatewayAgentService(config, chat_client=FakeChatClient(), mcp_tool=stub_mcp)
        try:
            metrics = await service.analyze_text("Fast deterministic check")
            chunks = []
            async for item in service.stream_text(
                [{"role": "user", "content": "Test the gateway"}]
            ):
                chunks.append(item)
            return chunks, metrics
        finally:
            await service.aclose()

    chunks, metrics = asyncio.run(collect())
    assert metrics["words"] == 3
    assert stub_mcp.connect_calls == 1
    assert stub_mcp.closed is True
    assert chunks == ["Hello", " from gateway"]
    assert len(seen_messages) == 1
    assert seen_messages[0].role == "user"
    assert seen_messages[0].text == "Test the gateway"


def test_gateway_agent_service_initializes_default_openai_client_with_api_key() -> None:
    from agent_framework import MCPStreamableHTTPTool
    from agent_framework.openai import OpenAIChatClient

    config = load_config(
        {
            "AI_GATEWAY_BASE_URL": "https://my-gw.ai.gateway.azure.com/default/models/openai/v1",
            "AI_GATEWAY_API_KEY": "secret-key",
            "AI_GATEWAY_MODEL": "gpt-5-mini",
            "MCP_SKILL_URL": "http://127.0.0.1:7081/runtime/webhooks/mcp",
        },
        now=fixed_now(),
    )

    async def build_and_close() -> None:
        service = GatewayAgentService(config)
        try:
            assert isinstance(service._chat_client, OpenAIChatClient)
            assert service._chat_client.default_headers == {"api-key": "secret-key"}
            assert isinstance(service.mcp_tool, MCPStreamableHTTPTool)
            assert service.mcp_tool.url == "http://127.0.0.1:7081/runtime/webhooks/mcp"
            assert list(service.mcp_tool.allowed_tools or ()) == ["analyze_text"]
        finally:
            await service.aclose()

    asyncio.run(build_and_close())


@pytest.mark.parametrize(
    "url",
    [
        "https://skill.example/runtime/webhooks/mcp?code=secret",
        "https://user:secret@skill.example/runtime/webhooks/mcp",
        "https://skill.example/runtime/webhooks/mcp#secret",
        "http://skill.example/runtime/webhooks/mcp",
        "https://skill.example/secret",
    ],
)
def test_skill_url_rejects_credentials_and_insecure_remote_urls(url: str) -> None:
    with pytest.raises(ValueError, match="MCP_SKILL_URL") as error:
        load_config(valid_env() | {"MCP_SKILL_URL": url}, now=fixed_now())
    assert "secret" not in str(error.value)


def hosted_config(**overrides: str):
    return load_config(
        valid_env()
        | {
            "MCP_SKILL_URL": "https://skill.example/runtime/webhooks/mcp",
            "MCP_SKILL_AUTH": "managed_identity",
            "MCP_SKILL_AUDIENCE": "api://skill-application",
        }
        | overrides,
        now=fixed_now(),
    )


@pytest.mark.parametrize(
    "overrides",
    [
        {"MCP_SKILL_AUTH": ""},
        {"MCP_SKILL_AUTH": "unknown"},
        {"MCP_SKILL_AUDIENCE": ""},
        {"MCP_SKILL_AUDIENCE": "api://skill?secret=token"},
        {"MCP_SKILL_CLIENT_ID": "not-a-uuid"},
    ],
)
def test_hosted_skill_requires_valid_identity_configuration(overrides: dict[str, str]) -> None:
    config = hosted_config(**overrides)
    assert "not configured or authenticated" in config.mcp_skill_config_error


def test_hosted_skill_authenticates_mcp_handshake_and_invocation(monkeypatch) -> None:
    import httpx2
    import gateway
    from agent_framework import MCPStreamableHTTPTool

    requests = []
    credential_calls = []
    token = ["test-token-not-for-logs"]

    class FakeCredential:
        def __init__(self, **kwargs):
            credential_calls.append(kwargs)

        def get_token(self, scope):
            credential_calls.append(scope)
            return SimpleNamespace(token=token[0])

        def close(self):
            credential_calls.append("closed")

    def handle(request):
        requests.append(request)
        assert request.headers["authorization"] == f"Bearer {token[0]}"
        if request.method == "DELETE":
            return httpx2.Response(200)
        if request.method == "GET":
            return httpx2.Response(405)
        payload = json.loads(request.content)
        method = payload.get("method")
        if method == "notifications/initialized":
            return httpx2.Response(202)
        if method == "server/discover":
            return httpx2.Response(
                200,
                headers={"content-type": "application/json"},
                json={"jsonrpc": "2.0", "id": payload["id"], "error": {"code": -32601, "message": "Method not found"}},
            )
        results = {
            "initialize": {
                "protocolVersion": "2025-03-26",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "skill", "version": "1"},
            },
            "ping": {},
            "tools/list": {"tools": [{"name": "analyze_text", "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}}}]},
            "tools/call": {"content": [{"type": "text", "text": '{"characters":4,"words":1}'}]},
        }
        return httpx2.Response(
            200,
            headers={"content-type": "application/json", "mcp-session-id": "session-1"},
            json={"jsonrpc": "2.0", "id": payload["id"], "result": results[method]},
        )

    client = httpx2.AsyncClient(transport=httpx2.MockTransport(handle))

    def create_tool(**kwargs):
        return MCPStreamableHTTPTool(**kwargs, http_client=client)

    monkeypatch.setattr(gateway, "MCPStreamableHTTPTool", create_tool)
    config = hosted_config(MCP_SKILL_CLIENT_ID="11111111-2222-3333-4444-555555555555")

    async def run():
        service = GatewayAgentService(config, credential_factory=FakeCredential)
        try:
            assert (await service.analyze_text("test"))["characters"] == 4
            assert service.mcp_skill_status == "connected"
            assert service.mcp_skill_last_successful_call_at is not None
            token[0] = "refreshed-token"
            assert (await service.analyze_text("test"))["characters"] == 4
        finally:
            await service.aclose()
            await client.aclose()

    asyncio.run(run())
    assert credential_calls[0] == {"client_id": config.mcp_skill_client_id}
    assert "api://skill-application/.default" in credential_calls
    assert credential_calls[-1] == "closed"
    assert len(requests) >= 3
