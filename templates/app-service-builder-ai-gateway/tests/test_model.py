from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx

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
            assert service.mcp_tool.allowed_tools is None
        finally:
            await service.aclose()

    asyncio.run(build_and_close())


@pytest.mark.parametrize("client_id", ["", "11111111-2222-3333-4444-555555555555"])
def test_keyless_gateway_uses_async_gateway_scope_and_closes_credential(monkeypatch, client_id) -> None:
    import gateway

    config = load_config({
        "AI_GATEWAY_BASE_URL": "https://sample.ai.gateway.azure.com",
        "AZURE_CLIENT_ID": client_id,
    })
    assert config.client_id == (client_id or None)
    credential = SimpleNamespace(
        get_token=AsyncMock(return_value=SimpleNamespace(token="model-token")),
        close=AsyncMock(),
    )
    captured = {}

    def make_client(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace()

    monkeypatch.setattr(gateway, "OpenAIChatClient", make_client)
    monkeypatch.setattr(gateway, "Agent", lambda **kwargs: SimpleNamespace())
    factories = []

    def factory(**kwargs):
        factories.append(kwargs)
        return credential

    async def run():
        service = GatewayAgentService(
            config, credential_factory=factory, default_credential_factory=factory,
        )
        try:
            assert await captured["api_key"]() == "model-token"
            credential.get_token.assert_awaited_once_with("https://azure-api.net/aigateway/.default")
            assert "credential" not in captured
            assert factories == ([{"client_id": client_id}] if client_id else [{}])
        finally:
            await service.aclose()
        credential.close.assert_awaited_once()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("auth", "audience", "expected"),
    [
        ("", "", "aigateway_entra"),
        ("aigateway_entra", "", "aigateway_entra"),
        ("managed_identity", "", "aigateway_entra"),
        ("managed_identity", "https://azure-api.net/aigateway", "aigateway_entra"),
        ("aigateway_key", "", "aigateway_key"),
    ],
)
def test_federated_auth_selection(auth, audience, expected) -> None:
    config = load_config({
        "AI_GATEWAY_BASE_URL": "https://sample.ai.gateway.azure.com",
        "AI_GATEWAY_API_KEY": "test-key",
        "MCP_SKILL_URL": "https://sample.ai.gateway.azure.com/default/toolservers/text-insights/mcp",
        "MCP_SKILL_AUTH": auth,
        "MCP_SKILL_AUDIENCE": audience,
    })
    assert config.mcp_skill_auth_mode == expected
    assert not config.mcp_skill_config_error


@pytest.mark.parametrize("url", [
    "http://skill.azurewebsites.net/runtime/webhooks/mcp",
    "https://skill.azurewebsites.net/runtime/webhooks/mcp?code=secret",
    "https://user:secret@skill.azurewebsites.net/runtime/webhooks/mcp",
    "https://skill.azurewebsites.net/runtime/webhooks/mcp#fragment",
])
def test_hosted_skill_rejects_unsafe_urls(url) -> None:
    with pytest.raises(ValueError, match="MCP_SKILL_URL"):
        load_config({"AI_GATEWAY_BASE_URL": "https://sample.ai.gateway.azure.com", "MCP_SKILL_URL": url})


@pytest.mark.parametrize(
    ("auth", "audience", "url", "remote_name", "scope"),
    [
        ("aigateway_entra", "", "https://sample.ai.gateway.azure.com/default/toolservers/text-insights/mcp",
         "text_insights_analyze_text", "https://azure-api.net/aigateway/.default"),
        ("managed_identity", "api://11111111-2222-3333-4444-555555555555",
         "https://skill.azurewebsites.net/runtime/webhooks/mcp", "analyze_text",
         "api://11111111-2222-3333-4444-555555555555/.default"),
        ("aigateway_key", "", "https://sample.ai.gateway.azure.com/default/toolservers/text-insights/mcp",
         "text-insights_analyze_text", None),
    ],
)
def test_hosted_mcp_transport_and_health(monkeypatch, auth, audience, url, remote_name, scope) -> None:
    import json
    import gateway
    from app import create_app

    config = load_config({
        "AI_GATEWAY_BASE_URL": "https://sample.ai.gateway.azure.com",
        "AI_GATEWAY_API_KEY": "test-key",
        "MCP_SKILL_URL": url,
        "MCP_SKILL_AUTH": auth,
        "MCP_SKILL_AUDIENCE": audience,
    })
    credential = SimpleNamespace(
        get_token=AsyncMock(return_value=SimpleNamespace(token="mcp-token")),
        close=AsyncMock(),
    )
    calls = []

    async def handle(request):
        if scope:
            assert request.headers["authorization"] == "Bearer mcp-token"
            assert "api-key" not in request.headers
        else:
            assert request.headers["api-key"] == "test-key"
            assert "authorization" not in request.headers
        if request.method == "DELETE":
            return httpx.Response(200)
        payload = json.loads(request.content)
        method = payload["method"]
        calls.append(payload)
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "initialize":
            result = {"protocolVersion": "2025-11-25", "capabilities": {"tools": {}},
                      "serverInfo": {"name": "test-skill", "version": "1"}}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": [
                {"name": name, "description": "Test tool",
                 "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}}
                for name in (remote_name, "unrelated_tool")
            ]}
        elif method == "tools/call":
            assert payload["params"]["name"] == remote_name
            result = {"content": [{"type": "text", "text": '{"characters":5,"words":1}'}], "isError": False}
        else:
            raise AssertionError(method)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": payload["id"], "result": result})

    original_client = httpx.AsyncClient

    def client_factory(**kwargs):
        return original_client(transport=httpx.MockTransport(handle), **kwargs)

    monkeypatch.setattr(gateway.httpx, "AsyncClient", client_factory)
    monkeypatch.setattr(gateway, "Agent", lambda **kwargs: SimpleNamespace())

    async def run():
        service = GatewayAgentService(
            config, chat_client=SimpleNamespace(), default_credential_factory=lambda: credential,
        )
        app = create_app(config, agent_service=service)
        try:
            async with original_client(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                before = (await client.get("/health")).json()
                assert before["mcpSkillLastSuccessfulCallAt"] is None
                assert before["mcpSkillStatus"] == "unverified"
                assert before["status"] == "degraded"
                response = await client.post("/api/tools/analyze_text", json={"text": "hello"},
                                             headers={"Origin": "http://localhost:8080"})
                assert response.status_code == 200, response.text
                health = (await client.get("/health")).json()
                assert health["mcpSkillStatus"] == "connected"
                assert health["mcpSkillAuth"] == auth
                assert datetime.fromisoformat(health["mcpSkillLastSuccessfulCallAt"]).utcoffset().total_seconds() == 0
                assert url not in json.dumps(health)
                assert [f.name for f in service.mcp_tool.functions] == [remote_name]
            if scope:
                assert credential.get_token.await_count >= 3
                assert all(call.args == (scope,) for call in credential.get_token.await_args_list)
        finally:
            await service.aclose()
        if scope:
            credential.close.assert_awaited_once()
        assert any(call["method"] == "tools/call" for call in calls)

    asyncio.run(run())


@pytest.mark.parametrize("names", [[], ["other_tool"], ["first_analyze_text", "second_analyze_text"]])
def test_mcp_discovery_rejects_missing_or_ambiguous_analysis_tool(names) -> None:
    from gateway import McpSkillUnavailableError

    config = load_config({"AI_GATEWAY_BASE_URL": "https://sample.ai.gateway.azure.com"})
    tool = SimpleNamespace(is_connected=True, functions=[SimpleNamespace(name=name) for name in names])

    async def run():
        service = GatewayAgentService(config, chat_client=SimpleNamespace(), mcp_tool=tool)
        try:
            with pytest.raises(McpSkillUnavailableError):
                await service.analyze_text("hello")
            assert service.mcp_skill_status == "unavailable"
            assert service.mcp_skill_last_successful_call_at is None
        finally:
            await service.aclose()

    asyncio.run(run())
