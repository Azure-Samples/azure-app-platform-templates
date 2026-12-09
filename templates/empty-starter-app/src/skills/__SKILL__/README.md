# MCP Hosted Skill (`__SKILL_NAME__`)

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

Standalone `azd up` keeps the MCP extension's System-key protection. Set `MCP_SKILL_APP_CLIENT_ID` to an existing Entra application ID, `MCP_BUILDER_CLIENT_ID` to the caller's client ID, and `MCP_BUILDER_PRINCIPAL_ID` to its service principal object ID to deploy restricted Function EasyAuth. All three are required; empty or partial values leave the deployment unchanged.

EasyAuth requires HTTPS, returns 401 for unauthenticated requests, and restricts the audience to `api://<skill-app-id>` and the configured caller. No Graph permissions or app-creation hooks are needed. System-key protection is not removed automatically. Verify deployed Entra enforcement before separately disabling the MCP key requirement for keyless calls, or supply the backend key through a gateway credential header.
