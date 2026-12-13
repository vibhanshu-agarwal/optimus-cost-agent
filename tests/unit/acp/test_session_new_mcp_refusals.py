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

from optimus.acp import bootstrap, launch_approvals, trusted_paths
from optimus.acp.launch_approvals import KeyringApprovalStore
from optimus.acp.spec import AcpDuplexAdapter, AcpOutboundChannel, InMemoryAcpSpecSessionStore
from optimus.mcp.client_disposition import ClientMcpSessionState
from optimus.mcp.client_trust import ClientMcpDurableRecord, ClientMcpDurableStore, ClientMcpTrustError
from optimus.mcp.local_ipc import LocalIpcError, PendingClientMcpCandidateEndpoint
from tests.support.contract_doubles import checked_agent_runner
from tests.unit.acp.test_launch_approvals import FakeKeyring
from tests.unit.acp.test_spec_protocol import FakeRunner

_KEY_ENTRY = ("optimus-cost-agent-approvals", "hmac_integrity_key")
_PLANTED = "planted-value-that-must-not-appear"
_STORED = "the stored approval of the MCP server you just allowed"
_REJECT = "start the session again and reject that server to skip its stored approval"
_ROTATE = (
    "the approvals signing key cannot be read; run optimus-trust rotate-key. It invalidates every existing approval, and its output "
    "says what to approve and restart"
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
        monkeypatch.setattr(trusted_paths, "resolve_trusted_operator_roots", lambda **_: SimpleNamespace(approval_runtime_root=self.root))
        self.answer = "allow_once"
        self.runtime = bootstrap.build_client_mcp_runtime(workspace_root=self.workspace, system_environ={})
        self.sessions = InMemoryAcpSpecSessionStore()

        async def answer(_method: str, _params: dict[str, Any]) -> dict[str, Any]:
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

    def other_process(self) -> KeyringApprovalStore:
        return KeyringApprovalStore(keyring_backend=self.keyring, runtime_root=self.root)

    async def new_session(self) -> dict[str, Any]:
        request = {"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(self.workspace), "mcpServers": [_SERVER]}}
        return (await self.adapter.handle_client_request(request)).response

    async def open_session(self) -> ClientMcpSessionState:
        return self.sessions.get((await self.new_session())["result"]["sessionId"]).client_mcp_state

    async def approve_server(self) -> tuple[str, str]:
        """What optimus-trust mcp review stores for the server: its keyring address."""
        state = await self.open_session()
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
        # #881: a signature outside ASCII; compare_digest raises TypeError on it.
        stored[address] = json.dumps({**json.loads(stored[address]), "record_hmac": _PLANTED + chr(233)})
    elif cause == "CREDENTIAL_STORE_READ_FAILED":
        _fail_read_of(address, agent, monkeypatch)
    elif cause == "POLICY_MISMATCH":
        stored[address] = json.dumps({**json.loads(stored[address]), "policy_compatibility": _PLANTED})
    elif cause == "HMAC_KEY_INVALID":
        stored[_KEY_ENTRY] = _PLANTED
    elif cause == "HMAC_KEY_MISSING":
        del stored[_KEY_ENTRY]
    elif cause == "APPROVAL_STORE_READ_FAILED":
        _fail_read_of(_KEY_ENTRY, agent, monkeypatch)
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


def _fail_read_of(entry: tuple[str, str], agent: _Agent, monkeypatch: pytest.MonkeyPatch) -> None:
    read = agent.keyring.get_password

    def failing(service: str, key: str) -> str | None:
        if (service, key) == entry:
            raise RuntimeError(_PLANTED)
        return read(service, key)

    monkeypatch.setattr(agent.keyring, "get_password", failing)


@contextmanager
def _lock_file_is_a_folder(path: Path) -> Iterator[None]:
    path.unlink(missing_ok=True)
    path.mkdir(parents=True)
    try:
        yield
    finally:
        path.rmdir()


@pytest.mark.parametrize(
    ("cause", "text"),
    [
        ("INTEGRITY_FAILURE", f"{_STORED} does not verify with the current approvals signing key; {_REJECT}"),
        ("RECORD_CORRUPT", f"{_STORED} cannot be read; {_REJECT}"),
        (
            "CREDENTIAL_STORE_READ_FAILED",
            "the credential store lookup for any stored approval of the MCP server you just allowed failed; "
            "start the session again and reject that server to skip the lookup",
        ),
        ("POLICY_MISMATCH", f"the policy version in {_STORED} does not match the current version; {_REJECT}"),
        ("LOCK_CONTENTION", "the approvals store lock was busy; start the session again"),
        ("LOCK_FAILED", "the lock file in the Optimus approvals folder cannot be opened or locked; start the session again"),
        (
            "APPROVAL_STORE_READ_FAILED",
            "the approvals signing key could not be read from the operating system credential store; start the session again when it can be read",
        ),
        ("HMAC_KEY_INVALID", _ROTATE),
        ("HMAC_KEY_MISSING", _ROTATE),
        ("client_mcp.ipc_stop_incomplete", "the MCP review channel is still closing; start the session again"),
    ],
)
async def test_session_new_names_the_cause_and_the_next_step(
    agent: _Agent, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, cause: str, text: str
) -> None:
    address = await agent.approve_server()
    open_before = set(agent.sessions._sessions)
    with _break(cause, agent, address, monkeypatch), caplog.at_level(logging.WARNING, logger="optimus.acp.spec"):
        response = await agent.new_session()

    error = response["error"]
    assert error["code"] == -32600
    assert error["data"] == {"reason": cause}
    assert error["message"] == f"client MCP setup refused: {text}"
    assert [record.getMessage() for record in caplog.records] == [f"client MCP setup refused session/new ({cause})"]
    for stored in (_PLANTED, *agent.keyring._store.values(), address[1]):
        assert stored not in json.dumps(response) + caplog.text
    assert set(agent.sessions._sessions) == open_before  # refused, not half-open


async def test_a_failed_lookup_is_named_when_no_approval_is_stored(agent: _Agent, monkeypatch: pytest.MonkeyPatch) -> None:
    address = await agent.approve_server()
    del agent.keyring._store[address]
    with _break("CREDENTIAL_STORE_READ_FAILED", agent, address, monkeypatch):
        response = await agent.new_session()
    assert response["error"]["data"] == {"reason": "CREDENTIAL_STORE_READ_FAILED"}


@pytest.mark.parametrize("cause", ["INTEGRITY_FAILURE", "RECORD_CORRUPT", "CREDENTIAL_STORE_READ_FAILED", "POLICY_MISMATCH"])
async def test_rejecting_the_server_opens_the_session_without_it(agent: _Agent, monkeypatch: pytest.MonkeyPatch, cause: str) -> None:
    _break(cause, agent, await agent.approve_server(), monkeypatch)
    agent.answer = "reject_once"
    assert (await agent.open_session()).lease_for("tools") is None


async def test_an_unknown_setup_failure_stays_generic_and_logs_only_its_class(
    agent: _Agent, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    publish = create_autospec(PendingClientMcpCandidateEndpoint.publish, side_effect=RuntimeError(_PLANTED))
    monkeypatch.setattr(PendingClientMcpCandidateEndpoint, "publish", publish)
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
