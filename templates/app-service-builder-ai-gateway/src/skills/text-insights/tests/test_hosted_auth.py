import copy
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError


path = Path(__file__).resolve().parents[1] / "scripts" / "hosted_auth.py"
spec = importlib.util.spec_from_file_location("hosted_auth", path)
auth = importlib.util.module_from_spec(spec)
spec.loader.exec_module(auth)

CLIENT = "11111111-2222-3333-4444-555555555555"
PRINCIPAL = "22222222-2222-3333-4444-555555555555"
APP = "33333333-2222-3333-4444-555555555555"
TENANT = "44444444-2222-3333-4444-555555555555"
SUB = "55555555-2222-3333-4444-555555555555"
ENDPOINT = "https://skill.azurewebsites.net/runtime/webhooks/mcp"


def policy():
    return {"properties": {
        "platform": {"enabled": True},
        "globalValidation": {"requireAuthentication": True, "unauthenticatedClientAction": "Return401"},
        "httpSettings": {"requireHttps": True},
        "identityProviders": {"azureActiveDirectory": {
            "enabled": True,
            "registration": {"clientId": APP, "openIdIssuer": f"https://login.microsoftonline.com/{TENANT}/v2.0"},
            "validation": {
                "allowedAudiences": [f"api://{APP}"],
                "defaultAuthorizationPolicy": {"allowedApplications": [CLIENT], "allowedPrincipals": {"identities": [PRINCIPAL]}},
            },
        }},
    }}


class HostedAuthTests(unittest.TestCase):
    def test_receipt_hooks_cover_up_provision_and_deploy(self):
        config = (path.parents[1] / "azure.yaml").read_text()
        for hook in ("preup", "preprovision", "predeploy", "postup"):
            self.assertIn(f"  {hook}:\n", config)
        self.assertNotIn("  postprovision:\n", config)

    def test_invalidation_and_preprovision_failures_leave_false(self):
        receipt = {"value": "true"}

        def fake_command(*args):
            if args[:4] == ("azd", "env", "set", "MCP_SKILL_AUTH_VERIFIED"):
                receipt["value"] = args[4]
            return ""

        with patch.object(auth, "command", side_effect=fake_command):
            auth.invalidate_receipt()
            self.assertEqual(receipt["value"], "false")
            receipt["value"] = "true"
            with patch.object(auth, "manifest_digest", side_effect=auth.SetupError("invalid")):
                with patch.dict(os.environ, {"AZURE_RESOURCE_GROUP": "", "AZURE_FUNCTION_APP_NAME": ""}):
                    with self.assertRaises(auth.SetupError):
                        auth.preprovision()
            self.assertEqual(receipt["value"], "false")

    def test_committed_manifest_matches_capability_files(self):
        digest = auth.manifest_digest()
        self.assertEqual(len(digest), 64)

    def test_manifest_rejects_modified_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            files = {}
            for name in auth.CONTRACT_FILES:
                file = root / name
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_bytes(b"original")
                files[name] = hashlib.sha256(b"original").hexdigest()
            (root / "hosted-auth-contract.json").write_text(json.dumps({"version": "managed-identity-v1", "files": files}))
            with patch.object(auth, "ROOT", root):
                auth.manifest_digest()
                (root / "infra" / "resources.bicep").write_bytes(b"modified")
                with self.assertRaises(auth.SetupError):
                    auth.manifest_digest()

    def test_preprovision_is_idempotent_and_validates_identity(self):
        env = {
            "AZURE_RESOURCE_GROUP": "group", "AZURE_FUNCTION_APP_NAME": "function",
            "MCP_BUILDER_CLIENT_ID": CLIENT, "MCP_BUILDER_PRINCIPAL_ID": PRINCIPAL,
            "AZURE_SUBSCRIPTION_ID": SUB, "AZURE_ENV_NAME": "test",
        }
        calls = []

        def fake_az(*args):
            if args[:2] == ("account", "show"):
                return {"id": SUB, "tenantId": TENANT}
            return {"endpoints": {"microsoftGraphResourceId": "https://graph.microsoft.com"}}

        def fake_graph(method, url, body=None, **kwargs):
            calls.append((method, url, body, kwargs))
            if f"/servicePrincipals/{PRINCIPAL}" in url:
                return {"appId": CLIENT, "servicePrincipalType": "ManagedIdentity"}
            if method == "get":
                return {"appId": APP}
            return None

        with patch.dict(os.environ, env), patch.object(auth, "command") as command, \
             patch.object(auth, "manifest_digest", return_value="abc"), \
             patch.object(auth, "az_json", side_effect=fake_az), \
             patch.object(auth, "graph", side_effect=fake_graph), patch.object(auth, "set_level") as set_level:
            auth.preprovision()
            first = calls[:]
            calls.clear()
            auth.preprovision()
            self.assertEqual(first, calls)
            self.assertEqual(set_level.call_args_list[0].args, ("group", "function", "System"))
            command.assert_any_call("azd", "env", "set", "MCP_SKILL_APP_CLIENT_ID", APP)

    def test_policy_rejects_all_weakened_or_mismatched_requirements(self):
        auth.validate_auth(policy(), CLIENT, PRINCIPAL, APP, TENANT)
        alterations = [
            ("platform", "enabled", False),
            ("globalValidation", "requireAuthentication", False),
            ("globalValidation", "unauthenticatedClientAction", "AllowAnonymous"),
            ("globalValidation", "excludedPaths", ["/runtime"]),
            ("httpSettings", "requireHttps", False),
        ]
        for section, key, value in alterations:
            with self.subTest(section=section, key=key):
                settings = policy()
                settings["properties"][section][key] = value
                with self.assertRaises(auth.SetupError):
                    auth.validate_auth(settings, CLIENT, PRINCIPAL, APP, TENANT)
        for section, key, value in [
            ("registration", "clientId", CLIENT),
            ("registration", "openIdIssuer", "https://login.microsoftonline.com/other/v2.0"),
            ("validation", "allowedAudiences", ["api://wrong"]),
        ]:
            settings = policy()
            settings["properties"]["identityProviders"]["azureActiveDirectory"][section][key] = value
            with self.assertRaises(auth.SetupError):
                auth.validate_auth(settings, CLIENT, PRINCIPAL, APP, TENANT)
        for key in ("allowedApplications", "allowedPrincipals"):
            settings = policy()
            settings["properties"]["identityProviders"]["azureActiveDirectory"]["validation"]["defaultAuthorizationPolicy"][key] = []
            with self.assertRaises(auth.SetupError):
                auth.validate_auth(settings, CLIENT, PRINCIPAL, APP, TENANT)

    def test_postup_gates_and_restores_key_on_failure(self):
        env = {
            "AZURE_RESOURCE_GROUP": "group", "AZURE_FUNCTION_APP_NAME": "function",
            "MCP_BUILDER_CLIENT_ID": CLIENT, "MCP_BUILDER_PRINCIPAL_ID": PRINCIPAL,
            "MCP_SKILL_APP_CLIENT_ID": APP, "AZURE_SUBSCRIPTION_ID": SUB,
            "MCP_ENDPOINT_URL": ENDPOINT,
        }
        def exercise(settings, verify_error=None):
            levels = []
            receipts = []
            def az_response(*args):
                if args[:2] == ("account", "show"):
                    return {"tenantId": TENANT}
                if args[:2] == ("functionapp", "show"):
                    return {"id": "/subscriptions/id/resourceGroups/group/providers/Microsoft.Web/sites/function", "defaultHostName": "skill.azurewebsites.net"}
                if args[:2] == ("rest", "--method"):
                    return copy.deepcopy(settings)
                return [{"name": auth.SETTING, "value": "Anonymous"}]
            with patch.dict(os.environ, env), patch.object(auth, "az_json", side_effect=az_response), \
                 patch.object(auth, "set_level", side_effect=lambda group, app, level: levels.append(level)), \
                 patch.object(auth, "command", side_effect=lambda *args: receipts.append(args)), \
                 patch.object(auth, "manifest_digest", return_value="abc"), \
                 patch.object(auth, "verify_anonymous_denied", side_effect=verify_error):
                if verify_error or settings != policy():
                    with self.assertRaises(auth.SetupError):
                        auth.verify_after_up()
                else:
                    auth.verify_after_up()
            return levels, receipts
        levels, receipts = exercise(policy())
        self.assertEqual(levels, ["System", "Anonymous"])
        self.assertIn(("azd", "env", "set", "MCP_SKILL_AUTH_CONTRACT", "managed-identity-v1"), receipts)
        self.assertIn(("azd", "env", "set", "MCP_SKILL_AUTH_MANIFEST_SHA256", "abc"), receipts)
        self.assertEqual(receipts[-1], ("azd", "env", "set", "MCP_SKILL_AUTH_VERIFIED", "true"))
        for settings, failure, expected in [
            ({}, None, ["System", "System"]),
            (policy(), auth.SetupError("verification failed"), ["System", "Anonymous", "System"]),
        ]:
            levels, receipts = exercise(settings, failure)
            self.assertEqual(levels, expected)
            self.assertEqual(receipts[-1], ("azd", "env", "set", "MCP_SKILL_AUTH_VERIFIED", "false"))

    def test_rollback_failure_does_not_restore_verified_receipt(self):
        env = {
            "AZURE_RESOURCE_GROUP": "group", "AZURE_FUNCTION_APP_NAME": "function",
            "MCP_BUILDER_CLIENT_ID": CLIENT, "MCP_BUILDER_PRINCIPAL_ID": PRINCIPAL,
            "MCP_SKILL_APP_CLIENT_ID": APP, "AZURE_SUBSCRIPTION_ID": SUB,
            "MCP_ENDPOINT_URL": ENDPOINT,
        }
        receipt = {"value": "true"}
        def fake_command(*args):
            if args[:4] == ("azd", "env", "set", "MCP_SKILL_AUTH_VERIFIED"):
                receipt["value"] = args[4]
        def fake_az(*args):
            if args[:2] == ("account", "show"):
                return {"tenantId": TENANT}
            if args[:2] == ("functionapp", "show"):
                return {"id": "/sites/function", "defaultHostName": "skill.azurewebsites.net"}
            return policy()
        with patch.dict(os.environ, env), patch.object(auth, "command", side_effect=fake_command), \
             patch.object(auth, "manifest_digest", return_value="abc"), \
             patch.object(auth, "az_json", side_effect=fake_az), \
             patch.object(auth, "set_level", side_effect=[None, auth.SetupError("apply failed"), auth.SetupError("rollback failed")]):
            with self.assertRaisesRegex(auth.SetupError, "restoring the system-key requirement also failed"):
                auth.verify_after_up()
        self.assertEqual(receipt["value"], "false")

    def test_probe_requires_entra_challenge_not_only_401(self):
        def response(headers):
            return HTTPError(ENDPOINT, 401, "Unauthorized", headers, None)
        with patch.object(auth, "build_opener") as opener:
            opener.return_value.open.side_effect = response({"WWW-Authenticate": "Bearer authorization_uri=example"})
            auth.verify_anonymous_denied(ENDPOINT, "skill.azurewebsites.net")
        with patch.object(auth, "build_opener") as opener, patch.object(auth.time, "sleep"):
            opener.return_value.open.side_effect = response({})
            with self.assertRaises(auth.SetupError):
                auth.verify_anonymous_denied(ENDPOINT, "skill.azurewebsites.net")
        with self.assertRaises(auth.SetupError):
            auth.verify_anonymous_denied(ENDPOINT, "different.azurewebsites.net")


if __name__ == "__main__":
    unittest.main()
