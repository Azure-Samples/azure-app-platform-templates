"""Compile optional skill authentication with standalone and Entra parameters."""

import json
from pathlib import Path
import shutil
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[1]
SKILLS = [
    "templates/build-blocks/mcp-skill",
    "templates/empty-starter-app/src/skills/__SKILL__",
    "templates/app-service-builder-ai-gateway/src/skills/text-insights",
]


@pytest.mark.skipif(shutil.which("az") is None, reason="Azure CLI with Bicep is required")
@pytest.mark.parametrize("skill", SKILLS)
@pytest.mark.parametrize("with_entra", [False, True])
def test_optional_entra_parameters_compile(tmp_path, skill, with_entra):
    infra = tmp_path / "infra"
    shutil.copytree(ROOT / skill / "infra", infra)
    values = {
        "skillAppClientId": "11111111-2222-3333-4444-555555555555" if with_entra else "",
        "allowedClientId": "22222222-3333-4444-5555-666666666666" if with_entra else "",
        "allowedPrincipalId": "33333333-4444-5555-6666-777777777777" if with_entra else "",
    }
    parameter_file = tmp_path / "skill.bicepparam"
    parameter_file.write_text(
        "using './infra/main.bicep'\n"
        "param environmentName = 'auth-test'\nparam location = 'westus2'\n"
        + "".join(f"param {name} = '{value}'\n" for name, value in values.items()),
        encoding="utf-8",
    )
    subprocess.run(
        ["az", "bicep", "build-params", "--file", str(parameter_file), "--stdout"],
        check=True, capture_output=True, text=True,
    )
    compiled = json.loads(subprocess.run(
        ["az", "bicep", "build", "--file", str(infra / "resources.bicep"), "--stdout"],
        check=True, capture_output=True, text=True,
    ).stdout)
    auth = next(resource for resource in compiled["resources"] if "authsettingsV2" in resource["name"])
    assert auth["condition"] == "[variables('enableEntraAuth')]"
    for name in values:
        assert compiled["parameters"][name]["defaultValue"] == ""
        assert f"not(empty(parameters('{name}')))" in compiled["variables"]["enableEntraAuth"]
    policy = auth["properties"]
    assert policy["globalValidation"] == {
        "requireAuthentication": True, "unauthenticatedClientAction": "Return401",
    }
    validation = policy["identityProviders"]["azureActiveDirectory"]["validation"]
    assert validation["defaultAuthorizationPolicy"]["allowedApplications"] == ["[parameters('allowedClientId')]"]
    assert validation["defaultAuthorizationPolicy"]["allowedPrincipals"]["identities"] == ["[parameters('allowedPrincipalId')]"]
    parameters = json.loads((infra / "main.parameters.json").read_text())["parameters"]
    assert parameters["skillAppClientId"]["value"] == "${MCP_SKILL_APP_CLIENT_ID}"
    assert parameters["allowedClientId"]["value"] == "${MCP_BUILDER_CLIENT_ID}"
    assert parameters["allowedPrincipalId"]["value"] == "${MCP_BUILDER_PRINCIPAL_ID}"
