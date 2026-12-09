from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import re
from typing import Mapping
from urllib.parse import urlparse
import uuid

from dotenv import dotenv_values

HOST_PATTERN = re.compile(
    r"^(?=.{1,253}$)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$"
)
APP_HOST_SUFFIX = ".app.westus2.builderapps.dev"
GATEWAY_HOST_SUFFIX = ".ai.gateway.azure.com"
MODEL_ALIAS = "appservice-chat"
DEFAULT_MCP_SKILL_URL = "http://127.0.0.1:7071/runtime/webhooks/mcp"
AI_GATEWAY_AUDIENCE = "https://azure-api.net/aigateway"
AI_GATEWAY_TOKEN_SCOPE = f"{AI_GATEWAY_AUDIENCE}/.default"
MAX_TTL = timedelta(hours=2)
NIL_UUID = uuid.UUID(int=0)


def _merge_default_env(env: Mapping[str, str] | None) -> Mapping[str, str]:
    if env is not None:
        return env
    root = Path(__file__).resolve().parent
    merged: dict[str, str] = {}
    for candidate in (
        root / ".azure-app-platform" / "ports.env",
        root / "src" / "agent" / ".env",
        root / ".env",
    ):
        if candidate.is_file():
            for key, val in dotenv_values(candidate).items():
                if key and val is not None and val.strip():
                    merged[key] = val.strip()
    for key, val in os.environ.items():
        if val is not None and val.strip():
            merged[key] = val
    return merged


def _resolve_mcp_skill_url(source: Mapping[str, str]) -> str:
    explicit = source.get("MCP_SKILL_URL", "").strip()
    if explicit:
        parsed = urlparse(explicit)
        if (
            parsed.scheme not in ("http", "https")
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or "?" in explicit
            or "#" in explicit
            or any(c.isspace() for c in explicit)
            or parsed.port == 0
            or (parsed.hostname.lower() not in ("localhost", "127.0.0.1", "::1") and parsed.scheme != "https")
        ):
            raise ValueError("MCP_SKILL_URL must not contain credentials, query or fragment; hosted endpoints require HTTPS.")
        return explicit
    raw_port = (
        source.get("SKILL_TEXT_INSIGHTS_PORT", "").strip()
        or source.get("SKILL_PORT", "").strip()
    )
    if not raw_port:
        return DEFAULT_MCP_SKILL_URL
    if not raw_port.isascii() or not raw_port.isdecimal():
        raise ValueError("SKILL_TEXT_INSIGHTS_PORT must be an integer from 1024 to 65535.")
    port = int(raw_port, 10)
    if port < 1024 or port > 65535:
        raise ValueError("SKILL_TEXT_INSIGHTS_PORT must be an integer from 1024 to 65535.")
    return f"http://127.0.0.1:{port}/runtime/webhooks/mcp"


@dataclass(frozen=True)
class SampleConfig:
    public_host: str
    expires_at: datetime | None
    client_id: str | None
    gateway_host: str
    model: str = MODEL_ALIAS
    api_key: str | None = None
    explicit_base_url: str | None = None
    builder_app_name: str = ""
    mcp_skill_url: str = DEFAULT_MCP_SKILL_URL
    gateway_token_scope: str = AI_GATEWAY_TOKEN_SCOPE
    mcp_skill_auth: str = ""
    mcp_skill_audience: str = ""
    mcp_skill_client_id: str = ""

    @property
    def mcp_skill_hosted(self) -> bool:
        return (urlparse(self.mcp_skill_url).hostname or "").lower() not in ("localhost", "127.0.0.1", "::1")

    @property
    def mcp_skill_auth_mode(self) -> str:
        if not self.mcp_skill_hosted and not self.mcp_skill_auth:
            return "local"
        parsed = urlparse(self.mcp_skill_url)
        federated = (
            parsed.scheme == "https"
            and parsed.hostname == self.gateway_host
            and re.fullmatch(r"/default/toolservers/[^/]+/mcp", parsed.path) is not None
        )
        if federated and self.mcp_skill_auth == "aigateway_entra":
            return "aigateway_entra"
        if federated and self.mcp_skill_auth in ("", "managed_identity"):
            if self.mcp_skill_audience.rstrip("/") in ("", AI_GATEWAY_AUDIENCE):
                return "aigateway_entra"
        if federated and self.mcp_skill_auth == "aigateway_key" and self.api_key:
            return "aigateway_key"
        if self.mcp_skill_hosted and self.mcp_skill_auth == "managed_identity":
            return "managed_identity"
        return "invalid"

    @property
    def mcp_skill_config_error(self) -> str:
        mode = self.mcp_skill_auth_mode
        if mode in ("local", "aigateway_key"):
            return ""
        audience = self.mcp_skill_audience or (AI_GATEWAY_AUDIENCE if mode == "aigateway_entra" else "")
        try:
            parsed = urlparse(audience)
            valid = (
                parsed.scheme in ("api", "https")
                and bool(parsed.hostname)
                and parsed.username is None
                and parsed.password is None
                and not parsed.query
                and not parsed.fragment
                and parsed.port is None
                and not audience.rstrip("/").endswith("/.default")
                and not any(c.isspace() for c in audience)
            )
            if self.mcp_skill_client_id:
                _require_uuid(self.mcp_skill_client_id, "MCP_SKILL_CLIENT_ID")
        except ValueError:
            valid = False
        if mode == "invalid" or not valid:
            return "Hosted skill not configured or authenticated. Check MCP_SKILL_AUTH, MCP_SKILL_AUDIENCE and the authorized caller identity."
        return ""

    @property
    def gateway_configured(self) -> bool:
        return bool(self.gateway_host or self.explicit_base_url)

    @property
    def origin(self) -> str:
        if not self.public_host:
            return ""
        if self.public_host.startswith(("http://", "https://")):
            return self.public_host.rstrip("/")
        if self.public_host.startswith(("127.0.0.1", "localhost")):
            return f"http://{self.public_host}"
        return f"https://{self.public_host}"

    @property
    def model_url(self) -> str:
        if self.explicit_base_url:
            base = self.explicit_base_url.rstrip("/")
            return f"{base}/"
        return f"https://{self.gateway_host}/default/models/openai/v1/"

    def is_expired(self, now: datetime | None = None) -> bool:
        if self.expires_at is None:
            return False
        current = now or datetime.now(timezone.utc)
        return current >= self.expires_at

    def allowed_origin(
        self,
        origin_header: str,
        request_host: str = "",
        *,
        forwarded_host: str = "",
        sec_fetch_site: str = "",
    ) -> bool:
        candidate = (origin_header or "").strip().rstrip("/")
        if not candidate:
            return False
        if self.origin:
            return candidate == self.origin
        parsed = urlparse(candidate)
        hostname = (parsed.hostname or "").lower()
        if parsed.scheme in ("http", "https") and hostname:
            if hostname in ("127.0.0.1", "localhost"):
                return True
            for raw_header in (forwarded_host, request_host):
                first_host = (raw_header or "").split(",", 1)[0].strip().lower()
                if not first_host:
                    continue
                stripped_host = re.sub(r":(?:80|443)$", "", first_host)
                if parsed.netloc.lower() == first_host or hostname == stripped_host:
                    return True
            if parsed.scheme == "https" and hostname.endswith(".builderapps.dev"):
                if self.builder_app_name and (
                    hostname.startswith(f"{self.builder_app_name}-")
                    or hostname.startswith(f"{self.builder_app_name}.")
                ):
                    return True
                if sec_fetch_site.strip().lower() == "same-origin":
                    return True
        return False


def load_config(
    env: Mapping[str, str] | None = None,
    *,
    now: datetime | None = None,
) -> SampleConfig:
    explicit_env_passed = env is not None
    source = _merge_default_env(env)
    current = now or datetime.now(timezone.utc)

    raw_public_host = source.get("APP_PUBLIC_HOST", "").strip().lower()
    if raw_public_host:
        public_host = _require_host(raw_public_host, "APP_PUBLIC_HOST", APP_HOST_SUFFIX)
    elif explicit_env_passed and not any(
        source.get(k, "").strip()
        for k in ("AI_GATEWAY_BASE_URL", "AZURE_AI_GATEWAY_ENDPOINT", "AZURE_AI_GATEWAY_HOST", "AI_GATEWAY_API_KEY", "AZURE_AI_GATEWAY_API_KEY")
    ):
        public_host = _require_host("", "APP_PUBLIC_HOST", APP_HOST_SUFFIX)
    else:
        public_host = ""

    raw_expires = source.get("SAMPLE_EXPIRES_AT", "").strip()
    if raw_expires or (
        explicit_env_passed
        and raw_public_host
        and not any(
            source.get(k, "").strip()
            for k in ("AI_GATEWAY_BASE_URL", "AZURE_AI_GATEWAY_ENDPOINT", "AI_GATEWAY_API_KEY")
        )
    ):
        expires_at = _parse_expiry(raw_expires, current)
    else:
        expires_at = None

    api_key = (
        source.get("AI_GATEWAY_API_KEY", "").strip()
        or source.get("AZURE_AI_GATEWAY_API_KEY", "").strip()
        or None
    )

    raw_client_id = source.get("AZURE_CLIENT_ID", "").strip()
    client_id = _require_uuid(raw_client_id, "AZURE_CLIENT_ID") if raw_client_id else None

    explicit_base_url = (
        source.get("AI_GATEWAY_BASE_URL", "").strip()
        or source.get("AZURE_AI_GATEWAY_ENDPOINT", "").strip()
        or None
    )
    if explicit_base_url and not explicit_base_url.endswith("/openai/v1") and not explicit_base_url.endswith("/openai/v1/"):
        explicit_base_url = f"{explicit_base_url.rstrip('/')}/default/models/openai/v1"

    raw_gateway_host = source.get("AZURE_AI_GATEWAY_HOST", "").strip().lower()
    if not raw_gateway_host and explicit_base_url:
        parsed_url = urlparse(explicit_base_url)
        raw_gateway_host = (parsed_url.hostname or "").strip().lower()

    if explicit_base_url and raw_gateway_host:
        gateway_host = raw_gateway_host
    elif not explicit_env_passed and not raw_gateway_host:
        gateway_host = ""
    else:
        gateway_host = _require_host(
            raw_gateway_host,
            "AZURE_AI_GATEWAY_HOST",
            GATEWAY_HOST_SUFFIX,
        )

    model = (
        source.get("AI_GATEWAY_MODEL", "").strip()
        or source.get("AZURE_AI_GATEWAY_MODEL", "").strip()
        or source.get("OPENAI_MODEL", "").strip()
        or MODEL_ALIAS
    )
    builder_app_name = (
        source.get("AZURE_BUILDER_APP_NAME", "").strip().lower()
        or source.get("BUILDER_APP_NAME", "").strip().lower()
    )
    mcp_skill_url = _resolve_mcp_skill_url(source)

    return SampleConfig(
        public_host=public_host,
        expires_at=expires_at,
        client_id=client_id,
        gateway_host=gateway_host,
        model=model,
        api_key=api_key,
        explicit_base_url=explicit_base_url,
        builder_app_name=builder_app_name,
        mcp_skill_url=mcp_skill_url,
        gateway_token_scope=source.get("AI_GATEWAY_TOKEN_SCOPE", "").strip() or AI_GATEWAY_TOKEN_SCOPE,
        mcp_skill_auth=source.get("MCP_SKILL_AUTH", "").strip().lower(),
        mcp_skill_audience=source.get("MCP_SKILL_AUDIENCE", "").strip(),
        mcp_skill_client_id=source.get("MCP_SKILL_CLIENT_ID", "").strip(),
    )


def _require_host(raw: str, name: str, suffix: str) -> str:
    value = raw.strip().lower()
    if not value or not HOST_PATTERN.fullmatch(value) or not value.endswith(suffix):
        raise ValueError(f"{name} must be a valid hostname ending with {suffix}.")
    if value == suffix.lstrip("."):
        raise ValueError(f"{name} must include a resource label before {suffix}.")
    return value


def _require_uuid(raw: str, name: str) -> str:
    try:
        parsed = uuid.UUID(raw.strip())
    except ValueError as exc:
        raise ValueError(f"{name} must be a valid UUID.") from exc
    if parsed == NIL_UUID:
        raise ValueError(f"{name} must not be the all-zero UUID.")
    return str(parsed)


def _parse_expiry(raw: str, now: datetime) -> datetime:
    value = raw.strip()
    if not value:
        raise ValueError("SAMPLE_EXPIRES_AT is required.")
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ValueError("SAMPLE_EXPIRES_AT must be an ISO-8601 UTC timestamp.") from exc
    if parsed.tzinfo is None or parsed.utcoffset() != timedelta(0):
        raise ValueError("SAMPLE_EXPIRES_AT must use UTC.")
    if parsed <= now:
        raise ValueError("SAMPLE_EXPIRES_AT must be in the future.")
    if parsed - now > MAX_TTL:
        raise ValueError("SAMPLE_EXPIRES_AT must not be more than 2 hours in the future.")
    return parsed.astimezone(timezone.utc)
