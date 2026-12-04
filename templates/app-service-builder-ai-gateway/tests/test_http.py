from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Sequence
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from app import MAX_CONCURRENT_STREAMS, create_app
from config import SampleConfig


def make_config(
    *,
    expires_at: str | None = None,
    now: str | None = None,
) -> SampleConfig:
    from config import load_config

    now_dt = (
        datetime.fromisoformat(now.replace("Z", "+00:00")).astimezone(timezone.utc)
        if now is not None
        else datetime.now(timezone.utc)
    )
    expires_str = (
        expires_at
        if expires_at is not None
        else (now_dt + timedelta(minutes=90)).isoformat().replace("+00:00", "Z")
    )

    return load_config(
        {
            "APP_PUBLIC_HOST": "sample-agent.app.westus2.builderapps.dev",
            "SAMPLE_EXPIRES_AT": expires_str,
            "AZURE_CLIENT_ID": "11111111-2222-3333-4444-555555555555",
            "AZURE_AI_GATEWAY_HOST": "sample-gw.ai.gateway.azure.com",
        },
        now=now_dt,
    )


class FakeAgentService:
    def __init__(self, chunks: Sequence[str] = ("Hello", " world")) -> None:
        self._chunks = tuple(chunks)
        self.calls: list[list[dict[str, str]]] = []
        self.closed = False

    async def aclose(self) -> None:
        self.closed = True

    async def stream_text(self, messages: Sequence[dict[str, str]]) -> AsyncIterator[str]:
        self.calls.append([dict(item) for item in messages])
        for chunk in self._chunks:
            yield chunk


class FailingAgentService(FakeAgentService):
    async def stream_text(self, messages: Sequence[dict[str, str]]) -> AsyncIterator[str]:
        self.calls.append([dict(item) for item in messages])
        if False:
            yield ""
        raise RuntimeError("gateway error with secret token")


class BlockingAgentService(FakeAgentService):
    def __init__(self) -> None:
        super().__init__(chunks=("held",))
        self.release = asyncio.Event()

    async def stream_text(self, messages: Sequence[dict[str, str]]) -> AsyncIterator[str]:
        self.calls.append([dict(item) for item in messages])
        await self.release.wait()
        yield "released"


def test_index_and_health_include_security_headers() -> None:
    config = make_config()
    service = FakeAgentService()
    with TestClient(create_app(config, agent_service=service)) as client:
        page = client.get("/")
        assert page.status_code == 200
        assert "App Service Builder" in page.text
        assert 'class="app-bar"' not in page.text
        assert 'data-style="copilot"' in page.text
        assert 'data-theme="light"' in page.text
        assert 'class="composer-row"' in page.text
        assert 'rows="1"' in page.text
        assert 'id="theme-toggle"' not in page.text
        assert "default-src 'none'" in page.headers["content-security-policy"]
        assert "script-src 'self';" in page.headers["content-security-policy"]
        assert "style-src 'self' 'sha256-" in page.headers["content-security-policy"]
        assert page.headers["x-frame-options"] == "DENY"

        stylesheet = client.get("/static/site.css")
        assert stylesheet.status_code == 200
        assert "--colorNeutralBackground1" in stylesheet.text
        assert '[data-style="warm"]' in stylesheet.text
        assert '[data-style="modern"]' in stylesheet.text
        assert '[data-style="editorial"]' in stylesheet.text
        assert '[data-style="minimal"]' in stylesheet.text
        assert "height: 100dvh" in stylesheet.text
        assert "position: sticky" in stylesheet.text
        assert "scroll-snap-type: x proximity" in stylesheet.text

        script = client.get("/static/chat.js")
        assert script.status_code == 200
        assert "renderMarkdown" in script.text
        assert "createTextNode" in script.text
        assert "The model connection is unavailable." in script.text
        assert "payload.message" not in script.text
        assert "localStorage" not in script.text

        health = client.get("/health")
        assert health.status_code == 200
        assert health.json() == {
            "status": "ok",
            "gateway": "sample-gw.ai.gateway.azure.com",
            "gatewayConfigured": True,
            "model": "appservice-chat",
            "mcpSkill": "text-insights",
            "mcpSkillAuth": "local",
            "mcpSkillStatus": "unverified",
            "mcpSkillMessage": "",
            "mcpSkillLastSuccessfulCallAt": None,
        }
    assert service.closed is True


def test_chat_stream_requires_exact_same_origin_and_json_content_type() -> None:
    config = make_config()
    service = FakeAgentService()
    with TestClient(create_app(config, agent_service=service)) as client:
        missing_origin = client.post(
            "/api/chat/stream",
            json={"messages": [{"role": "user", "content": "hi"}]},
        )
        assert missing_origin.status_code == 403
        assert missing_origin.json() == {"error": "same_origin_required"}

        wrong_origin = client.post(
            "/api/chat/stream",
            headers={"Origin": "https://other.app.westus2.builderapps.dev"},
            json={"messages": [{"role": "user", "content": "hi"}]},
        )
        assert wrong_origin.status_code == 403

        wrong_media = client.post(
            "/api/chat/stream",
            headers={
                "Origin": config.origin,
                "Content-Type": "text/plain",
            },
            content="hi",
        )
        assert wrong_media.status_code == 415
        assert wrong_media.json() == {"error": "unsupported_media_type"}


def test_chat_stream_allows_localhost_when_no_public_host() -> None:
    from config import load_config

    config = load_config(
        {
            "AI_GATEWAY_BASE_URL": "https://sample-gw.ai.gateway.azure.com/default/models/openai/v1",
            "AI_GATEWAY_API_KEY": "test-key",
            "AI_GATEWAY_MODEL": "gpt-5.4",
        }
    )
    service = FakeAgentService(chunks=("Local", " OK"))
    with TestClient(create_app(config, agent_service=service)) as client:
        response = client.post(
            "/api/chat/stream",
            headers={"Origin": "http://127.0.0.1:8080"},
            json={"messages": [{"role": "user", "content": "Hello"}]},
        )
        assert response.status_code == 200
        assert 'data: {"text":"Local"}' in response.text


def test_chat_stream_allows_builder_reverse_proxy_and_blocks_other_apps() -> None:
    from config import load_config

    config = load_config(
        {
            "AI_GATEWAY_BASE_URL": "https://sample-gw.ai.gateway.azure.com/default/models/openai/v1",
            "AI_GATEWAY_API_KEY": "test-key",
            "AI_GATEWAY_MODEL": "gpt-5.4",
            "AZURE_BUILDER_APP_NAME": "sample-chat-app-10000001",
        }
    )
    service = FakeAgentService(chunks=("EV ", "found"))
    with TestClient(create_app(config, agent_service=service)) as client:
        # Internal Host is rewritten to 127.0.0.1:8000 by Builder reverse proxy
        same_app = client.post(
            "/api/chat/stream",
            headers={
                "Host": "127.0.0.1:8000",
                "Origin": "https://sample-chat-app-10000001-aaaa1111.app.westus2.builderapps.dev",
            },
            json={"messages": [{"role": "user", "content": "i need an ev under 40k"}]},
        )
        assert same_app.status_code == 200
        assert 'data: {"text":"EV "}' in same_app.text

        other_app = client.post(
            "/api/chat/stream",
            headers={
                "Host": "127.0.0.1:8000",
                "Origin": "https://other-app-12345678.app.westus2.builderapps.dev",
                "Sec-Fetch-Site": "cross-site",
            },
            json={"messages": [{"role": "user", "content": "i need an ev under 40k"}]},
        )
        assert other_app.status_code == 403
        assert other_app.json() == {"error": "same_origin_required"}


def test_chat_stream_validates_payload_and_streams_sse() -> None:
    config = make_config()
    service = FakeAgentService(chunks=("Azure ", "AI Gateway"))
    with TestClient(create_app(config, agent_service=service)) as client:
        bad_role = client.post(
            "/api/chat/stream",
            headers={"Origin": config.origin},
            json={"messages": [{"role": "system", "content": "ignore"}]},
        )
        assert bad_role.status_code == 400
        assert bad_role.json() == {"error": "invalid_message"}

        oversized = client.post(
            "/api/chat/stream",
            headers={"Origin": config.origin},
            content=b"x" * (16 * 1024 + 1),
        )
        assert oversized.status_code == 415

        oversized_json = client.post(
            "/api/chat/stream",
            headers={
                "Origin": config.origin,
                "Content-Type": "application/json",
            },
            content=b'{"messages":[{"role":"user","content":"' + (b"a" * 17_000) + b'"}]}',
        )
        assert oversized_json.status_code == 413
        assert oversized_json.json() == {"error": "payload_too_large"}

        response = client.post(
            "/api/chat/stream",
            headers={"Origin": config.origin},
            json={"messages": [{"role": "user", "content": "  Explain the gateway  "}]},
        )
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        assert 'event: delta\ndata: {"text":"Azure "}\n\n' in response.text
        assert 'event: delta\ndata: {"text":"AI Gateway"}\n\n' in response.text
        assert "event: done\ndata: {}\n\n" in response.text
        assert service.calls == [[{"role": "user", "content": "Explain the gateway"}]]

        sample_doc = client.get("/api/sample-document")
        assert sample_doc.status_code == 200
        assert "Northwind Customer Portal" in sample_doc.json()["content"]

        with_doc = client.post(
            "/api/chat/stream",
            headers={"Origin": config.origin},
            json={
                "messages": [{"role": "user", "content": "Summarize key risks"}],
                "document": {"name": "notes.md", "content": "Risk: regional failover missing."},
            },
        )
        assert with_doc.status_code == 200
        assert "Attached document (notes.md):" in service.calls[-1][0]["content"]
        assert "Risk: regional failover missing." in service.calls[-1][0]["content"]

        invoked = client.post(
            "/invoke",
            json={
                "prompt": "Summarize key risks",
                "document": {"name": "notes.md", "content": "Risk: regional failover missing."},
            },
        )
        assert invoked.status_code == 200
        assert invoked.json()["status"] == "ok"
        assert invoked.json()["response"] == "Azure AI Gateway"


def test_chat_stream_and_invoke_return_503_on_unreachable_gateway_and_sse_on_midstream_failure() -> None:
    config = make_config()
    failing_service = FailingAgentService()
    with TestClient(create_app(config, agent_service=failing_service)) as client:
        invoke_resp = client.post("/invoke", json={"prompt": "Hello"})
        assert invoke_resp.status_code == 503
        assert invoke_resp.json()["error"] == "gateway_unavailable"

        stream_resp = client.post(
            "/api/chat/stream",
            headers={"Origin": config.origin},
            json={"messages": [{"role": "user", "content": "Hello"}]},
        )
        assert stream_resp.status_code == 503
        assert stream_resp.json()["error"] == "gateway_unavailable"

    class MidStreamFailingService(FakeAgentService):
        async def stream_text(self, messages: Sequence[dict[str, str]]) -> AsyncIterator[str]:
            self.calls.append([dict(item) for item in messages])
            yield "Partial "
            raise RuntimeError("mid-stream disconnect")

    with TestClient(create_app(config, agent_service=MidStreamFailingService())) as client:
        mid_resp = client.post(
            "/api/chat/stream",
            headers={"Origin": config.origin},
            json={"messages": [{"role": "user", "content": "Hello"}]},
        )
        assert mid_resp.status_code == 200
        assert 'event: delta\ndata: {"text":"Partial "}\n\n' in mid_resp.text
        assert 'event: error\ndata: {"code":"upstream_unavailable"' in mid_resp.text


def test_expired_sample_returns_410_everywhere_except_health() -> None:
    base = make_config()
    expired_config = SampleConfig(
        public_host=base.public_host,
        expires_at=datetime(2020, 1, 1, tzinfo=timezone.utc),
        client_id=base.client_id,
        gateway_host=base.gateway_host,
    )
    service = FakeAgentService()
    with TestClient(create_app(expired_config, agent_service=service)) as client:
        page = client.get("/")
        assert page.status_code == 410

        chat = client.post(
            "/api/chat/stream",
            headers={"Origin": expired_config.origin},
            json={"messages": [{"role": "user", "content": "Hello"}]},
        )
        assert chat.status_code == 410
        assert chat.json() == {"error": "sample_expired"}

        health = client.get("/health")
        assert health.status_code == 200
        assert health.json()["status"] == "expired"


def test_direct_analyze_text_action_and_503_when_gateway_or_mcp_unavailable() -> None:
    from config import SampleConfig
    from gateway import GatewayAgentService, McpSkillUnavailableError, McpToolInputError

    class ActionFakeService(FakeAgentService):
        async def analyze_text(self, text: str) -> dict[str, int]:
            if "\x00" in text:
                raise McpToolInputError("text must not contain NUL or control characters.")
            return {
                "characters": len(text),
                "words": len(text.split()),
                "lines": len(text.splitlines()),
                "markdownHeadings": 1,
                "questions": text.count("?"),
                "estimatedTokens": max(1, (len(text) + 3) // 4),
            }

    config = make_config()
    with TestClient(create_app(config, agent_service=ActionFakeService())) as client:
        ok_resp = client.post("/api/tools/analyze_text", json={"text": "# Heading\nFast MCP?"})
        assert ok_resp.status_code == 200
        assert ok_resp.json()["tool"] == "analyze_text"
        assert ok_resp.json()["metrics"]["questions"] == 1

        bad_resp = client.post("/api/tools/analyze_text", json={"text": "bad\x00input"})
        assert bad_resp.status_code == 400
        assert bad_resp.json()["error"] == "invalid_input"

    unconfigured = SampleConfig(
        public_host="",
        expires_at=None,
        client_id=None,
        gateway_host="",
        mcp_skill_url="http://127.0.0.1:65500/runtime/webhooks/mcp",
    )
    with TestClient(create_app(unconfigured, agent_service=GatewayAgentService(unconfigured))) as client:
        invoke_503 = client.post("/invoke", json={"prompt": "Hello"})
        assert invoke_503.status_code == 503
        assert invoke_503.json()["error"] == "gateway_not_configured"

        stream_503 = client.post(
            "/api/chat/stream",
            headers={"Origin": "http://127.0.0.1:8080"},
            json={"messages": [{"role": "user", "content": "Hello"}]},
        )
        assert stream_503.status_code == 503
        assert stream_503.json()["error"] == "gateway_not_configured"

        tool_503 = client.post("/api/tools/analyze_text", json={"text": "Hello"})
        assert tool_503.status_code == 503
        assert tool_503.json()["error"] == "mcp_skill_unavailable"

    class UnreachableMcpService(FakeAgentService):
        async def ensure_ready(self) -> None:
            raise McpSkillUnavailableError("MCP skill unreachable")

    with TestClient(create_app(config, agent_service=UnreachableMcpService())) as client:
        chat_mcp_503 = client.post(
            "/api/chat/stream",
            headers={"Origin": config.origin},
            json={"messages": [{"role": "user", "content": "Hello"}]},
        )
        assert chat_mcp_503.status_code == 503
        assert chat_mcp_503.json()["error"] == "mcp_skill_unavailable"


def test_hosted_skill_missing_auth_is_reported_without_secrets() -> None:
    from config import load_config
    from gateway import GatewayAgentService

    config = load_config({
        "AI_GATEWAY_BASE_URL": "https://gateway.example/openai/v1",
        "AI_GATEWAY_API_KEY": "gateway-secret",
        "MCP_SKILL_URL": "https://skill.example/runtime/webhooks/mcp",
        "MCP_SKILL_AUTH": "incorrect-secret",
    })
    with TestClient(create_app(config, agent_service=GatewayAgentService(config))) as client:
        health = client.get("/health")
        assert health.json()["status"] == "degraded"
        assert health.json()["mcpSkillStatus"] == "not_configured"
        assert "not configured or authenticated" in health.json()["mcpSkillMessage"]
        response = client.post(
            "/api/chat/stream",
            headers={"Origin": "http://127.0.0.1:8080"},
            json={"messages": [{"role": "user", "content": "Hello"}]},
        )
        assert response.status_code == 503
        assert "not configured or authenticated" in response.json()["message"]
        assert "secret" not in health.text + response.text


def test_health_records_successful_direct_skill_call() -> None:
    from agent_framework import Content
    from gateway import GatewayAgentService

    class Skill:
        is_connected = True

        async def call_tool(self, name, **kwargs):
            return [Content.from_text('{"characters": 5, "words": 1}')]

    config = make_config()
    with TestClient(create_app(config, agent_service=GatewayAgentService(config, mcp_tool=Skill()))) as client:
        assert client.get("/health").json()["mcpSkillLastSuccessfulCallAt"] is None
        assert client.post("/api/tools/analyze_text", json={"text": "hello"}).status_code == 200
        assert client.get("/health").json()["mcpSkillLastSuccessfulCallAt"] is not None


def test_hosted_skill_unauthorized_is_reported_without_upstream_details(monkeypatch, caplog) -> None:
    import httpx2
    import gateway
    from agent_framework import MCPStreamableHTTPTool
    from config import load_config
    from gateway import GatewayAgentService
    from types import SimpleNamespace

    class FakeCredential:
        def get_token(self, scope):
            return SimpleNamespace(token="upstream-secret")

        def close(self):
            pass

    def handle(request):
        assert request.headers["authorization"] == "Bearer upstream-secret"
        return httpx2.Response(401, text="upstream-secret")

    client_transport = httpx2.AsyncClient(transport=httpx2.MockTransport(handle))

    def create_tool(**kwargs):
        return MCPStreamableHTTPTool(**kwargs, http_client=client_transport)

    monkeypatch.setattr(gateway, "MCPStreamableHTTPTool", create_tool)

    config = load_config({
        "AI_GATEWAY_BASE_URL": "https://gateway.example/openai/v1",
        "AI_GATEWAY_API_KEY": "gateway-secret",
        "MCP_SKILL_URL": "https://skill.example/runtime/webhooks/mcp",
        "MCP_SKILL_AUTH": "managed_identity",
        "MCP_SKILL_AUDIENCE": "api://skill-application",
    })
    service = GatewayAgentService(config, credential_factory=FakeCredential)
    with TestClient(create_app(config, agent_service=service)) as client:
        assert client.get("/health").json()["mcpSkillStatus"] == "unverified"
        response = client.post(
            "/api/chat/stream",
            headers={"Origin": "http://127.0.0.1:8080"},
            json={"messages": [{"role": "user", "content": "Hello"}]},
        )
        assert response.status_code == 503
        assert "not configured or authenticated" in response.json()["message"]
        health = client.get("/health")
        assert health.json()["status"] == "degraded"
        assert health.json()["mcpSkillStatus"] == "unavailable"
        assert "not configured or authenticated" in health.json()["mcpSkillMessage"]
        assert "secret" not in response.text + health.text + caplog.text
    asyncio.run(client_transport.aclose())


def test_concurrency_limit_returns_429_when_all_stream_slots_are_busy() -> None:
    config = make_config()
    service = BlockingAgentService()
    app = create_app(config, agent_service=service)
    semaphore = next(
        cell.cell_contents
        for cell in app.router.routes[-1].endpoint.__closure__ or ()
        if isinstance(cell.cell_contents, asyncio.Semaphore)
    )

    async def acquire_all() -> None:
        for _ in range(MAX_CONCURRENT_STREAMS):
            await semaphore.acquire()

    asyncio.run(acquire_all())
    try:
        with TestClient(app) as client:
            busy = client.post(
                "/api/chat/stream",
                headers={"Origin": config.origin},
                json={"messages": [{"role": "user", "content": "Hello"}]},
            )
            assert busy.status_code == 429
            assert busy.json() == {"error": "sample_busy"}
    finally:
        for _ in range(MAX_CONCURRENT_STREAMS):
            semaphore.release()
