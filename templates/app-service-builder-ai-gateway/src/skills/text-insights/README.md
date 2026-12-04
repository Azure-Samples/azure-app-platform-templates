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

## Hosted authentication

Assign Builder a managed identity first, then set the non-secret azd values `MCP_BUILDER_CLIENT_ID` and `MCP_BUILDER_PRINCIPAL_ID` to that identity's client and principal IDs. Run `azd up` from this directory. The deployment identity needs rights to create and manage an Entra application and service principal as well as deploy the Function; Azure CLI and Python are required. The hooks create/reuse the registration and deploy required Entra authentication. Missing permissions fail provisioning without turning off the system-key requirement. Tenant app registrations remain after `azd down`.

The `postup` hook reads back the Function auth policy after code deployment, then changes the extension setting and checks for a 401 bearer challenge. On failure it attempts to restore the system-key requirement; if restoration fails, secure the Function immediately. The receipt is invalidated before `azd up`, provisioning, and deployment, and is published only after a successful `azd up` verification. `azd provision` or `azd deploy` alone does not publish a verified receipt. If azd or its environment store fails before invalidation runs, an older receipt can remain; always require a successful current `azd up` as well. This sequence is not an atomic transaction and depends on Azure configuration propagation. The receipt certifies configuration readback and unauthenticated rejection only, not a successful Builder identity invocation. Do not change the auth policy independently; verify a hosted tool call after deployment.

`hosted-auth-contract.json` records the version and hashes of the hook and infrastructure. After verification the azd environment contains `MCP_SKILL_AUTH_CONTRACT`, `MCP_SKILL_AUTH_VERIFIED`, `MCP_SKILL_AUTH_AUDIENCE`, `MCP_SKILL_AUTH_ALLOWED_CLIENT_ID`, `MCP_SKILL_AUTH_RESOURCE_ID`, and `MCP_SKILL_AUTH_MANIFEST_SHA256`. The receipt is invalid when verification is not `true`, the manifest or file hashes differ, or it refers to a different identity or Function. Use a trusted pinned manifest digest rather than treating self-consistent files as proof of origin.

For apps created before this contract, regenerate from the updated starter or migrate the updated skill infrastructure, hooks, manifest and web client changes deliberately. Keep the system key required until the new verification succeeds. The hooks do not patch existing source.
