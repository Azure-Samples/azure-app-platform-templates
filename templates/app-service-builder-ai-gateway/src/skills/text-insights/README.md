# MCP Hosted Skill (`text-insights`)

Deterministic Azure Functions MCP Hosted Skill built on `azurefunctions-agents-runtime`.

## Endpoints

- `POST /runtime/webhooks/mcp` — Streamable HTTP MCP server exposing the deterministic `analyze_text` tool (`initialize`, `tools/list`, `tools/call`).
- `POST /api/tools/analyze_text` — Direct HTTP JSON endpoint executing `analyze_text` without model calls.
- `GET /api/health` — Readiness probe returning `{"status": "ok", "skill": "...", "tools": ["analyze_text"], "deterministic": true}`.

## Local Run

```bash
cp local.settings.json.example local.settings.json
uv run func start --port 7071
```

## Optional hosted Entra authentication

Standalone `azd up` keeps System-key protection. To deploy restricted Function EasyAuth, set `MCP_SKILL_APP_CLIENT_ID` to an existing Entra application ID, `MCP_BUILDER_CLIENT_ID` to the caller's client ID, and `MCP_BUILDER_PRINCIPAL_ID` to its service principal object ID. All three are required; empty or partial values leave the deployment unchanged.

The policy requires HTTPS and the configured audience and caller, returning 401 for unauthenticated requests. It does not create Entra applications or remove MCP System-key protection. See the Builder app's README for gateway federation and keyless direct calls.
