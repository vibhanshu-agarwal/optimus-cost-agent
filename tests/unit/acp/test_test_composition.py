"""Plan 12.2 closure (release supplement V2): the trusted, process-scoped test composition.

Offline acceptance before any paid/live use. A named, source-owned profile is bound into the HMAC
launch approval through the security-snapshot digest (`authorize_launch` refuses an approval that does
not bind it); the host refuses a composition other than the one the authorized candidate digested; the
Gateway composes the same profile itself and refuses a manifest naming another hash; the server hands
the trusted route policy to every session adapter. Without a profile the launch composes the shipped
registry (the Plan 12.2 closure), which binds the attached profile's reviewed hash.

The real ``qualification`` profile is Claude Haiku 5.5 on its provider-family route with an empirical
estimate (operator release and Codex disposition, 2026-10-09); both exceptions hold only for its pinned
hash (``optimus_model_policy.experimental``). The real ``attached`` profile (profile B, offline preparation
batch, 2026-10-11) is the same policy plus the accepted summary-quality receipt, under its own pinned hash:
each profile's approval binds only its own hash, and the shipped defaults compose to the attached one. The ordinary verified-route mechanism is also shown with a
SYNTHETIC, test-only profile whose facts are marked verified here and nowhere else. It is not a real
profile, approval or admissible live route.
"""

from __future__ import annotations

import asyncio
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from optimus.acp import __main__ as acp_main
from optimus.acp import local_infra
from optimus.acp.launch_approvals import KeyringApprovalStore
from optimus.acp.launch_gate import LaunchGateError, authorize_launch, resolve_launch_candidate
from optimus.acp.launch_policy import LaunchEnvironmentSnapshot
from optimus.acp.operator_paths import resolve_authorized_operator_paths
from optimus.acp.test_composition import compose_test_composition
from optimus.acp.trusted_paths import resolve_workspace_security_state
from optimus.agent.defaults import AgentModelError
from optimus.gateway.route_binding import RouteIdentityError
from optimus_model_policy import test_profiles as profiles
from optimus_model_policy.binding import APPROVAL_LITERAL_NAME, BindingError, approval_literal, packaged_defaults, trusted_approval_literal
from optimus_model_policy.registry import load_registry
from optimus_model_policy.test_profiles import TEST_PROFILE_LITERAL_NAME
from tests.unit.acp.conftest import FakeKeyring, authorize_workspace_for_test

_ENV = {
    "OPTIMUS_GATEWAY_URL": "http://127.0.0.1:8765",
    "OPTIMUS_API_KEY": "test-key",  # pragma: allowlist secret - synthetic test fixture
    "OPTIMUS_REDIS_URL": "redis://127.0.0.1:6379/0",
}
LUNA = "openai/gpt-6-luna"
HAIKU = "anthropic/claude-haiku-5.5"

# SYNTHETIC test-only facts: the estimator and endpoint are marked verified so the mechanism can be
# exercised end to end. Never a real profile, never shipped, never a qualification claim.
SYNTHETIC_OVERRIDE = textwrap.dedent(
    """\
    output_reserve_tokens: {implementer: 32768, summarizer: 8192}
    estimators:
      synthetic-r1: {method: utf8-bytes-ratio, tokens_per_byte: "1", per_message_tokens: 8, fixed_tokens: 64, verified: true}
    models:
      openai/gpt-6-luna:
        prices: {input_usd_per_million: "0.20", output_usd_per_million: "1.00"}
        capabilities: {native_tools: true, text_planning_grammar: true, structured_output: true, reasoning_levels: [none]}
        default_reasoning: none
        route:
          estimator: synthetic-r1
          endpoints:
            - {provider: openai/fast, quantization: unknown, context_window_tokens: 1050000, max_output_tokens: 128000, verified: true, observed_on: "2026-10-04"}
    roles:
      easy: [openai/gpt-6-luna]
    """
)


@pytest.fixture
def synthetic_profile(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> str:
    """Replace the qualification profile, for this test only, with the synthetic eligible one."""
    override = tmp_path / "synthetic-override.yaml"
    override.write_text(SYNTHETIC_OVERRIDE, encoding="utf-8")
    pinned = load_registry(packaged_defaults(), override).effective_hash
    real = profiles.TEST_PROFILES["qualification"]
    swapped = profiles.TestProfile(**{**real.__dict__, "effective_hash": pinned, "model_id": LUNA})
    monkeypatch.setitem(profiles.TEST_PROFILES, "qualification", swapped)
    monkeypatch.setattr(profiles, "_override_path", lambda _profile: override)
    return pinned


@pytest.fixture
def unavailable_profile(monkeypatch: pytest.MonkeyPatch) -> str:
    """Both reviewed profiles are available now: an unavailable stand-in under a real name, for this test
    only, keeps the refusal path covered."""
    stand_in = profiles.TestProfile(
        name="attached", override=None, effective_hash=None, model_id=None, role=None, output_cap=None, unavailable_reason="a stand-in"
    )
    monkeypatch.setitem(profiles.TEST_PROFILES, "attached", stand_in)
    return "attached"


def _candidate(workspace: Path, keyring: FakeKeyring, *, test_profile: str | None):
    snapshot = LaunchEnvironmentSnapshot.capture(_ENV)
    paths = resolve_authorized_operator_paths(workspace_root=workspace, snapshot_values=snapshot.values, platform_name=sys.platform)
    store = KeyringApprovalStore(keyring_backend=keyring, runtime_root=workspace / ".optimus-runtime")
    candidate = resolve_launch_candidate(
        snapshot=snapshot,
        workspace_state=resolve_workspace_security_state(workspace),
        operator_paths=paths,
        hmac_key=store.hmac_key,
        test_profile=test_profile,
    )
    return candidate, store


# --- Launch approval ------------------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["qualification", "attached"])
def test_a_profile_launch_binds_the_profiles_exact_hash_for_approval(tmp_path: Path, name: str) -> None:
    keyring = FakeKeyring()
    plain, _ = _candidate(tmp_path, keyring, test_profile=None)
    profiled, _ = _candidate(tmp_path, keyring, test_profile=name)

    literal = approval_literal(profiles.compose_test_profile_snapshot(name))
    assert literal == "optimus-model-registry-v1:" + profiles.TEST_PROFILES[name].effective_hash
    assert plain.security_literals[APPROVAL_LITERAL_NAME] == trusted_approval_literal()
    assert profiled.security_literals[APPROVAL_LITERAL_NAME] == literal
    [row] = [row for row in profiled.display_rows if row.name == APPROVAL_LITERAL_NAME]
    assert (row.display_value, row.source_class, row.decision) == (literal, f"test-profile:{name}", "requires exact approval")
    [plain_row] = [row for row in plain.display_rows if row.name == APPROVAL_LITERAL_NAME]
    assert plain_row.source_class == "trusted-composition"


def test_the_qualification_profile_launch_needs_its_own_approval(tmp_path: Path) -> None:
    keyring = FakeKeyring()
    plain, _ = _candidate(tmp_path, keyring, test_profile=None)
    profiled, _ = _candidate(tmp_path, keyring, test_profile="qualification")
    assert profiled.security_snapshot_digest != plain.security_snapshot_digest


def test_the_attached_profile_shares_the_shipped_hash_but_never_its_approval(tmp_path: Path) -> None:
    """The shipped defaults compose to the attached profile's reviewed hash, so both launches bind the same
    registry literal. Equal hashes never mean shared authority (Codex 6249427656): a profile launch also binds
    its own name, so neither launch's approval authorizes the other."""
    keyring = FakeKeyring()
    plain, _ = _candidate(tmp_path, keyring, test_profile=None)
    profiled, _ = _candidate(tmp_path, keyring, test_profile="attached")
    assert plain.security_literals[APPROVAL_LITERAL_NAME] == profiled.security_literals[APPROVAL_LITERAL_NAME]
    assert (
        plain.security_literals[APPROVAL_LITERAL_NAME] == "optimus-model-registry-v1:" + profiles.TEST_PROFILES["attached"].effective_hash
    )
    assert profiled.security_literals[TEST_PROFILE_LITERAL_NAME] == "attached"
    assert TEST_PROFILE_LITERAL_NAME not in plain.security_literals
    assert profiled.security_snapshot_digest != plain.security_snapshot_digest

    authorize_workspace_for_test(env=_ENV, workspace_root=tmp_path, fake_keyring=keyring)  # the shipped launch only
    profiled, store = _candidate(tmp_path, keyring, test_profile="attached")
    with pytest.raises(LaunchGateError) as caught:
        authorize_launch(candidate=profiled, store=store, launch_session_id="s1")
    assert caught.value.code == "SNAPSHOT_MISMATCH"

    other = tmp_path / "other"
    other.mkdir()
    authorize_workspace_for_test(env=_ENV, workspace_root=other, fake_keyring=keyring, test_profile="attached")  # the profile only
    plain, store = _candidate(other, keyring, test_profile=None)
    with pytest.raises(LaunchGateError) as caught:
        authorize_launch(candidate=plain, store=store, launch_session_id="s2")
    assert caught.value.code == "SNAPSHOT_MISMATCH"


@pytest.mark.parametrize(("approved", "launched"), [("qualification", "attached"), ("attached", "qualification")])
def test_one_profiles_approval_never_authorizes_the_other(tmp_path: Path, approved: str, launched: str) -> None:
    keyring = FakeKeyring()
    authorize_workspace_for_test(env=_ENV, workspace_root=tmp_path, fake_keyring=keyring, test_profile=approved)
    other, store = _candidate(tmp_path, keyring, test_profile=launched)
    with pytest.raises(LaunchGateError) as caught:
        authorize_launch(candidate=other, store=store, launch_session_id="s1")
    assert caught.value.code == "SNAPSHOT_MISMATCH"
    own, store = _candidate(tmp_path, keyring, test_profile=approved)
    assert authorize_launch(candidate=own, store=store, launch_session_id="s2").approval_mode == "durable"


@pytest.mark.parametrize("name", ["qualification", "attached"])
def test_an_approval_without_the_profile_never_authorizes_a_profile_launch(tmp_path: Path, name: str) -> None:
    keyring = FakeKeyring()
    authorize_workspace_for_test(env=_ENV, workspace_root=tmp_path, fake_keyring=keyring)
    profiled, store = _candidate(tmp_path, keyring, test_profile=name)
    with pytest.raises(LaunchGateError) as caught:
        authorize_launch(candidate=profiled, store=store, launch_session_id="s1")
    assert caught.value.code == "SNAPSHOT_MISMATCH"

    authorize_workspace_for_test(env=_ENV, workspace_root=tmp_path, fake_keyring=keyring, test_profile=name)
    profiled, store = _candidate(tmp_path, keyring, test_profile=name)
    assert authorize_launch(candidate=profiled, store=store, launch_session_id="s2").approval_mode == "durable"
    plain, store = _candidate(tmp_path, keyring, test_profile=None)
    with pytest.raises(LaunchGateError) as caught:  # and the profile approval never authorizes a plain launch
        authorize_launch(candidate=plain, store=store, launch_session_id="s3")
    assert caught.value.code == "SNAPSHOT_MISMATCH"


def test_an_unavailable_profile_refuses_the_candidate(tmp_path: Path, unavailable_profile: str) -> None:
    with pytest.raises(LaunchGateError) as caught:
        _candidate(tmp_path, FakeKeyring(), test_profile=unavailable_profile)
    assert (caught.value.code, caught.value.detail) == ("MODEL_REGISTRY_INVALID", "TEST_PROFILE_UNAVAILABLE")


# --- Host composition --------------------------------------------------------------------------------------


@pytest.mark.parametrize("approved", [None, "optimus-model-registry-v1:" + "0" * 64])
def test_a_composition_other_than_the_one_the_authorized_candidate_digested_is_refused(approved: str | None) -> None:
    """A consistency check, not the approval: the approval binds through `authorize_launch`'s digest
    (above); this refuses a host composition whose literal differs from the candidate's."""
    with pytest.raises(BindingError) as caught:
        compose_test_composition("qualification", approved_literal=approved)
    assert caught.value.code == "TEST_PROFILE_NOT_APPROVED"


@pytest.mark.parametrize("name", ["qualification", "attached"])
def test_the_real_profile_composes_haiku_on_its_provider_family_route(name: str) -> None:
    snapshot = profiles.compose_test_profile_snapshot(name)
    composition = compose_test_composition(name, approved_literal=approval_literal(snapshot))

    model = composition.agent_model({"OPTIMUS_AGENT_MODEL": "claude-haiku"}, cli_model=None)  # the alias never wins
    policy = composition.route_policy(model_id=model, shared_secret="test-key")  # pragma: allowlist secret - synthetic
    assert model == HAIKU
    assert (policy.identity.model_id, policy.identity.role, policy.identity.route, policy.identity.quantizations, policy.output_cap) == (
        HAIKU, "easy", ("anthropic",), ("unknown",), 32_768
    )  # fmt: skip
    with pytest.raises(AgentModelError):
        composition.agent_model(_ENV, cli_model=LUNA)


def test_a_synthetic_eligible_profile_composes_its_exact_model_and_route(synthetic_profile: str) -> None:
    composition = compose_test_composition("qualification", approved_literal="optimus-model-registry-v1:" + synthetic_profile)

    model = composition.agent_model({"OPTIMUS_AGENT_MODEL": "claude-haiku"}, cli_model=None)  # the alias never wins
    policy = composition.route_policy(model_id=model, shared_secret="test-key")  # pragma: allowlist secret - synthetic
    assert model == LUNA
    assert (policy.identity.model_id, policy.identity.role, policy.identity.route, policy.identity.quantizations, policy.output_cap) == (
        LUNA, "easy", ("openai/fast",), ("unknown",), 32_768
    )  # fmt: skip
    assert policy.identity.registry_hash == synthetic_profile
    with pytest.raises(RouteIdentityError):
        composition.route_policy(model_id="openai/other", shared_secret="test-key")  # pragma: allowlist secret - synthetic


def test_a_profile_runs_only_its_own_model(synthetic_profile: str) -> None:
    """Another explicit model is refused while composing, before any side effect (Fable m3)."""
    composition = compose_test_composition("qualification", approved_literal="optimus-model-registry-v1:" + synthetic_profile)
    assert composition.agent_model(_ENV, cli_model=LUNA) == LUNA
    with pytest.raises(AgentModelError):
        composition.agent_model(_ENV, cli_model="claude-haiku")


def test_the_enforced_gateway_request_carries_the_profiles_exact_route_filter(synthetic_profile: str, tmp_path: Path) -> None:
    """The composed route reaches the real in-process enforced Gateway as the documented filters: the
    exact endpoint only, quantization "unknown", no fallbacks, required parameters, reasoning "none"."""
    from optimus.agent.models import AgentRunRequest
    from optimus.agent.runner import AgentRunner
    from optimus.runtime.modes import ExecutionMode
    from tests.unit.agent.test_route_binding import InProcessGateway, ScriptedUpstream, _client
    from tests.unit.optimus_gateway.model_policy_support import SHARED_SECRET

    calls: list[dict[str, Any]] = []

    class Recording(ScriptedUpstream):
        def create_message_once(self, *, model, input_text, max_tokens, provider_controls, reasoning):
            calls.append({"provider_controls": dict(provider_controls), "reasoning": reasoning, "max_tokens": max_tokens})
            return super().create_message_once(
                model=model, input_text=input_text, max_tokens=max_tokens, provider_controls=provider_controls, reasoning=reasoning
            )

    snapshot = profiles.compose_test_profile_snapshot("qualification")
    composition = compose_test_composition("qualification", approved_literal=approval_literal(snapshot))
    binder = composition.route_policy(model_id=LUNA, shared_secret=SHARED_SECRET).capture(
        session_id="s", turn_seq=1, deliver_notice=lambda text: True
    )
    gateway = InProcessGateway(snapshot, Recording(replies=["An answer."]))
    workspace = tmp_path / "ws"
    workspace.mkdir()
    request = AgentRunRequest(run_id="s:1", session_id="s", task="A question?", workspace_root=workspace, execution_mode=ExecutionMode.CHAT)

    result = AgentRunner(gateway_client=_client(gateway), model=LUNA).run(request, route_binder=binder)

    assert result.output_text == "An answer." and [status for status, _ in gateway.replies] == [200]
    [call] = calls
    assert call["provider_controls"] == {
        "only": ["openai/fast"],
        "quantizations": ["unknown"],
        "allow_fallbacks": False,
        "require_parameters": True,
    }
    assert (call["reasoning"], call["max_tokens"]) == ("none", 32_768)


# --- Server and entrypoint ----------------------------------------------------------------------------------


def test_the_server_hands_its_route_policy_to_every_session_adapter(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from optimus.acp import server as server_module
    from optimus.acp.dispatcher import JsonRpcDispatcher

    class _Stop(Exception):
        pass

    seen: list[Any] = []

    def adapter(**kwargs):
        seen.append(kwargs.get("route_policy"))
        raise _Stop

    monkeypatch.setattr(server_module, "AcpDuplexAdapter", adapter)
    marker = object()
    server = server_module.AcpStreamServer(JsonRpcDispatcher(agent_runner=object(), workspace_root=tmp_path), route_policy=marker)

    class _Writer:
        async def write_line(self, payload):
            return None

    with pytest.raises(_Stop):
        asyncio.run(server._serve_ndjson(object(), _Writer(), dedicated_writer=None, notice_control=None, join_dedicated_writer=True))
    assert seen == [marker] and server.route_policy is marker


@pytest.fixture
def launch(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    keyring = FakeKeyring()
    monkeypatch.setattr(acp_main, "keyring", keyring)
    for name, value in _ENV.items():
        monkeypatch.setenv(name, value)
    started: list[Any] = []
    monkeypatch.setattr(acp_main, "ensure_local_redis", lambda *a, **k: started.append(("redis",)))

    class _Gateway:
        def stop(self):
            started.append(("gateway-stopped",))

    monkeypatch.setattr(
        acp_main,
        "ensure_local_gateway",
        lambda **k: started.append(("gateway", k.get("test_profile"), k.get("model_registry"))) or _Gateway(),
    )

    class _Server:
        async def serve_ndjson(self, *args, **kwargs):
            return None

    def build(**kwargs):
        started.append(("server", kwargs.get("test_composition")))
        return _Server()

    monkeypatch.setattr(acp_main, "build_configured_server", build)
    monkeypatch.setattr(acp_main, "StdioNdjsonLineReader", lambda stream: None)
    monkeypatch.setattr(acp_main, "StdioNdjsonLineWriter", lambda stream: None)

    class _Dedicated:
        def __init__(self, writer):
            pass

        def start(self):
            return None

        def close_and_join(self):
            return None

    monkeypatch.setattr("optimus.acp.outbound_writer.DedicatedOutboundWriter", _Dedicated)
    return keyring, started


pytestmark = pytest.mark.usefixtures("isolated_windows_known_folders")


def test_an_unknown_profile_name_is_rejected_by_the_parser(capsys) -> None:
    with pytest.raises(SystemExit) as caught:
        acp_main.parse_args(["--plan12-test-profile", "bogus"])
    assert caught.value.code == 2 and "invalid choice" in capsys.readouterr().err


@pytest.mark.parametrize("flag", [["--no-auto-start"], ["--framed"], ["--check-config", "--strict"]])
def test_a_profile_refuses_the_paths_that_cannot_carry_its_binding(flag: list[str], capsys) -> None:
    """No Gateway of its own, no route policy on the framed transport, an unbound strict probe (Fable M1, m2)."""
    with pytest.raises(SystemExit) as caught:
        acp_main.parse_args(["--plan12-test-profile", "qualification", *flag])
    assert caught.value.code == 2 and f"cannot be combined with {flag[-1]}" in capsys.readouterr().err


def test_an_unavailable_profile_stops_startup_before_any_side_effect(launch, unavailable_profile: str, tmp_path: Path, capsys) -> None:
    keyring, started = launch
    authorize_workspace_for_test(env=_ENV, workspace_root=tmp_path, fake_keyring=keyring)

    assert acp_main.main(["--workspace-root", str(tmp_path), "--plan12-test-profile", unavailable_profile]) == 2
    assert "MODEL_REGISTRY_INVALID: TEST_PROFILE_UNAVAILABLE" in capsys.readouterr().err
    assert started == []


@pytest.mark.parametrize("name", ["qualification", "attached"])
def test_a_profile_launch_without_its_approval_stops_before_any_side_effect(launch, tmp_path: Path, capsys, name: str) -> None:
    keyring, started = launch
    authorize_workspace_for_test(env=_ENV, workspace_root=tmp_path, fake_keyring=keyring)  # a plain approval only

    assert acp_main.main(["--workspace-root", str(tmp_path), "--plan12-test-profile", name]) == 2
    assert started == []


@pytest.mark.parametrize("name", ["qualification", "attached"])
def test_the_approved_real_profile_composes_the_gateway_and_server(launch, tmp_path: Path, name: str) -> None:
    """With fakes for Redis, the Gateway and the server: no network and no upstream call."""
    keyring, started = launch
    authorize_workspace_for_test(env=_ENV, workspace_root=tmp_path, fake_keyring=keyring, test_profile=name)

    assert acp_main.main(["--workspace-root", str(tmp_path), "--plan12-test-profile", name]) == 0
    real = profiles.TEST_PROFILES[name].effective_hash
    assert [entry for entry in started if entry[0] == "gateway"] == [("gateway", name, "optimus-model-registry-v1:" + real)]
    [(_, composition)] = [entry for entry in started if entry[0] == "server"]
    assert composition.snapshot.effective_hash == real and composition.profile.model_id == HAIKU


def test_an_approved_synthetic_profile_composes_the_gateway_and_server(launch, synthetic_profile: str, tmp_path: Path) -> None:
    keyring, started = launch
    authorize_workspace_for_test(env=_ENV, workspace_root=tmp_path, fake_keyring=keyring, test_profile="qualification")

    assert acp_main.main(["--workspace-root", str(tmp_path), "--plan12-test-profile", "qualification"]) == 0
    gateway = [entry for entry in started if entry[0] == "gateway"]
    server = [entry for entry in started if entry[0] == "server"]
    assert gateway == [("gateway", "qualification", "optimus-model-registry-v1:" + synthetic_profile)]
    [(_, composition)] = server
    assert composition.snapshot.effective_hash == synthetic_profile and composition.profile.model_id == LUNA


def test_a_profile_launch_refuses_a_gateway_it_did_not_start(
    launch, synthetic_profile: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys
) -> None:
    """Fable M1: a Gateway already listening on the port is not adopted, even a compatible one. The real
    `ensure_local_gateway` leaves it alone and the launch stops before the server, instead of serving every request into
    a generic refusal. (#465: an incompatible one is refused earlier, with its reason, in `test_gateway_attach.py`.)"""
    keyring, started = launch
    authorize_workspace_for_test(env=_ENV, workspace_root=tmp_path, fake_keyring=keyring, test_profile="qualification")
    monkeypatch.setattr(acp_main, "ensure_local_gateway", local_infra.ensure_local_gateway)
    monkeypatch.setattr(local_infra, "_tcp_reachable", lambda host, port: True)  # someone else's Gateway is up
    monkeypatch.setattr(local_infra, "verify_local_gateway", lambda *_a, **_k: None)  # and it proved compatible

    assert acp_main.main(["--workspace-root", str(tmp_path), "--plan12-test-profile", "qualification"]) == 2
    assert "TEST_PROFILE_GATEWAY_NOT_STARTED" in capsys.readouterr().err
    assert started == [("redis",)]  # no server


def test_a_profile_launch_with_another_model_stops_before_any_side_effect(launch, synthetic_profile: str, tmp_path: Path, capsys) -> None:
    keyring, started = launch
    authorize_workspace_for_test(env=_ENV, workspace_root=tmp_path, fake_keyring=keyring, test_profile="qualification")

    assert acp_main.main(["--workspace-root", str(tmp_path), "--plan12-test-profile", "qualification", "--model", "claude-haiku"]) == 2
    assert "AGENT_MODEL_INVALID" in capsys.readouterr().err
    assert started == []


def test_without_a_profile_the_launch_composes_the_shipped_registry(launch, tmp_path: Path) -> None:
    keyring, started = launch
    authorize_workspace_for_test(env=_ENV, workspace_root=tmp_path, fake_keyring=keyring)

    assert acp_main.main(["--workspace-root", str(tmp_path)]) == 0
    literal = trusted_approval_literal()
    assert literal is not None and ("gateway", None, literal) in started and ("server", None) in started


# The Gateway child's argv is checked in test_local_infra_model_registry.py.


def _gateway_runner(monkeypatch: pytest.MonkeyPatch) -> tuple[Any, list[Any]]:
    from optimus_gateway import __main__ as gateway_main
    from tests.unit.optimus_gateway.test_main_model_registry import _API_KEY, _SECRET, _Keyring, _manifest, _Server

    for name in ("OPTIMUS_LOCAL_GATEWAY_BIND_HOST", "OPTIMUS_LOCAL_GATEWAY_PORT", "OPTIMUS_LOCAL_GATEWAY_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("OPTIMUS_LOCAL_GATEWAY_SHARED_SECRET", _SECRET)
    monkeypatch.setenv("OPTIMUS_LOCAL_GATEWAY_PROVIDER_API_KEY", _API_KEY)
    monkeypatch.setattr(gateway_main, "_keyring_module", _Keyring())
    configs: list[Any] = []
    monkeypatch.setattr(gateway_main, "serve_gateway", lambda *, config: configs.append(config) or _Server())

    def run(manifest_literal, profile):
        argv = ["--bind-host", "127.0.0.1", "--port", "8765", "--manifest", _manifest(manifest_literal)]
        return gateway_main.main(argv + (["--plan12-test-profile", profile] if profile else []))

    return run, configs


def test_the_gateway_composes_the_attached_profile_only_under_its_own_hash(monkeypatch: pytest.MonkeyPatch) -> None:
    run, configs = _gateway_runner(monkeypatch)
    attached = approval_literal(profiles.compose_test_profile_snapshot("attached"))
    qualification = approval_literal(profiles.compose_test_profile_snapshot("qualification"))

    assert run(attached, "attached") == 0
    policy = configs[-1].model_policy
    assert policy.snapshot.effective_hash == policy.approved_hash == profiles.TEST_PROFILES["attached"].effective_hash
    configs.clear()
    assert run(qualification, "attached") == 2 and configs == []  # the other profile's signed hash
    assert run(attached, "qualification") == 2 and configs == []


def test_the_gateway_refuses_an_unavailable_profile(monkeypatch: pytest.MonkeyPatch, unavailable_profile: str, capsys) -> None:
    run, configs = _gateway_runner(monkeypatch)
    assert run(None, unavailable_profile) == 2 and "TEST_PROFILE_UNAVAILABLE" in capsys.readouterr().err
    assert configs == []


def test_the_gateway_composes_the_named_profile_itself(monkeypatch: pytest.MonkeyPatch) -> None:
    run, configs = _gateway_runner(monkeypatch)
    literal = approval_literal(profiles.compose_test_profile_snapshot("qualification"))

    assert run(literal, "qualification") == 0
    assert configs[-1].model_policy.snapshot.effective_hash == configs[-1].model_policy.approved_hash == literal.split(":")[-1]
    configs.clear()
    assert run(None, "qualification") == 2 and configs == []  # a manifest naming no registry
    assert run("optimus-model-registry-v1:" + "d" * 64, "qualification") == 2 and configs == []  # another hash
    assert run(literal, None) == 2 and configs == []  # an unprofiled Gateway never enforces a profile's manifest


def test_a_profile_launch_with_an_early_child_exit_preserves_the_own_gateway_requirement(launch, monkeypatch, tmp_path, capsys) -> None:
    keyring, started = launch
    authorize_workspace_for_test(env=_ENV, workspace_root=tmp_path, fake_keyring=keyring, test_profile="qualification")
    monkeypatch.setattr(acp_main, "ensure_local_gateway", local_infra.ensure_local_gateway)
    monkeypatch.setattr(local_infra, "_tcp_reachable", lambda *args: False)
    monkeypatch.setattr(local_infra.subprocess, "Popen", lambda *args, **kwargs: SimpleNamespace(pid=42, returncode=2, poll=lambda: 2))

    assert acp_main.main(["--workspace-root", str(tmp_path), "--plan12-test-profile", "qualification"]) == 2

    assert started == [("redis",)]
    err = capsys.readouterr().err
    assert "TEST_PROFILE_GATEWAY_NOT_STARTED" in err and "GATEWAY_CHILD_EXITED_EARLY" not in err
