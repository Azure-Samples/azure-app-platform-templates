from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import suppress
from datetime import datetime, timezone
import json
from typing import Any, Literal, Protocol

from agent_framework import Agent, MCPStreamableHTTPTool, Message, SupportsChatGetResponse
from agent_framework.openai import OpenAIChatClient
from anyio import CancelScope
from azure.core.credentials_async import AsyncTokenCredential
from azure.identity.aio import DefaultAzureCredential, ManagedIdentityCredential
import httpx

from config import AI_GATEWAY_AUDIENCE, SampleConfig

AGENT_NAME = "app-service-builder-agent"
MCP_SKILL_NAME = "text-insights"
MCP_TOOL_NAME = "analyze_text"
AGENT_INSTRUCTIONS = (
    "You are a concise Azure App Service Builder and Azure AI Gateway document assistant. "
    "Use the deterministic `analyze_text` MCP tool (or its namespaced `_analyze_text` variant) to obtain exact structural metrics "
    "(characters, words, lines, markdownHeadings, questions, estimatedTokens) before summarizing or answering "
    "questions about text or attached documents. Ground your reply in the tool outputs and never invent metrics."
)
REQUEST_TIMEOUT_SECONDS = 30.0
CONNECT_TIMEOUT_SECONDS = 5.0
OPENAI_NO_BEARER_AUTH = "workload-identity-auth"
HOSTED_SKILL_ERROR = "Hosted skill not configured or authenticated. Check the skill connection, audience and authorized caller identity."


class AsyncBearerAuth(httpx.Auth):
    def __init__(self, credential: AsyncTokenCredential, scope: str) -> None:
        self._credential = credential
        self._scope = scope

    async def async_auth_flow(self, request: httpx.Request) -> AsyncIterator[httpx.Request]:
        token = await self._credential.get_token(self._scope)
        request.headers["Authorization"] = f"Bearer {token.token}"
        yield request


class GatewayNotConfiguredError(RuntimeError):
    """Raised when Azure AI Gateway is not configured."""


class McpSkillUnavailableError(RuntimeError):
    """Raised when the MCP Hosted Skill endpoint cannot be connected or queried."""


class McpToolInputError(ValueError):
    """Raised when deterministic MCP tool validation rejects caller input."""


def _strip_placeholder_bearer_auth(chat_client: object) -> None:
    raw_client = getattr(chat_client, "client", None)
    if raw_client is None or not hasattr(raw_client, "_prepare_request"):
        return
    orig_prepare_request = raw_client._prepare_request

    async def _prepare_request_without_placeholder_bearer(request):
        await orig_prepare_request(request)
        if request.headers.get("authorization") == f"Bearer {OPENAI_NO_BEARER_AUTH}":
            del request.headers["authorization"]

    raw_client._prepare_request = _prepare_request_without_placeholder_bearer


def _extract_mcp_text(result: Any) -> str:
    if isinstance(result, str):
        return result
    if isinstance(result, Sequence):
        for item in result:
            text_val = getattr(item, "text", None)
            if isinstance(text_val, str) and text_val:
                return text_val
    return str(result or "")


class AgentStreamProvider(Protocol):
    async def aclose(self) -> None: ...

    def stream_text(self, messages: Sequence[dict[str, str]]) -> AsyncIterator[str]: ...


class GatewayAgentService:
    def __init__(
        self,
        config: SampleConfig,
        *,
        chat_client: SupportsChatGetResponse | None = None,
        mcp_tool: Any | None = None,
        credential_factory: Callable[..., AsyncTokenCredential] = ManagedIdentityCredential,
        default_credential_factory: Callable[..., AsyncTokenCredential] = DefaultAzureCredential,
        http_client: httpx.AsyncClient | None = None,
        request_timeout: float = REQUEST_TIMEOUT_SECONDS,
    ) -> None:
        self._config = config
        self._owns_http_client = http_client is None
        self._http_client = http_client or httpx.AsyncClient(
            timeout=httpx.Timeout(request_timeout, connect=CONNECT_TIMEOUT_SECONDS),
            trust_env=False,
        )
        self._owns_chat_client = chat_client is None
        self._owns_mcp_tool = mcp_tool is None
        self._request_timeout = request_timeout
        self._mcp_lock = asyncio.Lock()
        self._mcp_error = ""
        self._mcp_last_successful_call_at: str | None = None
        self._remote_tool_name: str | None = None
        self._credentials: list[AsyncTokenCredential] = []
        self._mcp_http_client: httpx.AsyncClient | None = None

        def make_credential(client_id: str | None) -> AsyncTokenCredential:
            credential = credential_factory(client_id=client_id) if client_id else default_credential_factory()
            self._credentials.append(credential)
            return credential

        if chat_client is None and config.gateway_configured:
            if config.api_key:
                chat_client = OpenAIChatClient(
                    model=config.model,
                    base_url=config.model_url,
                    api_key=OPENAI_NO_BEARER_AUTH,
                    default_headers={"api-key": config.api_key},
                )
                _strip_placeholder_bearer_auth(chat_client)
            else:
                credential = make_credential(config.client_id)

                async def _gateway_token() -> str:
                    token = await credential.get_token(config.gateway_token_scope)
                    return token.token

                chat_client = OpenAIChatClient(
                    model=config.model,
                    base_url=config.model_url,
                    api_key=_gateway_token,
                )

        self._chat_client = chat_client
        if mcp_tool is None and not config.mcp_skill_config_error and config.mcp_skill_auth_mode != "local":
            mode = config.mcp_skill_auth_mode
            auth = None
            headers = {}
            if mode == "aigateway_key":
                headers["api-key"] = config.api_key
            else:
                audience = config.mcp_skill_audience or AI_GATEWAY_AUDIENCE
                auth = AsyncBearerAuth(
                    make_credential(config.mcp_skill_client_id or config.client_id),
                    f"{audience.rstrip('/')}/.default",
                )
            self._mcp_http_client = httpx.AsyncClient(
                auth=auth, headers=headers,
                timeout=httpx.Timeout(request_timeout, connect=CONNECT_TIMEOUT_SECONDS),
                trust_env=False, follow_redirects=False,
            )
        self._mcp_tool = (
            mcp_tool
            if mcp_tool is not None
            else MCPStreamableHTTPTool(
                name=MCP_SKILL_NAME,
                url=config.mcp_skill_url,
                allowed_tools=None,
                load_prompts=False,
                request_timeout=int(request_timeout),
                http_client=self._mcp_http_client,
            )
        )
        self._agent = (
            Agent(
                client=chat_client,
                name=AGENT_NAME,
                instructions=AGENT_INSTRUCTIONS,
                tools=[self._mcp_tool],
            )
            if chat_client is not None
            else None
        )

    @property
    def mcp_tool(self) -> Any:
        return self._mcp_tool

    async def _ensure_mcp_connected(self) -> None:
        if self._config.mcp_skill_config_error:
            raise McpSkillUnavailableError(self._config.mcp_skill_config_error)
        if getattr(self._mcp_tool, "is_connected", False) and self._remote_tool_name and not self._mcp_error:
            return
        async with self._mcp_lock:
            if getattr(self._mcp_tool, "is_connected", False) and self._remote_tool_name and not self._mcp_error:
                return
            try:
                if not getattr(self._mcp_tool, "is_connected", False):
                    await self._mcp_tool.connect()
                functions = list(getattr(self._mcp_tool, "functions", ()))
                names = [f.name for f in functions]
                candidates = [name for name in names if name.endswith("_analyze_text")]
                if MCP_TOOL_NAME in names:
                    self._remote_tool_name = MCP_TOOL_NAME
                elif len(candidates) == 1:
                    self._remote_tool_name = candidates[0]
                else:
                    raise McpSkillUnavailableError("The MCP skill must expose one unambiguous analyze_text tool.")
                # Discovery must see remote namespace prefixes before restricting agent tools.
                self._mcp_tool.allowed_tools = [self._remote_tool_name]
                self._mcp_error = ""
            except Exception as exc:
                self._mcp_error = HOSTED_SKILL_ERROR if self._config.mcp_skill_hosted else "Local MCP skill is unavailable. Start the local skill and retry."
                raise McpSkillUnavailableError(self._mcp_error) from exc

    @property
    def mcp_skill_status(self) -> str:
        if self._config.mcp_skill_config_error:
            return "not_configured"
        if self._mcp_error:
            return "unavailable"
        return "connected" if self._remote_tool_name and getattr(self._mcp_tool, "is_connected", False) else "unverified"

    @property
    def mcp_skill_message(self) -> str:
        return self._config.mcp_skill_config_error or self._mcp_error

    @property
    def mcp_skill_last_successful_call_at(self) -> str | None:
        return self._mcp_last_successful_call_at

    async def ensure_ready(self) -> None:
        if self._agent is None:
            raise GatewayNotConfiguredError(
                "Azure AI Gateway is not configured. Set AI_GATEWAY_BASE_URL (or AZURE_AI_GATEWAY_HOST) and credentials."
            )
        await self._ensure_mcp_connected()

    async def analyze_text(self, text: str) -> dict[str, Any]:
        if not isinstance(text, str) or not text.strip():
            raise McpToolInputError("empty_text")
        await self._ensure_mcp_connected()
        try:
            raw_result = await self._mcp_tool.call_tool(self._remote_tool_name, text=text)
        except Exception as exc:
            msg = str(exc)
            if any(token in msg.lower() for token in ("non-empty", "exceed", "nul or control", "must be a utf-8")):
                raise McpToolInputError("The MCP skill rejected the input.") from exc
            try:
                await self._mcp_tool.connect(reset=True)
                self._remote_tool_name = None
                await self._ensure_mcp_connected()
                raw_result = await self._mcp_tool.call_tool(self._remote_tool_name, text=text)
            except Exception as retry_exc:
                retry_msg = str(retry_exc)
                if any(token in retry_msg.lower() for token in ("non-empty", "exceed", "nul or control", "must be a utf-8")):
                    raise McpToolInputError("The MCP skill rejected the input.") from retry_exc
                self._mcp_error = HOSTED_SKILL_ERROR if self._config.mcp_skill_hosted else "Local MCP skill is unavailable. Start the local skill and retry."
                raise McpSkillUnavailableError(self._mcp_error) from retry_exc

        text_payload = _extract_mcp_text(raw_result).strip()
        try:
            parsed = json.loads(text_payload)
        except json.JSONDecodeError as exc:
            raise McpToolInputError("invalid_mcp_tool_output") from exc
        if not isinstance(parsed, dict):
            raise McpToolInputError("invalid_mcp_tool_output")
        if "error" in parsed and "characters" not in parsed:
            raise McpToolInputError("The MCP skill rejected the input.")
        self._mcp_error = ""
        self._mcp_last_successful_call_at = datetime.now(timezone.utc).isoformat()
        return parsed

    async def aclose(self) -> None:
        try:
            if hasattr(self._mcp_tool, "close") and (
                self._owns_mcp_tool or getattr(self._mcp_tool, "is_connected", False)
            ):
                await self._mcp_tool.close()
        finally:
            try:
                if self._owns_chat_client and self._chat_client is not None and hasattr(self._chat_client, "close"):
                    await self._chat_client.close()
            finally:
                try:
                    if self._mcp_http_client is not None:
                        await self._mcp_http_client.aclose()
                    if self._owns_http_client:
                        await self._http_client.aclose()
                finally:
                    for credential in self._credentials:
                        await credential.close()

    async def stream_text(self, messages: Sequence[dict[str, str]]) -> AsyncIterator[str]:
        await self.ensure_ready()
        assert self._agent is not None
        agent = self._agent
        agent_messages = [Message(item["role"], [item["content"]]) for item in messages]
        queue: asyncio.Queue[
            tuple[Literal["text"], str]
            | tuple[Literal["done"], None]
            | tuple[Literal["error"], Exception]
        ] = asyncio.Queue()

        async def produce() -> None:
            try:
                async with asyncio.timeout(self._request_timeout):
                    # The route primes the stream before SSE runs in a different task.
                    # Keep the agent's ContextVar lifetime entirely in this producer.
                    async for update in agent.run(agent_messages, stream=True):
                        raw = getattr(update, "raw_representation", None)
                        raw = getattr(raw, "raw_representation", raw)
                        if getattr(raw, "type", None) == "response.output_text.done":
                            continue
                        text = getattr(update, "text", "") or ""
                        if text:
                            queue.put_nowait(("text", text))
                await queue.put(("done", None))
            except Exception as exc:
                await queue.put(("error", exc))

        producer = asyncio.create_task(produce())
        try:
            while True:
                item = await queue.get()
                if item[0] == "done":
                    break
                if item[0] == "error":
                    raise item[1]
                yield item[1]
        finally:
            producer.cancel()
            # Starlette's disconnect scope must not interrupt producer cleanup.
            with CancelScope(shield=True):
                with suppress(asyncio.CancelledError):
                    await producer
