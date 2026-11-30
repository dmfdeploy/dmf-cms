"""D9: the chart adds the approval token volume and value only while the value is on."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

CHART = Path(__file__).resolve().parent.parent / "charts" / "dmf-cms"
BASE = [
    "--set", "image.repository=dmf-cms", "--set", "image.tag=0.1.0",
    "--set", "env.secretKeySecret.existingSecretName=dmf-cms-runtime",
    "--set", "oidc.clientSecret.existingSecretName=dmf-cms-runtime",
    "--set", "oidc.issuerUrl=https://auth.example.invalid", "--set", "oidc.clientId=dmf-cms",
]
pytestmark = pytest.mark.skipif(shutil.which("helm") is None, reason="helm is not installed")


def _render(*extra: str) -> str:
    result = subprocess.run(["helm", "template", "dmf-cms", str(CHART), *BASE, *extra],
                            capture_output=True, text=True, check=True)
    return result.stdout


def _env(text: str) -> dict[str, str]:
    deployment = next(d for d in yaml.safe_load_all(text) if d and d.get("kind") == "Deployment")
    container = deployment["spec"]["template"]["spec"]["containers"][0]
    return {e["name"]: e.get("value") for e in container["env"]}


def test_off_by_default_renders_no_approval_value_or_volume():
    text = _render()
    assert "DMF_CONSOLE_APPROVAL" not in text
    assert "approval-token" not in text
    assert "serviceAccountToken" not in text


def test_on_renders_the_value_and_a_projected_token_for_the_service_audience():
    text = _render("--set", "approval.enabled=true",
                   "--set", "approval.serviceUrl=http://approval-service.dmf-approval.svc:8080")
    assert 'DMF_CONSOLE_APPROVAL_ENABLED\n              value: "true"' in text
    env = _env(text)
    assert env["DMF_CONSOLE_APPROVAL_SERVICE_URL"] == "http://approval-service.dmf-approval.svc:8080"
    assert "audience: approval-service" in text
    assert "expirationSeconds: 600" in text
    assert "mountPath: /var/run/secrets/dmf-approval" in text
