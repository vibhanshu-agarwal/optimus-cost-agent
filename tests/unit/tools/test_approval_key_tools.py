"""#714: evidence tools open the approvals service on the per-user lock root and never create the signing key.

Fake keyring only: each tool starts with an empty fake backend, is refused typed, and leaves it empty. The lock root each
tool opens the store on is recorded, so a workspace runtime root would show.
"""

from __future__ import annotations

import ast
import importlib
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from optimus.acp import launch_approvals
from tests.unit.acp.test_launch_approvals import FakeKeyring

_REPO = Path(__file__).resolve().parents[3]


@pytest.fixture
def opened(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    """The runtime root of every existing-only open; any ordinary (key-creating) open fails the test."""
    roots: list[Path] = []
    real = launch_approvals.KeyringApprovalStore.open_existing.__func__  # type: ignore[attr-defined]

    def open_existing(cls, *, keyring_backend, runtime_root):
        roots.append(runtime_root)
        return real(cls, keyring_backend=keyring_backend, runtime_root=runtime_root)

    monkeypatch.setattr(launch_approvals.KeyringApprovalStore, "open_existing", classmethod(open_existing))
    return roots


def _per_user(monkeypatch: pytest.MonkeyPatch, module: object, tmp_path: Path) -> Path:
    root = tmp_path / "per-user-approvals"
    roots = SimpleNamespace(approval_runtime_root=root)
    import optimus.acp.trusted_paths as trusted_paths

    monkeypatch.setattr(trusted_paths, "resolve_trusted_operator_roots", lambda **_k: roots)
    if hasattr(module, "resolve_trusted_operator_roots"):
        monkeypatch.setattr(module, "resolve_trusted_operator_roots", lambda **_k: roots)
    return root


def test_t1_custody_projection_never_creates_the_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, opened) -> None:
    runner = importlib.import_module("tools.run_plan117_custody_feasibility")
    root = _per_user(monkeypatch, runner, tmp_path)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    fake = FakeKeyring()
    with pytest.raises(runner.CustodyRunnerError) as refused:
        runner.read_durable_approval_projection(workspace_root=workspace, keyring_backend=fake)
    assert refused.value.reason_code == "durable_approval_missing"
    assert fake._store == {}
    assert opened == [root]


def test_t2_redaction_authorization_never_creates_the_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, opened) -> None:
    from tools.evidence_gather_support import redaction as redaction_mod
    from tools.evidence_gather_support.common import HostError

    root = _per_user(monkeypatch, redaction_mod, tmp_path)
    workspace = (tmp_path / "workspace").resolve()
    workspace.mkdir()
    fake = FakeKeyring()
    env = {"OPTIMUS_GATEWAY_URL": "http://127.0.0.1:8765", "OPTIMUS_REDIS_URL": "redis://127.0.0.1:6379/0"}
    with pytest.raises(HostError) as refused:
        redaction_mod.authorize_redaction_launch(workspace_root=workspace, environ=env, keyring_backend=fake)
    assert refused.value.code == "REDACTION_AUTHORIZATION_NO_DURABLE_APPROVAL"
    assert fake._store == {}
    assert opened == [root]


def test_t3_capture_authorization_never_creates_the_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, opened) -> None:
    tool = importlib.import_module("tools.run_plan996_acpx_security_evidence")
    root = _per_user(monkeypatch, tool, tmp_path)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    fake = FakeKeyring()
    with pytest.raises(tool.LaunchGateError) as refused:
        tool.authorize_capture(
            workspace=workspace,
            environment={"OPTIMUS_GATEWAY_URL": "http://127.0.0.1:8765"},
            keyring_backend=fake,
            launch_session_id="sess_" + "a" * 24,
        )
    assert refused.value.code == "NO_APPROVAL"
    assert fake._store == {}
    assert opened == [root]


def test_t3_manifest_signing_reads_the_key_and_opens_no_store() -> None:
    """The evidence manifest is signed with read_manifest_hmac_key (refuses, never creates: tests/unit/acp/
    test_hmac_key_repair.py); the only store this tool builds is authorize_capture's existing-only one."""
    tree = ast.parse((_REPO / "tools" / "run_plan996_acpx_security_evidence.py").read_text(encoding="utf-8"))
    builders = []
    for function in (node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)):
        for call in (node for node in ast.walk(function) if isinstance(node, ast.Call)):
            target = call.func
            if isinstance(target, ast.Name) and target.id == "KeyringApprovalStore":
                builders.append(function.name)
            if isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name) and target.value.id == "KeyringApprovalStore":
                builders.append(f"{function.name}.{target.attr}")
    assert builders == ["authorize_capture.open_existing"]


def test_t5_live_redaction_gate_never_creates_the_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, opened) -> None:
    tool = importlib.import_module("tools.run_redaction_gate_live_evidence")
    root = _per_user(monkeypatch, tool, tmp_path)
    fake = FakeKeyring()
    monkeypatch.setattr(tool, "keyring", fake)
    monkeypatch.setattr(tool.shutil, "which", lambda name: str(tmp_path / name))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    with pytest.raises(launch_approvals.ApprovalError) as refused:
        tool._drive_acpx_into_gate(acpx_path="acpx", workspace=workspace, roots=SimpleNamespace(), runtime=SimpleNamespace())
    assert refused.value.code == "HMAC_KEY_MISSING"
    assert fake._store == {}
    assert opened == [root]
    assert "keyring" in sys.modules  # the fake replaced only the tool's own reference


def test_t1_an_empty_injected_key_creates_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, opened) -> None:
    runner = importlib.import_module("tools.run_plan117_custody_feasibility")
    root = _per_user(monkeypatch, runner, tmp_path)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    fake = FakeKeyring()
    with pytest.raises(runner.CustodyRunnerError) as refused:
        runner.read_durable_approval_projection(workspace_root=workspace, keyring_backend=fake, hmac_key=b"")
    assert refused.value.reason_code == "durable_approval_missing"
    assert fake._store == {}
    assert opened == [root]


def _held(keyring: FakeKeyring, root: Path):
    launch_approvals.KeyringApprovalStore(keyring_backend=keyring, runtime_root=root)  # the key exists
    return launch_approvals.KeyringApprovalStore(keyring_backend=keyring, runtime_root=root)._service_lock()


def test_t1_waits_on_the_shared_approvals_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runner = importlib.import_module("tools.run_plan117_custody_feasibility")
    root = _per_user(monkeypatch, runner, tmp_path)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    fake = FakeKeyring()
    with _held(fake, root), pytest.raises(runner.CustodyRunnerError) as refused:
        runner.read_durable_approval_projection(workspace_root=workspace, keyring_backend=fake)
    assert refused.value.reason_code == "approval_store_lock_contention"


def test_t2_waits_on_the_shared_approvals_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tools.evidence_gather_support import redaction as redaction_mod
    from tools.evidence_gather_support.common import HostError

    root = _per_user(monkeypatch, redaction_mod, tmp_path)
    workspace = (tmp_path / "workspace").resolve()
    workspace.mkdir()
    fake = FakeKeyring()
    env = {"OPTIMUS_GATEWAY_URL": "http://127.0.0.1:8765", "OPTIMUS_REDIS_URL": "redis://127.0.0.1:6379/0"}
    with _held(fake, root), pytest.raises(HostError) as refused:
        redaction_mod.authorize_redaction_launch(workspace_root=workspace, environ=env, keyring_backend=fake)
    assert refused.value.code == "redaction_approval_store_lock_contention"


def test_t2_a_key_gone_before_the_locked_reread_is_still_no_approval(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Codex code round 2, item 6: the key present at open but gone at the locked reread maps like a missing key."""
    from tools.evidence_gather_support import redaction as redaction_mod
    from tools.evidence_gather_support.common import HostError

    _per_user(monkeypatch, redaction_mod, tmp_path)
    workspace = (tmp_path / "workspace").resolve()
    workspace.mkdir()

    class _Vanishing(FakeKeyring):
        reads = 0

        def get_password(self, service: str, key: str) -> str | None:
            if key == "hmac_integrity_key":
                self.reads += 1
                if self.reads > 1:  # present at open, gone at the locked reread
                    return None
            return super().get_password(service, key)

    fake = _Vanishing()
    launch_approvals.KeyringApprovalStore(keyring_backend=FakeKeyring(), runtime_root=tmp_path)  # no effect on `fake`
    import base64

    fake.set_password("optimus-cost-agent-approvals", "hmac_integrity_key", base64.urlsafe_b64encode(bytes(32)).decode())
    env = {"OPTIMUS_GATEWAY_URL": "http://127.0.0.1:8765", "OPTIMUS_REDIS_URL": "redis://127.0.0.1:6379/0"}
    with pytest.raises(HostError) as refused:
        redaction_mod.authorize_redaction_launch(workspace_root=workspace, environ=env, keyring_backend=fake)
    assert refused.value.code == "REDACTION_AUTHORIZATION_NO_DURABLE_APPROVAL"
