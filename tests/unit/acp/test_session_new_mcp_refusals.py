"""#728: session/new names the cause of a refused client-MCP setup, with one fixed next step and no stored value.

The production wiring (build_client_mcp_runtime) on a fake keyring and a temporary approvals folder: the approvals lock,
the signing key, the trust store and the disposition are the real ones.
"""

from __future__ import annotations

import json
import logging
import sys
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import create_autospec

import pytest

from optimus.acp import bootstrap, launch_approval_cli, launch_approvals, trusted_paths
from optimus.acp.launch_approvals import KeyringApprovalStore
from optimus.acp.spec import AcpDuplexAdapter, AcpOutboundChannel, InMemoryAcpSpecSessionStore
from optimus.mcp.client_trust import ClientMcpDurableRecord, ClientMcpDurableStore, ClientMcpTrustError
from optimus.mcp.local_ipc import LocalIpcError, PendingClientMcpCandidateEndpoint
from tests.support.contract_doubles import checked_agent_runner
from tests.unit.acp.test_launch_approvals import FakeKeyring
from tests.unit.acp.test_spec_protocol import FakeRunner

_KEY_ENTRY = ("optimus-cost-agent-approvals", "hmac_integrity_key")
_PLANTED = "planted-value-that-must-not-appear"
_ROTATE_THEN_RESTART = (
    "run optimus-trust rotate-key, then approve again (rotation invalidates every existing approval); "
    "restart running Optimus agents and Gateways before you approve again"
)
_SERVER = {"type": "http", "name": "tools", "url": "https://mcp.example.com/v1", "headers": []}


class _Agent:
    """One running agent: it has read the signing key, and the person answers every MCP server it asks about."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.keyring = FakeKeyring()
        self.root = tmp_path / "approvals"
        self.workspace = tmp_path / "workspace"
        self.workspace.mkdir()
        monkeypatch.setitem(sys.modules, "keyring", self.keyring)
        for module in (trusted_paths, launch_approval_cli):
            monkeypatch.setattr(module, "resolve_trusted_operator_roots", lambda **_: SimpleNamespace(approval_runtime_root=self.root))
        self.answer = "allow_once"
        self.asked: list[dict[str, Any]] = []
        self._start()

    def _start(self) -> None:
        self.runtime = bootstrap.build_client_mcp_runtime(workspace_root=self.workspace, system_environ={})
        self.sessions = InMemoryAcpSpecSessionStore()

        async def answer(_method: str, params: dict[str, Any]) -> dict[str, Any]:
            self.asked.append(params)
            return {"outcome": {"outcome": "selected", "optionId": self.answer}}

        outbound = create_autospec(AcpOutboundChannel, instance=True, spec_set=True)
        outbound.request.side_effect = answer
        self.adapter = AcpDuplexAdapter(
            runner=checked_agent_runner(FakeRunner()),
            workspace_root=self.workspace,
            sessions=self.sessions,
            outbound=outbound,
            client_mcp_runtime=self.runtime,
        )

    def restart(self) -> None:
        self.runtime.close()
        self._start()

    def other_process(self) -> KeyringApprovalStore:
        return KeyringApprovalStore(keyring_backend=self.keyring, runtime_root=self.root)

    async def new_session(self) -> dict[str, Any]:
        request = {"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(self.workspace), "mcpServers": [_SERVER]}}
        return (await self.adapter.handle_client_request(request)).response

    async def approve_server(self) -> tuple[str, str]:
        """What optimus-trust mcp review stores for the server: its keyring address."""
        response = await self.new_session()
        state = self.sessions.get(response["result"]["sessionId"]).client_mcp_state
        lease, capability = state.lease_for("tools"), state._capability_for("tools")
        store = self.other_process()
        trust = ClientMcpDurableStore(keyring_backend=self.keyring, hmac_key=store.hmac_key, locked_key=store.locked_key)
        trust.write(
            ClientMcpDurableRecord.build(
                workspace_digest=lease.workspace_digest,
                identity=capability.safe_identity,
                identity_fingerprint=lease.identity_fingerprint,
                hmac_key=store.hmac_key,
            )
        )
        return trust.service_name, trust.entry_key(lease.workspace_digest, "tools", lease.identity_fingerprint)


@pytest.fixture
def agent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[_Agent]:
    running = _Agent(tmp_path, monkeypatch)
    try:
        yield running
    finally:
        running.runtime.close()


def _break(cause: str, agent: _Agent, address: tuple[str, str], monkeypatch: pytest.MonkeyPatch) -> Any:
    """Bring about one real cause; returns what must stay held while the session is requested."""
    stored = agent.keyring._store
    if cause == "INTEGRITY_FAILURE":
        KeyringApprovalStore.rotate_key_entry(keyring_backend=agent.keyring, runtime_root=agent.root)
    elif cause == "RECORD_CORRUPT":
        stored[address] = _PLANTED
    elif cause == "POLICY_MISMATCH":
        stored[address] = json.dumps({**json.loads(stored[address]), "policy_compatibility": _PLANTED})
    elif cause == "HMAC_KEY_INVALID":
        stored[_KEY_ENTRY] = _PLANTED
    elif cause == "HMAC_KEY_MISSING":
        del stored[_KEY_ENTRY]
    elif cause == "APPROVAL_STORE_READ_FAILED":
        read = agent.keyring.get_password

        def locked(service: str, key: str) -> str | None:
            if (service, key) == _KEY_ENTRY:
                raise RuntimeError(_PLANTED)
            return read(service, key)

        monkeypatch.setattr(agent.keyring, "get_password", locked)
    elif cause == "LOCK_CONTENTION":
        monkeypatch.setattr(launch_approvals, "_LOCK_WAIT_SECONDS", 0.05)
        return agent.other_process()._service_lock()
    elif cause == "LOCK_FAILED":
        return _lock_file_is_a_folder(agent.root / "locks" / launch_approvals._LOCK_FILE_NAME)
    elif cause == "client_mcp.ipc_stop_incomplete":
        publish = create_autospec(PendingClientMcpCandidateEndpoint.publish, side_effect=LocalIpcError(cause))
        monkeypatch.setattr(PendingClientMcpCandidateEndpoint, "publish", publish)
    else:
        raise AssertionError(cause)
    return nullcontext()


@contextmanager
def _lock_file_is_a_folder(path: Path) -> Iterator[None]:
    path.unlink(missing_ok=True)
    path.mkdir(parents=True)
    try:
        yield
    finally:
        path.rmdir()


@pytest.mark.parametrize(
    ("cause", "step"),
    [
        ("INTEGRITY_FAILURE", "restart the Optimus agent. If this repeats, start the session again and reject that server"),
        ("RECORD_CORRUPT", "start the session again and reject that server"),
        ("POLICY_MISMATCH", "start the session again and reject that server"),
        ("LOCK_CONTENTION", "start the session again"),
        ("LOCK_FAILED", "check access to the Optimus approvals folder"),
        ("APPROVAL_STORE_READ_FAILED", "unlock or repair it"),
        ("HMAC_KEY_INVALID", _ROTATE_THEN_RESTART),
        ("HMAC_KEY_MISSING", _ROTATE_THEN_RESTART),
        ("client_mcp.ipc_stop_incomplete", "restart the Optimus agent if this repeats"),
    ],
)
async def test_session_new_names_the_cause_and_the_next_step(
    agent: _Agent, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, cause: str, step: str
) -> None:
    address = await agent.approve_server()
    open_before = set(agent.sessions._sessions)
    with _break(cause, agent, address, monkeypatch), caplog.at_level(logging.WARNING, logger="optimus.acp.spec"):
        response = await agent.new_session()

    error = response["error"]
    assert error["code"] == -32600
    assert error["data"] == {"reason": cause}
    assert error["message"].startswith("client MCP setup refused: ") and step in error["message"]
    assert [record.getMessage() for record in caplog.records] == [f"client MCP setup refused session/new ({cause})"]
    for stored in (_PLANTED, *agent.keyring._store.values(), address[1]):
        assert stored not in json.dumps(response) + caplog.text
    assert set(agent.sessions._sessions) == open_before  # refused, not half-open


@pytest.mark.parametrize("cause", ["INTEGRITY_FAILURE", "RECORD_CORRUPT", "POLICY_MISMATCH"])
async def test_rejecting_the_server_opens_the_session_without_it(agent: _Agent, monkeypatch: pytest.MonkeyPatch, cause: str) -> None:
    _break(cause, agent, await agent.approve_server(), monkeypatch)
    agent.answer = "reject_once"
    assert "result" in await agent.new_session()


@pytest.mark.parametrize("cause", ["INTEGRITY_FAILURE", "HMAC_KEY_INVALID", "HMAC_KEY_MISSING"])
async def test_a_restart_after_the_rotation_opens_the_session(agent: _Agent, monkeypatch: pytest.MonkeyPatch, cause: str) -> None:
    _break(cause, agent, await agent.approve_server(), monkeypatch)
    assert "error" in await agent.new_session()
    if cause != "INTEGRITY_FAILURE":  # that cause is itself a rotation
        KeyringApprovalStore.rotate_key_entry(keyring_backend=agent.keyring, runtime_root=agent.root)
        assert "error" in await agent.new_session()  # the old approval, still refused until the restart
    agent.restart()
    assert "result" in await agent.new_session()


@pytest.mark.parametrize("cause", ["RECORD_CORRUPT", "POLICY_MISMATCH"])
async def test_a_manual_review_replaces_the_damaged_approval(agent: _Agent, monkeypatch: pytest.MonkeyPatch, cause: str) -> None:
    _break(cause, agent, await agent.approve_server(), monkeypatch)
    assert "error" in await agent.new_session()
    monkeypatch.setattr(launch_approval_cli, "_require_tty", lambda: None)
    monkeypatch.setattr("builtins.input", lambda _prompt="": "y")
    command = ["--workspace-root", str(agent.workspace), "mcp", "review", "--no-ipc", "--effect-ceiling", "non_mutating"]
    command += ["--server-name", "tools", "--canonical-target", _SERVER["url"], "--fingerprint", agent.asked[-1]["identityFingerprint"]]
    assert launch_approval_cli.main(command) == 0
    assert "result" in await agent.new_session()


async def test_an_unknown_setup_failure_stays_generic_and_logs_only_its_class(
    agent: _Agent, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    address = await agent.approve_server()
    read = agent.keyring.get_password

    def failing(service: str, key: str) -> str | None:
        if (service, key) == address:  # the trust record itself: an untyped backend failure
            raise RuntimeError(_PLANTED)
        return read(service, key)

    monkeypatch.setattr(agent.keyring, "get_password", failing)
    with caplog.at_level(logging.WARNING, logger="optimus.acp.spec"):
        response = await agent.new_session()
    assert response["error"] == {"code": -32600, "message": "invalid request"}
    assert [record.getMessage() for record in caplog.records] == ["client MCP setup refused session/new (RuntimeError)"]
    assert _PLANTED not in caplog.text


class _BorrowedCode(RuntimeError):
    """A backend error that happens to carry an allowlisted code."""

    code = "LOCK_CONTENTION"


class _RaisingCode(RuntimeError):
    @property
    def code(self) -> str:
        raise RuntimeError(_PLANTED)


@pytest.mark.parametrize(
    "failure",
    [
        LocalIpcError(_PLANTED),
        ClientMcpTrustError("HMAC_KEY_CHANGED"),
        LocalIpcError("LOCK_CONTENTION"),
        ClientMcpTrustError("client_mcp.ipc_stop_incomplete"),
        _BorrowedCode("LOCK_CONTENTION"),
        _RaisingCode(_PLANTED),
    ],
    ids=["ipc_unknown_code", "trust_unlisted_code", "ipc_with_trust_code", "trust_with_ipc_code", "borrowed_code", "raising_code"],
)
async def test_a_cause_outside_the_table_is_never_named(
    agent: _Agent, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, failure: Exception
) -> None:
    publish = create_autospec(PendingClientMcpCandidateEndpoint.publish, side_effect=failure)
    monkeypatch.setattr(PendingClientMcpCandidateEndpoint, "publish", publish)
    with caplog.at_level(logging.WARNING, logger="optimus.acp.spec"):
        response = await agent.new_session()
    assert response["error"] == {"code": -32600, "message": "invalid request"}
    assert [record.getMessage() for record in caplog.records] == [f"client MCP setup refused session/new ({type(failure).__name__})"]
