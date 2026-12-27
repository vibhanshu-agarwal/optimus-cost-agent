"""Plan 12.15 Task 2: the staged budget candidate moves the shipped and Auto hashes, so an approval of the pre-candidate
registry no longer authorizes anything, and a fresh approval of the staged registry binds it.

The pre-candidate registry is the packaged defaults with the one staged line removed (the rollback); each path is
checked with that stale approval first and a fresh one second: the launch gate's durable approval, ``optimus-trust
run-gateway`` (ordinary and Auto) and the Gateway's startup manifest (ordinary and Auto).
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from optimus.acp.launch_gate import LaunchGateError, authorize_launch
from optimus_gateway import __main__ as gateway_main
from optimus_model_policy import binding as binding_module
from optimus_model_policy.binding import (
    APPROVAL_LITERAL_NAME,
    AUTO_COMPOSITION,
    AUTO_OVERLAY_FILENAME,
    COMPOSITION_LITERAL_NAME,
    approval_literal,
    packaged_defaults,
    use_operator_override,
)
from optimus_model_policy.registry import load_registry
from tests.unit.acp.conftest import FakeKeyring, authorize_workspace_for_test
from tests.unit.acp.test_launch_gate_model_registry import _ENV, _candidate
from tests.unit.acp.test_operator_registry_override import _run_gateway
from tests.unit.optimus_gateway.test_main_model_registry import _manifest, started  # noqa: F401 - fixture

STAGED = '    context_budget: {input_target_usd: "0.012288", extra_signature_tokens: 8192}\n'


def _pre_candidate(tmp_path: Path) -> Path:
    text = packaged_defaults().read_text(encoding="utf-8")
    assert text.count(STAGED) == 1, "the candidate is staged on the shipped entry"
    path = tmp_path / "pre-candidate-defaults.yaml"
    path.write_text(text.replace(STAGED, ""), encoding="utf-8")
    return path


def _literals(defaults: Path, *, auto: bool) -> str:
    layers = (packaged_defaults().with_name(AUTO_OVERLAY_FILENAME),) if auto else ()
    return approval_literal(load_registry(defaults, *layers))


def test_a_pre_candidate_approval_is_refused_and_a_fresh_one_binds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    keyring, staged, pre = FakeKeyring(), packaged_defaults(), _pre_candidate(tmp_path)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setattr(binding_module, "packaged_defaults", lambda: pre)
    authorize_workspace_for_test(env=_ENV, workspace_root=workspace, fake_keyring=keyring)
    old, store = _candidate(workspace, keyring)
    assert authorize_launch(candidate=old, store=store, launch_session_id="s1").approval_mode == "durable"

    monkeypatch.setattr(binding_module, "packaged_defaults", lambda: staged)
    fresh, store = _candidate(workspace, keyring)
    assert old.security_literals[APPROVAL_LITERAL_NAME] == _literals(pre, auto=False)
    assert fresh.security_literals[APPROVAL_LITERAL_NAME] == _literals(staged, auto=False) != _literals(pre, auto=False)
    with pytest.raises(LaunchGateError) as caught:
        authorize_launch(candidate=fresh, store=store, launch_session_id="s2")
    assert caught.value.code == "SNAPSHOT_MISMATCH"

    authorize_workspace_for_test(env=_ENV, workspace_root=workspace, fake_keyring=keyring)  # the fresh approval
    fresh, store = _candidate(workspace, keyring)
    assert authorize_launch(candidate=fresh, store=store, launch_session_id="s3").approval_mode == "durable"


@pytest.mark.parametrize("auto", [False, True], ids=["ordinary", "auto"])
def test_run_gateway_refuses_a_pre_candidate_registry_approval_and_signs_a_fresh_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, auto: bool
) -> None:
    use_operator_override(None)
    stale, fresh = _literals(_pre_candidate(tmp_path), auto=auto), _literals(packaged_defaults(), auto=auto)
    assert stale != fresh
    composition = {COMPOSITION_LITERAL_NAME: AUTO_COMPOSITION} if auto else {}

    code, spawned, err = _run_gateway(
        tmp_path, monkeypatch, approval=SimpleNamespace(security_literals={APPROVAL_LITERAL_NAME: stale, **composition}), auto=auto
    )
    assert (code, spawned) == (2, []) and "MODEL_REGISTRY_NOT_APPROVED" in err

    code, spawned, _ = _run_gateway(
        tmp_path, monkeypatch, approval=SimpleNamespace(security_literals={APPROVAL_LITERAL_NAME: fresh, **composition}), auto=auto
    )
    assert code == 0 and len(spawned) == 1


@pytest.mark.parametrize("auto", [False, True], ids=["ordinary", "auto"])
def test_the_gateway_refuses_a_pre_candidate_manifest_and_serves_a_fresh_one(tmp_path: Path, started: list, auto: bool) -> None:  # noqa: F811
    use_operator_override(None)
    stale, fresh = _literals(_pre_candidate(tmp_path), auto=auto), _literals(packaged_defaults(), auto=auto)
    argv = ["--bind-host", "127.0.0.1", "--port", "8765", *(["--auto-composition"] if auto else [])]

    assert gateway_main.main([*argv, "--manifest", _manifest(stale)]) == 2
    assert started == []
    assert gateway_main.main([*argv, "--manifest", _manifest(fresh)]) == 0
    assert approval_literal(started[0].model_policy.snapshot) == fresh
