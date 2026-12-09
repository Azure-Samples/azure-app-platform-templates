from __future__ import annotations

import asyncio
from contextvars import ContextVar
import json
from types import SimpleNamespace

from agent_framework import AgentResponseUpdate, Content, ResponseStream
from fastapi.testclient import TestClient
import pytest

from app import create_app
import gateway
from gateway import GatewayAgentService
from test_http import make_config


class ContextStreamingAgent:
    def __init__(self, mode: str = "complete") -> None:
        self.mode = mode
        self.context = ContextVar("stream_telemetry")
        self.task: asyncio.Task | None = None
        self.reset = False
        self.cancelled = False

    def run(self, messages, *, stream: bool):
        assert stream is True
        assert messages[0].text == "Hello"

        async def updates():
            self.task = asyncio.current_task()
            token = self.context.set("captured")
            try:
                if self.mode == "failure":
                    raise RuntimeError("upstream unavailable")
                if self.mode == "blocked-before-text":
                    await asyncio.Event().wait()
                yield AgentResponseUpdate(contents=[Content.from_text("Hello")])
                if self.mode == "queued":
                    for _ in range(100):
                        yield AgentResponseUpdate(contents=[Content.from_text(" queued")])
                if self.mode == "blocked":
                    await asyncio.Event().wait()
                if self.mode == "midstream":
                    raise RuntimeError("upstream disconnected")
                yield AgentResponseUpdate(contents=[Content.from_text(" world")])
                yield AgentResponseUpdate(
                    contents=[Content.from_text("Hello world")],
                    raw_representation=SimpleNamespace(type="response.output_text.done"),
                )
            except asyncio.CancelledError:
                self.cancelled = True
                raise
            finally:
                self.context.reset(token)
                self.reset = True

        return ResponseStream(updates())


def make_service(monkeypatch, agent, *, timeout: float = 30.0):
    monkeypatch.setattr(gateway, "Agent", lambda **kwargs: agent)
    return GatewayAgentService(
        make_config(),
        chat_client=SimpleNamespace(),
        mcp_tool=SimpleNamespace(is_connected=True, functions=[SimpleNamespace(name="analyze_text")]),
        request_timeout=timeout,
    )


def test_sse_context_reset_and_final_text_are_clean(monkeypatch) -> None:
    agent = ContextStreamingAgent()
    config = make_config()
    service = make_service(monkeypatch, agent)
    with TestClient(create_app(config, agent_service=service)) as client:
        response = client.post(
            "/api/chat/stream",
            headers={"Origin": config.origin},
            json={"messages": [{"role": "user", "content": "Hello"}]},
        )
    assert response.status_code == 200
    assert response.text == (
        'event: delta\ndata: {"text":"Hello"}\n\n'
        'event: delta\ndata: {"text":" world"}\n\n'
        "event: done\ndata: {}\n\n"
    )
    assert agent.reset
    assert agent.task is not None and agent.task.done()


@pytest.mark.parametrize("mode", ["failure", "blocked-before-text"])
def test_upstream_failure_or_timeout_before_text_returns_json_503(monkeypatch, mode) -> None:
    agent = ContextStreamingAgent(mode)
    config = make_config()
    service = make_service(monkeypatch, agent, timeout=0.05)
    with TestClient(create_app(config, agent_service=service)) as client:
        response = client.post(
            "/api/chat/stream",
            headers={"Origin": config.origin},
            json={"messages": [{"role": "user", "content": "Hello"}]},
        )
    assert response.status_code == 503
    assert response.headers["content-type"].startswith("application/json")
    assert response.json()["error"] == "gateway_unavailable"
    assert agent.reset
    assert agent.task is not None and agent.task.done()


def test_real_midstream_failure_still_emits_error(monkeypatch) -> None:
    agent = ContextStreamingAgent("midstream")
    config = make_config()
    service = make_service(monkeypatch, agent)
    with TestClient(create_app(config, agent_service=service)) as client:
        response = client.post(
            "/api/chat/stream",
            headers={"Origin": config.origin},
            json={"messages": [{"role": "user", "content": "Hello"}]},
        )
    assert response.status_code == 200
    assert 'event: delta\ndata: {"text":"Hello"}\n\n' in response.text
    assert response.text.count("event: error") == 1
    assert "event: done" not in response.text
    assert agent.reset


@pytest.mark.parametrize("mode", ["blocked", "queued", "blocked-before-text"])
def test_disconnect_or_request_cancellation_closes_producer(monkeypatch, mode) -> None:
    async def exercise() -> None:
        agent = ContextStreamingAgent(mode)
        config = make_config()
        service = make_service(monkeypatch, agent)
        app = create_app(config, agent_service=service)
        disconnected = asyncio.Event()
        body_sent = False
        frames = []
        body = json.dumps({"messages": [{"role": "user", "content": "Hello"}]}).encode()

        async def receive():
            nonlocal body_sent
            if not body_sent:
                body_sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            await disconnected.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            frames.append(message)
            if b"event: delta" in message.get("body", b""):
                disconnected.set()

        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "https",
            "path": "/api/chat/stream",
            "raw_path": b"/api/chat/stream",
            "query_string": b"",
            "root_path": "",
            "headers": [
                (b"host", config.public_host.encode()),
                (b"origin", config.origin.encode()),
                (b"content-type", b"application/json"),
            ],
            "client": ("127.0.0.1", 12345),
            "server": (config.public_host, 443),
        }
        request_task = asyncio.create_task(app(scope, receive, send))
        try:
            if mode == "blocked-before-text":
                async with asyncio.timeout(1):
                    while agent.task is None:
                        await asyncio.sleep(0)
                request_task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await request_task
            else:
                await asyncio.wait_for(request_task, timeout=1)
                assert disconnected.is_set()
                assert not any(b"event: error" in frame.get("body", b"") for frame in frames)
            if mode != "queued":
                assert agent.cancelled
            assert agent.reset
            assert agent.task is not None and agent.task.done()
            if mode != "queued":
                assert agent.task.cancelled()
        finally:
            if not request_task.done():
                request_task.cancel()
                try:
                    await request_task
                except asyncio.CancelledError:
                    pass
            await service.aclose()

    asyncio.run(exercise())
