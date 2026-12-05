from pathlib import Path

import pytest

from evidence_handoff_runtime.config import LifecycleBootstrapContext
from optimus.acp.launch_gate import AuthorizedLaunch, LaunchCandidate
from optimus.acp.launch_policy import LaunchEnvironmentSnapshot
from optimus.acp.local_gateway_secrets import (
    CredentialLayer,
    CredentialProvenance,
    ProviderCredentialResolution,
    ProviderSecrets,
)
from optimus_gateway.models import GatewayServiceConfig


@pytest.mark.parametrize(
    "name",
    ["base_url", "tavily_base_url", "tool_redis_url", "osv_base_url", "pypi_base_url", "npm_base_url", "maven_base_url", "otlp_endpoint"],
)
def test_gateway_config_repr_hides_credential_urls(name: str) -> None:
    scheme = "redis" if name == "tool_redis_url" else "https"
    value = f"{scheme}://synthetic-user:synthetic-pass@example.test/path?token=synthetic-query"  # pragma: allowlist secret - synthetic test value
    kwargs = {
        "bind_host": "localhost",
        "bind_port": 1234,
        "shared_secret": "shared",  # pragma: allowlist secret - synthetic test value
        "provider": "openrouter",
        "provider_api_key": "key",  # pragma: allowlist secret - synthetic test value
        "base_url": "https://example.test",
        "tool_allowed_domains": ("example.test",),
    }
    kwargs[name] = value
    config = GatewayServiceConfig(**kwargs)
    assert value not in repr(config)
    assert "synthetic-pass" not in repr(config)
    assert "bind_port=1234" in repr(config)
    assert "provider='openrouter'" in repr(config)
    assert "tool_allowed_domains=('example.test',)" in repr(config)
    assert "tool_max_calls_per_tool=5" in repr(config)
    assert getattr(config, name) == value


def test_launch_candidate_and_enclosing_repr_hide_secrets() -> None:
    provider = ProviderSecrets(
        provider="openrouter",
        model_provider_api_key="synthetic-key",  # pragma: allowlist secret - synthetic test value
        base_url="https://user:provider-password@example.test",  # pragma: allowlist secret - synthetic test value
    )
    provenance = CredentialProvenance(layer=CredentialLayer.ENVIRONMENT, field_name="provider")
    resolution = ProviderCredentialResolution(
        secrets=provider, provider_provenance=provenance, api_key_provenance=provenance, base_url_provenance=provenance
    )
    candidate = LaunchCandidate(
        inherited=LaunchEnvironmentSnapshot.capture({"X": "inherited-secret"}),
        workspace_identity=None,
        workspace_state=None,
        operator_paths=None,
        security_snapshot_digest="digest",
        registry_version="v1",
        display_rows=(),
        gateway_environ={"X": "gateway-secret"},
        gateway_tool_environ={"X": "tool-secret"},
        agent_environ={"X": "agent-secret"},
        secret_inventory=("OPTIMUS_API_KEY",),
        security_literals={"endpoint": "https://example.test/?token=literal-secret#fragment-secret"},
        secret_fingerprints={"OPTIMUS_API_KEY": "fingerprint"},  # pragma: allowlist secret - synthetic test value
        monotonic_grants={},
        model_observation=None,
        provider_credentials=resolution,
        shared_secret="shared-secret",  # pragma: allowlist secret - synthetic test value
    )
    authorized = AuthorizedLaunch(candidate=candidate, approval_id="approval", approval_mode="once", launch_session_id="session")
    for rendered in (repr(candidate), str(candidate), repr(authorized), repr(provider), repr(candidate.inherited), repr(resolution)):
        for secret in (
            "inherited-secret",
            "gateway-secret",
            "tool-secret",
            "agent-secret",
            "literal-secret",
            "fragment-secret",
            "shared-secret",
            "provider-password",
        ):
            assert secret not in rendered
    assert "registry_version='v1'" in repr(candidate)
    assert "OPTIMUS_API_KEY" in repr(candidate)
    assert "fingerprint" in repr(candidate)
    assert candidate.gateway_environ["X"] == "gateway-secret"


def test_bootstrap_repr_hides_password_and_retains_diagnostics() -> None:
    context = LifecycleBootstrapContext(
        service_secrets=("service-secret",),
        identity_values=(),
        path_aliases=(),
        temporary_capture_root=Path("capture"),
        staging_root=Path("staging"),
        quarantine_root=Path("quarantine"),
        forbidden_persistence_roots=(),
        allowed_origins=(),
        enrollment_principal_ids=(),
        capabilities=(),
        store_admin_password="bootstrap-password",  # pragma: allowlist secret - synthetic test value
    )
    assert "bootstrap-password" not in repr(context)
    assert "service-secret" not in str(context)
    assert "service_secret_count=1" in repr(context)
    assert context.store_admin_password == "bootstrap-password"  # pragma: allowlist secret - synthetic test value
