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

import json
import re
import secrets
import threading
import time
from collections.abc import Callable, Mapping
from typing import Any, Literal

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
from optimus_security.dependency_policy import MAVEN_ROUTE, DependencyPolicy, PolicyOff, is_closed_route, parse_policy

AUTOMATIC_SECONDS = 5.0
EXPLICIT_SECONDS = 30.0
RUN_SECONDS = 3590.0  # under the Gateway's one-hour lifetime, so a small backward wall-clock step cannot refuse the open
OPEN_SECONDS = 5.0
CONCURRENT_REQUESTS = 8
MAX_REPLY_BYTES = 4 * 1024 * 1024  # a spring reply carries two documents of up to 1 MiB each, base64-encoded in JSON
Origin = Literal["listed", "verified_central", "direct"]
_IDENTITY_ACTIONS = frozenset({"model", "publication", "osv_batch", "osv_query"})
Phase = Literal["automatic", "explicit"]
_RULE = re.compile(r"[A-Za-z0-9_.:-]{1,64}")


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
        return "dependency.disabled"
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

    def _binding_or_stop(self) -> LaunchBinding:
        if not isinstance(self._binding, LaunchBinding):
            raise DependencyStop(self._binding)
        if self._guard is None:
            raise DependencyStop("dependency.guard_missing")
        if self._settings.gateway_identity != self._binding.identity_digest:
            raise DependencyStop("dependency.launch_identity_unavailable")
        return self._binding

    def open_run(self, *, session_id: str | None, mode: ExecutionMode, outer_deadline: float | None = None) -> DependencyRun:
        """Attest the Gateway, pin its incarnation and open a run, or raise `DependencyStop` having sent no dependency request.

        ``outer_deadline`` is the enclosing monotonic deadline, if tighter than the one-hour run lifetime."""
        binding = self._binding_or_stop()
        started = self._monotonic()
        run_deadline = min(started + RUN_SECONDS, outer_deadline if outer_deadline is not None else float("inf"))
        nonce = gateway_identity.new_nonce()
        identity_post = self._post_factory(self._settings, timeout=gateway_identity.READ_SECONDS, path=gateway_identity.PATH)
        try:
            status, reply = identity_post(build_request(nonce), deadline=run_deadline)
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
        run = DependencyRun(
            self, binding, attested.incarnation, session_id=session_id, mode=mode, started=started, run_deadline=run_deadline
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
    ) -> None:
        self._client, self._binding, self._incarnation = client, binding, incarnation
        self._session_id, self._mode = session_id, mode
        self.run_id = secrets.token_hex(16)
        self._run_deadline = run_deadline
        self._automatic_deadline = min(run_deadline, started + AUTOMATIC_SECONDS)
        self._explicit_left = EXPLICIT_SECONDS
        self._explicit_in_flight = 0
        self._explicit_since = 0.0
        self._verified: set[tuple[str, str, str]] = set()
        self._lock = threading.Lock()
        self._slots = threading.BoundedSemaphore(CONCURRENT_REQUESTS)
        self._cancelled = False
        self._posts: dict[str, Post] = {}

    @property
    def cancelled(self) -> bool:
        return self._cancelled

    def _wall(self, deadline: float) -> str:
        return format_utc(self._client._wall_ms() + int((deadline - self._client._monotonic()) * 1000))

    def open(self) -> None:
        deadline = min(self._run_deadline, self._client._monotonic() + OPEN_SECONDS)
        fields = {"open_id": secrets.token_hex(16), "run_deadline_utc": self._wall(self._run_deadline)}
        self._send(MAVEN_ROUTE, "open", fields, deadline)

    def call(
        self,
        route: str,
        action: str,
        fields: Mapping[str, Any],
        *,
        phase: Phase,
        origin: Origin | None = None,
        via: tuple[str, str, str] | None = None,
    ) -> dict[str, Any]:
        """One dependency action (not ``open``) under ``phase``'s allowance. Raises `DependencyStop` to refuse or discard.

        An identity-bearing action needs the host's origin decision (design F1), checked here before any request:
        ``listed`` (every group publicly listed), ``verified_central`` (``via`` names a model this run received verified,
        whose bytes declared the identity) or ``direct`` (the strict `/deps` command, when the policy allows it). OSV
        identities must each be listed or verified in this run. Anything else is not looked up."""
        if action in {"open", "cancel"}:
            raise DependencyStop("dependency.action_reserved")
        self._admit(action, fields, origin, via)
        if phase == "automatic":
            return self._remember(action, fields, self._send(route, action, fields, self._automatic_deadline))
        # The explicit allowance is spent by the union of explicit work in flight: reads that overlap share one window.
        with self._lock:
            now = self._client._monotonic()
            if self._explicit_in_flight == 0:
                self._explicit_since = now
            self._explicit_in_flight += 1
            deadline = min(self._run_deadline, self._explicit_since + self._explicit_left)
        try:
            return self._remember(action, fields, self._send(route, action, fields, deadline))
        finally:
            with self._lock:
                self._explicit_in_flight -= 1
                if self._explicit_in_flight == 0:
                    spent = self._client._monotonic() - self._explicit_since
                    self._explicit_left = max(0.0, self._explicit_left - spent)

    def _admit(self, action: str, fields: Mapping[str, Any], origin: Origin | None, via: tuple[str, str, str] | None) -> None:
        if action not in _IDENTITY_ACTIONS:
            return
        policy = self._binding.policy
        if action in {"osv_batch", "osv_query"}:
            items = fields.get("identities") if action == "osv_batch" else [fields.get("identity")]
            if not isinstance(items, list) or not all(self._known(item) for item in items):
                raise DependencyStop("dependency.origin_unknown")
            return
        group = fields.get("group")
        if not isinstance(group, str) or policy.private_denies(group):
            raise DependencyStop("dependency.origin_unknown")
        if origin == "listed" and policy.publicly_listed(group):
            return
        if origin == "direct" and policy.allow_direct_coordinate:
            return
        with self._lock:
            verified = via is not None and via in self._verified
        if origin == "verified_central" and verified:
            return
        raise DependencyStop("dependency.origin_unknown")

    def _known(self, item: object) -> bool:
        if not isinstance(item, dict) or not all(isinstance(item.get(k), str) for k in ("group", "artifact", "version")):
            return False
        if self._binding.policy.publicly_listed(item["group"]):
            return True
        with self._lock:
            return (item["group"], item["artifact"], item["version"]) in self._verified

    def _remember(self, action: str, fields: Mapping[str, Any], reply: dict[str, Any]) -> dict[str, Any]:
        if action == "model" and reply.get("status") == "verified":
            with self._lock:
                self._verified.add((str(fields["group"]), str(fields["artifact"]), str(fields["version"])))
        return reply

    def cancel(self) -> None:
        """Stop the run: no request starts after this, and a result still in flight is discarded. Best effort upstream."""
        with self._lock:
            if self._cancelled:
                return
            self._cancelled = True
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

    def _send(self, route: str, action: str, fields: Mapping[str, Any], deadline: float, *, after_cancel: bool = False) -> dict[str, Any]:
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
            if self._cancelled and not after_cancel:
                raise DependencyStop("dependency.cancelled")
            body = {**fields, "action": action, "run_id": self.run_id, "deadline_utc": self._wall(deadline)}
            raw = json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")
            headers = {
                INCARNATION_HEADER: self._incarnation,
                PROOF_HEADER: self._binding.sign(incarnation=self._incarnation, route=route, raw_body=raw),
            }
            try:
                status, reply = self._post(route)(raw, headers=headers, deadline=deadline)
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

    def _post(self, route: str) -> Post:
        with self._lock:
            post = self._posts.get(route)
            if post is None:
                post = self._client._post_factory(self._client._settings, timeout=RUN_SECONDS, path=route, max_reply_bytes=MAX_REPLY_BYTES)
                self._posts[route] = post
        return post


__all__ = ["DependencyClient", "DependencyRun", "DependencyStop", "launch_binding"]
