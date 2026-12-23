"""#465 through the real entrypoints: what a refused launch runs, and that both sides compose one identity."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from optimus.acp import __main__ as acp_main
from optimus.acp import launch_approval_cli, local_infra
from optimus.acp.gateway_refusal import GatewayRefusalServer
from optimus.acp.launch_gate import require_gateway_tool_urls
from optimus.acp.launch_policy import LAUNCH_VARIABLE_POLICIES
from optimus.acp.local_gateway_secrets import CredentialLayer, CredentialProvenance, ProviderCredentialResolution, ProviderSecrets
from optimus.acp.local_infra import LocalInfrastructureError
from optimus.acp.trusted_paths import TrustedOperatorRoots
from optimus.config.gateway import GATEWAY_IDENTITY_ENVIRON, OptimusGatewaySettings
from optimus_gateway import __main__ as gateway_main
from optimus_model_policy.binding import (
    APPROVAL_LITERAL_NAME,
    AUTO_COMPOSITION,
    COMPOSITION_LITERAL_NAME,
    auto_approval_literal,
    trusted_approval_literal,
)
from optimus_security import gateway_identity as gi
from tests.unit.acp.conftest import FakeKeyring, authorize_workspace_for_test

_REFUSAL = LocalInfrastructureError(code="GATEWAY_CONFIGURATION_MISMATCH", user_message="the stated reason")
_ENV = {
    "OPTIMUS_GATEWAY_URL": "http://127.0.0.1:8765",
    "OPTIMUS_API_KEY": "test-key",  # pragma: allowlist secret - synthetic test fixture
    "OPTIMUS_REDIS_URL": "redis://127.0.0.1:6379/0",
    # Named here because the environment outranks the keyring: without them, a developer machine's real credentials decide.
    "OPTIMUS_LOCAL_GATEWAY_PROVIDER": "openrouter",
    "OPTIMUS_LOCAL_GATEWAY_PROVIDER_API_KEY": "sk-or-test-key",  # pragma: allowlist secret - synthetic test fixture
    "OPTIMUS_LOCAL_GATEWAY_SHARED_SECRET": "shared-secret-value",  # pragma: allowlist secret - synthetic test fixture
}


@pytest.fixture
def launch(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, list[Any]]:
    """An authorized launch whose services are recorded. The Gateway step is the test's to set."""
    keyring = FakeKeyring()
    authorize_workspace_for_test(env=_ENV, workspace_root=tmp_path, fake_keyring=keyring)
    monkeypatch.setattr(acp_main, "keyring", keyring)
    for name, value in _ENV.items():
        monkeypatch.setenv(name, value)
    seen: dict[str, list[Any]] = {"served": [], "built": [], "preflight": [], "delivery": []}

    async def serving(server: Any, **_kwargs: Any) -> int:
        seen["served"].append(server)
        return 0

    class Delivery:
        def __init__(self, *_a: object, **_k: object) -> None:
            pass

        def start(self) -> None:
            seen["delivery"].append("start")

        def negotiate(self) -> None:
            pass

        def stop(self) -> None:
            pass

    monkeypatch.setattr(acp_main, "_run_serving_process", serving)
    monkeypatch.setattr(acp_main, "ensure_local_redis", lambda *_a, **_k: None)
    monkeypatch.setattr(acp_main, "confirm_local_redis", lambda *_a, **_k: None)
    monkeypatch.setattr(acp_main, "build_configured_server", lambda **kwargs: seen["built"].append(kwargs) or object())
    monkeypatch.setattr(acp_main, "run_preflight", lambda *_a, **_k: seen["preflight"].append(True))
    monkeypatch.setattr("optimus.usage.capture_delivery.CaptureDelivery", Delivery)
    return seen


def _refuse(**_kwargs: object) -> None:
    raise _REFUSAL


def _refuse_running(*_a: object, **_k: object) -> None:
    raise _REFUSAL


def test_a_refused_launch_serves_only_the_diagnostic_host(launch, monkeypatch, tmp_path, capsys) -> None:
    monkeypatch.setattr(acp_main, "ensure_local_gateway", _refuse)
    assert acp_main.main(["--workspace-root", str(tmp_path)]) == 0
    [server] = launch["served"]
    assert isinstance(server, GatewayRefusalServer)
    assert launch["built"] == [] and launch["preflight"] == [] and launch["delivery"] == []
    assert "GATEWAY_CONFIGURATION_MISMATCH: the stated reason" in capsys.readouterr().err


def test_a_launch_that_starts_nothing_is_refused_the_same_way(launch, monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(acp_main, "confirm_running_gateway", _refuse_running)
    assert acp_main.main(["--no-auto-start", "--workspace-root", str(tmp_path)]) == 0
    assert isinstance(launch["served"][0], GatewayRefusalServer)
    assert launch["built"] == [] and launch["delivery"] == []


@pytest.mark.parametrize("flags", [["--check-config", "--strict"], ["--check-config", "--strict", "--no-auto-start"]])
def test_strict_check_config_refuses_with_the_reason_before_its_model_probe(launch, monkeypatch, tmp_path, capsys, flags) -> None:
    monkeypatch.setattr(acp_main, "ensure_local_gateway", _refuse)
    monkeypatch.setattr(acp_main, "confirm_running_gateway", _refuse_running)
    assert acp_main.main([*flags, "--workspace-root", str(tmp_path)]) == 2
    assert launch["preflight"] == [] and launch["served"] == []
    assert "the stated reason" in capsys.readouterr().err


def test_a_local_service_that_does_not_prove_itself_is_refused_in_the_panel(launch, monkeypatch, tmp_path, capsys) -> None:
    """#480/#481: a Redis or Phoenix refusal reaches the person in the editor the way a Gateway refusal does."""
    started: list[object] = []
    refusal = LocalInfrastructureError(code="REDIS_IDENTITY_UNCONFIRMED", user_message="the listener's reason")
    monkeypatch.setattr(acp_main, "ensure_local_redis", lambda *_a, **_k: (_ for _ in ()).throw(refusal))
    monkeypatch.setattr(acp_main, "ensure_local_gateway", lambda **kwargs: started.append(kwargs))
    assert acp_main.main(["--workspace-root", str(tmp_path)]) == 0
    assert isinstance(launch["served"][0], GatewayRefusalServer)
    assert started == [] and launch["built"] == [] and launch["delivery"] == []
    assert acp_main.main(["--check-config", "--workspace-root", str(tmp_path)]) == 2
    assert "REDIS_IDENTITY_UNCONFIRMED: the listener's reason" in capsys.readouterr().err


@pytest.mark.parametrize("flags", [[], ["--check-config"], ["--check-config", "--strict"]], ids=["serve", "check", "strict"])
def test_a_launch_that_starts_nothing_confirms_its_redis_first(launch, monkeypatch, tmp_path, capsys, flags) -> None:
    """Codex #480 review item 3: `--no-auto-start` reuses whatever Redis listens, so it must prove itself the same way."""
    refusal = LocalInfrastructureError(code="REDIS_IDENTITY_UNCONFIRMED", user_message="the listener's reason")
    confirmed: list[str] = []

    def refuse(url: str) -> None:
        confirmed.append(url)
        raise refusal

    monkeypatch.setattr(acp_main, "confirm_local_redis", refuse)
    monkeypatch.setattr(acp_main, "confirm_running_gateway", lambda *_a, **_k: confirmed.append("gateway"))
    code = acp_main.main([*flags, "--no-auto-start", "--workspace-root", str(tmp_path)])
    assert confirmed == [_ENV["OPTIMUS_REDIS_URL"]] and launch["preflight"] == [] and launch["built"] == []
    if flags:
        assert code == 2 and launch["served"] == []
        assert "REDIS_IDENTITY_UNCONFIRMED: the listener's reason" in capsys.readouterr().err
    else:
        assert code == 0 and isinstance(launch["served"][0], GatewayRefusalServer)


@pytest.mark.parametrize("flags", [[], ["--check-config", "--strict"]], ids=["serve", "strict-check"])
def test_a_refusal_keeps_waiting_on_a_gateway_child_whose_stop_failed(launch, monkeypatch, tmp_path, capsys, flags) -> None:
    """#692: a refusal that retains its own child (the stop failed and it still runs) is shown, and the launch then
    waits for that child as the success path does, rather than returning while it runs on."""
    events: list[str] = []

    class StuckChild:
        """A fake child that is still running for its first two polls; nothing is terminated or killed."""

        polls = 0

        def poll(self) -> int | None:
            StuckChild.polls += 1
            if StuckChild.polls > 2:
                events.append("exited")
                return 0
            return None

    refusal = LocalInfrastructureError(code="GATEWAY_IDENTITY_UNCONFIRMED", user_message="the child's reason")
    refusal.__dict__["_optimus_pending_gateway"] = local_infra.LocalGatewayProcess(process=StuckChild(), log_path=None)

    def refuse(**_kwargs: object) -> None:
        raise refusal

    async def serving(server: Any, **_kwargs: Any) -> int:
        events.append("served")
        return 0

    monkeypatch.setattr(acp_main, "ensure_local_gateway", refuse)
    monkeypatch.setattr(acp_main, "_run_serving_process", serving)
    assert acp_main.main([*flags, "--workspace-root", str(tmp_path)]) == (2 if flags else 0)
    assert events == (["exited"] if flags else ["served", "exited"])
    assert "GATEWAY_IDENTITY_UNCONFIRMED: the child's reason" in capsys.readouterr().err


def test_check_config_waits_on_the_retained_child_when_its_refusal_cannot_be_written(launch, monkeypatch, tmp_path) -> None:
    """Codex #692 review 1: a stderr that is gone must not skip the wait on a child whose stop failed."""
    polls: list[int] = []

    class StuckChild:
        def poll(self) -> int | None:
            polls.append(1)
            return 0 if len(polls) > 2 else None

    refusal = LocalInfrastructureError(code="GATEWAY_IDENTITY_UNCONFIRMED", user_message="the child's reason")
    refusal.__dict__["_optimus_pending_gateway"] = local_infra.LocalGatewayProcess(process=StuckChild(), log_path=None)

    def refuse(**_kwargs: object) -> None:
        raise refusal

    def print_to_a_closed_pipe(*args: object, **kwargs: Any) -> None:
        if args and "GATEWAY_IDENTITY_UNCONFIRMED" in str(args[0]):
            raise BrokenPipeError
        print(*args, **kwargs)

    monkeypatch.setattr(acp_main, "ensure_local_gateway", refuse)
    monkeypatch.setattr(acp_main, "print", print_to_a_closed_pipe, raising=False)
    with pytest.raises(BrokenPipeError):
        acp_main.main(["--check-config", "--strict", "--workspace-root", str(tmp_path)])
    assert len(polls) == 3  # polled until the child exited


def test_plain_check_config_makes_no_request_so_it_needs_no_confirmation(launch, monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(acp_main, "ensure_local_gateway", _refuse)
    monkeypatch.setattr(acp_main, "confirm_running_gateway", _refuse_running)
    assert acp_main.main(["--check-config", "--workspace-root", str(tmp_path)]) == 0


def test_a_confirmed_launch_binds_every_request_to_what_it_compared(launch, monkeypatch, tmp_path) -> None:
    compared: list[object] = []
    monkeypatch.setattr(acp_main, "ensure_local_gateway", lambda **kwargs: compared.append(kwargs["expected_identity"]))
    acp_main.main(["--workspace-root", str(tmp_path)])
    environ = launch["built"][0]["environ"]
    identity = compared[0]
    assert isinstance(identity, gi.GatewayIdentity)
    assert environ[GATEWAY_IDENTITY_ENVIRON] == identity.digest
    assert OptimusGatewaySettings.from_env(environ).auth_headers()[gi.HEADER] == identity.digest
    assert launch["delivery"] == ["start"]
    assert "borrowed_gateway_check" not in launch["built"][0]


@pytest.mark.parametrize("flags", [[], ["--no-auto-start"]], ids=["auto-start", "no-auto-start"])
def test_only_verified_gateway_reuse_wires_a_fresh_prompt_check(launch, monkeypatch, tmp_path, flags) -> None:
    calls = []
    refusals = []
    reachable = True

    def verify(url, *, api_key, hmac_key, expected, log):
        calls.append((url, expected.digest))
        if not reachable:
            raise LocalInfrastructureError(code="GATEWAY_IDENTITY_UNCONFIRMED", user_message="listener lost")

    monkeypatch.setattr(local_infra, "_tcp_reachable", lambda *_args: True)
    monkeypatch.setattr(local_infra, "verify_local_gateway", verify)
    monkeypatch.setattr(acp_main, "record_gateway_refusal", lambda root, **kwargs: refusals.append((root, kwargs)))
    assert acp_main.main([*flags, "--workspace-root", str(tmp_path)]) == 0
    [built] = launch["built"]
    check = built.get("borrowed_gateway_check")
    assert check is not None
    [startup_call] = calls
    assert startup_call[1] == built["environ"][GATEWAY_IDENTITY_ENVIRON]

    reachable = False
    with pytest.raises(LocalInfrastructureError, match="listener lost"):
        check()
    reachable = True
    assert check() is True
    assert calls == [startup_call] * 3
    [(_runtime_root, fields)] = refusals
    assert fields == {"code": "GATEWAY_IDENTITY_UNCONFIRMED", "reason": "listener lost"}


def test_settings_with_no_expectation_send_no_binding() -> None:
    settings = OptimusGatewaySettings.from_env({"OPTIMUS_API_KEY": "k"})  # pragma: allowlist secret - synthetic test fixture
    assert gi.HEADER not in settings.auth_headers()


def test_the_binding_is_never_taken_from_the_environment() -> None:
    policy = LAUNCH_VARIABLE_POLICIES[GATEWAY_IDENTITY_ENVIRON]
    assert policy.approval == "reject_inherited"


# --- One identity, composed on each side from its own inputs ----------------------------------------------------------


_KEY = b"test-gateway-attach-wiring-key!!"
_SECRET = "shared-secret-value"  # pragma: allowlist secret - synthetic test fixture
_API_KEY = "sk-or-test-key"  # pragma: allowlist secret - synthetic test fixture
_BASE_URL = "http://127.0.0.1:9/stub/v1"


class _Keyring:
    def get_password(self, _service: str, key: str) -> str | None:
        return base64.urlsafe_b64encode(_KEY).decode("ascii") if key == "hmac_integrity_key" else None


class _Server:
    server_address = ("127.0.0.1", 8765)

    def serve_forever(self) -> None:
        raise KeyboardInterrupt

    def shutdown(self) -> None:
        return None


def _credentials() -> ProviderCredentialResolution:
    provenance = CredentialProvenance(CredentialLayer.ENVIRONMENT, "test")
    return ProviderCredentialResolution(
        secrets=ProviderSecrets(provider="openrouter", model_provider_api_key=_API_KEY, base_url=_BASE_URL),
        provider_provenance=provenance,
        api_key_provenance=provenance,
        base_url_provenance=provenance,
    )


def _served_by_real_gateway(monkeypatch: pytest.MonkeyPatch, argv: list[str], env: dict[str, str], keyring: Any) -> gi.ServedIdentity:
    """Run the real Gateway entrypoint on the exact arguments and environment a parent gave its child."""
    assert argv[:2] == ["-m", "optimus_gateway"]
    for name in ("OPTIMUS_LOCAL_GATEWAY_BIND_HOST", "OPTIMUS_LOCAL_GATEWAY_PORT", "OPTIMUS_LOCAL_GATEWAY_BASE_URL", *gi.TOOL_POLICY_NAMES):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(gateway_main, "_keyring_module", keyring)
    configs: list[Any] = []

    def serving(*, config: Any) -> _Server:
        configs.append(config)
        return _Server()

    monkeypatch.setattr(gateway_main, "serve_gateway", serving)
    assert gateway_main.main(argv[2:]) == 0
    return configs[0].local_identity


@pytest.mark.parametrize("auto", [False, True])
def test_what_a_launch_expects_is_what_the_gateway_it_starts_serves(monkeypatch, tmp_path, auto: bool) -> None:
    """The child's real arguments and environment, into the real Gateway entrypoint. A drift here would refuse every launch's
    own Gateway, and is invisible to a test that builds either side by hand."""
    (tmp_path / ".env.gateway").write_text("OPTIMUS_GATEWAY_TOOL_ALLOWED_DOMAINS=example.com\nTAVILY_API_KEY=tvly\n", encoding="utf-8")
    inherited = {"OPTIMUS_GATEWAY_TOOL_MAX_CALLS_PER_TOOL": "2"}
    launch_inputs: dict[str, Any] = {
        "gateway_url": "http://127.0.0.1:8765",
        "provider_credentials": _credentials(),
        "shared_secret": _SECRET,
        "manifest_hmac_key": _KEY,
        "system_env": inherited,
        "config_root": tmp_path,
        "tool_environ": require_gateway_tool_urls(tmp_path, inherited),  # what the launch gate hands on (#680)
        "model_registry": auto_approval_literal() if auto else trusted_approval_literal(),
        "auto_composition": auto,
        "usage_accounting": True,
        "approved_accounting_config": None,
    }
    expected = local_infra.expected_gateway_identity(**launch_inputs)
    assert expected is not None

    spawned: dict[str, Any] = {}

    class Child:
        pid = 1
        returncode = None

        def poll(self) -> None:
            return None

    def popen(args: list[str], **kwargs: Any) -> Child:
        spawned.update(argv=args[1:], env=kwargs["env"])
        return Child()

    calls = {"n": 0}

    def reachable(*_a: object, **_k: object) -> bool:
        calls["n"] += 1
        return calls["n"] > 1

    monkeypatch.setattr(local_infra.subprocess, "Popen", popen)
    monkeypatch.setattr(local_infra, "_tcp_reachable", reachable)
    monkeypatch.setattr(local_infra, "verify_local_gateway", lambda *_a, **_k: None)
    local_infra.ensure_local_gateway(
        **launch_inputs,
        workspace_digest="a" * 64,
        security_snapshot_digest="b" * 64,
        policy_version="P9.99-v1",
        runtime_root=tmp_path / "runtime",
        expected_identity=expected,
    )

    served = _served_by_real_gateway(monkeypatch, spawned["argv"], spawned["env"], _Keyring())
    assert served.identity == expected
    nonce = gi.new_nonce()
    assert gi.read_reply(json.loads(json.dumps(served.reply(nonce))), nonce=nonce, hmac_key=_KEY) == expected


@pytest.mark.parametrize("auto", [False, True])
def test_an_agent_under_the_same_approval_can_reuse_what_run_gateway_starts(monkeypatch, tmp_path, auto: bool) -> None:
    """The documented persistent-Gateway flow. A tool setting from the shell, not the file, was the difference Codex found."""
    # run-gateway reads the workspace's file and an agent its operator config root's; they must say the same.
    workspace, config = tmp_path / "workspace", tmp_path / "config"
    for root in (workspace, config):
        root.mkdir()
        (root / ".env.gateway").write_text(
            f"OPTIMUS_LOCAL_GATEWAY_PROVIDER=openrouter\nOPTIMUS_LOCAL_GATEWAY_PROVIDER_API_KEY={_API_KEY}\n"
            f"OPTIMUS_LOCAL_GATEWAY_SHARED_SECRET={_SECRET}\nOPTIMUS_LOCAL_GATEWAY_BASE_URL={_BASE_URL}\n"
            "OPTIMUS_GATEWAY_TOOL_ALLOWED_DOMAINS=example.com\n",
            encoding="utf-8",
        )
        (root / ".env.gateway").chmod(0o600)  # the launch gate refuses anything wider on POSIX
    monkeypatch.setenv("OPTIMUS_GATEWAY_TOOL_MAX_CALLS_PER_TOOL", "2")
    registry = auto_approval_literal() if auto else trusted_approval_literal()
    approved = SimpleNamespace(
        security_literals={
            APPROVAL_LITERAL_NAME: registry,
            **({COMPOSITION_LITERAL_NAME: AUTO_COMPOSITION} if auto else {}),
        }
    )
    monkeypatch.setattr(launch_approval_cli.KeyringApprovalStore, "read_durable", lambda self, digest: approved)
    keyring = FakeKeyring()
    roots = TrustedOperatorRoots(default_config_root=config, approval_runtime_root=tmp_path / "runtime")
    spawned: dict[str, Any] = {}

    def run(args: list[str], **kwargs: Any) -> SimpleNamespace:
        spawned.update(argv=args[1:], env=kwargs["env"])
        return SimpleNamespace(returncode=0, stdout="")

    monkeypatch.setattr(launch_approval_cli.subprocess, "run", run)
    monkeypatch.setattr(launch_approval_cli, "_require_tty", lambda: None)
    assert (
        launch_approval_cli._cmd_run_gateway(
            workspace, bind_host="127.0.0.1", bind_port=8765, trusted_roots=roots, credential_keyring_backend=keyring, auto=auto
        )
        == 0
    )

    key = launch_approval_cli.KeyringApprovalStore(keyring_backend=keyring, runtime_root=roots.approval_runtime_root).hmac_key
    expected = local_infra.expected_gateway_identity(
        gateway_url="http://127.0.0.1:8765",
        provider_credentials=_credentials(),
        shared_secret=_SECRET,
        manifest_hmac_key=key,
        tool_environ=require_gateway_tool_urls(config, {"OPTIMUS_GATEWAY_TOOL_MAX_CALLS_PER_TOOL": "2"}),
        config_root=config,
        model_registry=registry,
        auto_composition=auto,
        usage_accounting=True,
        approved_accounting_config=None,
    )
    assert expected is not None
    assert _served_by_real_gateway(monkeypatch, spawned["argv"], spawned["env"], keyring).identity == expected


@pytest.mark.parametrize("flags", [[], ["--check-config", "--strict"]], ids=["panel", "strict"])
def test_an_early_owned_gateway_exit_explains_the_failure_without_running_a_normal_host(launch, monkeypatch, tmp_path, capsys, flags):
    marker = b"private-child-output"
    spawned = []

    def spawn(*args, stdout, **kwargs):
        stdout.write(marker)
        stdout.flush()
        spawned.append(1)
        return SimpleNamespace(pid=42, returncode=2, poll=lambda: 2)

    monkeypatch.setattr(local_infra.subprocess, "Popen", spawn)
    monkeypatch.setattr(local_infra, "_tcp_reachable", lambda *args: False)

    assert acp_main.main([*flags, "--workspace-root", str(tmp_path)]) == (2 if flags else 0)

    assert spawned == [1]
    assert launch["built"] == [] and launch["preflight"] == [] and launch["delivery"] == []
    err = capsys.readouterr().err
    assert "GATEWAY_CHILD_EXITED_EARLY" in err and ".optimus/local-gateway.log" in err
    assert marker.decode() not in err
    assert marker in (tmp_path / ".optimus" / "local-gateway.log").read_bytes()
    if flags:
        assert launch["served"] == []
        return

    [server] = launch["served"]
    assert isinstance(server, GatewayRefusalServer)
    [initialized] = server._answer({"id": 1, "method": "initialize"})
    assert initialized["result"]["protocolVersion"] == 1
    [session] = server._answer({"id": 2, "method": "session/new"})
    session_id = session["result"]["sessionId"]
    for prompt_id in (3, 4):
        [update, result] = server._answer({"id": prompt_id, "method": "session/prompt", "params": {"sessionId": session_id}})
        text = update["params"]["update"]["content"]["text"]
        assert "GATEWAY_CHILD_EXITED_EARLY" in text and ".optimus/local-gateway.log" in text and "restart" in text
        assert marker.decode() not in text
        assert result["result"] == {"stopReason": "end_turn"}


@pytest.mark.parametrize("compatible", [True, False])
def test_an_early_owned_gateway_exit_still_authenticates_a_concurrent_listener(launch, monkeypatch, tmp_path, capsys, compatible):
    spawned = []
    verified = []

    def spawn(*args, **kwargs):
        spawned.append(1)
        return SimpleNamespace(pid=42, returncode=2, poll=lambda: 2)

    def verify(*args, expected, **kwargs):
        verified.append(expected)
        if not compatible:
            raise _REFUSAL

    monkeypatch.setattr(local_infra.subprocess, "Popen", spawn)
    monkeypatch.setattr(local_infra, "_tcp_reachable", lambda *args: bool(spawned))
    monkeypatch.setattr(local_infra, "verify_local_gateway", verify)

    assert acp_main.main(["--workspace-root", str(tmp_path)]) == 0

    assert spawned == [1] and len(verified) == 1 and isinstance(verified[0], gi.GatewayIdentity)
    err = capsys.readouterr().err
    assert "GATEWAY_CHILD_EXITED_EARLY" not in err
    if compatible:
        [built] = launch["built"]
        assert built["borrowed_gateway_check"]() is True
        assert launch["delivery"] == ["start"]
    else:
        [server] = launch["served"]
        assert isinstance(server, GatewayRefusalServer)
        assert launch["built"] == [] and launch["delivery"] == []
        assert _REFUSAL.code in err and _REFUSAL.user_message in err
