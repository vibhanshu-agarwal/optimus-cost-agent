"""#728, #881: session/new, and the renewal at session/prompt, name the cause of a refused client-MCP setup, with one fixed next
step and no stored value.

The production wiring (build_client_mcp_runtime) on a fake keyring and a temporary approvals folder: the approvals lock,
the signing key, the trust store and the disposition are the real ones.
"""

from __future__ import annotations

import ast
import asyncio
import json
import logging
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from multiprocessing.connection import Client
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import create_autospec

import pytest

from optimus.acp import bootstrap, errors, launch_approvals, trusted_paths
from optimus.acp.launch_approvals import KeyringApprovalStore
from optimus.acp.spec import AcpDuplexAdapter, AcpOutboundChannel, InMemoryAcpSpecSessionStore
from optimus.guardrails.prompt_injection import ConfigTrustScanner, TrustScanFinding, TrustScanResult, TrustScanVerdict
from optimus.mcp.client_disposition import ClientMcpSessionState
from optimus.mcp.client_trust import ClientMcpDurableRecord, ClientMcpDurableStore, ClientMcpTrustError
from optimus.mcp.local_ipc import LocalIpcError, PendingClientMcpCandidateEndpoint
from tests.support.contract_doubles import checked_agent_runner
from tests.unit.acp.test_launch_approvals import FakeKeyring
from tests.unit.acp.test_spec_protocol import FakeRunner
from tools.tracked_repository_files import tracked_repository_files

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
        self.runner = FakeRunner()
        self.runtime = bootstrap.build_client_mcp_runtime(workspace_root=self.workspace, system_environ={})
        self.sessions = InMemoryAcpSpecSessionStore()

        async def answer(_method: str, _params: dict[str, Any]) -> dict[str, Any]:
            return {"outcome": {"outcome": "selected", "optionId": self.answer}}

        outbound = create_autospec(AcpOutboundChannel, instance=True, spec_set=True)
        outbound.request.side_effect = answer
        self.adapter = AcpDuplexAdapter(
            runner=checked_agent_runner(self.runner),
            workspace_root=self.workspace,
            sessions=self.sessions,
            outbound=outbound,
            client_mcp_runtime=self.runtime,
        )

    def other_process(self) -> KeyringApprovalStore:
        return KeyringApprovalStore(keyring_backend=self.keyring, runtime_root=self.root)

    async def new_session(self, server: dict[str, Any] = _SERVER) -> dict[str, Any]:
        request = {"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(self.workspace), "mcpServers": [server]}}
        return (await self.adapter.handle_client_request(request)).response

    async def open_session(self) -> ClientMcpSessionState:
        return self.sessions.get((await self.new_session())["result"]["sessionId"]).client_mcp_state

    async def suspended_session(self) -> tuple[str, ClientMcpSessionState]:
        """An open session whose idle MCP servers were suspended: its next prompt must renew them."""
        session_id = (await self.new_session())["result"]["sessionId"]
        state = self.sessions.get(session_id).client_mcp_state
        _suspend(state)
        return session_id, state

    async def prompt(self, session_id: str) -> dict[str, Any]:
        params = {"sessionId": session_id, "prompt": [{"type": "text", "text": "hello"}]}
        request = {"jsonrpc": "2.0", "id": 2, "method": "session/prompt", "params": params}
        return (await self.adapter.handle_client_request(request)).response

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


def _suspend(state: ClientMcpSessionState) -> None:
    state.register_close_hook(lambda: None, peer=True)
    for hook in state.prepare_suspend():
        hook()
    assert state.complete_suspend(())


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


_CAUSES = [
    ("INTEGRITY_FAILURE", f"{_STORED} does not verify with the current approvals signing key; {_REJECT}"),
    ("RECORD_CORRUPT", f"{_STORED} cannot be read; {_REJECT}"),
    (
        "CREDENTIAL_STORE_READ_FAILED",
        "the credential store lookup for any stored approval of the MCP server you just allowed failed; "
        "start the session again and reject that server to skip the lookup",
    ),
    ("POLICY_MISMATCH", f"the policy version in {_STORED} does not match the current version; {_REJECT}"),
    ("LOCK_CONTENTION", "the approvals store lock was busy; start the session again"),
    ("LOCK_FAILED", "the lock file in the Optimus approvals folder cannot be opened or locked; start the session again when it can"),
    (
        "APPROVAL_STORE_READ_FAILED",
        "the approvals signing key could not be read from the operating system credential store; start the session again when it can be read",
    ),
    ("HMAC_KEY_INVALID", _ROTATE),
    ("HMAC_KEY_MISSING", _ROTATE),
    ("client_mcp.ipc_stop_incomplete", "the MCP review channel is still closing; start the session again when it has closed"),
]

_CLEARS_IN_THE_OPEN_SESSION = {"LOCK_CONTENTION", "LOCK_FAILED", "APPROVAL_STORE_READ_FAILED", "client_mcp.ipc_stop_incomplete"}


@pytest.mark.parametrize(("cause", "text"), _CAUSES)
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


@pytest.mark.parametrize(("cause", "text"), _CAUSES)
async def test_a_refused_renewal_names_the_cause_and_the_next_step(
    agent: _Agent, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, cause: str, text: str
) -> None:
    address = await agent.approve_server()
    session_id, state = await agent.suspended_session()
    with _break(cause, agent, address, monkeypatch), caplog.at_level(logging.WARNING, logger="optimus.acp.spec"):
        response = await agent.prompt(session_id)

    if cause in _CLEARS_IN_THE_OPEN_SESSION:
        text = text.replace("start the session again", "send the prompt again")
    assert response["error"] == {
        "code": -32912,
        "message": f"client MCP setup refused: {text}",
        "data": {"reason": "mcp_reopen_refused", "cause": cause},
    }
    assert [record.getMessage() for record in caplog.records] == [f"client MCP renewal refused session/prompt ({cause})"]
    for stored in (_PLANTED, *agent.keyring._store.values(), address[1]):
        assert stored not in json.dumps(response) + caplog.text
    assert state.suspended and agent.runner.requests == []  # refused, and the next prompt can renew again


@pytest.mark.parametrize("failure", [RuntimeError(_PLANTED), LocalIpcError(_PLANTED), ClientMcpTrustError("HMAC_KEY_CHANGED")])
async def test_an_unknown_renewal_failure_stays_generic_and_logs_only_its_class(
    agent: _Agent, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, failure: Exception
) -> None:
    session_id, _ = await agent.suspended_session()
    publish = create_autospec(PendingClientMcpCandidateEndpoint.publish, side_effect=failure)
    monkeypatch.setattr(PendingClientMcpCandidateEndpoint, "publish", publish)
    with caplog.at_level(logging.WARNING, logger="optimus.acp.spec"):
        response = await agent.prompt(session_id)
    assert response["error"] == {"code": -32912, "message": "client MCP unavailable", "data": {"reason": "mcp_reopen_refused"}}
    assert [record.getMessage() for record in caplog.records] == [f"client MCP renewal refused session/prompt ({type(failure).__name__})"]
    assert _PLANTED not in json.dumps(response) + caplog.text


async def test_a_rejected_renewal_answers_as_before(agent: _Agent, caplog: pytest.LogCaptureFixture) -> None:
    session_id, _ = await agent.suspended_session()
    agent.answer = "reject_once"
    with caplog.at_level(logging.WARNING, logger="optimus.acp.spec"):
        response = await agent.prompt(session_id)
    assert response["error"] == {"code": -32912, "message": "client MCP unavailable", "data": {"reason": "mcp_reopen_refused"}}
    assert caplog.records == []


@pytest.mark.parametrize("cause", ["LOCK_CONTENTION", "LOCK_FAILED", "APPROVAL_STORE_READ_FAILED"])
async def test_a_prompt_sent_again_renews_once_the_cause_has_cleared(agent: _Agent, monkeypatch: pytest.MonkeyPatch, cause: str) -> None:
    address = await agent.approve_server()
    session_id, state = await agent.suspended_session()
    with monkeypatch.context() as patched, _break(cause, agent, address, patched):
        assert (await agent.prompt(session_id))["error"]["data"]["cause"] == cause
    assert "result" in await agent.prompt(session_id)
    assert not state.suspended and len(agent.runner.requests) == 1


async def test_a_prompt_sent_again_renews_once_the_review_channel_has_closed(agent: _Agent) -> None:
    """A connected reviewer really holds the old listener open."""
    session_id = (await agent.new_session())["result"]["sessionId"]
    state = agent.sessions.get(session_id).client_mcp_state
    endpoint = agent.runtime.candidate_endpoint
    address, owner = endpoint.endpoint_address[1], endpoint._thread
    with Client(address) as peer:
        assert peer.poll(5) and peer.recv_bytes()  # the listener is now waiting for this peer's answer
        _suspend(state)
        assert (await agent.prompt(session_id))["error"]["data"]["cause"] == "client_mcp.ipc_stop_incomplete"
    await asyncio.to_thread(owner.join, 5)
    assert not owner.is_alive()
    assert "result" in await agent.prompt(session_id)
    assert not state.suspended and len(agent.runner.requests) == 1


async def test_session_new_cancels_running_and_waiting_lookups_without_publishing_sessions(
    agent: _Agent, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = threading.Event()
    read = agent.keyring.get_password
    calls: list[str] = []
    workers: list[threading.Thread] = []
    loop_failures: list[dict[str, Any]] = []
    monkeypatch.setattr(loop, "call_exception_handler", loop_failures.append)

    def controlled_read(service: str, key: str) -> str | None:
        if service == ClientMcpDurableStore.service_name:
            name = key.split(":")[2]
            calls.append(name)
            workers.append(threading.current_thread())
            if name == "running":
                loop.call_soon_threadsafe(entered.set)
                if release.wait(5):
                    raise RuntimeError(_PLANTED)  # a late credential-store failure after cancellation
        return read(service, key)

    monkeypatch.setattr(agent.keyring, "get_password", controlled_read)
    running = asyncio.create_task(agent.new_session({**_SERVER, "name": "running"}))
    queued: asyncio.Task[dict[str, Any]] | None = None
    try:
        await asyncio.wait_for(entered.wait(), 5)
        assert not running.done()
        running.cancel()
        await asyncio.sleep(0)
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(asyncio.shield(running), 2)
        assert not agent.sessions._sessions

        queued = asyncio.create_task(agent.new_session({**_SERVER, "name": "waiting"}))
        # Permission resolves immediately. Once the provisional session exists and has yielded, the read is waiting.
        await asyncio.sleep(0)
        assert not queued.done() and agent.sessions._sessions
        queued.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(asyncio.shield(queued), 2)
        assert not agent.sessions._sessions
    finally:
        release.set()
        await asyncio.gather(*(task for task in (running, queued) if task is not None), return_exceptions=True)
    assert "result" in await asyncio.wait_for(agent.new_session({**_SERVER, "name": "next"}), 5)
    assert calls == ["running", "next"]
    assert workers[0] is workers[1] and workers[0] is not threading.current_thread()
    assert [record for record in caplog.records if record.name == "optimus.acp.spec"] == []
    assert not loop_failures
    assert (await asyncio.to_thread(agent.runtime.close)).complete
    assert not workers[0].is_alive()


async def test_runtime_close_joins_a_cancelled_pending_trust_lookup(agent: _Agent, monkeypatch: pytest.MonkeyPatch) -> None:
    loop = asyncio.get_running_loop()
    read_entered = asyncio.Event()
    supervisor_closed = asyncio.Event()
    release = threading.Event()
    workers: list[threading.Thread] = []
    read = agent.keyring.get_password
    close_supervisor = agent.runtime.supervisor.close

    def blocked_read(service: str, key: str) -> str | None:
        if service == ClientMcpDurableStore.service_name:
            workers.append(threading.current_thread())
            loop.call_soon_threadsafe(read_entered.set)
            assert release.wait(5), "test did not release the credential read"
        return read(service, key)

    def observed_supervisor_close() -> None:
        close_supervisor()
        loop.call_soon_threadsafe(supervisor_closed.set)

    monkeypatch.setattr(agent.keyring, "get_password", blocked_read)
    request = asyncio.create_task(agent.new_session())
    closing = None
    try:
        await asyncio.wait_for(read_entered.wait(), 5)
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(asyncio.shield(request), 2)
        assert not agent.sessions._sessions

        with monkeypatch.context() as scoped:
            scoped.setattr(agent.runtime.supervisor, "close", observed_supervisor_close)
            closing = asyncio.create_task(asyncio.to_thread(agent.runtime.close))
            await asyncio.wait_for(supervisor_closed.wait(), 5)
            done, _ = await asyncio.wait((closing,), timeout=0.05)
            assert not done, "runtime close returned while the cancelled read was still held"
            assert len(workers) == 1 and workers[0].is_alive()
    finally:
        release.set()
        await asyncio.gather(request, return_exceptions=True)
        if closing is not None:
            await closing
    assert closing is not None and closing.result().complete
    assert not workers[0].is_alive()


async def test_live_session_new_lookups_serialize_under_approval_lock_contention(agent: _Agent, monkeypatch: pytest.MonkeyPatch) -> None:
    names = ("first", "second", "third")
    loop = asyncio.get_running_loop()
    first_entered = asyncio.Event()
    release_first = threading.Event()
    timeline: list[tuple[str, str]] = []
    read = ClientMcpDurableStore.read
    holder = agent.other_process()

    def observed_read(
        store: ClientMcpDurableStore, workspace_digest: str, name: str, identity_fingerprint: str
    ) -> ClientMcpDurableRecord | None:
        timeline.append(("begin", name))
        try:
            if len(timeline) == 1:
                loop.call_soon_threadsafe(first_entered.set)
                assert release_first.wait(5), "test did not release the first lookup"
            return read(store, workspace_digest, name, identity_fingerprint)
        finally:
            timeline.append(("end", name))

    monkeypatch.setattr(ClientMcpDurableStore, "read", observed_read)
    monkeypatch.setattr(launch_approvals, "_LOCK_WAIT_SECONDS", 0.15)
    with holder._service_lock():
        requests = [asyncio.create_task(agent.new_session({**_SERVER, "name": name})) for name in names]
        try:
            await asyncio.wait_for(first_entered.wait(), 5)
            assert len(agent.sessions._sessions) == len(names)
            assert all(not request.done() for request in requests)
        finally:
            release_first.set()
            responses = await asyncio.wait_for(asyncio.gather(*requests), 5)

    assert all(response["error"]["data"] == {"reason": "LOCK_CONTENTION"} for response in responses)
    lookup_order = [name for phase, name in timeline if phase == "begin"]
    assert sorted(lookup_order) == sorted(names)
    assert timeline == [(phase, name) for name in lookup_order for phase in ("begin", "end")]
    assert not agent.sessions._sessions


async def test_a_renewal_cancelled_while_its_lookup_fails_is_not_logged_as_a_refusal(
    agent: _Agent, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    await agent.approve_server()
    session_id, state = await agent.suspended_session()
    entered, release = threading.Event(), threading.Event()

    def failing_late(*_args: object) -> None:
        entered.set()
        assert release.wait(5)
        raise ClientMcpTrustError("RECORD_CORRUPT")

    monkeypatch.setattr(ClientMcpDurableStore, "read", create_autospec(ClientMcpDurableStore.read, side_effect=failing_late))
    with caplog.at_level(logging.WARNING, logger="optimus.acp.spec"):
        prompt = asyncio.create_task(agent.prompt(session_id))
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            await agent.adapter.handle_client_notification({"method": "session/cancel", "params": {"sessionId": session_id}})
            response = await asyncio.wait_for(asyncio.shield(prompt), 2)
        finally:
            release.set()
            await asyncio.gather(prompt, return_exceptions=True)
    assert response["result"] == {"stopReason": "cancelled"}
    assert [record for record in caplog.records if record.name == "optimus.acp.spec"] == []
    assert state.suspended


@pytest.mark.parametrize(
    ("server", "rule_id"),
    [
        ({"type": "http", "name": "tools", "url": f"ftp://{_PLANTED}/"}, "client_mcp.invalid_url"),
        ({"type": "http", "name": "tools", "url": f"https://user:{_PLANTED}@mcp.example.com/"}, "client_mcp.invalid_url_userinfo"),
        ({"type": _PLANTED, "name": "tools"}, "client_mcp.invalid_transport"),
        ({"name": "tools", "command": f"dir/{_PLANTED}"}, "client_mcp.invalid_bare_command"),
        ({"name": "tools", "command": "x", "env": [{"name": "PATH", "value": _PLANTED}]}, "client_mcp.injection_env_name"),
        (
            {"type": "http", "name": "tools", "url": f"https://mcp.example.com/{_PLANTED}", "headers": [{"name": "X\x1b", "value": "v"}]},
            "injection.control_character",  # the scanner's own rule
        ),
    ],
)
async def test_an_unusable_definition_names_only_its_rule(
    agent: _Agent, caplog: pytest.LogCaptureFixture, server: dict[str, Any], rule_id: str
) -> None:
    with caplog.at_level(logging.WARNING, logger="optimus.acp.spec"):
        response = await agent.new_session(server)
    assert response["error"] == {"code": -32602, "message": "invalid request", "data": {"reason": rule_id}}  # ADR-062
    assert [record.getMessage() for record in caplog.records] == [f"client MCP definition refused session/new ({rule_id})"]
    assert _PLANTED not in json.dumps(response) + caplog.text and agent.sessions._sessions == {}


async def test_a_definition_list_of_the_wrong_shape_still_answers_without_data(agent: _Agent) -> None:
    params = {"cwd": str(agent.workspace), "mcpServers": {}}
    response = (await agent.adapter.handle_client_request({"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": params})).response
    assert response["error"] == {"code": -32602, "message": "invalid request"}  # ADR-062 changes only the typed refusal


async def test_a_rule_id_holding_definition_text_is_never_shown(
    agent: _Agent, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def leaking(_self: object, text: str, *, subject: Any, source_path: str) -> TrustScanResult:
        return TrustScanResult(TrustScanVerdict.BLOCK, subject, source_path, (TrustScanFinding(text, "reason", "excerpt"),))

    monkeypatch.setattr(ConfigTrustScanner, "scan_text", create_autospec(ConfigTrustScanner.scan_text, side_effect=leaking))
    with caplog.at_level(logging.WARNING, logger="optimus.acp.spec"):
        response = await agent.new_session({**_SERVER, "url": f"https://mcp.example.com/{_PLANTED}"})
    assert response["error"] == {"code": -32602, "message": "invalid request"}
    assert [record.getMessage() for record in caplog.records] == ["client MCP definition refused session/new (ClientMcpConfigError)"]


def test_the_list_of_shown_rules_is_every_rule_a_definition_can_break() -> None:
    listing = Path(errors.__file__).resolve()
    written = {
        node.value
        for path in tracked_repository_files(listing.parents[3], pathspecs=("src/optimus",))
        if path.suffix == ".py" and path != listing
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.startswith(("client_mcp.", "injection."))
    }
    elsewhere = {  # no definition can break these: config files on disk, and the review channel
        "injection.unscannable_path",
        "client_mcp.ipc_network_endpoint",
        "client_mcp.ipc_not_listening",
        "client_mcp.ipc_stop_incomplete",
        "client_mcp.ipc_timeout",
    }
    assert written - elsewhere == errors._CLIENT_MCP_DEFINITION_RULES  # a new ID in any other tracked Optimus module must join one
    for rule_id in errors._CLIENT_MCP_DEFINITION_RULES:
        shown = errors.error_response(1, errors.client_mcp_definition_refusal(rule_id)[0])
        assert shown["error"]["data"] == {"reason": rule_id}  # the sanitizer keeps it
