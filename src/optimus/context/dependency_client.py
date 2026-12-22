"""The ACP host's dependency metadata client (Plan 12.17 Task 2, S6; controls L1 host side, P1, R1 host side).

The client talks only to this launch's own Gateway, over the existing loopback URL and key, and only when the launch
composed that Gateway itself: `launch_binding` returns a `LaunchBinding` from the expected identity and approved
policy, or a fixed reason (``dependency.disabled``, ``dependency.launch_identity_unavailable``) that keeps the surface
off with zero requests. The binding is handed over in-process, never through the environment.

Each run (one turn or command) starts with a versioned identity challenge: the reply must prove this launch's identity
and policy fingerprint, and its incarnation is pinned for the run, so a restarted or different Gateway is refused before
any dependency request. The client issues the run id, signs the exact body bytes of every request, and holds the
deadlines: the run's outer deadline (at most one hour), five seconds for automatic preparation from the run's start, and
30 seconds of explicit dependency work across the run. Every request also passes this launch's guard (none means
deny, zero sends). After a cancel no further request starts and a late result is discarded.

Errors carry fixed codes only; the bearer and proof never reach a message or a repr.
"""

from __future__ import annotations

import base64
import json
import re
import secrets
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from typing import Any, Final, Literal

from packaging.version import InvalidVersion, Version

from context_engine.dependency import ClosureSession, ModelUnavailable
from context_engine.maven_model import (
    Coordinate,
    CoordinateRejected,
    PomModel,
    PomRejected,
    check_artifact,
    check_group,
    check_version,
    coordinate,
    is_release,
    project_pom,
)
from optimus.config.gateway import OptimusGatewaySettings
from optimus.guardrails.permissions import ExecutionMode, ToolSurface
from optimus.guardrails.pre_tool import PreToolGuard, PreToolRequest
from optimus.usage.savings_report import Post, ReportTransportError, gateway_post
from optimus_security import gateway_identity
from optimus_security.dependency_attestation import (
    INCARNATION_HEADER,
    PROOF_HEADER,
    LaunchBinding,
    build_request,
    format_utc,
)
from optimus_security.dependency_policy import (
    MAVEN_ROUTE,
    DependencyPolicy,
    PolicyOff,
    check_pypi_name,
    is_closed_route,
    parse_policy,
    pypi_group,
    reserved_for_pypi,
)
from optimus_security.dependency_policy import CoordinateRejected as NameRejected

AUTOMATIC_SECONDS = 5.0
EXPLICIT_SECONDS = 30.0
RUN_SECONDS = 3590.0  # under the Gateway's one-hour lifetime, so a small backward wall-clock step cannot refuse the open
OPEN_SECONDS = 5.0
CONCURRENT_REQUESTS = 8
MAX_REPLY_BYTES = 4 * 1024 * 1024  # a spring reply carries two documents of up to 1 MiB each, base64-encoded in JSON
# A selector is at most a mapping of lists of mappings (an OSV batch: depth 3). The bound is explicit because the JSON
# encoder's own recursion check depends on the C stack: a 100,000-deep value failed on Windows but encoded on Linux.
MAX_SELECTOR_DEPTH = 8
Origin = Literal["listed", "verified_central", "direct"]
_IDENTITY_ACTIONS = frozenset({"model", "publication", "osv_batch", "osv_query"})
_PYPI_ACTIONS = frozenset({"osv_batch_pypi", "pypi_publication"})  # admitted by `_admit_pypi`; never by a direct grant
OSV_HOST = "api.osv.dev"
PYPI_HOST = "pypi.org"
_OSV_BATCH_MAX = 24
BOOT_GROUP = "org.springframework.boot"  # the implicit group of Initializr's boot_version
_AWAITED = "dependency.awaiting_verified_model"
_RETRY: Final = frozenset({_AWAITED})  # every awaited import of a view is admitted in the same wave as the first
Phase = Literal["automatic", "explicit"]
_RULE = re.compile(r"[A-Za-z0-9_.:-]{1,64}")


def _pep503(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


class DependencyStop(Exception):
    """A request that did not happen or whose result is not used. ``reason`` is a fixed code, never a value."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def launch_binding(
    *,
    expected_identity: str | None,
    tool_environ: Mapping[str, str],
    hmac_key: bytes | None,
    ephemeral_hmac: bool,
) -> LaunchBinding | str:
    """The binding for a launch that composed its own Gateway with the policy on, or the reason the surface is off."""
    policy = parse_policy(tool_environ)
    if isinstance(policy, PolicyOff):
        # a set but malformed policy is off too (the plan), with its own code so /deps and the notice can say why
        return "dependency.policy_malformed" if policy.reason.startswith("malformed") else "dependency.disabled"
    if expected_identity is None or hmac_key is None or ephemeral_hmac:
        return "dependency.launch_identity_unavailable"
    return LaunchBinding.compose(identity_digest=expected_identity, policy=policy, hmac_key=hmac_key)


class DependencyClient:
    """One launch's client. ``binding`` is a `LaunchBinding` or the reason the surface is off."""

    def __init__(
        self,
        *,
        binding: LaunchBinding | str,
        settings: OptimusGatewaySettings,
        guard: PreToolGuard | None,
        post_factory: Callable[..., Post] = gateway_post,
        monotonic: Callable[[], float] = time.monotonic,
        wall_ms: Callable[[], int] = lambda: int(time.time() * 1000),
    ) -> None:
        self._binding, self._settings, self._guard = binding, settings, guard
        self._post_factory, self._monotonic, self._wall_ms = post_factory, monotonic, wall_ms

    @property
    def policy(self) -> DependencyPolicy | None:
        return self._binding.policy if isinstance(self._binding, LaunchBinding) else None

    @property
    def off_reason(self) -> str | None:
        """The launch's typed reason the surface is off (`dependency.disabled` when it was never enabled), or None when bound."""
        return None if isinstance(self._binding, LaunchBinding) else self._binding

    def clock(self) -> float:
        """The monotonic clock every run deadline is measured on."""
        return self._monotonic()

    def _binding_or_stop(self) -> LaunchBinding:
        if not isinstance(self._binding, LaunchBinding):
            raise DependencyStop(self._binding)
        if self._guard is None:
            raise DependencyStop("dependency.guard_missing")
        if self._settings.gateway_identity != self._binding.identity_digest:
            raise DependencyStop("dependency.launch_identity_unavailable")
        return self._binding

    def open_run(
        self,
        *,
        session_id: str | None,
        mode: ExecutionMode,
        outer_deadline: float | None = None,
        stop_requested: Callable[[], bool] | None = None,
    ) -> DependencyRun:
        """Attest the Gateway, pin its incarnation and open a run, or raise `DependencyStop` having sent no dependency request.

        ``outer_deadline`` is the enclosing monotonic deadline, if tighter than the one-hour run lifetime; one already past
        sends nothing. ``stop_requested`` is the last check before the attestation's transport, before the signed open and at
        every request's last check, so a command cancelled before its run is handed over sends nothing more. A request that
        passed its last check before the cancel is already in its transport: its reply is discarded and the Gateway is told (Codex Task 5 review 2 and 3;
        Fable Task 5 review 2)."""
        binding = self._binding_or_stop()
        started = self._monotonic()
        run_deadline = min(started + RUN_SECONDS, outer_deadline if outer_deadline is not None else float("inf"))
        if run_deadline - started <= 0:
            raise DependencyStop("dependency.deadline")
        nonce = gateway_identity.new_nonce()
        identity_post = self._post_factory(self._settings, timeout=gateway_identity.READ_SECONDS, path=gateway_identity.PATH)
        setup_deadline = min(run_deadline, started + AUTOMATIC_SECONDS)  # attestation and open together (Codex CP2 4th re-review 2)

        def claim() -> None:  # before the attestation's transport (Codex re-review 1) and again before its first byte
            if stop_requested is not None and stop_requested():
                raise DependencyStop("dependency.cancelled")

        claim()
        try:
            status, reply = identity_post(build_request(nonce), deadline=setup_deadline, claim=claim)
        except ReportTransportError as exc:
            raise DependencyStop(f"dependency.transport:{exc}") from None
        if status != 200:
            raise DependencyStop("dependency.attestation_unsupported")  # an old Gateway answers the versioned request 400
        try:
            attested = binding.attest(reply, nonce=nonce)
        except gateway_identity.IdentityReplyError as exc:
            reason = str(exc)
            raise DependencyStop(
                f"dependency.{reason}_mismatch" if reason in {"identity", "policy"} else "dependency.attestation_unsupported"
            ) from None
        claim()
        run = DependencyRun(
            self,
            binding,
            attested.incarnation,
            session_id=session_id,
            mode=mode,
            started=started,
            run_deadline=run_deadline,
            stop_requested=stop_requested,
        )
        run.open()
        return run


class DependencyRun:
    """One turn's or command's run on the pinned Gateway process. Thread-safe; at most eight requests at once."""

    def __init__(
        self,
        client: DependencyClient,
        binding: LaunchBinding,
        incarnation: str,
        *,
        session_id: str | None,
        mode: ExecutionMode,
        started: float,
        run_deadline: float,
        stop_requested: Callable[[], bool] | None = None,
    ) -> None:
        self._client, self._binding, self._incarnation = client, binding, incarnation
        self._stop_requested = stop_requested or (lambda: False)  # the enclosing command's cancel, before it holds this run
        self._session_id, self._mode = session_id, mode
        self.run_id = secrets.token_hex(16)
        self._run_deadline = run_deadline
        self._automatic_deadline = min(run_deadline, started + AUTOMATIC_SECONDS)
        self._explicit_left = EXPLICIT_SECONDS
        self._explicit_in_flight = 0
        self._explicit_since = 0.0
        self._provenance = _Provenance()
        self._grants: dict[str, tuple[str, str]] = {}
        self._anchor = (client._wall_ms(), client._monotonic())
        self._lock = threading.Lock()
        self._slots = threading.BoundedSemaphore(CONCURRENT_REQUESTS)
        self._cancelled = False
        self._cancel_sent = False
        self._posts: dict[str, Post] = {}

    @property
    def cancelled(self) -> bool:
        return self._cancelled

    def clock(self) -> float:
        """The monotonic clock this run's deadlines are measured on."""
        return self._client.clock()

    def now_ms(self) -> int:
        """The host's wall clock now: when a reply this run reads was observed."""
        return self._client._wall_ms()

    def _wall(self, deadline: float) -> str:
        wall, mono = self._anchor
        return format_utc(wall + int((deadline - mono) * 1000))

    def open(self) -> None:
        """Open the run within the setup allowance: the same five seconds from the run's start as the automatic phase, so
        attestation and open together never hold the turn longer; later explicit work keeps the run's own lifetime."""
        deadline = min(self._automatic_deadline, self._client._monotonic() + OPEN_SECONDS)
        fields = {"open_id": secrets.token_hex(16), "run_deadline_utc": self._wall(self._run_deadline)}
        self._send(MAVEN_ROUTE, "open", fields, deadline)
        from optimus.acp.debug_trace import acp_debug_log  # the signed deadline, for the agent-run suite's A2 timing (Plan 12.17 Task 6)

        wall, mono = self._anchor
        acp_debug_log(
            location="dependency_client.py:open",
            message="dependency.run_opened",
            hypothesis_id="P1217",
            data=lambda: {"run_id": self.run_id, "deadline_ms": wall + int((self._run_deadline - mono) * 1000)},
        )

    def call(
        self,
        route: str,
        action: str,
        fields: Mapping[str, Any],
        *,
        phase: Phase,
        origin: Origin | None = None,
        grant: str | None = None,
        ready: Callable[[], None] | None = None,
        until: float | None = None,
    ) -> dict[str, Any]:
        """One dependency action (not ``open``) under ``phase``'s allowance, and by ``until`` on `clock` if that is sooner.
        Raises `DependencyStop` to refuse or discard.
        ``ready`` is the host's last check, run after any wait for a request slot and just before transport; it raises
        `DependencyStop` to send nothing (Codex CP2 third re-review 1).

        An identity-bearing action needs the host's origin decision (design F1), checked here before any request, after
        the host's own grammar check of the whole selector and the private deny:

        - ``listed``: the group is publicly listed;
        - ``verified_central``: walking this run's registered roots (`register_closure`) over the models it received
          verified needs exactly this model next, and a verified public model's own bytes name exactly this identity
          (a parent, an imported BOM, a managed or a declared version). A workspace declaration, version, management
          entry or property never confers it: those identities need ``listed`` (Codex CP1 1, Fable CP1-fixes 1);
        - ``direct``: a one-use ``grant`` from `grant_direct` for exactly this action and selector, issued by the strict
          `/deps` command when the policy allows direct coordinates.

        ``archive`` takes neither: only a release whose POM this run received verified is asked for (`archive_admissible`).

        OSV identities must each be listed or resolved in this run's closure (or carry a direct grant); `osv_admissible`
        filters a batch before it is formed. A registered workspace identity is never looked up by ``listed`` or
        ``verified_central`` (a pinned public root is not a workspace module), and no root or workspace module enters an
        OSV batch without a direct grant. Initializr's ``boot_version`` is a
        Boot identity: ``listed`` when the Boot group is public, ``verified_central`` when this run verified a Boot model
        at exactly that version, or ``direct``. Anything else is not looked up.

        The fields are copied once, here: admission, signing and reply attribution all see that one private snapshot,
        so a caller that changes its mapping while the request waits for a slot cannot change what is sent."""
        if action in {"open", "cancel"}:
            raise DependencyStop("dependency.action_reserved")
        if not is_closed_route((route, action)):  # an action belongs to one route; both sides dispatch by action (Fable B1)
            raise DependencyStop("dependency.route_mismatch")
        if not _within_depth(dict(fields), MAX_SELECTOR_DEPTH):  # PR #872 Linux CI: never left to the C stack
            raise DependencyStop("dependency.selector_malformed")
        try:
            fields = json.loads(json.dumps(dict(fields), allow_nan=False))  # Codex CP1 re-review 8
        except TypeError, ValueError, RecursionError:
            raise DependencyStop("dependency.selector_malformed") from None
        self._admit(action, fields, origin, grant)
        with self._window(phase) as deadline:
            by = deadline if until is None else min(deadline, until)
            return self._remember(action, fields, self._send(route, action, fields, by, ready=ready))

    @contextmanager
    def charged(self, phase: Phase) -> Iterator[Callable[[], None]]:
        """Host work that belongs to ``phase`` (the workspace name checks): it spends the phase's allowance as a request
        does, and the ``check`` it yields raises `DependencyStop("dependency.deadline")` once that allowance is spent, so
        the work stops where it is (Codex CP2 third re-review 2)."""
        with self._window(phase) as deadline:

            def check() -> None:
                if deadline - self._client._monotonic() <= 0:
                    raise DependencyStop("dependency.deadline")

            check()
            yield check

    @contextmanager
    def _window(self, phase: Phase) -> Iterator[float]:
        """The deadline for work under ``phase``. The explicit allowance is spent by the union of explicit work in flight
        (requests and the host's charged checks): work that overlaps, or nests, shares one window."""
        if phase == "automatic":
            yield self._automatic_deadline
            return
        with self._lock:
            now = self._client._monotonic()
            if self._explicit_in_flight == 0:
                self._explicit_since = now
            self._explicit_in_flight += 1
            deadline = min(self._run_deadline, self._explicit_since + self._explicit_left)
        try:
            yield deadline
        finally:
            with self._lock:
                self._explicit_in_flight -= 1
                if self._explicit_in_flight == 0:
                    spent = self._client._monotonic() - self._explicit_since
                    self._explicit_left = max(0.0, self._explicit_left - spent)

    def register_closure(
        self, roots: tuple[Coordinate, ...], workspace: Mapping[Coordinate, bytes] | None = None, *, check: Callable[[], None] | None = None
    ) -> None:
        """Register the roots this run resolves, with the host's own local workspace descriptors (never fetched). Only
        what the walk from these roots needs next is ``verified_central``; a root itself never is. ``check`` runs before each
        descriptor is parsed, so charged work stops between parses (Codex CP2 4th re-review 3)."""
        local = {}
        for identity, data in (workspace or {}).items():
            if check is not None:
                check()
            try:
                local[identity] = project_pom(data)
            except PomRejected:
                raise DependencyStop("dependency.workspace_rejected") from None
        with self._lock:
            self._provenance.register(roots, local)

    def register_local_names(self, names: tuple[str, ...]) -> None:
        """Register Gradle project names (Plan 12.18 Task 2): each is a local-only artifact name in every group."""
        with self._lock:
            self._provenance.register_names(names)

    def grant_direct(self, action: str, fields: Mapping[str, Any]) -> str:
        """A one-use grant for the strict `/deps` command's one parsed action and selector (Task 5 issues it)."""
        if not self._binding.policy.allow_direct_coordinate:
            raise DependencyStop("dependency.direct_disabled")
        if reserved_for_pypi(str(fields.get("group", ""))):
            raise DependencyStop("dependency.direct_disabled")  # no direct grant names a Python name; the listed path runs
        token = secrets.token_hex(16)
        with self._lock:
            self._grants[token] = (action, _selector(action, fields))
        return token

    def model_origin(self, fields: Mapping[str, Any]) -> Origin | None:
        """The origin a closure read of this model may use now (Task 4's call sites): ``verified_central`` when the rule
        above admits it, else ``listed`` when its group is public, else None: it is not looked up."""
        if not self._selector_ok("model", fields):
            return None
        target = coordinate(fields["group"], fields["artifact"], fields["version"])
        with self._lock:
            if self._provenance.local(target):
                return None  # the host reads its own descriptor; it never asks Central for it
            if self._provenance.private_artifact(target.group, target.artifact):
                return None  # another version of a local-only artifact name (Codex CP1 re-review 10)
            if self._provenance.awaited(target):
                return "verified_central"
        return "listed" if self._binding.policy.publicly_listed(fields["group"]) else None

    def register_pypi(self, local: Iterable[str], public: Iterable[tuple[str, str]]) -> None:
        """Python names this run read as local (workspace, path, git, URL, another index, a project name, a uv source) and
        the (name, version) pairs a lock this run read records from public PyPI (Plan 12.18 Task 3)."""
        with self._lock:
            self._provenance.register_pypi(local, public)

    def pypi_admissible(self, identities: list[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
        """The Python identities of a prospective OSV batch this run may send."""
        return [item for item in identities if self._pypi_known(item)]

    def _pypi_known(self, item: object) -> bool:
        """Sendable only when all hold (Fable B2, M1, m2, m3): a normalized name and canonical public version; OSV is an
        allowed host; `pypi.<name>` is listed and not denied; a lock this run read records exactly this pair from public
        PyPI; and no local name of any ecosystem is this name. Lock provenance is workspace content: necessary, never
        sufficient, so the operator's listing is what admits the send."""
        if not isinstance(item, dict) or set(item) != {"name", "version"}:
            return False
        try:
            name = check_pypi_name(item["name"])
        except NameRejected:
            return False
        if not canonical_pypi_version(item["version"]) or len(item["version"]) > 48:
            return False
        policy = self._binding.policy
        if OSV_HOST not in policy.hosts or not policy.publicly_listed(pypi_group(name)):
            return False
        with self._lock:
            return self._provenance.pypi_public(name, item["version"])

    def _admit_pypi(self, action: str, fields: Mapping[str, Any], origin: Origin | None, grant: str | None) -> None:
        if grant is not None or origin == "direct":
            raise DependencyStop("dependency.origin_unknown")  # no grant names a Python identity
        if action == "pypi_publication":  # each action by its own rule and fields, as the Gateway does (Fable CP1 minor 4)
            if set(fields) != {"name"} or not self._pypi_name_known(fields["name"]):
                raise DependencyStop("dependency.origin_unknown")
            return
        items = fields.get("identities") if set(fields) == {"identities"} else None
        if not isinstance(items, list) or not 1 <= len(items) <= _OSV_BATCH_MAX or not all(self._pypi_known(item) for item in items):
            raise DependencyStop("dependency.origin_unknown")

    def pypi_name_admissible(self, name: str) -> bool:
        """Whether this run may ask PyPI for ``name``'s publication list."""
        return self._pypi_name_known(name)

    def _pypi_name_known(self, value: object) -> bool:
        """As `_pypi_known`, for a name: PyPI is an allowed host, `pypi.<name>` is listed, a lock this run read records the
        name from public PyPI at some version, and no local name of any ecosystem is this name (Fable B2)."""
        try:
            name = check_pypi_name(value)
        except NameRejected:
            return False
        policy = self._binding.policy
        if PYPI_HOST not in policy.hosts or not policy.publicly_listed(pypi_group(name)):
            return False
        with self._lock:
            return self._provenance.pypi_public_name(name)

    def archive_admissible(self, fields: Mapping[str, Any]) -> bool:
        """Whether this run may ask Central for a release's JAR (Plan 12.18 Task 5): it received that release's POM verified
        from the same host, so the request names nothing new there, and the release is no local module's."""
        if not self._selector_ok("archive", fields) or not is_release(fields["version"]):
            return False
        target = coordinate(fields["group"], fields["artifact"], fields["version"])
        with self._lock:
            return self._provenance.published(target)

    def osv_admissible(self, identities: list[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
        """The identities of a prospective OSV batch this run may send: well-formed, not private, and listed or resolved."""
        return [item for item in identities if self._osv_known(item)]

    def _admit(self, action: str, fields: Mapping[str, Any], origin: Origin | None, grant: str | None) -> None:
        if action == "spring":
            self._admit_spring(fields, origin, grant)
            return
        if action in _PYPI_ACTIONS:
            self._admit_pypi(action, fields, origin, grant)
            return
        if action == "archive":  # no origin or grant is taken: the run's own verified POM is the only one
            if (
                grant is not None
                or origin is not None
                or set(fields) != {"group", "artifact", "version"}
                or not self.archive_admissible(fields)
            ):
                raise DependencyStop("dependency.origin_unknown")
            return
        if action not in _IDENTITY_ACTIONS:
            raise DependencyStop("dependency.action_unclassified")  # an action no rule admits is never sent (Fable B1)
        if grant is not None or origin == "direct":
            self._spend_grant(action, fields, grant)  # refuses unless this grant names exactly this action and selector
            if action in {"osv_batch", "osv_query"} or self._selector_ok(action, fields):
                return
            raise DependencyStop("dependency.origin_unknown")
        if action in {"osv_batch", "osv_query"}:
            items = fields.get("identities") if action == "osv_batch" else [fields.get("identity")]
            if not isinstance(items, list) or not items or not all(self._osv_known(item) for item in items):
                raise DependencyStop("dependency.origin_unknown")
            return
        if not self._selector_ok(action, fields):
            raise DependencyStop("dependency.origin_unknown")
        policy = self._binding.policy
        if action == "model":
            target = coordinate(fields["group"], fields["artifact"], fields["version"])
            with self._lock:
                if self._provenance.local(target):
                    raise DependencyStop("dependency.origin_unknown")  # a workspace module is never looked up publicly
        with self._lock:  # a local-only artifact name is private at every version (Fable; Codex CP1 re-review 10)
            if self._provenance.private_artifact(fields["group"], fields["artifact"]):
                raise DependencyStop("dependency.origin_unknown")
        if origin == "listed" and policy.publicly_listed(fields["group"]):
            return
        if origin == "verified_central" and action == "model":
            with self._lock:
                if self._provenance.awaited(target):
                    return
        raise DependencyStop("dependency.origin_unknown")

    def _admit_spring(self, fields: Mapping[str, Any], origin: Origin | None, grant: str | None) -> None:
        """Initializr's Boot version (Codex CP1 re-review 9). As in `_admit`, a grant is spent first, even when it does not
        match; then the grammar and the Boot private deny; then the origin."""
        direct = grant is not None or origin == "direct"
        if direct:
            self._spend_grant("spring", fields, grant)
        version = fields.get("boot_version")
        try:
            check_version(version)  # type: ignore[arg-type]
        except CoordinateRejected, TypeError:
            raise DependencyStop("dependency.origin_unknown") from None
        policy = self._binding.policy
        if policy.private_denies(BOOT_GROUP):
            raise DependencyStop("dependency.origin_unknown")
        if direct:
            return
        with self._lock:  # a local Boot module's version, under either origin (Fable; Codex CP1 re-review 11)
            if self._provenance.local_version(BOOT_GROUP, version):  # type: ignore[arg-type]
                raise DependencyStop("dependency.origin_unknown")
        if origin == "listed" and policy.publicly_listed(BOOT_GROUP):
            return
        if origin == "verified_central":
            with self._lock:
                if self._provenance.verified_version(BOOT_GROUP, version):  # type: ignore[arg-type]
                    return
        raise DependencyStop("dependency.origin_unknown")

    def _selector_ok(self, action: str, fields: Mapping[str, Any]) -> bool:
        """The host's own grammar check of the whole selector, and the private deny, before any origin."""
        try:
            group = check_group(fields.get("group"))  # type: ignore[arg-type]
            check_artifact(fields.get("artifact"))  # type: ignore[arg-type]
            if action in {"model", "archive"}:
                coordinate(group, fields["artifact"], fields.get("version"))  # type: ignore[arg-type]
        except CoordinateRejected, TypeError:
            return False
        return not reserved_for_pypi(group) and not self._binding.policy.private_denies(group)  # `pypi.*` is never Maven (M2)

    def _osv_known(self, item: object) -> bool:
        if not isinstance(item, dict) or set(item) != {"group", "artifact", "version"}:
            return False
        try:
            identity = coordinate(item["group"], item["artifact"], item["version"])
        except CoordinateRejected, TypeError:
            return False
        policy = self._binding.policy
        if reserved_for_pypi(identity.group) or policy.private_denies(identity.group):
            return False
        with self._lock:
            if self._provenance.workspace(identity):
                return False  # a root or workspace module never enters an automatic batch, listed group or not
            if self._provenance.private_artifact(identity.group, identity.artifact):
                return False  # nor another version of a local-only artifact name (Codex CP1 re-review 10)
            return policy.publicly_listed(identity.group) or self._provenance.resolved(identity)

    def _spend_grant(self, action: str, fields: Mapping[str, Any], grant: str | None) -> None:
        with self._lock:
            granted = self._grants.pop(grant, None) if grant is not None else None  # spent even when it does not match
        if granted is None or granted != (action, _selector(action, fields)):
            raise DependencyStop("dependency.origin_unknown")
        if action in {"osv_batch", "osv_query"}:
            items = fields.get("identities") if action == "osv_batch" else [fields.get("identity")]
            if not isinstance(items, list) or not items or not all(self._osv_grammar(item) for item in items):
                raise DependencyStop("dependency.origin_unknown")

    def _osv_grammar(self, item: object) -> bool:
        if not isinstance(item, dict) or set(item) != {"group", "artifact", "version"}:
            return False
        try:
            identity = coordinate(item["group"], item["artifact"], item["version"])
        except CoordinateRejected, TypeError:
            return False
        return not reserved_for_pypi(identity.group) and not self._binding.policy.private_denies(identity.group)

    def _remember(self, action: str, fields: Mapping[str, Any], reply: dict[str, Any]) -> dict[str, Any]:
        if action == "model" and reply.get("status") == "verified" and isinstance(reply.get("body_b64"), str):
            try:
                identity = coordinate(fields["group"], fields["artifact"], fields["version"])
                model = project_pom(base64.b64decode(reply["body_b64"], validate=True))
            except CoordinateRejected, PomRejected, ValueError:
                return reply  # not usable as provenance; the reply itself stands
            with self._lock:
                self._provenance.add(identity, model)
        return reply

    def stop(self) -> None:
        """Withdraw every unsent request now, on the caller's thread and with no I/O: the state `_send` checks last is set
        before this returns, so nothing queued leaves after it (Codex Task 5 review 2). `cancel` tells the Gateway."""
        with self._lock:
            self._cancelled = True

    def cancel(self) -> None:
        """Stop the run: no request starts after this, and a result still in flight is discarded. Best effort upstream."""
        with self._lock:
            if self._cancel_sent:
                return
            self._cancel_sent = self._cancelled = True
        deadline = min(self._run_deadline, self._client._monotonic() + OPEN_SECONDS)
        try:
            self._send(MAVEN_ROUTE, "cancel", {}, deadline, after_cancel=True)
        except DependencyStop:
            pass  # the run is already stopped here; the Gateway's own deadline ends it anyway

    def _guarded(self, route: str, action: str) -> None:
        guard = self._client._guard
        if guard is None:
            raise DependencyStop("dependency.guard_missing")
        result = guard.check(
            PreToolRequest(
                run_id=self.run_id,
                session_id=self._session_id,
                execution_mode=self._mode,
                tool_surface=ToolSurface.PUBLIC_METADATA,
                action=f"dependency.{action}",
                public_metadata_route=(route, action),
            )
        )
        if not result.allowed:
            raise DependencyStop(f"dependency.denied:{result.rule_id}")

    def _send(
        self,
        route: str,
        action: str,
        fields: Mapping[str, Any],
        deadline: float,
        *,
        after_cancel: bool = False,
        ready: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        if not is_closed_route((route, action)):
            raise DependencyStop("dependency.route_malformed")
        self._guarded(route, action)
        if deadline - self._client._monotonic() <= 0:
            raise DependencyStop("dependency.deadline")
        # A cancel is a control action, not a fetch: it never waits behind the eight fetch slots (Fable CP1 P1).
        slotted = not after_cancel
        if slotted and not self._slots.acquire(timeout=deadline - self._client._monotonic()):
            raise DependencyStop("dependency.deadline")
        try:
            body = {**fields, "action": action, "run_id": self.run_id, "deadline_utc": self._wall(deadline)}
            raw = json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")
            headers = {
                INCARNATION_HEADER: self._incarnation,
                PROOF_HEADER: self._binding.sign(incarnation=self._incarnation, route=route, raw_body=raw),
            }
            post = self._post(route)  # it may wait for the run's lock: done before the last checks (Codex CP2 4th re-review 1)

            def claim() -> None:
                """The last checks, after every wait: the transport runs them once the connection is set up, right before the
                first byte, so a file that changed while it connected stops the send (Codex CP1 re-review, 1). It then checks
                the deadline itself, so the time they take counts."""
                if ready is not None:
                    ready()
                self._claim()

            if not after_cancel:  # a run out of time or already stopped opens no connection
                if deadline - self._client._monotonic() <= 0:
                    raise DependencyStop("dependency.deadline")
                self._claim()
            try:
                status, reply = post(raw, headers=headers, deadline=deadline, claim=None if after_cancel else claim)
            except ReportTransportError as exc:
                raise DependencyStop(f"dependency.transport:{exc}") from None
        finally:
            if slotted:
                self._slots.release()
        if self._cancelled and not after_cancel:
            raise DependencyStop("dependency.cancelled")  # a late result after cancel is never used
        if status != 200:
            rule = reply.get("rule_id") if isinstance(reply, dict) else None
            raise DependencyStop(f"dependency.gateway:{rule if isinstance(rule, str) and _RULE.fullmatch(rule) else status}")
        if not isinstance(reply, dict) or reply.get("run_id") != self.run_id or reply.get("action") != action:
            raise DependencyStop("dependency.reply_malformed")
        return reply

    def _claim(self) -> None:
        """The transport-start claim, under the lock `stop` takes (the command's stop is read under its own lock): a cancel
        that has returned is seen here; a request that claimed first may leave, its reply then discarded (Codex Task 5 second
        re-review 1)."""
        with self._lock:
            if self._cancelled or self._stop_requested():
                raise DependencyStop("dependency.cancelled")

    def _post(self, route: str) -> Post:
        with self._lock:
            post = self._posts.get(route)
            if post is None:
                post = self._client._post_factory(self._client._settings, timeout=RUN_SECONDS, path=route, max_reply_bytes=MAX_REPLY_BYTES)
                self._posts[route] = post
        return post


def _within_depth(value: object, limit: int) -> bool:
    """Whether ``value`` nests no more than ``limit`` container levels (the value itself is level 1). Iterative, and it
    stops one level past the bound, so a very deep or cyclic value is refused without recursion."""
    pending: list[tuple[object, int]] = [(value, 1)]
    while pending:
        item, depth = pending.pop()
        if isinstance(item, Mapping):
            children: Iterable[object] = item.values()
        elif isinstance(item, list | tuple):
            children = item
        else:
            continue
        if depth > limit:
            return False
        pending.extend((child, depth + 1) for child in children)
    return True


def canonical_pypi_version(value: object) -> bool:
    """A canonical PEP 440 public version, `str(Version(v)) == v` with no local segment: the Gateway's grammar too."""
    try:
        version = Version(value) if isinstance(value, str) else None
    except InvalidVersion:
        return False
    return version is not None and version.local is None and str(version) == value


def _selector(action: str, fields: Mapping[str, Any]) -> str:
    """The canonical selector a direct grant names: every field of the action, the cache switch included, so a grant
    for a cache peek never authorizes a fetch."""
    return json.dumps(dict(fields), sort_keys=True, separators=(",", ":"), default=str)


class _Provenance:
    """Which models this run's closure needs next (``verified_central``) and which identities it has resolved (OSV).

    Two walks. The closure walk runs Task 1's walker over the registered roots, reading the host's workspace descriptors
    and the models this run received verified; a model it cannot read yet is a frontier stop with `_AWAITED`. The public
    walk reads only the verified models and records the exact identities their own bytes name (`ClosureSession.named`).
    An identity counts only when both agree: the closure needs it and public bytes name it, so a workspace parent
    reference, dependency, version, management entry or property override never confers public provenance (plan D1).
    Roots and workspace identities never count. Callers hold the run's lock."""

    def __init__(self) -> None:
        self._roots: tuple[Coordinate, ...] = ()
        self._local: dict[Coordinate, PomModel] = {}
        self._local_names: frozenset[str] = frozenset()  # Gradle project names: their group is unknown, so local in every group
        self._pypi_local: frozenset[str] = frozenset()  # normalized Python names that are local or from a non-public source
        self._pypi_public: frozenset[tuple[str, str]] = frozenset()  # (name, version) a lock this run read has from PyPI
        self._verified: dict[Coordinate, PomModel] = {}
        self._session = ClosureSession(self._read, retry=_RETRY)
        self._public = ClosureSession(self._read_verified, retry=_RETRY)  # local bytes are invisible here, so they name nothing
        self._named: set[Coordinate] = set()
        self._pending: set[Coordinate] = set()
        self._stale = False
        self._awaited: frozenset[Coordinate] = frozenset()
        self._resolved: frozenset[Coordinate] = frozenset()

    def _read(self, identity: Coordinate) -> PomModel:
        model = self._local.get(identity) or self._verified.get(identity)
        if model is None:
            raise ModelUnavailable(_AWAITED)
        return model

    def _read_verified(self, identity: Coordinate) -> PomModel:
        model = self._verified.get(identity)
        if model is None:
            raise ModelUnavailable(_AWAITED)
        return model

    def register(self, roots: tuple[Coordinate, ...], local: Mapping[Coordinate, PomModel]) -> None:
        self._roots = tuple(dict.fromkeys((*self._roots, *roots)))
        self._local.update(local)
        self._session = ClosureSession(self._read, retry=_RETRY)  # local descriptors changed what earlier reads would have returned
        self._stale = True

    def register_names(self, names: tuple[str, ...]) -> None:
        self._local_names |= frozenset(names)

    def register_pypi(self, local: Iterable[str], public: Iterable[tuple[str, str]]) -> None:
        self._pypi_local |= frozenset(local)
        self._pypi_public |= frozenset(public)

    def pypi_public_name(self, name: str) -> bool:
        return any(self.pypi_public(name, version) for public, version in self._pypi_public if public == name)

    def pypi_public(self, name: str, version: str) -> bool:
        """Recorded from public PyPI and local in no ecosystem: a Maven, Gradle or Python local name with the same
        normalized name blocks it (Fable m7)."""
        if (name, version) not in self._pypi_public or name in self._pypi_local:
            return False
        others = {*self._local_names, *(identity.artifact for identity in self._local)}
        return all(_pep503(other) != name for other in others)

    def add(self, identity: Coordinate, model: PomModel) -> None:
        if identity not in self._verified:
            self._verified[identity] = model
            self._pending.add(identity)
            self._stale = True

    def _refresh(self) -> None:
        if not self._stale:
            return
        for identity in sorted(self._pending):
            names, complete = self._public.named(identity)
            self._named |= names
            if complete:
                self._pending.discard(identity)
        result = self._session.walk(self._roots)
        awaited = set()
        for stop in result.frontier:
            if stop.reason == _AWAITED:
                try:
                    awaited.add(coordinate(*stop.subject.split(":")))
                except CoordinateRejected, TypeError:
                    continue
        excluded = {*self._roots, *self._local}
        self._awaited = frozenset(identity for identity in awaited if identity not in excluded and identity in self._named)
        self._resolved = frozenset(identity for identity in result.nodes if identity not in excluded and identity in self._named)
        self._stale = False

    def workspace(self, identity: Coordinate) -> bool:
        """A registered root or local workspace module."""
        return identity in self._local or identity in self._roots

    def local(self, identity: Coordinate) -> bool:
        """A local workspace module: the host reads its descriptor and never asks Central for it. A pinned public root
        is not local, and its own lookup stays ``listed`` or ``direct``."""
        return identity in self._local

    def local_artifact(self, group: str, artifact: str) -> bool:
        """Whether a local workspace module has this group and artifact, at any version, or a Gradle project this name."""
        return artifact in self._local_names or any(identity.group == group and identity.artifact == artifact for identity in self._local)

    def private_artifact(self, group: str, artifact: str) -> bool:
        """A local module's group and artifact that no verified public bytes name: private at every version. When public
        bytes name it (a fork of a public library), the name is already public and another version may be looked up."""
        if not self.local_artifact(group, artifact):
            return False
        self._refresh()
        return not any(identity.group == group and identity.artifact == artifact for identity in self._named)

    def local_version(self, group: str, version: str) -> bool:
        """Whether a local workspace module in ``group`` has exactly ``version``."""
        return any(identity.group == group and identity.version == version for identity in self._local)

    def verified_version(self, group: str, version: str) -> bool:
        """Whether this run received a verified model in ``group`` at exactly ``version``."""
        return any(identity.group == group and identity.version == version for identity in self._verified)

    def published(self, identity: Coordinate) -> bool:
        """This run received the identity's own model verified (so its name is public), and it is no local module."""
        return identity in self._verified and not self.local(identity)

    def awaited(self, identity: Coordinate) -> bool:
        self._refresh()
        return identity in self._awaited

    def resolved(self, identity: Coordinate) -> bool:
        self._refresh()
        return identity in self._resolved


__all__ = ["DependencyClient", "DependencyRun", "DependencyStop", "launch_binding"]
