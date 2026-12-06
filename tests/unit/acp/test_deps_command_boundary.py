"""Plan 12.17 Task 5: `/deps` controls L1 and D1 at the real boundary (Codex Task 5 review, findings 4 and 5).

Typed as a prompt, through the real ACP adapter, the real service and client, and a real loopback Gateway over the fixture
transport. The Gateway and the host are composed here from separate policies and attestations, so a refusal comes from the
Gateway's own checks and a policy setting is signed on both sides (not a host object changed after the fact)."""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr

from optimus.config.gateway import OptimusGatewaySettings
from optimus.context.dependency_client import DependencyClient
from optimus.guardrails.pre_tool import PreToolGuard
from optimus.usage.savings_report import Post, gateway_post
from optimus_gateway import dependency_routes as dr
from optimus_gateway.dependency_cache import DependencyCache, InMemoryCacheClient
from optimus_gateway.dependency_fixture import FixtureTransport
from optimus_gateway.dependency_state import DependencyRunState, InMemoryRunScripts, ReplayFence
from optimus_gateway.models import GatewayServiceConfig
from optimus_security import dependency_attestation as da
from optimus_security import gateway_identity as gi
from optimus_security.dependency_policy import MAVEN_ROUTE, DependencyPolicy, parse_policy
from tests.unit.acp.test_dependency_acp import APP
from tests.unit.acp.test_deps_command import _Bare, _grants
from tests.unit.context.test_dependency_service import KEY, NOW_MS, POLICY, SHARED_SECRET, World, controls, pom
from tests.unit.optimus_gateway import test_dependency_routes as routes_test

# `/deps inventory` of the standard workspace reads these public models; the lookups below list these publications
LISTED = b"<metadata><groupId>org.x</groupId><artifactId>a</artifactId><versioning><versions><version>1</version></versions></versioning></metadata>"
NAMED = b"<metadata><groupId>org.y</groupId><artifactId>named</artifactId><versioning><versions><version>1</version><version>2</version></versions></versioning></metadata>"
OWN = b"<metadata><groupId>org.ws</groupId><artifactId>app</artifactId><versioning><versions><version>1</version><version>2</version></versions></versioning></metadata>"


def _listing(group: str, artifact: str) -> str:
    return f"https://repo1.maven.org/maven2/{group.replace('.', '/')}/{artifact}/maven-metadata.xml"


LISTED_URL, NAMED_URL, OWN_URL = _listing("org.x", "a"), _listing("org.y", "named"), _listing("org.ws", "app")
ROWS = [
    *controls(),
    ("GET", LISTED_URL, None, 200, LISTED),
    ("GET", NAMED_URL, None, 200, NAMED),
    ("GET", OWN_URL, None, 200, OWN),
]


def signed_policy(*, direct: bool, private: str = "none") -> DependencyPolicy:
    parsed = parse_policy(
        {
            "OPTIMUS_GATEWAY_DEPENDENCY_ENABLED": "true",
            "OPTIMUS_GATEWAY_DEPENDENCY_ALLOWED_HOSTS": "repo1.maven.org,start.spring.io,api.osv.dev",
            "OPTIMUS_GATEWAY_DEPENDENCY_PUBLIC_GROUPS": "org.springframework.boot,org.springframework.cloud,org.x",
            "OPTIMUS_GATEWAY_DEPENDENCY_PRIVATE_GROUPS": private,
            "OPTIMUS_GATEWAY_DEPENDENCY_ALLOW_DIRECT_COORDINATE": "true" if direct else "false",
            "OPTIMUS_GATEWAY_DEPENDENCY_MAX_CALLS_PER_RUN": "200",
            "OPTIMUS_GATEWAY_DEPENDENCY_MAX_SENDS_PER_RUN": "400",
        }
    )
    assert isinstance(parsed, DependencyPolicy)
    return parsed


class Boundary:
    """A loopback Gateway that can be replaced, and the host client that attests and signs against it.

    ``gateway_policy`` and ``host_policy`` are composed apart: the Gateway's `dependency_policy` and attestation projection on one
    side, the host's `LaunchBinding` on the other. ``attested=False`` serves no dependency attestation at all."""

    def __init__(
        self, *, gateway_policy: DependencyPolicy = POLICY, host_policy: DependencyPolicy | None = None, attested: bool = True
    ) -> None:
        self.gateway_policy, self.host_policy = gateway_policy, host_policy or gateway_policy
        self.clock = [NOW_MS]
        self.transport = routes_test._Counting(FixtureTransport.controls(ROWS, label="boundary controls"))
        self.identity = routes_test._identity()
        self.scripts = InMemoryRunScripts()
        self.tamper: Callable[[bytes], bytes] | None = None  # applied to the raw bytes of a Maven request after the host signed them
        self.tamper_open = False  # whether the signed open is altered too, or only the requests after it
        self.before_first_request: Callable[[], None] | None = None  # runs once, before the first request after the open
        self._once = threading.Lock()
        self.served = 0
        self.server: Any = None
        self.thread: threading.Thread | None = None
        self.serve(port=0, attested=attested)

    def serve(self, *, port: int, attested: bool = True) -> None:
        """A new Gateway process: the same configuration, a fresh incarnation and fresh run state."""
        self.served += 1
        attestation = (
            da.ServedAttestation.compose(digest=self.identity.digest, projection=self.gateway_policy.projection(), hmac_key=KEY)
            if attested
            else None
        )
        config = GatewayServiceConfig(
            bind_host="127.0.0.1",
            bind_port=port,
            shared_secret=SHARED_SECRET,
            provider="openrouter",
            provider_api_key="sk-or-test",  # pragma: allowlist secret - synthetic test fixture
            base_url="http://127.0.0.1:9/api/v1",
            dependency_policy=self.gateway_policy,
            local_identity=gi.ServedIdentity(self.identity, gi.proof_key(KEY)),
            dependency_attestation=attestation,
        )
        self.scripts = InMemoryRunScripts()
        routes = (
            None
            if attestation is None
            else dr.DependencyRoutes(
                policy=self.gateway_policy,
                attestation=attestation,
                state=DependencyRunState(client=self.scripts, wall_ms=lambda: self.clock[0]),
                cache=DependencyCache(client=InMemoryCacheClient(), wall_ms=lambda: self.clock[0]),
                transport=self.transport,
                fence=ReplayFence(),
            )
        )
        self.server, self.thread = routes_test._serve(routes, config)

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        assert self.thread is not None
        self.thread.join(5)

    def replace(self) -> None:
        """The honest equivalent of a restarted process: the first server is shut down and a second one, composed from the
        identical configuration with a freshly drawn incarnation, is served on the same port."""
        port = self.server.server_address[1]
        self.stop()
        self.serve(port=port)

    def _factory(self, settings: OptimusGatewaySettings, **kw: Any) -> Post:
        post = gateway_post(settings, **kw)
        if kw.get("path") != MAVEN_ROUTE:
            return post

        def wrapped(raw: bytes, **extra: Any) -> tuple[int, Any]:
            opening = b'"action":"open"' in raw
            if not opening:
                with self._once:
                    hook, self.before_first_request = self.before_first_request, None
                    if hook is not None:
                        hook()  # every later request waits here, so none reaches the old process after the replacement
            if self.tamper is not None and (self.tamper_open or not opening):
                raw = self.tamper(raw)
            return post(raw, **extra)

        return wrapped

    def world(self) -> World:
        port = self.server.server_address[1]
        client = DependencyClient(
            binding=da.LaunchBinding.compose(identity_digest=self.identity.digest, policy=self.host_policy, hmac_key=KEY),
            settings=OptimusGatewaySettings(
                gateway_url=f"http://127.0.0.1:{port}",
                optimus_api_key=SecretStr(SHARED_SECRET),
                gateway_identity=self.identity.digest,
            ),
            guard=PreToolGuard.for_workspace(workspace_root=".", allowed_network_hosts=(), public_metadata_enabled=True),
            post_factory=self._factory,
            wall_ms=lambda: self.clock[0],
        )
        return World(self.transport, client)


@pytest.fixture
def boundary() -> Iterator[Callable[..., Boundary]]:
    made: list[Boundary] = []

    def make(**kw: Any) -> Boundary:
        made.append(Boundary(**kw))
        return made[-1]

    yield make
    for each in made:
        each.stop()


@pytest.fixture
def root(tmp_path: Path) -> Path:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "pom.xml").write_bytes(APP)
    return workspace


@pytest.fixture
def own_modules(tmp_path: Path) -> Path:
    """An aggregator whose module `org.ws:app` is the workspace's own coordinate."""
    workspace = tmp_path / "own"
    (workspace / "app").mkdir(parents=True)
    (workspace / "pom.xml").write_bytes(pom("org.ws:parent:1", packaging="pom", modules="<module>app</module>"))
    (workspace / "app" / "pom.xml").write_bytes(pom("org.ws:app:1", parent="org.ws:parent:1"))
    return workspace


# --- L1: a refusal at the real boundary sends nothing -----------------------------------------------------------------------


async def test_a_gateway_that_serves_no_dependency_attestation_is_refused_with_its_typed_reason(
    boundary: Callable[..., Boundary], root: Path
) -> None:
    rig = boundary(attested=False)
    bare = _Bare(rig.world(), root)
    session_id = await bare.session()
    await bare.say(session_id, "/deps inventory")
    assert "dependency.attestation_unsupported" in bare.texts() and "Nothing was sent" in bare.texts()
    assert [p for p in bare.posts if p] == [gi.PATH]  # the versioned challenge was the only request, and it was refused
    assert rig.transport.calls == [] and bare.gateway.inputs == [] and not rig.scripts.hashes


async def test_a_valid_attestation_under_a_non_200_status_is_refused_before_any_open(boundary: Callable[..., Boundary], root: Path) -> None:
    """The status check on its own (Codex re-review 2): a freshly signed, valid reply that arrives under a non-200 status
    is refused with the typed reason, and no signed open is built."""
    rig = boundary()
    world = rig.world()
    real = world.client._post_factory  # noqa: SLF001

    def factory(settings: OptimusGatewaySettings, **kw: Any) -> Post:
        post = real(settings, **kw)
        if kw.get("path") != gi.PATH:
            return post

        def degraded(raw: bytes, **extra: Any) -> tuple[int, Any]:
            _status, reply = post(raw, **extra)
            return 503, reply

        return degraded

    world.client._post_factory = factory  # noqa: SLF001
    bare = _Bare(world, root)
    session_id = await bare.session()
    await bare.say(session_id, "/deps inventory")
    assert "dependency.attestation_unsupported" in bare.texts(), bare.texts()
    assert [p for p in bare.posts if p] == [gi.PATH] and MAVEN_ROUTE not in bare.posts
    assert rig.transport.calls == [] and bare.gateway.inputs == [] and not rig.scripts.hashes


@pytest.mark.parametrize("open_too", [True, False])
async def test_a_request_changed_after_signing_is_refused_by_the_gateway_before_any_handler(
    boundary: Callable[..., Boundary], root: Path, open_too: bool
) -> None:
    rig = boundary()
    bare = _Bare(rig.world(), root)
    rig.tamper = lambda raw: raw + b" "  # the host signed these bytes; the Gateway receives others
    rig.tamper_open = open_too  # the signed open itself is altered, or only what follows it
    session_id = await bare.session()
    await bare.say(session_id, "/deps inventory")
    assert "dependency.gateway:401" in bare.texts(), bare.texts()
    assert rig.transport.calls == [] and bare.gateway.inputs == []  # refused before the handler: no upstream send, no model call
    assert not any(run.get("ops") not in (None, "0") for run in rig.scripts.hashes.values())


async def test_a_same_config_replacement_after_pinning_is_refused_and_the_next_command_attests_afresh(
    boundary: Callable[..., Boundary], root: Path
) -> None:
    rig = boundary()
    first = rig.server
    rig.before_first_request = rig.replace  # after the attestation and the signed open, the process is replaced
    bare = _Bare(rig.world(), root)
    session_id = await bare.session()
    await bare.say(session_id, "/deps inventory", "r1")
    assert rig.served == 2 and rig.server is not first
    assert "dependency.gateway:409" in bare.texts(), bare.texts()  # the pinned incarnation is not the replacement's
    assert rig.transport.calls == [] and bare.gateway.inputs == []
    await bare.say(session_id, "/deps inventory", "r2")  # the next command attests the replacement and succeeds
    assert "deps.inventory: ok" in bare.texts() and "dep org.x:a:1" in bare.texts()
    assert rig.transport.calls and bare.gateway.inputs == []


# --- D1: the opt-in is a signed policy on both sides ------------------------------------------------------------------------


async def test_opt_in_off_lists_a_public_group_and_does_not_look_up_one_that_is_not_public(
    boundary: Callable[..., Boundary], own_modules: Path
) -> None:
    rig = boundary(gateway_policy=signed_policy(direct=False))
    bare = _Bare(rig.world(), own_modules)
    session_id = await bare.session()
    await bare.say(session_id, "/deps lookup org.x:a")
    assert "deps.lookup: ok" in bare.texts() and "version 1" in bare.texts()
    assert rig.transport.calls == [LISTED_URL]
    for text in ("/deps lookup org.y:named", "/deps lookup org.ws:app"):  # not public; the second is the workspace's own
        await bare.say(session_id, text)
        assert "not looked up" in bare.texts(), bare.texts()
    assert rig.transport.calls == [LISTED_URL] and bare.gateway.inputs == []  # nothing more left


async def test_opt_in_on_lists_the_workspaces_own_module_and_it_goes_out_once(
    boundary: Callable[..., Boundary], own_modules: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = boundary(gateway_policy=signed_policy(direct=True))
    issued = _grants(monkeypatch)
    bare = _Bare(rig.world(), own_modules)
    session_id = await bare.session()
    await bare.say(session_id, "/deps lookup org.ws:app")
    assert "deps.lookup: ok" in bare.texts() and "version 2" in bare.texts()
    assert rig.transport.calls == [OWN_URL]
    assert issued == [("publication", {"group": "org.ws", "artifact": "app"})]


async def test_an_explicit_private_rule_sends_nothing_even_with_the_opt_in(boundary: Callable[..., Boundary], own_modules: Path) -> None:
    rig = boundary(gateway_policy=signed_policy(direct=True, private="org.ws"))
    bare = _Bare(rig.world(), own_modules)
    session_id = await bare.session()
    await bare.say(session_id, "/deps lookup org.ws:app")
    assert "not looked up" in bare.texts(), bare.texts()
    assert rig.transport.calls == [] and bare.gateway.inputs == []


@pytest.mark.parametrize("host_direct", [True, False])
async def test_a_host_policy_that_differs_from_the_gateways_is_refused_at_attestation(
    boundary: Callable[..., Boundary], own_modules: Path, host_direct: bool
) -> None:
    rig = boundary(gateway_policy=signed_policy(direct=not host_direct), host_policy=signed_policy(direct=host_direct))
    bare = _Bare(rig.world(), own_modules)
    session_id = await bare.session()
    await bare.say(session_id, "/deps lookup org.ws:app")
    assert "dependency.policy_mismatch" in bare.texts() and rig.transport.calls == []
