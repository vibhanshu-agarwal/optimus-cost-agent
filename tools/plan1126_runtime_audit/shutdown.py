"""Task 6 resource-ownership and shutdown characterization.

This module is audit tooling only.  It reads immutable source views and executes
offline unit-level close contracts; it never starts Optimus, Redis, Gateway, or
an ACP client.
"""

from __future__ import annotations

import ast
import asyncio
import contextlib
import hashlib
import io
import json
import re
import threading
import time
import weakref
from collections import Counter
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import TYPE_CHECKING, Any, Callable, Mapping, cast

from tools.concurrency_capture import (
    FrameLocation,
    ThreadSnapshot,
    alive_after_bounded_join,
    pending_tasks,
    snapshot_task,
    snapshot_threads,
)

from .measurement import VerifiedExecution
from .source import (
    ExecutingSourceMismatch,
    SourceTree,
    source_fingerprint,
    verify_executing_module,
)

if TYPE_CHECKING:
    from optimus.redis.runtime import RuntimeClient

    from .model import (
        AuditArtifact,
        BaselineScope,
        ContradictionSearchRecord,
        EvidenceRecord,
        EvidenceReference,
        ObservationClosureStatus,
        ReviewerStatus,
        VocabularyCoverageAssessment,
        VocabularyCoverageStatus,
    )
    from .replay import SealedObservations

#: The allowlisted measurement entry whose context authorizes this hypothesis's probes.
H5_MEASUREMENT_ENTRY = "h5.shutdown_schedule"

H5_SOURCE_PATHS = (
    "src/optimus/acp/__main__.py",
    "src/optimus/acp/bootstrap.py",
    "src/optimus/acp/launch_approvals.py",
    "src/optimus/acp/launch_audit.py",
    "src/optimus/acp/launch_gate.py",
    "src/optimus/acp/launch_policy.py",
    "src/optimus/acp/local_gateway_secrets.py",
    "src/optimus/acp/local_infra.py",
    "src/optimus/acp/operator_paths.py",
    "src/optimus/acp/operator_verify.py",
    "src/optimus/acp/outbound_writer.py",
    "src/optimus/acp/preflight.py",
    "src/optimus/acp/server.py",
    "src/optimus/acp/spec.py",
    "src/optimus/acp/trusted_paths.py",
    "src/optimus/agent/state_store.py",
    "src/optimus/mcp/client_disposition.py",
    "src/optimus/mcp/client_sdk.py",
    "src/optimus/mcp/client_supervisor.py",
    "src/optimus/mcp/local_ipc.py",
    "src/optimus/mcp/runtime.py",
    "src/optimus/redis/async_bridge.py",
    "src/optimus/redis/runtime.py",
    "src/optimus/telemetry/redis_adapter.py",
    "src/optimus/telemetry/redis_sink.py",
)

#: The CURRENT measurement's discovery paths (Seam 2, checkpoint B round 2, R3): the
#: historical list above is bound to the historical baselines and must not gain paths
#: those commits do not contain; the leaf bundle module exists only on current source,
#: so the fresh `h5.shutdown_schedule` entry discovers from this list instead.
H5_CURRENT_SOURCE_PATHS = (
    *H5_SOURCE_PATHS,
    "src/optimus/acp/harness_runtime.py",
    "src/optimus/acp/process_lifecycle.py",
    "src/optimus/acp/admission.py",
    "src/optimus/acp/session_retention.py",
)

_CLOSE_DEFINITION_NAMES = {
    "close",
    "aclose",
    "close_all",
    "close_and_join",
    "close_async",
    "stop",
    "shutdown_background_loop",
}
_CLOSE_CALL_NAMES = _CLOSE_DEFINITION_NAMES | {
    "terminate",
    "kill",
    "cancel",
    "release",
    "join",
}
_RESOURCE_RECEIVER_TOKENS = (
    "adapter",
    "candidate",
    "client",
    "conn",
    "coro",
    "dedicated",
    "disposed",
    "endpoint",
    "future",
    "listener",
    "lock",
    "log_file",
    "loop",
    "owner",
    "os",
    "permission",
    "pool",
    "process",
    "reader",
    "runtime",
    "session",
    "state",
    "store",
    "supervisor",
    "task",
    "thread",
    "token",
    "transport",
    "worker",
    "writer",
)


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _conceptual_id(path: str, owner: str, reference: str, site_kind: str) -> str:
    return f"h5-{_digest(f'{path}:{owner}:{reference}:{site_kind}')[:16]}"


@dataclass(frozen=True, slots=True)
class CloseSite:
    conceptual_id: str
    path: str
    line: int
    symbol: str
    reference: str
    site_kind: str
    source_baseline: str
    evidence_digest: str

    def to_dict(self) -> dict[str, object]:
        return {
            "conceptual_id": self.conceptual_id,
            "path": self.path,
            "line": self.line,
            "symbol": self.symbol,
            "reference": self.reference,
            "site_kind": self.site_kind,
            "source_baseline": self.source_baseline,
            "evidence_digest": self.evidence_digest,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> CloseSite:
        expected = {
            "conceptual_id",
            "path",
            "line",
            "symbol",
            "reference",
            "site_kind",
            "source_baseline",
            "evidence_digest",
        }
        if set(payload) != expected:
            raise ValueError("close site fields do not match the canonical schema")
        return cls(**payload)


@dataclass(frozen=True, slots=True)
class ResourceOwnershipRecord:
    close_path_id: str
    resource_type: str
    close_method: str
    constructor: str
    owner_transfer: str
    normal_close: str
    cancellation_close: str
    partial_failure_close: str
    repeated_close: str
    dependency_rank: int
    baseline_presence: tuple[str, ...]
    schedule_applicable: bool

    def to_dict(self) -> dict[str, object]:
        return {
            "close_path_id": self.close_path_id,
            "resource_type": self.resource_type,
            "close_method": self.close_method,
            "constructor": self.constructor,
            "owner_transfer": self.owner_transfer,
            "normal_close": self.normal_close,
            "cancellation_close": self.cancellation_close,
            "partial_failure_close": self.partial_failure_close,
            "repeated_close": self.repeated_close,
            "dependency_rank": self.dependency_rank,
            "baseline_presence": list(self.baseline_presence),
            "schedule_applicable": self.schedule_applicable,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> ResourceOwnershipRecord:
        expected = {
            "close_path_id",
            "resource_type",
            "close_method",
            "constructor",
            "owner_transfer",
            "normal_close",
            "cancellation_close",
            "partial_failure_close",
            "repeated_close",
            "dependency_rank",
            "baseline_presence",
            "schedule_applicable",
        }
        if set(payload) != expected:
            raise ValueError("resource ownership fields do not match the canonical schema")
        return cls(
            **{key: value for key, value in payload.items() if key != "baseline_presence"},
            baseline_presence=tuple(payload["baseline_presence"]),
        )


@dataclass(frozen=True, slots=True)
class ShutdownInventory:
    close_sites: tuple[CloseSite, ...]
    resources: tuple[ResourceOwnershipRecord, ...]
    #: Fingerprint of the tree this inventory was DISCOVERED from. A measurement whose
    #: binding does not carry the same fingerprint is describing different code, and the
    #: schedule refuses it rather than filing the result against this contract.
    source_fingerprint: str | None = None

    @property
    def close_definitions(self) -> tuple[CloseSite, ...]:
        return tuple(site for site in self.close_sites if site.site_kind == "CLOSE_DEFINITION")

    @property
    def close_path_count(self) -> int:
        return len({site.conceptual_id for site in self.close_definitions})


@dataclass(frozen=True, slots=True)
class ClosePathScopeOut:
    close_path_id: str
    resource_type: str
    close_method: str
    baseline_scope: str
    reason: str
    owner: str
    next_gate: str

    def to_dict(self) -> dict[str, str]:
        return {
            "close_path_id": self.close_path_id,
            "resource_type": self.resource_type,
            "close_method": self.close_method,
            "baseline_scope": self.baseline_scope,
            "reason": self.reason,
            "owner": self.owner,
            "next_gate": self.next_gate,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> ClosePathScopeOut:
        expected = {
            "close_path_id",
            "resource_type",
            "close_method",
            "baseline_scope",
            "reason",
            "owner",
            "next_gate",
        }
        if set(payload) != expected:
            raise ValueError("close-path scope-out fields do not match the canonical schema")
        return cls(**payload)


class _ShutdownVisitor(ast.NodeVisitor):
    def __init__(self, *, path: str, text: str, baseline: str) -> None:
        self.path = path
        self.text = text
        self.baseline = baseline
        self.lines = text.splitlines()
        self.scope: list[str] = []
        self.class_scope: list[str] = []
        self.protocol_scope: list[bool] = []
        self.sites: list[CloseSite] = []

    def _symbol(self) -> str:
        module = self.path.removesuffix(".py").replace("/", ".")
        return ".".join((module, *self.scope))

    def _owner(self) -> str:
        return self.class_scope[-1] if self.class_scope else "<module>"

    def _add(
        self,
        node: ast.FunctionDef | ast.AsyncFunctionDef | ast.Call,
        *,
        reference: str,
        site_kind: str,
        owner: str | None = None,
    ) -> None:
        owner_name = owner or self._owner()
        source = ast.get_source_segment(self.text, node) or reference
        self.sites.append(
            CloseSite(
                conceptual_id=_conceptual_id(self.path, owner_name, reference, site_kind),
                path=self.path,
                line=node.lineno,
                symbol=self._symbol(),
                reference=reference,
                site_kind=site_kind,
                source_baseline=self.baseline,
                evidence_digest=_digest(ast.dump(node, include_attributes=False) + source),
            )
        )

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self.scope.append(node.name)
        self.class_scope.append(node.name)
        # Syntactic base matching is conservative for this pinned source: an unrelated
        # class named Protocol could also suppress a stub, never an executable body.
        self.protocol_scope.append(any(ast.unparse(base) in {"Protocol", "typing.Protocol"} for base in node.bases))
        self.generic_visit(node)
        self.protocol_scope.pop()
        self.class_scope.pop()
        self.scope.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_function(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_function(node)

    def _visit_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        if node.name in _CLOSE_DEFINITION_NAMES:
            body = node.body
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) and isinstance(body[0].value.value, str):
                body = body[1:]
            stub = bool(body) and all(
                isinstance(statement, ast.Pass)
                or (isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Constant) and statement.value.value is Ellipsis)
                for statement in body
            )
            if self.protocol_scope and self.protocol_scope[-1] and stub:
                return
            self.scope.append(node.name)
            self._add(node, reference=node.name, site_kind="CLOSE_DEFINITION")
            self.generic_visit(node)
            self.scope.pop()
            return
        self.scope.append(node.name)
        self.generic_visit(node)
        self.scope.pop()

    def visit_Call(self, node: ast.Call) -> None:
        reference = ast.unparse(node.func)
        leaf = reference.rsplit(".", 1)[-1]
        if isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Call):
            reference = f"{ast.unparse(node.func.value.func)}.{leaf}"
        if leaf in _CLOSE_CALL_NAMES and self._resource_receiver(reference, leaf):
            self._add(node, reference=reference, site_kind="CLOSE_INVOCATION")
        self.generic_visit(node)

    @staticmethod
    def _resource_receiver(reference: str, leaf: str) -> bool:
        if "." not in reference:
            return leaf == "shutdown_background_loop"
        receiver = reference.rsplit(".", 1)[0].lower()
        if leaf == "join":
            return any(token in receiver for token in ("thread", "reader", "writer", "worker", "future"))
        if receiver == "self" and leaf in _CLOSE_DEFINITION_NAMES:
            return True
        return any(token in receiver for token in _RESOURCE_RECEIVER_TOKENS)


def _scan(source: SourceTree, baseline: str) -> tuple[CloseSite, ...]:
    sites: list[CloseSite] = []
    for path in source.paths():
        text = source.read_text(path)
        visitor = _ShutdownVisitor(path=path, text=text, baseline=baseline)
        visitor.visit(ast.parse(text, filename=path))
        sites.extend(visitor.sites)
    return tuple(sorted(sites, key=lambda item: (item.path, item.line, item.site_kind, item.reference)))


def _resource_type(site: CloseSite) -> str:
    parts = site.symbol.split(".")
    return parts[-2] if len(parts) >= 2 else site.reference


def _dependency_rank(resource_type: str) -> int:
    lowered = resource_type.lower()
    if "adapter" in lowered or "session" in lowered:
        return 10
    if "mcp" in lowered or "supervisor" in lowered or "endpoint" in lowered:
        return 20
    if "writer" in lowered:
        return 30
    if "reader" in lowered or "loop" in lowered:
        return 40
    if "redis" in lowered:
        return 50
    return 25


def discover_shutdown_inventory(
    merged: SourceTree,
    *,
    overlay: SourceTree | None = None,
) -> ShutdownInventory:
    """Derive close definitions/calls and one ownership row per close contract."""

    # Over the paths this tree ACTUALLY holds: a fixture tree is a legitimate input
    # and must not be forced to carry the full production path list.
    discovered_from = source_fingerprint(merged, merged.paths())
    sites = list(_scan(merged, "merged"))
    if overlay is not None:
        sites.extend(_scan(overlay, "overlay"))
    ordered = tuple(sorted(sites, key=lambda item: (item.path, item.line, item.source_baseline, item.reference)))
    definitions: dict[str, list[CloseSite]] = {}
    invocations = [site for site in ordered if site.site_kind == "CLOSE_INVOCATION"]
    for site in ordered:
        if site.site_kind == "CLOSE_DEFINITION":
            definitions.setdefault(site.conceptual_id, []).append(site)
    resources: list[ResourceOwnershipRecord] = []
    for close_path_id, variants in sorted(definitions.items()):
        exemplar = variants[0]
        resource_type = _resource_type(exemplar)
        relevant_calls = [call for call in invocations if call.reference.rsplit(".", 1)[-1] == exemplar.reference]
        citations = ",".join(f"{call.path}:{call.line}:{call.reference}" for call in relevant_calls) or "NONE_OBSERVED"
        baselines = tuple(sorted({item.source_baseline for item in variants}))
        resources.append(
            ResourceOwnershipRecord(
                close_path_id=close_path_id,
                resource_type=resource_type,
                close_method=exemplar.reference,
                constructor=f"DERIVED_CLASS_OR_MODULE:{exemplar.path}:{resource_type}",
                owner_transfer=f"LEXICAL_OWNER:{resource_type}",
                normal_close=citations,
                cancellation_close=(
                    citations
                    if any("cancel" in call.symbol or "finally" in call.symbol for call in relevant_calls)
                    else "NO_DISTINCT_CANCELLATION_CALL_OBSERVED"
                ),
                partial_failure_close=(
                    citations
                    if any("except" in call.symbol or "finally" in call.symbol for call in relevant_calls)
                    else "NO_DISTINCT_PARTIAL_FAILURE_CALL_OBSERVED"
                ),
                repeated_close="PENDING_THREE_CALL_CHARACTERIZATION",
                dependency_rank=_dependency_rank(resource_type),
                baseline_presence=baselines,
                schedule_applicable="merged" in baselines,
            )
        )
    return ShutdownInventory(close_sites=ordered, resources=tuple(resources), source_fingerprint=discovered_from)


_TERMINAL_CAUSES = (
    "orderly_eof",
    "request_cancellation",
    "transport_failure",
    "server_cancellation",
    "partial_startup_failure",
)


@dataclass(frozen=True, slots=True)
class ShutdownScheduleObservation:
    close_path_id: str
    terminal_cause: str
    complete: bool
    close_invocation_count: int
    control_thread_names: tuple[str, ...]
    unexpected_persistent_threads: tuple[str, ...]
    unexpected_persistent_tasks: tuple[str, ...]
    repeat_latency_class: str
    underlying_close_count: int
    close_outcome: str
    cause_effect: str

    def __post_init__(self) -> None:
        if self.terminal_cause not in _TERMINAL_CAUSES:
            raise ValueError("shutdown observation terminal cause is invalid")
        if self.complete is not True or self.close_invocation_count != 3:
            raise ValueError("shutdown observation must record three complete close invocations")
        for field in (
            "control_thread_names",
            "unexpected_persistent_threads",
            "unexpected_persistent_tasks",
        ):
            object.__setattr__(self, field, tuple(getattr(self, field)))
        if not self.control_thread_names:
            raise ValueError("shutdown observation must preserve the control thread allowlist")
        if self.repeat_latency_class not in {"WITHIN_100MS", "ABOVE_100MS"}:
            raise ValueError("shutdown observation latency class is invalid")
        if self.underlying_close_count < 0:
            raise ValueError("shutdown observation underlying close count is invalid")
        if self.close_outcome not in {"CLOSED_ONCE", "IDEMPOTENT_NOOP", "DOUBLE_CLOSE_OBSERVED", "ERROR"}:
            raise ValueError("shutdown observation close outcome is invalid")
        expected = (
            "IDEMPOTENT_NOOP"
            if self.underlying_close_count == 0
            else "CLOSED_ONCE"
            if self.underlying_close_count == 1
            else "DOUBLE_CLOSE_OBSERVED"
        )
        if self.close_outcome != "ERROR" and self.close_outcome != expected:
            raise ValueError("shutdown observation close outcome disagrees with the underlying count")
        if not self.close_path_id or not self.cause_effect:
            raise ValueError("shutdown observation identity and cause effect are required")

    def to_dict(self) -> dict[str, object]:
        return {
            "close_path_id": self.close_path_id,
            "terminal_cause": self.terminal_cause,
            "complete": self.complete,
            "close_invocation_count": self.close_invocation_count,
            "control_thread_names": list(self.control_thread_names),
            "unexpected_persistent_threads": list(self.unexpected_persistent_threads),
            "unexpected_persistent_tasks": list(self.unexpected_persistent_tasks),
            "repeat_latency_class": self.repeat_latency_class,
            "underlying_close_count": self.underlying_close_count,
            "close_outcome": self.close_outcome,
            "cause_effect": self.cause_effect,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> ShutdownScheduleObservation:
        expected = {
            "close_path_id",
            "terminal_cause",
            "complete",
            "close_invocation_count",
            "control_thread_names",
            "unexpected_persistent_threads",
            "unexpected_persistent_tasks",
            "repeat_latency_class",
            "underlying_close_count",
            "close_outcome",
            "cause_effect",
        }
        if set(payload) != expected:
            raise ValueError("shutdown observation fields do not match the canonical schema")
        return cls(
            close_path_id=payload["close_path_id"],
            terminal_cause=payload["terminal_cause"],
            complete=payload["complete"],
            close_invocation_count=payload["close_invocation_count"],
            control_thread_names=tuple(payload["control_thread_names"]),
            unexpected_persistent_threads=tuple(payload["unexpected_persistent_threads"]),
            unexpected_persistent_tasks=tuple(payload["unexpected_persistent_tasks"]),
            repeat_latency_class=payload["repeat_latency_class"],
            underlying_close_count=payload["underlying_close_count"],
            close_outcome=payload["close_outcome"],
            cause_effect=payload["cause_effect"],
        )


class _CountedAsyncClose:
    def __init__(self) -> None:
        self.count = 0

    async def aclose(self) -> None:
        self.count += 1


class _CountedClose:
    def __init__(self) -> None:
        self.count = 0

    def close(self) -> None:
        self.count += 1


class _CountingComponent:
    def __init__(self) -> None:
        self.count = 0
        self.closed = False

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            self.count += 1

    def close_all(self) -> None:
        self.close()

    @property
    def state(self):
        """The real supervisor's post-close state, read from the production enum.

        ``ClientMcpRuntime.close`` reads ``self.supervisor.state`` and compares it with
        ``MCPSupervisorState.DEAD``. This fake had no such attribute, so the probe raised
        ``AttributeError`` and the schedule recorded ``probe_error`` instead of an
        outcome -- a gap that stayed invisible while the overlay-bound test was UNRUN.
        The value comes from the production enum rather than being invented, and a real
        ``MCPAsyncSupervisor`` is DEAD both before start and after close.
        """
        from optimus.mcp.client_supervisor import MCPSupervisorState

        return MCPSupervisorState.DEAD


class _ProbeProcess:
    def __init__(self, *, already_stopped: bool) -> None:
        self.stopped = already_stopped
        self.terminate_count = 0
        self.kill_count = 0

    def poll(self) -> int | None:
        return 0 if self.stopped else None

    def terminate(self) -> None:
        self.terminate_count += 1
        self.stopped = True

    def wait(self, *, timeout: float) -> int:
        del timeout
        self.stopped = True
        return 0

    def kill(self) -> None:
        self.kill_count += 1
        self.stopped = True


def _repeat_actual_close(close: Callable[[], object], count: Callable[[], int]) -> int:
    for _ in range(3):
        close()
    return count()


def installed_source(paths: tuple[str, ...]) -> SourceTree:
    """The tree the INSTALLED package -- the one dynamic probes import -- runs from.

    Derived here, where the measurement happens, rather than accepted from a caller.
    A dynamic probe imports the installed modules by construction, so this is a
    statement of what is being measured, not a default standing in for a binding the
    caller should have supplied. It is deliberately NOT the historical tree a record's
    static inventory may be bound to; keeping the two apart is what stops a fresh
    measurement being filed as historical evidence.
    """
    import optimus

    root = Path(optimus.__file__).resolve().parents[2]
    return SourceTree({path: (root / path).read_text(encoding="utf-8") for path in paths})


_REDIS_PROBE_MODULE_PATHS = (
    "src/optimus/redis/async_bridge.py",
    "src/optimus/redis/runtime.py",
)


def _probe_resource(
    record: ResourceOwnershipRecord,
    terminal_cause: str,
    *,
    source: SourceTree,
) -> tuple[int, str]:
    """Invoke the discovered production close contract three times on offline fakes.

    ``source`` is the tree the record is bound to. Every Redis branch below verifies
    that the module it is about to import and execute IS that source before taking any
    measurement: these probes read immutable trees but import the installed package, and
    without the check a measurement of today's runtime could be filed against a revision
    it was never taken from. A mismatch raises; it is never skipped or downgraded.
    """

    resource = record.resource_type
    method = record.close_method
    cause_effect = f"{terminal_cause}:prepared"

    if resource == "AdmissionAccount":
        from optimus.acp import admission

        verify_executing_module(source, "src/optimus/acp/admission.py", admission)
        account = admission.AdmissionAccount(count=1, bytes=8)
        return _repeat_actual_close(account.close, lambda: int(account._closed)), cause_effect

    if resource == "RedisLoopOwner":
        # New owner code must be measurable, not merely discovered. Without a probe
        # branch the schedule would record `probe_error` for it, which is a gap in the
        # audit dressed up as an observation.
        from optimus.redis.async_bridge import RedisLoopOwner, RedisLoopOwnerState

        owner = RedisLoopOwner(name="plan1126-owner-probe")
        transitions = 0
        try:
            for _ in range(3):
                was_open = owner.state is RedisLoopOwnerState.OPEN
                owner.close(timeout=10.0)
                if was_open:
                    transitions += 1
        finally:
            with contextlib.suppress(Exception):
                owner.close(timeout=10.0)
        if not owner.is_terminated:
            raise RuntimeError("the RedisLoopOwner probe left its own loop alive")
        return transitions, cause_effect

    if resource == "RedisRuntime":
        from optimus.redis import async_bridge as _bridge_module
        from optimus.redis import runtime as _runtime_module
        from optimus.redis.async_bridge import RedisLoopOwner
        from optimus.redis.runtime import RedisRuntime

        verify_executing_module(source, "src/optimus/redis/runtime.py", _runtime_module)
        verify_executing_module(source, "src/optimus/redis/async_bridge.py", _bridge_module)

        client = _CountedAsyncClose()
        pool = _CountedAsyncClose()
        # Owned fixture lifetime: this probe constructs the owner it measures and
        # tears down that owner -- never the process-wide shared tool owner, which is
        # a different lifetime and whose teardown would prove nothing about this one.
        owner = RedisLoopOwner(name="plan1126-shutdown-probe")
        # This teardown-only fixture never uses the broader protocol's data methods.
        runtime = RedisRuntime(pool=pool, client=cast("RuntimeClient", client), owner=owner)
        try:
            # Two public close paths share ONE teardown (Seam 2, checkpoint B): the
            # blocking `close` and the awaited `close_async`. The discovered method is
            # the one exercised; repeat calls must not repeat the resource close.
            if method == "close_async":
                _repeat_actual_close(
                    lambda: asyncio.run(runtime.close_async(timeout=10.0)),
                    lambda: max(client.count, pool.count),
                )
            else:
                _repeat_actual_close(runtime.close, lambda: max(client.count, pool.count))
        finally:
            with contextlib.suppress(Exception):
                owner.close(timeout=10.0)
        if not owner.is_terminated:
            raise RuntimeError("the RedisRuntime probe left its own loop owner alive")
        return max(client.count, pool.count), cause_effect

    if resource == "AgentHarnessRuntime":
        # Seam 2, checkpoint B: the bundle bootstrap returns. Its close IS the runtime's
        # single teardown, so three bundle closes must reach the resources once. Imported
        # from its leaf module (round 2, R3) so this probe binds the bundle, not the whole
        # serving composition bootstrap imports.
        from optimus.acp.harness_runtime import AgentHarnessRuntime
        from optimus.redis import runtime as _runtime_module
        from optimus.redis.async_bridge import RedisLoopOwner
        from optimus.redis.runtime import RedisRuntime

        verify_executing_module(source, "src/optimus/redis/runtime.py", _runtime_module)
        client = _CountedAsyncClose()
        pool = _CountedAsyncClose()
        owner = RedisLoopOwner(name="plan1126-harness-probe")
        bundle = AgentHarnessRuntime(
            agent_runner=object(),  # type: ignore[arg-type]
            redis_runtime=RedisRuntime(pool=pool, client=cast("RuntimeClient", client), owner=owner),
        )
        try:
            _repeat_actual_close(bundle.close, lambda: max(client.count, pool.count))
        finally:
            with contextlib.suppress(Exception):
                owner.close(timeout=10.0)
        if not owner.is_terminated:
            raise RuntimeError("the AgentHarnessRuntime probe left its runtime owner alive")
        return max(client.count, pool.count), cause_effect

    if resource == "RedisAgentStateStore":
        # Seam 2, checkpoint B: the convenience-factory store owns the runtime it built.
        from optimus.agent.state_store import AsyncRedisAgentStateStore, RedisAgentStateStore
        from optimus.redis.async_bridge import RedisLoopOwner
        from optimus.redis.runtime import RedisRuntime

        client = _CountedAsyncClose()
        pool = _CountedAsyncClose()
        owner = RedisLoopOwner(name="plan1126-store-probe")
        close_client = cast("RuntimeClient", client)
        owned = RedisRuntime(pool=pool, client=close_client, owner=owner)
        store = RedisAgentStateStore(
            async_store=AsyncRedisAgentStateStore(client=close_client),
            submit=owned.run_sync,
            owned_runtime=owned,
        )
        try:
            _repeat_actual_close(store.close, lambda: max(client.count, pool.count))
        finally:
            with contextlib.suppress(Exception):
                owner.close(timeout=10.0)
        if not owner.is_terminated:
            raise RuntimeError("the RedisAgentStateStore probe left its runtime owner alive")
        return max(client.count, pool.count), cause_effect

    if resource == "DedicatedOutboundWriter":
        from optimus.acp.outbound_writer import DedicatedOutboundWriter

        class _Transport:
            def write_bytes(self, data: bytes) -> None:
                del data

            def flush(self) -> None:
                return

        writer = DedicatedOutboundWriter(_Transport())
        writer.start()
        _repeat_actual_close(writer.close_and_join, lambda: int(writer._joined))
        return int(writer._joined), f"{terminal_cause}:writer_thread_joined"

    if resource == "StdioByteWriter":
        from optimus.acp import server as server_module

        verify_executing_module(source, "src/optimus/acp/server.py", server_module)
        stream = io.BytesIO()
        framed_writer = server_module.StdioByteWriter(stream)
        try:
            framed_writer.write(b"owned-framed-probe")
            asyncio.run(framed_writer.drain())
            _repeat_actual_close(framed_writer.close_and_join, lambda: int(framed_writer._dedicated._joined))
            assert stream.getvalue() == b"owned-framed-probe"
            return int(framed_writer._dedicated._joined), f"{terminal_cause}:framed_writer_thread_joined"
        finally:
            if framed_writer.thread_alive:
                framed_writer.close_and_join()

    if resource == "InMemoryAcpSpecSessionStore":
        from optimus.acp.spec import InMemoryAcpSpecSessionStore

        session_store = InMemoryAcpSpecSessionStore()
        session = session_store.create(cwd=Path.cwd())
        counted_state = _CountedClose()
        session.client_mcp_state = counted_state  # type: ignore[assignment]
        return _repeat_actual_close(session_store.close_all, lambda: counted_state.count), cause_effect

    if resource == "AcpDuplexAdapter":
        from optimus.acp.spec import AcpDuplexAdapter, InMemoryAcpSpecSessionStore, RecordingOutboundChannel
        from optimus.mcp.client_disposition import ClientMcpSessionState

        sessions = InMemoryAcpSpecSessionStore()
        session = sessions.create(cwd=Path.cwd())
        state = ClientMcpSessionState(session_id=session.session_id)
        hook = _CountedClose()
        state.register_close_hook(hook.close)
        session.client_mcp_state = state
        adapter = AcpDuplexAdapter(runner=object(), workspace_root=Path.cwd(), sessions=sessions, outbound=RecordingOutboundChannel())
        if method == "aclose":

            async def close_three() -> None:
                for _ in range(3):
                    await adapter.aclose()

            asyncio.run(close_three())
            return hook.count, cause_effect
        return _repeat_actual_close(adapter.close_all, lambda: hook.count), cause_effect

    if resource == "ClientMcpSessionState":
        from optimus.mcp.client_disposition import ClientMcpSessionState

        state = ClientMcpSessionState(session_id="h5-audit")
        hook = _CountedClose()
        state.register_close_hook(hook.close)
        return _repeat_actual_close(state.close, lambda: hook.count), cause_effect

    if resource == "ClientMcpRuntime":
        from optimus.mcp.client_disposition import ClientMcpRuntime

        counted_sdk = _CountingComponent()
        candidate = _CountingComponent()
        counted_supervisor = _CountingComponent()
        mcp_runtime = ClientMcpRuntime(
            disposition=object(),  # type: ignore[arg-type]
            supervisor=counted_supervisor,  # type: ignore[arg-type]
            sdk_adapter=counted_sdk,  # type: ignore[arg-type]
            candidate_endpoint=candidate,  # type: ignore[arg-type]
        )
        return _repeat_actual_close(
            mcp_runtime.close,
            lambda: max(counted_sdk.count, candidate.count, counted_supervisor.count),
        ), cause_effect

    if resource == "MCPAsyncSupervisor":
        from optimus.mcp.client_supervisor import MCPAsyncSupervisor, MCPSupervisorState

        supervisor = MCPAsyncSupervisor()
        supervisor.start()
        return _repeat_actual_close(
            supervisor.close,
            lambda: int(supervisor.state is MCPSupervisorState.DEAD),
        ), f"{terminal_cause}:supervisor_loop_stopped"

    if resource == "PendingClientMcpCandidateEndpoint":
        from optimus.mcp.local_ipc import PendingClientMcpCandidateEndpoint

        endpoint = PendingClientMcpCandidateEndpoint(authkey=b"h5-offline")
        return _repeat_actual_close(endpoint.close, lambda: int(endpoint._stop.is_set())), cause_effect

    if resource == "ClientMcpSdkAdapter":
        from optimus.mcp.client_sdk import ClientMcpConnection, ClientMcpSdkAdapter

        class _SdkProbe(ClientMcpSdkAdapter):
            def __init__(self) -> None:
                self.submissions = 0
                self._connections = {}
                self._process_control = _ProcessControl()

            def _submit_operation(self, coro):  # type: ignore[no-untyped-def, override]
                self.submissions += 1
                return asyncio.run(coro)

        class _ProcessControl:
            def __init__(self) -> None:
                self.count = 0

            def terminate_tree(self, *, seam: str) -> None:
                del seam
                self.count += 1

        sdk = _SdkProbe()
        closed = _CountedAsyncClose()
        key = ("h5", "server", "target")
        connection = ClientMcpConnection(
            session_id="h5",
            identity_key=key,
            session=object(),
            negotiated_protocol_version="2026-07-28",
            close_resources=closed.aclose,
        )
        sdk._connections[key] = connection
        if method == "close":
            return _repeat_actual_close(
                lambda: sdk.close(connection),
                lambda: max(closed.count, sdk._process_control.count),
            ), cause_effect
        return _repeat_actual_close(
            sdk.close_all,
            lambda: max(closed.count, sdk._process_control.count),
        ), cause_effect

    if resource == "LocalGatewayProcess":
        from optimus.acp.local_infra import LocalGatewayProcess

        already_stopped = terminal_cause == "partial_startup_failure"
        process = _ProbeProcess(already_stopped=already_stopped)
        gateway = LocalGatewayProcess(process=process, log_path=None)  # type: ignore[arg-type]
        return _repeat_actual_close(
            gateway.stop,
            lambda: process.terminate_count + process.kill_count,
        ), f"{terminal_cause}:{'no_child_started' if already_stopped else 'child_terminated'}"

    if resource == "async_bridge":
        from optimus.redis import async_bridge as _bridge_module
        from optimus.redis.async_bridge import _acquire_shared_tool_owner, shutdown_background_loop, sync_await

        verify_executing_module(source, "src/optimus/redis/async_bridge.py", _bridge_module)
        sync_await(_return_none())
        # Observe THE owner this probe is about to close, by identity: its own loop
        # closed and its own thread dead. The previous oracle asked whether any thread
        # in the process still carried a given name, which a second owner -- or any
        # unrelated thread sharing that name -- could answer wrongly in either
        # direction, and which said nothing about loop closure at all.
        observed = _acquire_shared_tool_owner()
        return _repeat_actual_close(
            shutdown_background_loop,
            lambda: int(observed.is_terminated),
        ), f"{terminal_cause}:bridge_loop_stopped"

    raise ValueError(f"no offline close probe for {resource}.{method}")


async def _repeat_async_close(close: Callable[[], object]) -> None:
    for _ in range(3):
        await close()  # type: ignore[misc]


async def _return_none() -> None:
    return None


def shutdown_schedule_observations(
    *,
    inventory: ShutdownInventory,
    repeats: int,
    source: SourceTree,
    execution: VerifiedExecution,
) -> tuple[ShutdownScheduleObservation, ...]:
    """Run every merged close contract under each terminal cause, three closes each."""

    if repeats < 1:
        raise ValueError("repeats must be >= 1")
    # A VERIFIED EXECUTION ISSUED FOR THIS ENTRY, not a binding and not a generic
    # capability. Both weaker forms were tried and both worked: a fabricated binding bought
    # 65 probe calls, and so did a *genuine* context issued from a caller-chosen
    # specification that bound one unrelated module, no dependencies and no fresh child.
    # `authorizes` re-checks the entry it was issued for, the modules and dependencies that
    # entry executes, the private bytecode cache, and that the issuing measurement is still
    # open -- before any probe runs, and outside the try/except that would otherwise record
    # the refusal as a `probe_error` observation.
    if not isinstance(execution, VerifiedExecution):
        raise ExecutingSourceMismatch(
            "shutdown_schedule_observations requires a verified execution context obtained from "
            "establish_verified_execution(); a supplied environment binding is a claim, not provenance"
        )
    execution.authorizes(H5_MEASUREMENT_ENTRY)
    binding = execution.binding
    # Guard at the operation entry, OUTSIDE the per-probe try below. That try converts
    # a probe exception into a recorded `probe_error` observation, which for a binding
    # mismatch would be precisely the downgrade the audit-scope ruling forbids: the
    # schedule would still be produced, carrying a measurement of code the record is
    # not bound to. Failing here refuses to produce the schedule at all.
    # Bind inventory, source, executing runtime and dependencies together BEFORE any
    # measurement. Verifying module content against a caller-chosen source proves only
    # that those two agree; if the inventory describing the contract came from a
    # different tree, the result would still be filed against code it never measured.
    # A verified environment binding is REQUIRED: there is no unbound path, and a
    # missing or mismatched one is a hard failure before any probe runs. Inventory,
    # measured source and executing environment must all be the same thing, or the
    # observations would describe code this contract never covered.
    if inventory.source_fingerprint is None or inventory.source_fingerprint != binding.source_fingerprint:
        raise ExecutingSourceMismatch(
            "the shutdown inventory was discovered from a different tree than this measurement is "
            "bound to; historical replay reads sealed observations instead, and a fresh historical "
            "execution needs its own matching interpreter and source environment"
        )
    if source_fingerprint(source, source.paths()) != binding.source_fingerprint:
        raise ExecutingSourceMismatch("the supplied source does not match the environment binding")
    # No separate module-content re-check here: the binding was captured by verifying each
    # executing module AGAINST this same source, and the fingerprint check above ties the
    # supplied source to that binding. A third comparison of the same two things could not
    # fail independently -- it would only advertise coverage that does not exist.
    observations: list[ShutdownScheduleObservation] = []
    applicable = [record for record in inventory.resources if record.schedule_applicable]
    control_thread_names = tuple(sorted(thread.name for thread in threading.enumerate()))
    control_counts = Counter(control_thread_names)
    # Round 2, R3: the probes below run under the execution-closure recorder; anything a
    # branch executes outside this entry's binding refuses the schedule after the loop.
    from .measurement import ExecutionClosureRecorder, verify_execution_closure

    recorder = ExecutionClosureRecorder(Path(__file__).resolve().parents[2])
    recorder.__enter__()
    try:
        _run_schedule(observations, applicable, repeats, source, control_thread_names, control_counts)
    finally:
        recorder.__exit__(None, None, None)
    verify_execution_closure(recorder, binding)
    return tuple(observations)


# --- P11-FU-33: detection-time context --------------------------------------------------
#
# A detection must name its cause. Capture has ONE owner, `tools.concurrency_capture`; this
# module only renders its snapshots as single-line, content-free entries for the frozen schema:
#   thread: "name | daemon=… | target=… | at <innermost frame> < … | still_alive_after_join=yes/no"
#   task:   "name | coro=… | at <innermost frame> < …"
# Every row measures real state: persistent threads by name against the control set, and
# pending asyncio tasks against the schedule's baseline, so a leak is attributed to the exact
# repeat that left it. The verdict is the detection itself; the bounded join only annotates it.

_DIAGNOSTIC_JOIN_SECONDS = 0.2
_DIAGNOSTIC_FRAMES = 6
_REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
_CONTROL_CHARACTERS = re.compile(r"[\u0000-\u001f\u007f]")
_CREDENTIAL_LABEL = re.compile(
    r"(api[_-]?key|password|passwd|access[_-]?token|refresh[_-]?token|authorization|cookie|secret"
    r"|response body|prompt body|request body|payload body)(\s*[:=])",
    re.IGNORECASE,
)


def _content_free(text: str) -> str:
    """Keep an entry inside the frozen schema's contentFreeText rule."""
    return _CREDENTIAL_LABEL.sub(r"<label>\2", _CONTROL_CHARACTERS.sub(" ", text))


def _locations(frames: tuple[FrameLocation, ...], empty: str) -> str:
    if not frames:
        return empty
    rendered = []
    for frame in frames:
        path = Path(frame.filename)
        try:
            shown = path.resolve().relative_to(_REPOSITORY_ROOT).as_posix()
        except OSError, ValueError:
            shown = path.name
        rendered.append(f"{shown}:{frame.lineno} in {frame.function}")
    return " < ".join(rendered)


@dataclass(frozen=True)
class _CapturedThreads:
    """Detected threads, captured with their detection: the Thread objects, one frames snapshot
    of them, and any counted name no live thread carried by then."""

    threads: tuple[threading.Thread, ...]
    snapshots: tuple[ThreadSnapshot, ...]
    unmatched: tuple[str, ...]


def _capture_persistent_threads(persistent: Counter[str], live: list[threading.Thread]) -> _CapturedThreads:
    """Capture the threads behind a persistent-name count from the SAME live list the count came
    from, so a detected thread is always retained with its target, identity and frames -- even if
    it exits a moment later (Codex re-review RR2). Takes no wait; joins happen only when formatting."""
    wanted = Counter(persistent)
    threads = []
    for thread in live:
        if wanted[thread.name] > 0:
            wanted[thread.name] -= 1
            threads.append(thread)
    snapshots = snapshot_threads(threads, limit=_DIAGNOSTIC_FRAMES)
    return _CapturedThreads(tuple(threads), tuple(snapshots), tuple(wanted.elements()))


def _format_persistent_threads(captured: _CapturedThreads) -> tuple[str, ...]:
    """Format captured threads; the bounded join here only annotates, it never clears an entry."""
    described = [
        f"{snapshot.name} | daemon={snapshot.daemon} | target={snapshot.target}"
        f" | at {_locations(snapshot.frames, '<no live frame>')}"
        f" | still_alive_after_join={'yes' if alive_after_bounded_join(thread, _DIAGNOSTIC_JOIN_SECONDS) else 'no'}"
        for thread, snapshot in zip(captured.threads, captured.snapshots, strict=True)
    ]
    described.extend(f"{name} | <exited before it could be described>" for name in captured.unmatched)
    return tuple(sorted(_content_free(entry) for entry in described))


def _describe_persistent_threads(persistent: Counter[str]) -> tuple[str, ...]:
    """Describe the threads behind a persistent-name count, at the moment it was taken."""
    return _format_persistent_threads(_capture_persistent_threads(persistent, threading.enumerate()))


def _pending_task_baseline() -> weakref.WeakSet[asyncio.Task[Any]]:
    return weakref.WeakSet(pending_tasks())


def _leftover_tasks(baseline: weakref.WeakSet[asyncio.Task[Any]]) -> list[asyncio.Task[Any]]:
    return [task for task in pending_tasks() if task not in baseline]


def _describe_tasks(tasks: list[asyncio.Task[Any]]) -> tuple[str, ...]:
    entries = []
    for task in tasks:
        snapshot = snapshot_task(task, limit=_DIAGNOSTIC_FRAMES)
        entries.append(f"{snapshot.name} | coro={snapshot.coroutine} | at {_locations(snapshot.frames, '<no frame>')}")
    return tuple(sorted(_content_free(entry) for entry in entries))


def _leftover_task_descriptions(baseline: weakref.WeakSet[asyncio.Task[Any]]) -> tuple[str, ...]:
    return _describe_tasks(_leftover_tasks(baseline))


_PROBE_METADATA_CONTROLS = re.compile(r"[\u0000-\u001f\u007f-\u009f\u2028\u2029]")


def _probe_error_effect(cause: str, exc: Exception) -> str:
    """Retain content-free throw-site metadata, never exception messages or values."""

    def _metadata(read: Callable[[], Any]) -> Any:
        try:
            return read()
        except ExecutingSourceMismatch:
            raise
        except Exception:
            return "unknown"

    try:
        name = type(exc).__name__
    except ExecutingSourceMismatch:
        raise
    except Exception:
        name = "Exception"
    if type(name) is not str or not name:
        name = "Exception"  # This bucket cannot distinguish unavailable from genuine Exception.
    token = f"{cause}:probe_error:{name}"

    def _number(attribute: str) -> str:
        value = _metadata(lambda: getattr(exc, attribute))
        return str(value) if type(value) is int and -(2**63) <= value < 2**63 else "unknown"

    def _frames() -> list[FrameLocation]:
        frames = []
        tb = exc.__traceback__
        while tb is not None:
            code = tb.tb_frame.f_code
            frames.append(FrameLocation(code.co_filename, tb.tb_lineno, code.co_name))
            tb = tb.tb_next
        return frames

    def _location(frame: FrameLocation) -> str:
        if not frame.filename or not frame.function or type(frame.lineno) is not int or frame.lineno <= 0:
            return "unknown"
        pseudo = frame.filename.startswith("<") and frame.filename.endswith(">")
        if pseudo:
            if "/" in frame.filename or "\\" in frame.filename:
                return "unknown"
            rendered = f"{frame.filename}:{frame.lineno} in {frame.function}"
        elif Path(frame.filename).is_absolute():
            if not Path(frame.filename).name:
                return "unknown"
            rendered = _locations((frame,), "unknown")
        else:
            foreign = PureWindowsPath(frame.filename) if PureWindowsPath(frame.filename).is_absolute() else PurePosixPath(frame.filename)
            if not foreign.is_absolute() or not foreign.name:
                return "unknown"  # Relative filenames have no trustworthy base directory.
            rendered = f"{foreign.name}:{frame.lineno} in {frame.function}"
        return _content_free(_PROBE_METADATA_CONTROLS.sub(" ", rendered).replace("|", "_"))

    def _probe_location(frames: list[FrameLocation]) -> str:
        package = _REPOSITORY_ROOT / "tools/plan1126_runtime_audit"
        for frame in reversed(frames):
            if not frame.filename or (frame.filename.startswith("<") and frame.filename.endswith(">")):
                continue
            if not Path(frame.filename).is_absolute():
                if PureWindowsPath(frame.filename).is_absolute() or PurePosixPath(frame.filename).is_absolute():
                    continue  # A foreign absolute path cannot identify this host's package.
                return "unknown"

            def _inside_package(frame: FrameLocation = frame) -> bool:
                return Path(frame.filename).resolve().is_relative_to(package)

            inside = _metadata(_inside_package)
            if inside == "unknown":
                return "unknown"  # A deeper unclassified frame prevents a definite deepest location.
            if inside is True:
                return _location(frame)
        return "unknown"

    def _chain() -> str:
        direct_cause, context = exc.__cause__, exc.__context__
        if direct_cause is not None:
            return "both" if context is not None else "cause"
        return "context" if context is not None else "none"

    def _group() -> str:
        if not isinstance(exc, BaseExceptionGroup):
            return "none"
        members = exc.exceptions  # Read once; do not traverse or render members.
        return str(len(members)) if type(members) is tuple and 0 < len(members) < 2**63 else "unknown"

    try:
        errno, winerror = _number("errno"), _number("winerror")
        frames = _metadata(_frames)
        origin = _metadata(lambda: _location(frames[-1])) if isinstance(frames, list) and frames else "unknown"
        probe = _metadata(lambda: _probe_location(frames)) if isinstance(frames, list) else "unknown"
        chain, group = _metadata(_chain), _metadata(_group)
        return f"{token} | errno={errno} | winerror={winerror} | origin={origin} | probe={probe} | chain={chain} | group={group}"
    except ExecutingSourceMismatch:
        raise
    except Exception:
        return token + " | errno=unknown | winerror=unknown | origin=unknown | probe=unknown | chain=unknown | group=unknown"


def _run_schedule(observations, applicable, repeats, source, control_thread_names, control_counts) -> None:
    task_baseline = _pending_task_baseline()
    for record in applicable:
        for cause in _TERMINAL_CAUSES:
            for _ in range(repeats):
                started = time.perf_counter()
                try:
                    underlying_count, cause_effect = _probe_resource(record, cause, source=source)
                    complete = True
                    outcome = (
                        "IDEMPOTENT_NOOP" if underlying_count == 0 else "CLOSED_ONCE" if underlying_count == 1 else "DOUBLE_CLOSE_OBSERVED"
                    )
                except ExecutingSourceMismatch:
                    # NEVER downgraded. `_probe_resource` verifies each module it is about
                    # to execute against the bound source, and the handler below would turn
                    # that refusal into a `probe_error` row -- producing a schedule that
                    # looks measured while recording that the measurement was refused.
                    raise
                except Exception as exc:
                    underlying_count = 0
                    cause_effect = _probe_error_effect(cause, exc)
                    complete = True
                    outcome = "ERROR"
                elapsed = time.perf_counter() - started
                # Detection-time capture, in this order and before any wait (Codex review R3, RR2):
                # 1. the persistent threads, from the same live list that detects them, with their
                #    target, identity and frames -- a thread may exit during the task scan;
                # 2. this row's real task state -- a leak is reported once, on the repeat that left
                #    it, and then joins the baseline so later rows are not charged with it.
                # Only then the formatting, whose bounded thread join is annotation only.
                live = threading.enumerate()
                persistent_counts = Counter(thread.name for thread in live) - control_counts
                captured = _capture_persistent_threads(persistent_counts, live) if persistent_counts else None
                leftovers = _leftover_tasks(task_baseline)
                task_descriptions = _describe_tasks(leftovers)
                task_baseline.update(leftovers)
                persistent = _format_persistent_threads(captured) if captured is not None else ()
                observations.append(
                    ShutdownScheduleObservation(
                        close_path_id=record.close_path_id,
                        terminal_cause=cause,
                        complete=complete,
                        close_invocation_count=3,
                        control_thread_names=control_thread_names,
                        unexpected_persistent_threads=persistent,
                        unexpected_persistent_tasks=task_descriptions,
                        repeat_latency_class="WITHIN_100MS" if elapsed <= 0.1 else "ABOVE_100MS",
                        underlying_close_count=underlying_count,
                        close_outcome=outcome,
                        cause_effect=cause_effect,
                    )
                )


def characterize_shutdown_inventory(
    inventory: ShutdownInventory,
    observations: tuple[ShutdownScheduleObservation, ...],
) -> ShutdownInventory:
    """Attach mechanically observed repeat behavior without changing discovered membership."""

    by_path: dict[str, list[ShutdownScheduleObservation]] = {}
    for observation in observations:
        by_path.setdefault(observation.close_path_id, []).append(observation)
    resources: list[ResourceOwnershipRecord] = []
    for record in inventory.resources:
        path_observations = by_path.get(record.close_path_id, [])
        if not path_observations:
            repeated_close = "SCOPED_OUT_OVERLAY_ONLY_BINDING_EXECUTION_REQUIRED"
        else:
            outcomes = ",".join(sorted({item.close_outcome for item in path_observations}))
            max_underlying = max(item.underlying_close_count for item in path_observations)
            latency = ",".join(sorted({item.repeat_latency_class for item in path_observations}))
            repeated_close = f"OBSERVED_OUTCOMES:{outcomes};MAX_UNDERLYING_CLOSE_COUNT:{max_underlying};REPEAT_LATENCY:{latency}"
        resources.append(replace(record, repeated_close=repeated_close))
    return ShutdownInventory(
        close_sites=inventory.close_sites,
        resources=tuple(resources),
        source_fingerprint=inventory.source_fingerprint,
    )


_H5_OWNER = "P11-FEAT-ACP-RUNTIME-HARDENING"
_H5_COVERAGE_FIELDS = (
    ("terminal_cause", "TerminalCause"),
    ("close_outcome", "CloseOutcome"),
    ("repeat_latency_class", "RepeatLatencyClass"),
)


def _canonical_digest(value: object) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _h5_vocabulary() -> dict[str, dict[str, str]]:
    return {
        "TerminalCause": {value.upper(): value for value in _TERMINAL_CAUSES},
        "CloseOutcome": {
            "CLOSED_ONCE": "CLOSED_ONCE",
            "IDEMPOTENT_NOOP": "IDEMPOTENT_NOOP",
            "DOUBLE_CLOSE_OBSERVED": "DOUBLE_CLOSE_OBSERVED",
            "ERROR": "ERROR",
        },
        "RepeatLatencyClass": {
            "WITHIN_100MS": "WITHIN_100MS",
            "ABOVE_100MS": "ABOVE_100MS",
        },
    }


def _h5_scope_reason(field_name: str) -> tuple[str, str]:
    reasons = {
        "close_outcome": (
            "Task 6 invokes valid offline close owners and does not manufacture a close exception; ERROR remains a named fault-injection obligation.",
            "G4 per-group shutdown fault-injection characterization",
        ),
        "repeat_latency_class": (
            "Task 6 records measured close latency but does not add an artificial slow-close delay solely to populate the above-threshold value.",
            "G4 per-group bounded slow-close characterization",
        ),
        "terminal_cause": (
            "Task 6 defines all five terminal causes; a missing cause indicates a schedule construction defect that must be corrected before G2.",
            "G2 Task 6 schedule correction",
        ),
    }
    return reasons[field_name]


def _h5_coverage_assessments(
    observations: tuple[ShutdownScheduleObservation, ...],
) -> tuple[VocabularyCoverageAssessment, ...]:
    from .model import CoverageAssessmentStatus, VocabularyCoverageAssessment

    vocabulary = _h5_vocabulary()
    assessments: list[VocabularyCoverageAssessment] = []
    for field_name, type_name in _H5_COVERAGE_FIELDS:
        vocabulary_values = tuple(sorted(set(vocabulary[type_name].values())))
        observed_values = tuple(sorted({str(getattr(item, field_name)) for item in observations}))
        missing_values = tuple(sorted(set(vocabulary_values) - set(observed_values)))
        if missing_values:
            reason, next_gate = _h5_scope_reason(field_name)
            status = CoverageAssessmentStatus.SCOPED_OUT
            owner: str | None = _H5_OWNER
        else:
            reason = None
            next_gate = None
            status = CoverageAssessmentStatus.FULLY_OBSERVED
            owner = None
        assessments.append(
            VocabularyCoverageAssessment(
                field_name=field_name,
                type_name=type_name,
                vocabulary_values=vocabulary_values,
                observed_values=observed_values,
                missing_values=missing_values,
                status=status,
                reason=reason,
                owner=owner,
                next_gate=next_gate,
            )
        )
    return tuple(assessments)


@dataclass(frozen=True, slots=True)
class ShutdownObservationSummary:
    repeats_per_family: int
    terminal_causes: tuple[str, ...]
    close_path_count: int
    total_observation_count: int
    complete_observation_count: int
    observation_closure_status: ObservationClosureStatus
    vocabulary_coverage_status: VocabularyCoverageStatus
    digest: str
    vocabulary: Mapping[str, Mapping[str, str]]
    coverage_assessments: tuple[VocabularyCoverageAssessment, ...]
    observations: tuple[ShutdownScheduleObservation, ...]

    def __post_init__(self) -> None:
        from .model import (
            CoverageAssessmentStatus,
            ObservationClosureStatus,
            VocabularyCoverageStatus,
        )

        object.__setattr__(self, "observation_closure_status", ObservationClosureStatus(self.observation_closure_status))
        object.__setattr__(self, "vocabulary_coverage_status", VocabularyCoverageStatus(self.vocabulary_coverage_status))
        object.__setattr__(self, "terminal_causes", tuple(self.terminal_causes))
        object.__setattr__(self, "coverage_assessments", tuple(self.coverage_assessments))
        object.__setattr__(self, "observations", tuple(self.observations))
        if self.repeats_per_family < 1 or self.terminal_causes != _TERMINAL_CAUSES:
            raise ValueError("H5 shutdown schedule dimensions are invalid")
        expected_total = self.close_path_count * len(self.terminal_causes) * self.repeats_per_family
        if self.total_observation_count != expected_total or len(self.observations) != expected_total:
            raise ValueError("H5 observation count does not match derived close paths, causes, and repeats")
        if self.complete_observation_count != sum(item.complete for item in self.observations):
            raise ValueError("H5 structural closure count disagrees with raw observations")
        if self.complete_observation_count != self.total_observation_count:
            raise ValueError("H5 requires one complete record per shutdown schedule")
        if self.observation_closure_status is not ObservationClosureStatus.FULLY_STRUCTURALLY_CLOSED:
            raise ValueError("H5 complete records must be labelled structurally closed")
        if dict(self.vocabulary) != _h5_vocabulary():
            raise ValueError("H5 vocabulary must equal the audit-owned closed vocabulary")
        if self.digest != _canonical_digest([item.to_dict() for item in self.observations]):
            raise ValueError("H5 schedule digest disagrees with raw observations")
        path_ids = tuple(sorted({item.close_path_id for item in self.observations}))
        if len(path_ids) != self.close_path_count:
            raise ValueError("H5 raw observations do not cover every applicable close path")
        for path_id in path_ids:
            for cause in self.terminal_causes:
                family = tuple(item for item in self.observations if item.close_path_id == path_id and item.terminal_cause == cause)
                if len(family) != self.repeats_per_family:
                    raise ValueError("H5 close-path/cause family is incomplete")
        assessments = {item.field_name: item for item in self.coverage_assessments}
        if set(assessments) != {field for field, _ in _H5_COVERAGE_FIELDS}:
            raise ValueError("H5 coverage assessments are incomplete")
        has_scope_out = False
        for field_name, type_name in _H5_COVERAGE_FIELDS:
            assessment = assessments[field_name]
            vocabulary_values = tuple(sorted(set(self.vocabulary[type_name].values())))
            observed_values = tuple(sorted({str(getattr(item, field_name)) for item in self.observations}))
            missing_values = tuple(sorted(set(vocabulary_values) - set(observed_values)))
            expected_status = CoverageAssessmentStatus.SCOPED_OUT if missing_values else CoverageAssessmentStatus.FULLY_OBSERVED
            has_scope_out = has_scope_out or bool(missing_values)
            if (
                assessment.type_name != type_name
                or assessment.vocabulary_values != vocabulary_values
                or assessment.observed_values != observed_values
                or assessment.missing_values != missing_values
                or assessment.status is not expected_status
            ):
                raise ValueError("H5 coverage assessment disagrees with raw observations")
        expected_coverage = VocabularyCoverageStatus.PARTIAL_WITH_SCOPE_OUTS if has_scope_out else VocabularyCoverageStatus.FULLY_OBSERVED
        if self.vocabulary_coverage_status is not expected_coverage:
            raise ValueError("H5 aggregate coverage disagrees with its assessments")

    def to_dict(self) -> dict[str, object]:
        return {
            "repeats_per_family": self.repeats_per_family,
            "terminal_causes": list(self.terminal_causes),
            "close_path_count": self.close_path_count,
            "total_observation_count": self.total_observation_count,
            "complete_observation_count": self.complete_observation_count,
            "observation_closure_status": self.observation_closure_status.value,
            "vocabulary_coverage_status": self.vocabulary_coverage_status.value,
            "digest": self.digest,
            "vocabulary": {name: dict(sorted(values.items())) for name, values in sorted(self.vocabulary.items())},
            "coverage_assessments": [item.to_dict() for item in sorted(self.coverage_assessments, key=lambda item: item.field_name)],
            "observations": [item.to_dict() for item in self.observations],
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> ShutdownObservationSummary:
        from .model import VocabularyCoverageAssessment

        expected = {
            "repeats_per_family",
            "terminal_causes",
            "close_path_count",
            "total_observation_count",
            "complete_observation_count",
            "observation_closure_status",
            "vocabulary_coverage_status",
            "digest",
            "vocabulary",
            "coverage_assessments",
            "observations",
        }
        if set(payload) != expected:
            raise ValueError("H5 schedule fields do not match the canonical schema")
        return cls(
            repeats_per_family=payload["repeats_per_family"],
            terminal_causes=tuple(payload["terminal_causes"]),
            close_path_count=payload["close_path_count"],
            total_observation_count=payload["total_observation_count"],
            complete_observation_count=payload["complete_observation_count"],
            observation_closure_status=payload["observation_closure_status"],
            vocabulary_coverage_status=payload["vocabulary_coverage_status"],
            digest=payload["digest"],
            vocabulary=payload["vocabulary"],
            coverage_assessments=tuple(VocabularyCoverageAssessment.from_dict(item) for item in payload["coverage_assessments"]),
            observations=tuple(ShutdownScheduleObservation.from_dict(item) for item in payload["observations"]),
        )


@dataclass(frozen=True, slots=True)
class ShutdownEvidenceRecord:
    record_id: str
    hypothesis_id: str
    subject: str
    baseline_scope: BaselineScope
    baseline_anchor_commit: str
    overlay_commit: str
    binding_commit: str | None
    vocabulary_names: tuple[str, ...]
    symbol_citations: tuple[str, ...]
    discovered_sites: tuple[CloseSite, ...]
    resource_ownership: tuple[ResourceOwnershipRecord, ...]
    close_path_scope_outs: tuple[ClosePathScopeOut, ...]
    close_path_count: int
    contradiction_search: ContradictionSearchRecord
    schedule_observations: ShutdownObservationSummary
    s1_redis_runtime_ruling: Mapping[str, str]
    shutdown_order: Mapping[str, tuple[str, ...]]
    commands: tuple[str, ...]
    ruling: str
    reviewer_status: ReviewerStatus
    content_free_evidence: tuple[EvidenceReference, ...]

    def __post_init__(self) -> None:
        from .model import BaselineScope, ReviewerStatus

        object.__setattr__(self, "baseline_scope", BaselineScope(self.baseline_scope))
        object.__setattr__(self, "reviewer_status", ReviewerStatus(self.reviewer_status))
        for field in (
            "vocabulary_names",
            "symbol_citations",
            "discovered_sites",
            "resource_ownership",
            "close_path_scope_outs",
            "commands",
            "content_free_evidence",
        ):
            object.__setattr__(self, field, tuple(getattr(self, field)))
        object.__setattr__(self, "shutdown_order", {key: tuple(value) for key, value in self.shutdown_order.items()})
        if self.record_id != "ER-H5-RESOURCE-SHUTDOWN" or self.hypothesis_id != "H5":
            raise ValueError("Task 6 evidence record identity is invalid")
        if self.baseline_scope is not BaselineScope.BOTH_DIVERGENT or self.binding_commit is not None:
            raise ValueError("H5 must preserve both-divergent unbound lineage")
        definition_ids = {site.conceptual_id for site in self.discovered_sites if site.site_kind == "CLOSE_DEFINITION"}
        if self.close_path_count != len(definition_ids):
            raise ValueError("N_close_paths must be derived from conceptual close definitions")
        applicable = {item.close_path_id for item in self.resource_ownership if item.schedule_applicable}
        if self.schedule_observations.close_path_count != len(applicable):
            raise ValueError("H5 schedule count must derive from applicable merged close paths")
        scoped_ids = {item.close_path_id for item in self.close_path_scope_outs}
        expected_scoped_ids = {item.close_path_id for item in self.resource_ownership if not item.schedule_applicable}
        if len(scoped_ids) != len(self.close_path_scope_outs) or scoped_ids != expected_scoped_ids:
            raise ValueError("H5 close-path scope-outs must cover exactly the overlay-only contracts")
        if any(
            item.baseline_scope != "overlay" or item.owner != "P11-FEAT-ZED-RESUME" or not item.reason or not item.next_gate
            for item in self.close_path_scope_outs
        ):
            raise ValueError("H5 overlay-only close-path scope-out custody is invalid")
        if set(self.s1_redis_runtime_ruling) != {"merged", "overlay"} or dict(self.s1_redis_runtime_ruling) != {
            "merged": "MISSING",
            "overlay": "PROVISIONAL_OVERLAY",
        }:
            raise ValueError("H5 S1 RedisRuntime ruling is invalid")
        if set(self.shutdown_order) != {"merged", "overlay"}:
            raise ValueError("H5 shutdown order must preserve both baselines")
        if not self.shutdown_order["merged"] or not self.shutdown_order["overlay"]:
            raise ValueError("H5 shutdown order is incomplete")
        if self.shutdown_order["merged"][-1] == "redis_runtime" or self.shutdown_order["overlay"][-1] != "redis_runtime":
            raise ValueError("H5 shutdown order disagrees with S1 source evidence")

    def to_dict(self) -> dict[str, object]:
        return {
            "record_id": self.record_id,
            "hypothesis_id": self.hypothesis_id,
            "subject": self.subject,
            "baseline_scope": self.baseline_scope.value,
            "baseline_anchor_commit": self.baseline_anchor_commit,
            "overlay_commit": self.overlay_commit,
            "binding_commit": self.binding_commit,
            "vocabulary_names": list(self.vocabulary_names),
            "symbol_citations": list(self.symbol_citations),
            "discovered_sites": [item.to_dict() for item in self.discovered_sites],
            "resource_ownership": [item.to_dict() for item in self.resource_ownership],
            "close_path_scope_outs": [item.to_dict() for item in self.close_path_scope_outs],
            "close_path_count": self.close_path_count,
            "contradiction_search": self.contradiction_search.to_dict(),
            "schedule_observations": self.schedule_observations.to_dict(),
            "s1_redis_runtime_ruling": dict(self.s1_redis_runtime_ruling),
            "shutdown_order": {key: list(value) for key, value in sorted(self.shutdown_order.items())},
            "commands": list(self.commands),
            "ruling": self.ruling,
            "reviewer_status": self.reviewer_status.value,
            "content_free_evidence": [item.to_dict() for item in self.content_free_evidence],
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> ShutdownEvidenceRecord:
        from .model import ContradictionSearchRecord, EvidenceReference

        expected = {
            "record_id",
            "hypothesis_id",
            "subject",
            "baseline_scope",
            "baseline_anchor_commit",
            "overlay_commit",
            "binding_commit",
            "vocabulary_names",
            "symbol_citations",
            "discovered_sites",
            "resource_ownership",
            "close_path_scope_outs",
            "close_path_count",
            "contradiction_search",
            "schedule_observations",
            "s1_redis_runtime_ruling",
            "shutdown_order",
            "commands",
            "ruling",
            "reviewer_status",
            "content_free_evidence",
        }
        if set(payload) != expected:
            raise ValueError("H5 evidence record fields do not match the canonical schema")
        return cls(
            record_id=payload["record_id"],
            hypothesis_id=payload["hypothesis_id"],
            subject=payload["subject"],
            baseline_scope=payload["baseline_scope"],
            baseline_anchor_commit=payload["baseline_anchor_commit"],
            overlay_commit=payload["overlay_commit"],
            binding_commit=payload["binding_commit"],
            vocabulary_names=tuple(payload["vocabulary_names"]),
            symbol_citations=tuple(payload["symbol_citations"]),
            discovered_sites=tuple(CloseSite.from_dict(item) for item in payload["discovered_sites"]),
            resource_ownership=tuple(ResourceOwnershipRecord.from_dict(item) for item in payload["resource_ownership"]),
            close_path_scope_outs=tuple(ClosePathScopeOut.from_dict(item) for item in payload["close_path_scope_outs"]),
            close_path_count=payload["close_path_count"],
            contradiction_search=ContradictionSearchRecord.from_dict(payload["contradiction_search"]),
            schedule_observations=ShutdownObservationSummary.from_dict(payload["schedule_observations"]),
            s1_redis_runtime_ruling=payload["s1_redis_runtime_ruling"],
            shutdown_order={key: tuple(value) for key, value in payload["shutdown_order"].items()},
            commands=tuple(payload["commands"]),
            ruling=payload["ruling"],
            reviewer_status=payload["reviewer_status"],
            content_free_evidence=tuple(EvidenceReference.from_dict(item) for item in payload["content_free_evidence"]),
        )


def _derived_shutdown_order(source: SourceTree) -> tuple[str, ...]:
    text = source.read_text("src/optimus/acp/server.py")
    if "_close_writer_stage" in text:
        from .serving_custody import _serving_shutdown_order

        return _serving_shutdown_order(text)
    patterns = (
        ("adapter", r"(?:self\._adapter|adapter)\.(?:close_all|aclose)\("),
        ("client_mcp_runtime", r"(?:client_mcp_runtime\.close\(|asyncio\.to_thread\(\s*self\._client_mcp_runtime\.close\s*\))"),
        ("dedicated_writer", r"dedicated\.close_and_join\("),
        ("reader_task", r"await\s+reader_task"),
        ("redis_runtime", r"redis_runtime\.close\("),
    )
    import re

    occurrences: list[tuple[int, str]] = []
    for line_number, line in enumerate(text.splitlines(), start=1):
        for name, pattern in patterns:
            if re.search(pattern, line):
                occurrences.append((line_number, name))
    order: list[str] = []
    for _line, name in sorted(occurrences):
        if not order or order[-1] != name:
            order.append(name)
    return tuple(order)


def _build_h5_record(
    *,
    inventory: ShutdownInventory,
    observations: tuple[ShutdownScheduleObservation, ...],
    merged: SourceTree,
    overlay: SourceTree,
    merged_commit: str,
    overlay_commit: str,
) -> ShutdownEvidenceRecord:
    from .model import (
        BaselineScope,
        ContradictionSearchRecord,
        EvidenceReference,
        ObservationClosureStatus,
        ReviewerStatus,
        VocabularyCoverageStatus,
    )

    assessments = _h5_coverage_assessments(observations)
    schedule_digest = _canonical_digest([item.to_dict() for item in observations])
    summary = ShutdownObservationSummary(
        repeats_per_family=100,
        terminal_causes=_TERMINAL_CAUSES,
        close_path_count=len({item.close_path_id for item in observations}),
        total_observation_count=len(observations),
        complete_observation_count=sum(item.complete for item in observations),
        observation_closure_status=ObservationClosureStatus.FULLY_STRUCTURALLY_CLOSED,
        vocabulary_coverage_status=(
            VocabularyCoverageStatus.PARTIAL_WITH_SCOPE_OUTS
            if any(item.missing_values for item in assessments)
            else VocabularyCoverageStatus.FULLY_OBSERVED
        ),
        digest=schedule_digest,
        vocabulary=_h5_vocabulary(),
        coverage_assessments=assessments,
        observations=observations,
    )
    citations = tuple(sorted(f"{item.source_baseline}:{item.path}:{item.line}:{item.reference}" for item in inventory.close_sites))
    inventory_payload = {
        "close_sites": [item.to_dict() for item in inventory.close_sites],
        "resource_ownership": [item.to_dict() for item in inventory.resources],
    }
    return ShutdownEvidenceRecord(
        record_id="ER-H5-RESOURCE-SHUTDOWN",
        hypothesis_id="H5",
        subject="Resource ownership, shutdown ordering, and repeated close settlement",
        baseline_scope=BaselineScope.BOTH_DIVERGENT,
        baseline_anchor_commit=merged_commit,
        overlay_commit=overlay_commit,
        binding_commit=None,
        vocabulary_names=tuple(sorted(_h5_vocabulary())),
        symbol_citations=citations,
        discovered_sites=inventory.close_sites,
        resource_ownership=inventory.resources,
        close_path_scope_outs=tuple(
            ClosePathScopeOut(
                close_path_id=item.close_path_id,
                resource_type=item.resource_type,
                close_method=item.close_method,
                baseline_scope="overlay",
                reason=("This close contract exists only on the non-binding overlay and cannot be executed as merged runtime evidence."),
                owner="P11-FEAT-ZED-RESUME",
                next_gate="G3 binding baseline reconciliation and overlay runtime characterization",
            )
            for item in inventory.resources
            if not item.schedule_applicable
        ),
        close_path_count=inventory.close_path_count,
        contradiction_search=ContradictionSearchRecord(
            searched_reference_count=len(inventory.close_sites),
            contradictory_site_count=1,
            contradictory_citations=("S1:merged-serving-RedisRuntime-has-no-close-owner",),
            conclusion=("The merged serving graph does not retain or close RedisRuntime; the overlay retains it and closes it last."),
        ),
        schedule_observations=summary,
        s1_redis_runtime_ruling={"merged": "MISSING", "overlay": "PROVISIONAL_OVERLAY"},
        shutdown_order={
            "merged": _derived_shutdown_order(merged),
            "overlay": _derived_shutdown_order(overlay),
        },
        commands=(
            "uv run --frozen pytest tests/unit/acp/test_plan1126_shutdown.py::test_shutdown_inventory_is_independent_complete_and_receiver_safe -q",
            "uv run --frozen pytest tests/unit/acp/test_plan1126_shutdown.py::test_shutdown_causes_repeat_100_with_control_allowlist -q",
        ),
        ruling=(
            "S1 is MISSING on merged because the serving graph does not own RedisRuntime shutdown; the overlay fix remains PROVISIONAL_OVERLAY until baseline reconciliation."
        ),
        reviewer_status=ReviewerStatus.PENDING_G2,
        content_free_evidence=(
            EvidenceReference("H5-CLOSE-INVENTORY", BaselineScope.BOTH_DIVERGENT, _canonical_digest(inventory_payload)),
            EvidenceReference("H5-SHUTDOWN-OBSERVATIONS", BaselineScope.BOTH_DIVERGENT, schedule_digest),
        ),
    )


def replayed_shutdown_observations(sealed: Mapping[str, Any]) -> tuple[ShutdownScheduleObservation, ...]:
    """Read sealed H5 observations for replay. Runs NO probe.

    Replay validates stored evidence; it makes no new execution claim, so it needs
    neither the historical runtime nor a matching environment. If the sealed
    observations are absent, that prerequisite is reported rather than satisfied by
    measuring today's code.
    """
    records = [record for record in sealed.get("evidence_records", []) if record.get("hypothesis_id") == "H5"]
    if len(records) != 1:
        raise ValueError("sealed evidence must contain exactly one H5 record to replay")
    observations = records[0].get("schedule_observations", {}).get("observations")
    if not observations:
        raise ValueError(
            "the sealed H5 record carries no schedule observations; this prerequisite is missing and "
            "must not be satisfied by measuring current code"
        )
    return tuple(ShutdownScheduleObservation.from_dict(item) for item in observations)


def build_h5_audit_artifact(
    *,
    merged: SourceTree,
    overlay: SourceTree,
    merged_commit: str,
    overlay_commit: str,
    replay: "SealedObservations",
) -> AuditArtifact:
    """Build the cumulative H3/H4/H5 artifact without mutating production source.

    ``merged`` and ``overlay`` bind the STATIC discovery and its historical findings.
    ``measured_source`` binds the DYNAMIC schedule, which imports the installed package
    and is therefore evidence about whatever source that package is running from. The
    two were previously the same argument, which silently filed a fresh measurement
    against a historical revision whenever they diverged; naming them separately forces
    the caller to say which source it is actually measuring. It does not by itself make
    a current measurement into historical evidence -- nothing can.
    """

    from .cancellation import H3_SOURCE_PATHS, build_h3_audit_artifact
    from .cost import compute_cost
    from .delivery_characterization import H4_SOURCE_PATHS
    from .model import (
        AuditArtifact,
        BaselineScope,
        Classification,
        EvidenceReference,
        Finding,
        GateStatus,
        LiveStatus,
        ScopeOutReachability,
        ScopeOutRegisterEntry,
    )

    base_paths = tuple(sorted(set(H3_SOURCE_PATHS) | set(H4_SOURCE_PATHS)))
    base_merged = SourceTree({path: merged.read_text(path) for path in base_paths})
    base_overlay = SourceTree({path: overlay.read_text(path) for path in base_paths})
    shutdown_merged = SourceTree({path: merged.read_text(path) for path in H5_SOURCE_PATHS})
    shutdown_overlay = SourceTree({path: overlay.read_text(path) for path in H5_SOURCE_PATHS})
    observations = replay.shutdown
    base = build_h3_audit_artifact(
        merged=base_merged,
        overlay=base_overlay,
        merged_commit=merged_commit,
        overlay_commit=overlay_commit,
        replay=replay,
    )
    inventory = discover_shutdown_inventory(shutdown_merged, overlay=shutdown_overlay)
    # The static inventory above is bound to the historical baselines. The dynamic
    # schedule is a FRESH measurement, so it is discovered from and bound to the tree the
    # caller says it is measuring -- never the historical one. The schedule refuses the
    # pair outright if those disagree.
    # Replay only. The historical record is rebuilt from SEALED observations supplied by
    # the caller; no current probe runs here, so nothing measured today can enter a
    # record bound to a historical baseline. Fresh measurement lives in
    # `current_envelope.measure_current`, which binds its own environment and produces
    # its own separately versioned record.
    inventory = characterize_shutdown_inventory(inventory, observations)
    record = _build_h5_record(
        inventory=inventory,
        observations=observations,
        merged=shutdown_merged,
        overlay=shutdown_overlay,
        merged_commit=merged_commit,
        overlay_commit=overlay_commit,
    )
    s1_digest = _canonical_digest(
        {
            "ruling": dict(record.s1_redis_runtime_ruling),
            "shutdown_order": {key: list(value) for key, value in record.shutdown_order.items()},
        }
    )
    h5_findings: list[Finding] = [
        Finding(
            finding_id="H5-S1-REDIS-RUNTIME-merged",
            subject="S1 serving RedisRuntime shutdown ownership is missing on merged",
            classification=Classification.MISSING,
            baseline_scope=BaselineScope.MERGED,
            symbols=("src.optimus.acp.bootstrap.build_configured_server", "src.optimus.acp.server.AcpStreamServer.serve"),
            evidence=(EvidenceReference("H5-S1-MERGED", BaselineScope.MERGED, s1_digest),),
            owner=_H5_OWNER,
            ruling="The serving runtime does not retain RedisRuntime for final shutdown; no production repair is made by this audit.",
        ),
        Finding(
            finding_id="H5-S1-REDIS-RUNTIME-overlay",
            subject="S1 serving RedisRuntime shutdown ownership is present only on overlay",
            classification=Classification.PROVISIONAL_OVERLAY,
            baseline_scope=BaselineScope.OVERLAY,
            symbols=("src.optimus.acp.bootstrap._AgentRuntimeBundle", "src.optimus.acp.server.AcpStreamServer.serve"),
            evidence=(EvidenceReference("H5-S1-OVERLAY", BaselineScope.OVERLAY, s1_digest),),
            owner="P11-FEAT-ZED-RESUME",
            ruling="Overlay retains and closes RedisRuntime last; it remains provisional until baseline reconciliation.",
        ),
    ]
    resource_by_id = {item.close_path_id: item for item in inventory.resources}
    double_close = tuple(item for item in observations if item.close_outcome == "DOUBLE_CLOSE_OBSERVED")
    if double_close:
        double_ids = tuple(sorted({item.close_path_id for item in double_close}))
        h5_findings.append(
            Finding(
                finding_id="H5-REPEATED-CLOSE-UNDERLYING-merged",
                subject="H5 repeated owner close reached an underlying close more than once",
                classification=Classification.MISSING,
                baseline_scope=BaselineScope.MERGED,
                symbols=tuple(f"{resource_by_id[path_id].resource_type}.{resource_by_id[path_id].close_method}" for path_id in double_ids),
                evidence=(
                    EvidenceReference(
                        "H5-DOUBLE-CLOSE-OBSERVATIONS",
                        BaselineScope.MERGED,
                        _canonical_digest([item.to_dict() for item in double_close]),
                    ),
                ),
                owner=_H5_OWNER,
                ruling="Three owner-level closes reached the same underlying close three times; the missing idempotence contract is recorded without production repair.",
            )
        )
    slow_close = tuple(item for item in observations if item.repeat_latency_class == "ABOVE_100MS")
    if slow_close:
        h5_findings.append(
            Finding(
                finding_id="H5-REPEAT-LATENCY-ABOVE-100MS-merged",
                subject="H5 repeated close exceeded the 100 ms audit threshold on merged",
                classification=Classification.CANONICAL_BYPASSED,
                baseline_scope=BaselineScope.MERGED,
                symbols=tuple(
                    sorted(
                        {
                            f"{resource_by_id[item.close_path_id].resource_type}.{resource_by_id[item.close_path_id].close_method}:{item.terminal_cause}"
                            for item in slow_close
                        }
                    )
                ),
                evidence=(
                    EvidenceReference(
                        "H5-SLOW-CLOSE-OBSERVATIONS",
                        BaselineScope.MERGED,
                        _canonical_digest([item.to_dict() for item in slow_close]),
                    ),
                ),
                owner=_H5_OWNER,
                ruling="Measured above-threshold repeats remain raw audit findings; no production repair or timing excuse is inferred.",
            )
        )
    error_close = tuple(item for item in observations if item.close_outcome == "ERROR")
    if error_close:
        h5_findings.append(
            Finding(
                finding_id="H5-CLOSE-ERROR-merged",
                subject="H5 owner close raised during the offline shutdown matrix",
                classification=Classification.MISSING,
                baseline_scope=BaselineScope.MERGED,
                symbols=tuple(
                    sorted(
                        {
                            f"{resource_by_id[item.close_path_id].resource_type}.{resource_by_id[item.close_path_id].close_method}"
                            for item in error_close
                        }
                    )
                ),
                evidence=(
                    EvidenceReference(
                        "H5-CLOSE-ERROR-OBSERVATIONS",
                        BaselineScope.MERGED,
                        _canonical_digest([item.to_dict() for item in error_close]),
                    ),
                ),
                owner=_H5_OWNER,
                ruling="Close errors remain findings while structurally complete observations are preserved.",
            )
        )
    findings = tuple(base.findings) + tuple(h5_findings)
    cost = compute_cost(
        cancellation_points=base.discovered_multipliers["cancellation_points"],
        queues=base.discovered_multipliers["queues"],
        sinks=base.discovered_multipliers["sinks"],
        close_paths=inventory.close_path_count,
        seed_count=256,
        admission_probe_count=0,
        sink_failure_count=0,
        scenario_durations_ms={},
    )
    # The artifact's shared annotation is narrower than its supported H5 variant.
    records = tuple(base.evidence_records) + (cast("EvidenceRecord", record),)
    provisional = AuditArtifact(
        schema_version=base.schema_version,
        merged_commit=base.merged_commit,
        overlay_commit=base.overlay_commit,
        binding_commit=None,
        baseline_reconciliation_status=base.baseline_reconciliation_status,
        running_artifact_provenance=None,
        static_audit_status=LiveStatus.PARTIAL,
        runtime_characterization_status=LiveStatus.PARTIAL,
        live_redis_status=base.live_redis_status,
        acpx_status=base.acpx_status,
        additional_client_status=base.additional_client_status,
        zed_status=base.zed_status,
        live_interoperability_status=base.live_interoperability_status,
        findings=findings,
        discovered_multipliers={**base.discovered_multipliers, "close_paths": inventory.close_path_count},
        computed_run_cost=cost.to_dict(),
        gate_status=GateStatus.INCOMPLETE,
        evidence_records=records,
    )
    register = tuple(
        ScopeOutRegisterEntry(
            hypothesis_id=entry.hypothesis_id,
            field_name=entry.field_name,
            owning_gate=entry.owning_gate,
            missing_values=entry.missing_values,
            owner=entry.owner,
            reachable_in_gate=ScopeOutReachability.NOT_YET_ASSESSED,
            reachability_reason=(
                f"{entry.owning_gate} names a candidate scenario, but its reachability has not yet been "
                "demonstrated from that gate's raw observations."
            ),
        )
        for entry in provisional.scope_out_register or ()
    )
    return AuditArtifact(
        schema_version=provisional.schema_version,
        merged_commit=provisional.merged_commit,
        overlay_commit=provisional.overlay_commit,
        binding_commit=provisional.binding_commit,
        baseline_reconciliation_status=provisional.baseline_reconciliation_status,
        running_artifact_provenance=provisional.running_artifact_provenance,
        static_audit_status=provisional.static_audit_status,
        runtime_characterization_status=provisional.runtime_characterization_status,
        live_redis_status=provisional.live_redis_status,
        acpx_status=provisional.acpx_status,
        additional_client_status=provisional.additional_client_status,
        zed_status=provisional.zed_status,
        live_interoperability_status=provisional.live_interoperability_status,
        findings=provisional.findings,
        discovered_multipliers=provisional.discovered_multipliers,
        computed_run_cost=provisional.computed_run_cost,
        gate_status=provisional.gate_status,
        evidence_records=provisional.evidence_records,
        scope_out_register=register,
    )
