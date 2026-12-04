"""Provision and verify the hosted skill's Entra connection."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import UUID

SETTING = "AzureFunctionsJobHost__extensions__mcp__system__webhookAuthorizationLevel"
ROOT = Path(__file__).resolve().parents[1]
CONTRACT_FILES = (
    "azure.yaml",
    "infra/main.bicep",
    "infra/resources.bicep",
    "infra/main.parameters.json",
    "scripts/hosted_auth.py",
)


class SetupError(RuntimeError):
    pass


def command(*args: str) -> str:
    try:
        result = subprocess.run(args, capture_output=True, text=True, check=False)
    except OSError as exc:
        raise SetupError(f"Unable to run {args[0]}; install it and sign in.") from exc
    if result.returncode:
        raise SetupError(
            f"{args[0]} command failed. Check Azure login, subscription, and permission to manage "
            "the Function and Entra app registration; the underlying command returned an error."
        )
    return result.stdout.strip()


def az_json(*args: str):
    output = command("az", *args, "--output", "json")
    try:
        return json.loads(output) if output else None
    except json.JSONDecodeError as exc:
        raise SetupError("Azure CLI returned an invalid response.") from exc


def required(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise SetupError(f"{name} is required.")
    return value


def guid(name: str) -> str:
    try:
        value = UUID(required(name))
    except ValueError as exc:
        raise SetupError(f"{name} must be a nonzero UUID.") from exc
    if not value.int:
        raise SetupError(f"{name} must be a nonzero UUID.")
    return str(value)


def manifest_digest() -> str:
    try:
        raw = (ROOT / "hosted-auth-contract.json").read_bytes()
        manifest = json.loads(raw)
        files = manifest["files"]
        if manifest["version"] != "managed-identity-v1" or set(files) != set(CONTRACT_FILES):
            raise ValueError("invalid contract")
        for path in CONTRACT_FILES:
            if hashlib.sha256((ROOT / path).read_bytes()).hexdigest() != files[path]:
                raise ValueError("file mismatch")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise SetupError("Hosted skill auth contract is missing or does not match the infrastructure and hooks; upgrade the skill.") from exc
    return hashlib.sha256(raw).hexdigest()


def set_level(group: str, app: str, level: str) -> None:
    command(
        "az", "functionapp", "config", "appsettings", "set",
        "--resource-group", group, "--name", app,
        "--settings", f"{SETTING}={level}", "--output", "none",
    )


def graph(method: str, url: str, body: dict | None = None, *, upsert: bool = False):
    args = ["rest", "--method", method, "--url", url]
    if body is not None:
        args += ["--headers", "Content-Type=application/json"]
        if upsert:
            args += ["Prefer=create-if-missing"]
        args += ["--body", json.dumps(body)]
    return az_json(*args)


def invalidate_receipt() -> None:
    command("azd", "env", "set", "MCP_SKILL_AUTH_VERIFIED", "false")


def preprovision() -> None:
    invalidate_receipt()
    group = os.environ.get("AZURE_RESOURCE_GROUP", "").strip()
    app = os.environ.get("AZURE_FUNCTION_APP_NAME", "").strip()
    if group and app:
        set_level(group, app, "System")
    manifest_digest()
    client_id = guid("MCP_BUILDER_CLIENT_ID")
    principal_id = guid("MCP_BUILDER_PRINCIPAL_ID")
    subscription = guid("AZURE_SUBSCRIPTION_ID")
    environment = required("AZURE_ENV_NAME")
    account = az_json("account", "show", "--subscription", subscription)
    if account["id"].lower() != subscription:
        raise SetupError("The selected Azure subscription does not match AZURE_SUBSCRIPTION_ID.")
    tenant_id = str(UUID(account["tenantId"]))
    if az_json("account", "show")["tenantId"].lower() != tenant_id:
        raise SetupError("The Azure CLI default account must use the deployment subscription's tenant.")
    cloud = az_json("cloud", "show")
    graph_base = cloud["endpoints"]["microsoftGraphResourceId"].rstrip("/")
    if graph_base != "https://graph.microsoft.com":
        raise SetupError("Hosted skill Entra provisioning currently supports Azure public cloud only.")
    builder = graph("get", f"{graph_base}/v1.0/servicePrincipals/{principal_id}")
    if builder.get("appId", "").lower() != client_id or builder.get("servicePrincipalType") != "ManagedIdentity":
        raise SetupError("Builder client and principal IDs must identify the same managed identity in the deployment tenant.")
    key = hashlib.sha256(f"{tenant_id}/{subscription}/{environment}".encode()).hexdigest()[:32]
    url = f"{graph_base}/v1.0/applications(uniqueName='azure-app-platform-skill-{key}')"
    graph("patch", url, {"displayName": f"Azure App Platform skill {environment}", "signInAudience": "AzureADMyOrg"}, upsert=True)
    app_registration = graph("get", url)
    app_id = str(UUID(app_registration["appId"]))
    audience = f"api://{app_id}"
    graph("patch", url, {"identifierUris": [audience]})
    graph("patch", f"{graph_base}/v1.0/servicePrincipals(appId='{app_id}')", {"displayName": f"Azure App Platform skill {environment}"}, upsert=True)
    command("azd", "env", "set", "MCP_SKILL_APP_CLIENT_ID", app_id)
    print("Entra skill registration is ready; Function authentication will be configured during provisioning.")


def validate_auth(settings: dict, client_id: str, principal_id: str, app_id: str, tenant_id: str) -> None:
    props = settings.get("properties") or {}
    global_validation = props.get("globalValidation") or {}
    providers = props.get("identityProviders") or {}
    provider = providers.get("azureActiveDirectory") or {}
    registration = provider.get("registration") or {}
    validation = provider.get("validation") or {}
    policy = validation.get("defaultAuthorizationPolicy") or {}
    principals = policy.get("allowedPrincipals") or {}
    if not (
        (props.get("platform") or {}).get("enabled") is True
        and global_validation.get("requireAuthentication") is True
        and global_validation.get("unauthenticatedClientAction") == "Return401"
        and (props.get("httpSettings") or {}).get("requireHttps") is True
        and provider.get("enabled") is True
        and registration.get("clientId", "").lower() == app_id
        and registration.get("openIdIssuer", "").rstrip("/").lower() == f"https://login.microsoftonline.com/{tenant_id}/v2.0"
        and validation.get("allowedAudiences") == [f"api://{app_id}"]
        and [v.lower() for v in policy.get("allowedApplications") or []] == [client_id]
        and [v.lower() for v in principals.get("identities") or []] == [principal_id]
        and not principals.get("groups")
        and not global_validation.get("excludedPaths")
        and not any(value.get("enabled") for name, value in providers.items() if name != "azureActiveDirectory" and isinstance(value, dict))
    ):
        raise SetupError("Function Entra authentication readback does not match the required policy; the MCP system key remains required.")


def verify_anonymous_denied(endpoint: str, expected_host: str) -> None:
    parsed = urlparse(endpoint)
    if parsed.scheme != "https" or parsed.hostname != expected_host.lower() or parsed.port is not None or parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path != "/runtime/webhooks/mcp":
        raise SetupError("MCP_ENDPOINT_URL must be an HTTPS MCP endpoint without credentials.")
    class NoRedirect(HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    opener = build_opener(NoRedirect())
    for attempt in range(40):
        try:
            with opener.open(Request(endpoint, method="POST", data=b"{}", headers={"Content-Type": "application/json"}), timeout=10) as response:
                status = response.status
                challenge = response.headers.get("WWW-Authenticate", "")
        except HTTPError as exc:
            status = exc.code
            challenge = exc.headers.get("WWW-Authenticate", "")
        except URLError as exc:
            if attempt == 39:
                raise SetupError("Unable to verify unauthenticated access to the MCP endpoint.") from exc
            time.sleep(3)
            continue
        if status == 401 and "bearer" in challenge.lower():
            return
        if attempt < 39:
            time.sleep(3)
    raise SetupError("The MCP endpoint did not return HTTP 401 with an Entra bearer challenge.")


def verify_after_up() -> None:
    invalidate_receipt()
    group, app = required("AZURE_RESOURCE_GROUP"), required("AZURE_FUNCTION_APP_NAME")
    set_level(group, app, "System")
    digest = manifest_digest()
    client_id, principal_id = guid("MCP_BUILDER_CLIENT_ID"), guid("MCP_BUILDER_PRINCIPAL_ID")
    app_id, subscription = guid("MCP_SKILL_APP_CLIENT_ID"), guid("AZURE_SUBSCRIPTION_ID")
    tenant_id = str(UUID(az_json("account", "show", "--subscription", subscription)["tenantId"]))
    endpoint = required("MCP_ENDPOINT_URL")
    try:
        site = az_json("functionapp", "show", "--resource-group", group, "--name", app)
        auth = az_json("rest", "--method", "get", "--url", f"https://management.azure.com{site['id']}/config/authsettingsV2?api-version=2022-09-01")
        validate_auth(auth, client_id, principal_id, app_id, tenant_id)
        set_level(group, app, "Anonymous")
        values = az_json("functionapp", "config", "appsettings", "list", "--resource-group", group, "--name", app)
        if not any(item.get("name") == SETTING and item.get("value") == "Anonymous" for item in values):
            raise SetupError("The MCP extension authorization setting did not persist.")
        verify_anonymous_denied(endpoint, site["defaultHostName"])
        command("azd", "env", "set", "MCP_SKILL_AUTH_CONTRACT", "managed-identity-v1")
        command("azd", "env", "set", "MCP_SKILL_AUTH_AUDIENCE", f"api://{app_id}")
        command("azd", "env", "set", "MCP_SKILL_AUTH_ALLOWED_CLIENT_ID", client_id)
        command("azd", "env", "set", "MCP_SKILL_AUTH_RESOURCE_ID", site["id"])
        command("azd", "env", "set", "MCP_SKILL_AUTH_MANIFEST_SHA256", digest)
        command("azd", "env", "set", "MCP_SKILL_AUTH_VERIFIED", "true")
    except Exception:
        try:
            invalidate_receipt()
        finally:
            try:
                set_level(group, app, "System")
            except SetupError as rollback_error:
                raise SetupError("Authentication verification failed and restoring the system-key requirement also failed. Secure the Function immediately.") from rollback_error
        raise
    print("Function Entra configuration and unauthenticated rejection verified; managed-identity invocation still requires verification from Builder.")


if __name__ == "__main__":
    try:
        if len(sys.argv) != 2 or sys.argv[1] not in ("invalidate", "pre", "post"):
            raise SetupError("Usage: hosted_auth.py invalidate|pre|post")
        if sys.argv[1] == "invalidate":
            invalidate_receipt()
        elif sys.argv[1] == "pre":
            preprovision()
        else:
            verify_after_up()
    except (SetupError, KeyError, ValueError) as exc:
        print(f"Hosted skill setup failed: {exc}", file=sys.stderr)
        sys.exit(1)
