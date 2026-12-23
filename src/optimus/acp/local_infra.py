from __future__ import annotations

import contextlib
import hashlib
import ipaddress
import json
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
from collections.abc import Callable, Mapping
from contextvars import copy_context
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import redis
from pydantic import SecretStr
from redis.asyncio.connection import SSLConnection as RedisSSLConnection
from redis.asyncio.connection import parse_url as parse_redis_url
from redis.backoff import NoBackoff
from redis.retry import Retry

from optimus.acp.local_gateway_secrets import ProviderCredentialResolution
from optimus.acp.process_lifecycle import cleanup_failure, raise_preserving_failure
from optimus.agent.defaults import default_agent_model
from optimus.config.gateway import _DEFAULT_GATEWAY_URL, _LOOPBACK_HOSTS, LOCAL_PROVIDER_KEY_NAMES, OptimusGatewaySettings
from optimus.runtime.frozen_exception import frozen_exception
from optimus.usage.savings_report import ReportTransportError, gateway_post
from optimus_model_policy.binding import operator_override, trusted_snapshot
from optimus_security import gateway_identity
from optimus_security.accounting_config import AccountingConfigError, accounting_literal, accounting_root, config_literal
from optimus_security.dependency_attestation import manifest_literal as dependency_manifest_literal
from optimus_security.launch_manifest import build_gateway_child_manifest, serialize_gateway_child_manifest
from optimus_security.memory_index_config import ACL_NAME as MEMORY_INDEX_ACL_NAME
from optimus_security.memory_index_config import MemoryIndexConfig, MemoryIndexConfigError, memory_index_literal, memory_index_root
from optimus_security.memory_index_config import config_literal as memory_index_config_literal
from optimus_security.memory_index_config import read as read_memory_index_config
from optimus_security.memory_store_config import ACL_NAME as MEMORY_STORE_ACL_NAME
from optimus_security.memory_store_config import MemoryStoreConfig, MemoryStoreConfigError, memory_store_literal, memory_store_root
from optimus_security.memory_store_config import config_literal as memory_store_config_literal
from optimus_security.memory_store_config import read as read_memory_store_config
from optimus_security.url_schemes import open_http_url

# _LOOPBACK_HOSTS reused from optimus.config.gateway (agent-side package, already imported
# elsewhere in bootstrap.py) rather than src/optimus_gateway/models.py's own separate copy of the
# same frozenset — the local-gateway-service plan documents optimus_gateway as "a distinct
# process/deployable, not a module the agent imports," so this module must not import across
# that boundary even though optimus_gateway/models.py happens to define an identical constant.

# The agent-facing environ (passed to build_configured_server / strict run_preflight) must never
# contain a real vendor key OR the local gateway's own auth secret. LOCAL_PROVIDER_KEY_NAMES alone
# is not enough: it's the set OptimusGatewaySettings.from_env() explicitly rejects (ANTHROPIC_API_KEY,
# OPENAI_API_KEY, etc.), but OPTIMUS_LOCAL_GATEWAY_PROVIDER_API_KEY — the var GatewayServiceConfig
# reads for the openai/openrouter path — was deliberately NOT put in that set (it exists precisely
# to avoid the ANTHROPIC_API_KEY-style collision; see
# docs/superpowers/plans/archive/2026-07-07-local-optimus-gateway-service.md, Scope item 5), so it would
# otherwise leak through untouched even though it is still a real provider API key. Also strip
# OPTIMUS_LOCAL_GATEWAY_SHARED_SECRET: once apply_local_defaults() has copied its value into
# OPTIMUS_API_KEY, the agent view should keep only that public contract name, not the
# gateway-internal duplicate under its own name. Found in 2026-07-08 review, round 3.
# Retired Plan 11.4 trust-seam names remain strip-only exclusions (not launch-registry
# members); keep them as plain literals so Task 9 retirement rg can still see them.
RETIRED_AGENT_ENVIRON_KEYS = frozenset(
    {
        "OPTIMUS_PRODUCTION_MODE",
        "OPTIMUS_EXTRA_GATEWAY_ORIGINS",
    }
)
_AGENT_ENVIRON_EXCLUDED_KEYS = (
    LOCAL_PROVIDER_KEY_NAMES
    | {
        "OPTIMUS_LOCAL_GATEWAY_PROVIDER_API_KEY",
        "OPTIMUS_LOCAL_GATEWAY_SHARED_SECRET",
    }
    | RETIRED_AGENT_ENVIRON_KEYS
)

_REDIS_CONTAINER_NAME = "optimus-redis"
_REDIS_IMAGE = "redis:8"
_REDIS_READY_TIMEOUT_SECONDS = 15.0
_REDIS_PROBE_SECONDS = 2.0
_GATEWAY_READY_TIMEOUT_SECONDS = 10.0
_POLL_INTERVAL_SECONDS = 0.5
_DEFAULT_REDIS_URL = "redis://127.0.0.1:6379/0"
_MEMORY_RESOURCE_LABEL = "optimus.memory.resource"
_MEMORY_HEADROOM_MB = 512  # room above maxmemory for persistence rewrites (agent-selected)
DEFAULT_REDIS_URL = _DEFAULT_REDIS_URL
_PHOENIX_CONTAINER_NAME = "optimus-phoenix"
_PHOENIX_IMAGE = "arizephoenix/phoenix:latest"
_PHOENIX_PORT = 6006
_PHOENIX_READY_TIMEOUT_SECONDS = 30.0
LOCAL_PHOENIX_BASE_URL = "http://127.0.0.1:6006"
LOCAL_PHOENIX_OTLP_ENDPOINT = "http://127.0.0.1:6006/v1/traces"
_PHOENIX_HEALTHZ_URL = f"{LOCAL_PHOENIX_BASE_URL}/healthz"
_SYSTEM_ENV_KEYS = ("SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "PATHEXT", "PATH", "TEMP", "TMP")
_EMPTY_MAPPING: Mapping[str, str] = {}


@frozen_exception
@dataclass(frozen=True)
class LocalInfrastructureError(Exception):
    code: str
    user_message: str

    def __str__(self) -> str:
        return self.user_message


def _noop_log(_message: str) -> None:
    return


def _is_loopback(host: str | None) -> bool:
    return (host or "").lower() in _LOOPBACK_HOSTS


def apply_local_defaults(
    environ: Mapping[str, str],
    *,
    config_root: Path,
    resolved_shared_secret: str | None = None,
) -> dict[str, str]:
    """Fill in loopback defaults for URLs and model.

    Plan 9.96, Task 5: credential resolution (the shared secret projected to
    OPTIMUS_API_KEY) is no longer performed here by re-reading
    .env.gateway/keyring — the launch gate's resolve_launch_candidate()
    resolves it exactly once and the caller passes the result in via
    resolved_shared_secret. This function's own config_root/environ inputs
    are used only for the URL/model default-filling that has nothing to
    do with credentials.
    """
    resolved = dict(environ)

    if not resolved.get("OPTIMUS_REDIS_URL", "").strip():
        resolved["OPTIMUS_REDIS_URL"] = _DEFAULT_REDIS_URL
    if not resolved.get("OPTIMUS_GATEWAY_URL", "").strip():
        resolved["OPTIMUS_GATEWAY_URL"] = _DEFAULT_GATEWAY_URL

    if not _is_loopback(urlparse(resolved["OPTIMUS_GATEWAY_URL"]).hostname):
        return resolved

    if not resolved.get("OPTIMUS_AGENT_MODEL", "").strip():
        # Plan 12.2 Task 5: one default source -- today's alias while registry enforcement is
        # inactive, the trusted registry's medium default once it is active.
        resolved["OPTIMUS_AGENT_MODEL"] = default_agent_model(trusted_snapshot())
    if not resolved.get("OPTIMUS_API_KEY", "").strip() and resolved_shared_secret:
        resolved["OPTIMUS_API_KEY"] = resolved_shared_secret

    return resolved


def strip_local_provider_keys(environ: Mapping[str, str]) -> dict[str, str]:
    """Produce the agent-facing environ view: never contains a real vendor key or the local
    gateway's own auth secret under its gateway-side name.

    ensure_local_gateway() legitimately reads provider keys and the shared secret from the
    UNSANITIZED environ to construct the spawned gateway's own child env. But
    OptimusGatewaySettings.from_env() — reached from build_configured_server and, in strict mode,
    run_preflight — explicitly rejects any LOCAL_PROVIDER_KEY_NAMES entry with
    ProviderKeyViolation (the anthropic-provider collision), and even where a name isn't on that
    reject list (OPTIMUS_LOCAL_GATEWAY_PROVIDER_API_KEY for openai/openrouter), it's still a real
    provider API key that should never sit in the agent's own view — see
    _AGENT_ENVIRON_EXCLUDED_KEYS above. The two call sites must never share one environ object.
    Callers pass this function's output to build_configured_server/run_preflight; they pass the
    original, unsanitized environ to ensure_local_gateway.
    """
    return {key: value for key, value in environ.items() if key not in _AGENT_ENVIRON_EXCLUDED_KEYS}


def _tcp_reachable(host: str, port: int, *, timeout: float = 1.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _docker_daemon_reachable(docker: str) -> bool:
    try:
        result = subprocess.run([docker, "ps"], capture_output=True, text=True, check=False, timeout=5)
    except OSError, subprocess.TimeoutExpired:
        return False
    return result.returncode == 0


def _pinned(docker: str, host: str | None) -> list[str]:
    """The Docker command, pinned to one engine when ``host`` is given, so a context switched meanwhile is not followed."""
    return [docker] if host is None else [docker, "--host", host]


def _container_exists(docker: str, name: str, *, host: str | None = None) -> bool:
    try:
        result = subprocess.run(
            [*_pinned(docker, host), "ps", "-a", "--filter", f"name=^/{name}$", "--format", "{{.Names}}"],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
    except OSError, subprocess.TimeoutExpired:
        return False
    return name in result.stdout.split()


def _docker_published_port_owners(docker: str, port: int, *, host: str | None = None) -> list[tuple[str, str]]:
    """Return exact (name, image) pairs publishing ``port`` on the Docker host."""
    try:
        result = subprocess.run(
            [*_pinned(docker, host), "ps", "--filter", f"publish={port}", "--format", "{{.Names}}\t{{.Image}}"],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
    except OSError, subprocess.TimeoutExpired:
        return []
    if result.returncode != 0:
        return []
    owners: list[tuple[str, str]] = []
    for line in result.stdout.splitlines():
        name, sep, image = line.partition("\t")
        if not sep or not name.strip():
            continue
        owners.append((name.strip(), image.strip()))
    return owners


def _container_redis_run_id(docker: str) -> str | None:
    """The run_id the optimus-redis container's server reports from inside the container, or None."""
    try:
        result = subprocess.run(
            [docker, "exec", _REDIS_CONTAINER_NAME, "redis-cli", "INFO", "server"],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
    except OSError, subprocess.TimeoutExpired:
        return None
    if result.returncode != 0:
        return None
    for line in result.stdout.splitlines():
        key, _, value = line.strip().partition(":")
        if key == "run_id" and value:
            return value
    return None


def _redis_run_id(host: str, port: int, *, tls: bool) -> str | None:
    """The run_id the server at ``host:port`` reports, from one attempt within the probe's bound; None for anything that
    is not a Redis answering INFO. Built from the address only, so no URL option can lengthen or retry it."""
    client = redis.Redis(
        host=host,
        port=port,
        ssl=tls,
        socket_timeout=_REDIS_PROBE_SECONDS,
        socket_connect_timeout=_REDIS_PROBE_SECONDS,
        retry=Retry(NoBackoff(), 0),
        decode_responses=True,
    )
    try:
        run_id = client.info("server").get("run_id")
    except Exception:  # noqa: BLE001 - a refused, stalled or malformed reply proves nothing; the caller refuses
        return None
    finally:
        client.close()
    return run_id if isinstance(run_id, str) and run_id else None


def _confirm_redis_identity(host: str, port: int, *, tls: bool) -> None:
    """#480: reuse a listening Redis only when it is the optimus-redis container itself: the run_id it reports, a random
    value per server start, equals the one read inside the container. Anything else refuses, and the listener is never
    stopped or changed. (OPTIMUS_REDIS_URL carries no credentials, so no authenticated identity is available to prove.)"""
    run_id = _redis_run_id(host, port, tls=tls)
    docker = shutil.which("docker")
    if run_id is not None and docker is not None and run_id == _container_redis_run_id(docker):
        return
    raise LocalInfrastructureError(
        code="REDIS_IDENTITY_UNCONFIRMED",
        user_message=(
            f"Something is listening at {host}:{port}, but it did not prove it is this setup's Redis, the "
            f"{_REDIS_CONTAINER_NAME} container. Optimus will not use it, and will not stop or change it. Stop that "
            f"listener yourself so Optimus can start {_REDIS_CONTAINER_NAME} there, or set OPTIMUS_REDIS_URL to the port "
            f"{_REDIS_CONTAINER_NAME} publishes, and approve the launch again."
        ),
    )


def _redis_endpoint(redis_url: str) -> tuple[str, int, bool] | None:
    """Where the runtime connects for this URL, and whether over TLS, read with the parser its pool uses: a `?port=`
    option and a percent-encoded host count, so what is checked is what is used. None for a URL that parser refuses,
    which pre-flight then refuses too."""
    try:
        options = parse_redis_url(redis_url)
        return str(options.get("host", "localhost")), int(options.get("port", 6379)), options.get("connection_class") is RedisSSLConnection
    except ValueError, TypeError:
        return None


def _redis_host_is_local(host: str, port: int) -> bool:
    """Whether the runtime's connection to ``host`` lands on this machine: any loopback address (all of 127.0.0.0/8 and
    ::1), or a name such as `localhost` that resolves to one. Anything else is a remote Redis, left to pre-flight."""
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        pass
    try:
        addresses = {str(info[4][0]).split("%")[0] for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)}
        return any(ipaddress.ip_address(address).is_loopback for address in addresses)
    except OSError, ValueError:
        return False


def confirm_local_redis(redis_url: str) -> None:
    """For a launch that starts nothing (`--no-auto-start`): a loopback Redis that answers must prove itself as one this
    launch would start must. A remote Redis, or none at all, is left to pre-flight."""
    endpoint = _redis_endpoint(redis_url)
    if endpoint is not None and _redis_host_is_local(endpoint[0], endpoint[1]) and _tcp_reachable(endpoint[0], endpoint[1]):
        _confirm_redis_identity(endpoint[0], endpoint[1], tls=endpoint[2])


def ensure_local_redis(redis_url: str, *, log: Callable[[str], None] = _noop_log) -> None:
    endpoint = _redis_endpoint(redis_url)
    if endpoint is None or not _redis_host_is_local(endpoint[0], endpoint[1]):
        return
    host, port, tls = endpoint
    if _tcp_reachable(host, port):
        _confirm_redis_identity(host, port, tls=tls)
        return

    docker = shutil.which("docker")
    if docker is None:
        log("optimus-agent: docker not found on PATH; leaving Redis pre-flight to fail closed.")
        return
    if not _docker_daemon_reachable(docker):
        log("optimus-agent: Docker daemon not reachable; leaving Redis pre-flight to fail closed.")
        return

    if _container_exists(docker, _REDIS_CONTAINER_NAME):
        log(f"optimus-agent: starting existing {_REDIS_CONTAINER_NAME} container...")
        subprocess.run([docker, "start", _REDIS_CONTAINER_NAME], capture_output=True, text=True, check=False)
    else:
        log(f"optimus-agent: creating {_REDIS_CONTAINER_NAME} container ({_REDIS_IMAGE})...")
        subprocess.run(
            [docker, "run", "-d", "--name", _REDIS_CONTAINER_NAME, "-p", f"127.0.0.1:{port}:6379", _REDIS_IMAGE],
            capture_output=True,
            text=True,
            check=False,
        )

    deadline = time.monotonic() + _REDIS_READY_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        if _tcp_reachable(host, port):
            _confirm_redis_identity(host, port, tls=tls)  # another listener may have taken the port first
            return
        time.sleep(_POLL_INTERVAL_SECONDS)
    log(f"optimus-agent: {_REDIS_CONTAINER_NAME} did not become reachable in time; leaving pre-flight to fail closed.")


def _phoenix_health_ready(url: str) -> bool:
    try:
        with open_http_url(url, timeout=1.0) as response:
            return 200 <= int(getattr(response, "status", 200)) < 300
    except urllib.error.URLError, TimeoutError, OSError, ValueError:
        return False


def _docker_container_image(docker: str, name: str, *, host: str | None = None) -> str | None:
    try:
        result = subprocess.run(
            [*_pinned(docker, host), "inspect", "--format", "{{.Config.Image}}", name],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
    except OSError, subprocess.TimeoutExpired:
        return None
    if result.returncode != 0:
        return None
    image = result.stdout.strip()
    return image or None


def _assert_phoenix_port_identity(*, docker: str, log: Callable[[str], None], host: str | None = None) -> None:
    owners = _docker_published_port_owners(docker, _PHOENIX_PORT, host=host)
    if not owners:
        return
    names = [name for name, _image in owners]
    if any(name != _PHOENIX_CONTAINER_NAME for name in names):
        observed = ", ".join(names)
        raise LocalInfrastructureError(
            code="PHOENIX_PORT_CONFLICT",
            user_message=(
                f"Local Phoenix port {_PHOENIX_PORT} is owned by Docker container {observed}, "
                f"not {_PHOENIX_CONTAINER_NAME}. Stop or reconfigure that container yourself; "
                "Optimus will not stop or delete the conflicting container."
            ),
        )
    for name, image in owners:
        if image != _PHOENIX_IMAGE:
            raise LocalInfrastructureError(
                code="PHOENIX_IMAGE_CONFLICT",
                user_message=(
                    f"Named container {name} is running image {image!r}, expected {_PHOENIX_IMAGE!r}. "
                    "Stop or recreate the container yourself; Optimus will not mutate it."
                ),
            )


def _local_docker_endpoint(docker: str) -> str | None:
    """The selected Docker engine's endpoint (it reflects DOCKER_HOST too) when that engine runs on this machine: a Unix
    socket, or a named pipe on this machine (`//./pipe/...`, not `//server/pipe/...`). None otherwise. A remote engine's
    port bindings say nothing about this machine's ports."""
    try:
        result = subprocess.run(
            [docker, "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"], capture_output=True, text=True, check=False, timeout=5
        )
    except OSError, subprocess.TimeoutExpired:
        return None
    endpoint = result.stdout.strip()
    parsed = urlparse(endpoint)
    local = parsed.scheme == "unix" or (parsed.scheme == "npipe" and not parsed.netloc and parsed.path.startswith("//./pipe/"))
    return endpoint if result.returncode == 0 and local else None


def _phoenix_binding_conflict(docker: str, host: str) -> str | None:
    """#481: why the optimus-phoenix container is not what answers at the OTLP endpoint, or None when it is: it runs the
    expected image, and the local engine ``host`` holds exactly 127.0.0.1:6006 for it now. Docker binds that address
    exclusively, so while it does, nothing else can answer there."""
    try:
        result = subprocess.run(
            [*_pinned(docker, host), "inspect", "--type", "container", _PHOENIX_CONTAINER_NAME],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
        view: dict[str, Any] | None = json.loads(result.stdout)[0] if result.returncode == 0 else None
    except OSError, subprocess.TimeoutExpired, ValueError, IndexError, TypeError:
        view = None
    if not isinstance(view, dict):
        return f"{_PHOENIX_CONTAINER_NAME} does not exist"
    if not (view.get("State") or {}).get("Running"):
        return f"{_PHOENIX_CONTAINER_NAME} is not running"
    if (view.get("Config") or {}).get("Image") != _PHOENIX_IMAGE:
        return f"{_PHOENIX_CONTAINER_NAME} runs another image"
    bound = ((view.get("NetworkSettings") or {}).get("Ports") or {}).get(f"{_PHOENIX_PORT}/tcp") or []
    if [(binding.get("HostIp"), binding.get("HostPort")) for binding in bound] != [("127.0.0.1", str(_PHOENIX_PORT))]:
        return f"Docker does not publish {_PHOENIX_CONTAINER_NAME} on 127.0.0.1:{_PHOENIX_PORT}"
    return None


def _phoenix_unconfirmed(reason: str) -> LocalInfrastructureError:
    return LocalInfrastructureError(
        code="PHOENIX_IDENTITY_UNCONFIRMED",
        user_message=(
            f"Something answers at {LOCAL_PHOENIX_BASE_URL}, but it is not this setup's Phoenix: {reason}. Optimus will not "
            "send traces there, and will not stop or change what is listening. Stop it yourself so Optimus can start "
            f"{_PHOENIX_CONTAINER_NAME} there, and launch again."
        ),
    )


def ensure_local_phoenix(*, log: Callable[[str], None] = _noop_log) -> str:
    """Return the fixed OTLP endpoint once it is bound to the optimus-phoenix container and healthy (#481)."""
    docker = shutil.which("docker")
    if docker is None:
        raise LocalInfrastructureError(
            code="PHOENIX_DOCKER_MISSING",
            user_message="docker not found on PATH; cannot start local Phoenix.",
        )
    if not _docker_daemon_reachable(docker):
        raise LocalInfrastructureError(
            code="PHOENIX_DOCKER_UNREACHABLE",
            user_message="Docker daemon not reachable; cannot start local Phoenix.",
        )

    host = _local_docker_endpoint(docker)  # every Docker command below is pinned to this engine
    if host is None:
        raise _phoenix_unconfirmed("Docker's selected engine is not on this machine, so its containers cannot vouch for it")
    _assert_phoenix_port_identity(docker=docker, log=log, host=host)

    conflict = _phoenix_binding_conflict(docker, host)
    if conflict is not None and _tcp_reachable("127.0.0.1", _PHOENIX_PORT):
        # The container does not hold the port, yet something answers there: starting it would fail, and the health
        # check below would read the other listener.
        raise _phoenix_unconfirmed(f"{conflict}, yet something already listens on its port")
    if _container_exists(docker, _PHOENIX_CONTAINER_NAME, host=host):
        configured = _docker_container_image(docker, _PHOENIX_CONTAINER_NAME, host=host)
        if configured is not None and configured != _PHOENIX_IMAGE:
            raise LocalInfrastructureError(
                code="PHOENIX_IMAGE_CONFLICT",
                user_message=(
                    f"Named container {_PHOENIX_CONTAINER_NAME} is configured with image "
                    f"{configured!r}, expected {_PHOENIX_IMAGE!r}. Stop or recreate it yourself; "
                    "Optimus will not mutate it."
                ),
            )
        if not _phoenix_health_ready(_PHOENIX_HEALTHZ_URL):
            log(f"optimus-agent: starting existing {_PHOENIX_CONTAINER_NAME} container...")
            subprocess.run(
                [*_pinned(docker, host), "start", _PHOENIX_CONTAINER_NAME],
                capture_output=True,
                text=True,
                check=False,
            )
    else:
        log(f"optimus-agent: creating {_PHOENIX_CONTAINER_NAME} container ({_PHOENIX_IMAGE})...")
        subprocess.run(
            [
                *_pinned(docker, host),
                "run",
                "-d",
                "--name",
                _PHOENIX_CONTAINER_NAME,
                "-p",
                f"127.0.0.1:{_PHOENIX_PORT}:{_PHOENIX_PORT}",
                _PHOENIX_IMAGE,
            ],
            capture_output=True,
            text=True,
            check=False,
        )

    deadline = time.monotonic() + _PHOENIX_READY_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        if _phoenix_health_ready(_PHOENIX_HEALTHZ_URL):
            conflict = _phoenix_binding_conflict(docker, host)  # what answered must be the container
            if conflict is not None:
                raise _phoenix_unconfirmed(conflict)
            return LOCAL_PHOENIX_OTLP_ENDPOINT
        time.sleep(_POLL_INTERVAL_SECONDS)
    raise LocalInfrastructureError(
        code="PHOENIX_NOT_READY",
        user_message=(f"{_PHOENIX_CONTAINER_NAME} did not become healthy at {_PHOENIX_HEALTHZ_URL} in time."),
    )


@dataclass
class LocalGatewayProcess:
    process: subprocess.Popen | None
    log_path: Path | None
    _stop_lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False, compare=False)
    _stop_thread: threading.Thread | None = field(default=None, init=False, repr=False, compare=False)
    _stop_error: BaseException | None = field(default=None, init=False, repr=False, compare=False)

    @property
    def stop_pending(self) -> bool:
        return self._stop_thread is not None and self._stop_thread.is_alive()

    @property
    def stop_failure(self) -> BaseException | None:
        return self._stop_error

    def stop(self) -> None:
        with self._stop_lock:
            if self._stop_thread is None:
                if self.process is None or self.process.poll() is not None:
                    return
                self._stop_thread = threading.Thread(
                    target=copy_context().run,
                    args=(self._stop_owned_process,),
                    name="optimus-gateway-stop",
                    daemon=False,
                )
                try:
                    self._stop_thread.start()
                except BaseException:
                    self._stop_thread = None
                    raise
            worker = self._stop_thread
        worker.join()
        if self._stop_error is not None:
            raise_preserving_failure(self._stop_error)

    def _stop_owned_process(self) -> None:
        try:
            if self.process is None or self.process.poll() is not None:
                return
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=5)
        except BaseException as exc:
            self._stop_error = exc


def _gateway_destination(gateway_url: str) -> tuple[str, int]:
    """The host and port this launch's requests go to. The HTTP senders use a URL's explicit port, otherwise its scheme's
    default, so a Gateway is started and confirmed there and nowhere else."""
    parsed = urlparse(gateway_url)
    return parsed.hostname or "127.0.0.1", parsed.port or (443 if parsed.scheme == "https" else 80)


def _listener_label(gateway_url: str) -> str:
    """A Gateway URL may carry a path or query the settings allow; what is shown or logged names only the address."""
    host, port = _gateway_destination(gateway_url)
    return f"{urlparse(gateway_url).scheme}://{f'[{host}]' if ':' in host else host}:{port}"


def gateway_accounting(
    config_root: Path, approved: str | None, *, log: Callable[[str], None] = _noop_log
) -> tuple[Path | None, str | None]:
    """Plan 12.8 (ADR-032): the Gateway's accounting root under the authorized config root and the literal its manifest
    binds, when the configuration found there is the approved one; otherwise the Gateway runs without accounting. A file
    that cannot be read is refused (#726): nobody chose to run without it."""
    accounting_dir = accounting_root(config_root)
    try:
        current = config_literal(accounting_dir)
    except AccountingConfigError as exc:
        if exc.code == "read_failed":
            raise LocalInfrastructureError(
                code="ACCOUNTING_CONFIG_UNREADABLE",
                user_message=f"The approved usage accounting configuration could not be read ({exc}), and without it the Gateway would "
                "not record its usage. Make the file readable, then start again.",
            ) from exc
        log(f"optimus-agent: the accounting configuration cannot be used ({exc}).")
        current = f"unusable:{exc.code}"
    if current != approved:
        log("optimus-agent: the accounting configuration is not the approved one; the Gateway starts without accounting.")
        return None, None
    return accounting_dir, accounting_literal(accounting_dir, current)


def _launch_accounting(config_root: Path, approved: str | None) -> tuple[Path, str | None]:
    """`gateway_accounting` for an agent launch, whose gate read and approved the same files moments ago. A difference is a
    change during this launch, so it is refused: going on would lose the Gateway's usage stream for the session (#726)."""
    accounting_dir, accounting = gateway_accounting(config_root, approved)
    if accounting_dir is None:
        raise LocalInfrastructureError(
            code="ACCOUNTING_CONFIG_CHANGED",
            user_message="The usage accounting configuration (gateway-accounting.json, or savings-references.yaml beside it) changed "
            "while this agent was starting, and without the approved one the Gateway would not record its usage. Start again. If you "
            "changed it on purpose, run optimus-trust approve first.",
        )
    return accounting_dir, accounting


def gateway_memory_index(
    config_root: Path, approved: str | None, *, log: Callable[[str], None] = _noop_log
) -> tuple[Path | None, str | None]:
    """Plan 12.10 (ADR-037): the context index's root and the literal the Gateway's manifest binds, when the configuration
    found there is the approved one. Otherwise the Gateway serves no index, and the launch keeps today's context."""
    root = memory_index_root(config_root)
    try:
        current = memory_index_config_literal(root)
    except MemoryIndexConfigError as exc:
        log(f"optimus-agent: the context index configuration cannot be used ({exc}).")
        current = f"unusable:{exc.code}"
    if current is None and approved is None:
        return None, None
    if current != approved:
        log("optimus-agent: the context index configuration is not the approved one; the Gateway serves no index.")
        return None, None
    return root, memory_index_literal(root, current)


def gateway_memory_store(
    config_root: Path, approved: str | None, *, log: Callable[[str], None] = _noop_log
) -> tuple[Path | None, str | None]:
    """Plan 12.11 (ADR-042): the memory store's root and the literal the Gateway's manifest binds, when the configuration found
    there is the approved one. Otherwise the Gateway serves no memory store, and the launch runs without memory."""
    root = memory_store_root(config_root)
    try:
        current = memory_store_config_literal(root)
    except MemoryStoreConfigError as exc:
        log(f"optimus-agent: the memory store configuration cannot be used ({exc}).")
        current = f"unusable:{exc.code}"
    if current is None and approved is None:
        return None, None
    if current != approved:
        log("optimus-agent: the memory store configuration is not the approved one; the Gateway serves no memory store.")
        return None, None
    return root, memory_store_literal(root, current)


_DedicatedRedisConfig = MemoryIndexConfig | MemoryStoreConfig


@dataclass(frozen=True)
class MemoryRedisStatus:
    """Where a dedicated Redis (the index's or the memory store's) stands. Anything but ready leaves the launch without that
    feature; nothing is refused."""

    state: str  # "ready", "off", "unavailable", "conflict" or "changed"
    detail: str = ""
    config: _DedicatedRedisConfig | None = None  # present for a ready dedicated Redis


def _memory_container_view(docker: str, name: str) -> dict[str, Any] | None:
    try:
        result = subprocess.run([docker, "inspect", "--type", "container", name], capture_output=True, text=True, check=False, timeout=10)
    except OSError, subprocess.TimeoutExpired:
        return None
    if result.returncode != 0:
        return None
    try:
        view: dict[str, Any] = json.loads(result.stdout)[0]
    except ValueError, IndexError, TypeError:
        return None
    return view


def _memory_server_args(config: MemoryIndexConfig) -> list[str]:
    # At the ceiling writes are refused and searches keep answering. Redis's default returns zero results there, which reads as "nothing found".
    return [
        "redis-server",
        "--aclfile",
        "/etc/redis/users.acl",
        "--appendonly",
        "yes",
        "--appendfsync",
        "everysec",
        "--save",
        "300 1",
        "--maxmemory",
        f"{config.maxmemory_mb}mb",
        "--maxmemory-policy",
        "noeviction",
        "--search-on-oom",
        "IGNORE",
    ]


def _memory_store_server_args(config: MemoryStoreConfig) -> list[str]:
    # Accepted memory is never evicted: at maxmemory writes are refused, and the Gateway stops new saves before that. Every write
    # is fsynced (ADR-042): under everysec a confirmed save waited about a second, and one writer confirmed one save a second.
    return [
        "redis-server",
        "--aclfile",
        "/etc/redis/users.acl",
        "--appendonly",
        "yes",
        "--appendfsync",
        "always",
        "--save",
        "300 1",
        "--maxmemory",
        f"{config.maxmemory_mb}mb",
        "--maxmemory-policy",
        "noeviction",
    ]


def _memory_container_conflict(
    view: Mapping[str, Any], config: _DedicatedRedisConfig, acl_path: Path, server_args: list[str]
) -> str | None:
    """Why an existing container is not the one setup described, or None. Optimus never adopts or replaces another's."""
    settings = view.get("Config") or {}
    host = view.get("HostConfig") or {}
    if (settings.get("Labels") or {}).get(_MEMORY_RESOURCE_LABEL) != config.resource:
        return "it was not created for this configuration"
    if settings.get("Image") != config.image:
        return "it runs another image"
    bindings = (host.get("PortBindings") or {}).get("6379/tcp") or []
    if [(binding.get("HostIp"), binding.get("HostPort")) for binding in bindings] != [(config.host, str(config.port))]:
        return "it publishes another port"
    volumes = [mount.get("Name") for mount in view.get("Mounts") or [] if mount.get("Destination") == "/data"]
    if volumes != [config.volume]:
        return "it uses another volume"
    if host.get("Memory") != (config.maxmemory_mb + _MEMORY_HEADROOM_MB) * 1024 * 1024:
        return "it has another memory limit"
    if settings.get("Cmd") != server_args:
        return "it runs Redis with other settings"
    acl = [
        (mount.get("Type"), mount.get("Source"), mount.get("ReadOnly"))
        for mount in host.get("Mounts") or []
        if mount.get("Target") == "/etc/redis/users.acl"
    ]
    if acl != [("bind", str(acl_path.resolve()), True)]:
        return "it does not use the configured ACL file"
    return None


def _memory_volume_conflict(docker: str, config: _DedicatedRedisConfig) -> str | None:
    """Create the labelled volume, or confirm the one here is ours. Create is idempotent, so concurrent launches agree."""
    try:
        subprocess.run(
            [docker, "volume", "create", "--label", f"{_MEMORY_RESOURCE_LABEL}={config.resource}", config.volume],
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
        result = subprocess.run([docker, "volume", "inspect", config.volume], capture_output=True, text=True, check=False, timeout=10)
        labels = json.loads(result.stdout)[0].get("Labels") or {}
    except OSError, subprocess.TimeoutExpired, ValueError, IndexError, TypeError:
        return "its volume could not be read"
    return None if labels.get(_MEMORY_RESOURCE_LABEL) == config.resource else "its volume belongs to something else"


def ensure_memory_redis(
    root: Path, *, approved_literal: str | None = None, start: bool = True, log: Callable[[str], None] = _noop_log
) -> MemoryRedisStatus:
    """Plan 12.10 (ADR-037): start or confirm the dedicated index Redis from the approved configuration. It needs no secret and no
    running Gateway, so any launch under the approval can ensure it, and concurrent launches agree on the one named resource.
    It refuses an unexpected container or listener and never touches either. `start=False` only checks."""
    try:
        literal, config, refusal = read_memory_index_config(root)
    except MemoryIndexConfigError as exc:
        return MemoryRedisStatus("changed" if approved_literal is not None else "conflict", f"the configuration cannot be read ({exc})")
    if approved_literal is not None and literal != approved_literal:
        return MemoryRedisStatus("changed", "the configuration changed after approval")
    if config is None:
        return MemoryRedisStatus("off" if refusal is None else "conflict", refusal or "")
    status = _ensure_dedicated_redis(
        config, root / MEMORY_INDEX_ACL_NAME, _memory_server_args(config), "the context index", start=start, log=log
    )
    return replace(status, config=config) if status.state == "ready" else status


def ensure_memory_store_redis(
    root: Path, *, approved_literal: str | None = None, start: bool = True, log: Callable[[str], None] = _noop_log
) -> MemoryRedisStatus:
    """Plan 12.11 (ADR-042): the same for the memory store's own dedicated Redis, from its approved configuration."""
    try:
        literal, config, refusal = read_memory_store_config(root)
    except MemoryStoreConfigError as exc:
        return MemoryRedisStatus("changed" if approved_literal is not None else "conflict", f"the configuration cannot be read ({exc})")
    if approved_literal is not None and literal != approved_literal:
        return MemoryRedisStatus("changed", "the configuration changed after approval")
    if config is None:
        return MemoryRedisStatus("off" if refusal is None else "conflict", refusal or "")
    status = _ensure_dedicated_redis(
        config, root / MEMORY_STORE_ACL_NAME, _memory_store_server_args(config), "the memory store", start=start, log=log
    )
    return replace(status, config=config) if status.state == "ready" else status


def _ensure_dedicated_redis(
    config: _DedicatedRedisConfig, acl_path: Path, server_args: list[str], feature: str, *, start: bool, log: Callable[[str], None]
) -> MemoryRedisStatus:
    try:
        acl_digest = hashlib.sha256(acl_path.read_bytes()).hexdigest()
    except OSError:
        return MemoryRedisStatus("conflict", "the ACL file is missing; run optimus-trust memory-setup")
    if acl_digest != config.acl_sha256:
        return MemoryRedisStatus("conflict", "the ACL file is not the configured one")
    docker = shutil.which("docker")
    if docker is None or not _docker_daemon_reachable(docker):
        return MemoryRedisStatus("unavailable", "Docker is not reachable")

    view = _memory_container_view(docker, config.container)
    if view is None and start:
        if _tcp_reachable(config.host, config.port):
            return MemoryRedisStatus("conflict", f"something else is listening on {config.host}:{config.port}")
        volume_conflict = _memory_volume_conflict(docker, config)
        if volume_conflict is not None:
            return MemoryRedisStatus("conflict", volume_conflict)
        log(f"optimus-agent: creating {config.container} for {feature}...")
        run = [
            docker,
            "run",
            "-d",
            "--name",
            config.container,
            "--label",
            f"{_MEMORY_RESOURCE_LABEL}={config.resource}",
            "--restart",
            "no",
            "-p",
            f"{config.host}:{config.port}:6379",
            "--memory",
            f"{config.maxmemory_mb + _MEMORY_HEADROOM_MB}m",
            "-v",
            f"{config.volume}:/data",
            "--mount",
            f"type=bind,src={acl_path.resolve()},dst=/etc/redis/users.acl,readonly",
            config.image,
            *server_args,
        ]
        try:
            subprocess.run(run, capture_output=True, text=True, check=False, timeout=120)
        except OSError, subprocess.TimeoutExpired:
            return MemoryRedisStatus("unavailable", "the container could not be created in time")
        view = _memory_container_view(docker, config.container)  # a concurrent launch may have won the name; either way it is checked
    if view is None:
        return MemoryRedisStatus("unavailable", "the container does not exist")
    conflict = _memory_container_conflict(view, config, acl_path, server_args)
    if conflict is not None:
        return MemoryRedisStatus("conflict", f"container {config.container} exists, but {conflict}; Optimus will not change it")
    if not (view.get("State") or {}).get("Running"):
        if not start:
            return MemoryRedisStatus("unavailable", "the container is stopped")
        try:
            subprocess.run([docker, "start", config.container], capture_output=True, text=True, check=False, timeout=30)
        except OSError, subprocess.TimeoutExpired:
            return MemoryRedisStatus("unavailable", "the container could not be started in time")
    deadline = time.monotonic() + _REDIS_READY_TIMEOUT_SECONDS
    while True:
        if _tcp_reachable(config.host, config.port):
            return MemoryRedisStatus("ready")
        if time.monotonic() >= deadline:
            return MemoryRedisStatus("unavailable", "the container did not become reachable in time")
        time.sleep(_POLL_INTERVAL_SECONDS)


def expected_gateway_identity(
    *,
    gateway_url: str,
    provider_credentials: ProviderCredentialResolution | None,
    shared_secret: str | None,
    manifest_hmac_key: bytes,
    system_env: Mapping[str, str] = _EMPTY_MAPPING,
    tool_environ: Mapping[str, str] = _EMPTY_MAPPING,
    config_root: Path | None = None,
    model_registry: str | None = None,
    test_profile: str | None = None,
    stage_c_envelope: str | None = None,
    auto_composition: bool = False,
    usage_accounting: bool = False,
    approved_accounting_config: str | None = None,
    approved_memory_index: str | None = None,
    approved_memory_store: str | None = None,
) -> gateway_identity.GatewayIdentity | None:
    """#465 (ADR-036): the identity of the Gateway this launch would start. None when the launch names no local upstream:
    a remote Gateway, or a host given only the Gateway URL and key, whose approval binds no upstream to compare."""
    if not _is_loopback(urlparse(gateway_url).hostname):
        return None
    secrets = None if provider_credentials is None else provider_credentials.secrets
    if secrets is None or not shared_secret:
        return None
    accounting = None
    if usage_accounting and config_root is not None:
        accounting = _launch_accounting(config_root, approved_accounting_config)[1]
    memory_index = None if config_root is None else gateway_memory_index(config_root, approved_memory_index)[1]
    memory_store = None if config_root is None else gateway_memory_store(config_root, approved_memory_store)[1]
    if test_profile is not None:
        composition = gateway_identity.profile_composition(test_profile)
    else:
        composition = gateway_identity.COMPOSITION_AUTO if auto_composition else gateway_identity.COMPOSITION_STANDARD
    return gateway_identity.compose_identity(
        provider=secrets.provider,
        base_url=secrets.base_url,
        provider_api_key=secrets.model_provider_api_key,
        shared_secret=shared_secret,
        composition=composition,
        model_registry=model_registry,
        stage_c_envelope=stage_c_envelope,
        accounting=accounting,
        memory_index=memory_index,
        memory_store=memory_store,
        tool_environ=tool_environ,
        hmac_key=manifest_hmac_key,
    )


_ATTACH_REMEDY = (
    "Stop that listener (another Optimus agent or `optimus-trust run-gateway` may own it), or give this agent entry its "
    "own OPTIMUS_GATEWAY_URL port and approve the launch again."
)


def verify_local_gateway(
    gateway_url: str,
    *,
    api_key: str | None,
    hmac_key: bytes,
    expected: gateway_identity.GatewayIdentity | None,
    log: Callable[[str], None] = _noop_log,
) -> None:
    """Confirm that what listens at ``gateway_url`` is a Gateway serving this launch's configuration, or refuse with a
    stated reason (`LocalInfrastructureError`). One bounded authenticated request that calls no upstream; a listener
    that is refused is never terminated. With no ``expected`` it can only confirm a current Gateway answers this key."""
    if not api_key:
        log("optimus-agent: no Gateway key to confirm the listening Gateway with; leaving pre-flight to fail closed.")
        return
    settings = OptimusGatewaySettings(gateway_url=gateway_url, optimus_api_key=SecretStr(api_key))
    nonce = gateway_identity.new_nonce()
    listener = _listener_label(gateway_url)
    unconfirmed = LocalInfrastructureError(
        code="GATEWAY_IDENTITY_UNCONFIRMED",
        user_message=(
            f"Something is listening at {listener}, but it did not confirm that it is a current Optimus Gateway: it may "
            f"be an older Gateway or another program. This agent will not use it, so no model request was sent. {_ATTACH_REMEDY}"
        ),
    )
    try:
        post = gateway_post(settings, timeout=gateway_identity.READ_SECONDS, path=gateway_identity.PATH)
        status, reply = post(gateway_identity.build_request(nonce))
    except ReportTransportError:
        raise unconfirmed from None
    if status in {401, 403}:
        raise LocalInfrastructureError(
            code="GATEWAY_KEY_REJECTED",
            user_message=(
                f"The Gateway at {listener} refused this agent's key, so it was started with a different configuration. "
                f"This agent will not use it, so no model request was sent. {_ATTACH_REMEDY}"
            ),
        )
    if status != 200:
        raise unconfirmed
    try:
        reported = gateway_identity.read_reply(reply, nonce=nonce, hmac_key=hmac_key)
    except gateway_identity.IdentityReplyError:
        raise unconfirmed from None
    if expected is None or reported.digest == expected.digest:
        return
    differing = ", ".join(gateway_identity.FIELD_LABELS[name] for name in gateway_identity.differing_fields(expected, reported))
    raise LocalInfrastructureError(
        code="GATEWAY_CONFIGURATION_MISMATCH",
        user_message=(
            f"A Gateway is already running at {listener} with a different configuration ({differing}). This agent will "
            f"not use it, so no model request was sent. {_ATTACH_REMEDY}"
        ),
    )


def record_gateway_refusal(runtime_root: Path, *, code: str, reason: str) -> None:
    """One JSON line in the launch's Gateway log: the refusal's cause outlives the session that showed it. Its text names a
    loopback URL and configuration labels only. A log that cannot be written never stops the refusal it describes."""
    line = json.dumps({"event": "gateway_refused", "at": datetime.now(timezone.utc).isoformat(), "code": code, "reason": reason})
    with contextlib.suppress(OSError):
        runtime_root.mkdir(parents=True, exist_ok=True)
        with open(runtime_root / "local-gateway.log", "ab") as log_file:
            log_file.write(line.encode("utf-8") + b"\n")


def confirm_running_gateway(
    gateway_url: str,
    *,
    api_key: str | None,
    hmac_key: bytes,
    expected: gateway_identity.GatewayIdentity | None,
    log: Callable[[str], None] = _noop_log,
    on_reuse: Callable[[Callable[[], bool]], None] | None = None,
) -> None:
    """For a launch that starts nothing (`--no-auto-start`): confirm a local Gateway that is listening. A remote one, or
    none at all, is left to pre-flight as before."""
    host, port = _gateway_destination(gateway_url)
    if _is_loopback(host) and _tcp_reachable(host, port):

        def confirm() -> bool:
            verify_local_gateway(gateway_url, api_key=api_key, hmac_key=hmac_key, expected=expected, log=log)
            return True

        confirm()
        if on_reuse is not None and expected is not None and api_key:
            on_reuse(confirm)


def ensure_local_gateway(
    *,
    gateway_url: str,
    provider_credentials: ProviderCredentialResolution | None,
    shared_secret: str | None,
    workspace_digest: str,
    security_snapshot_digest: str,
    manifest_hmac_key: bytes,
    policy_version: str,
    runtime_root: Path,
    system_env: Mapping[str, str] = _EMPTY_MAPPING,
    tool_environ: Mapping[str, str] = _EMPTY_MAPPING,
    config_root: Path | None = None,
    otlp_endpoint: str | None = None,
    log: Callable[[str], None] = _noop_log,
    model_registry: str | None = None,
    test_profile: str | None = None,
    stage_c_envelope: str | None = None,
    stage_c_ledger: Path | None = None,
    auto_composition: bool = False,
    usage_accounting: bool = False,
    approved_accounting_config: str | None = None,
    approved_memory_index: str | None = None,
    approved_memory_store: str | None = None,
    api_key: str | None = None,
    expected_identity: gateway_identity.GatewayIdentity | None = None,
    on_reuse: Callable[[Callable[[], bool]], None] | None = None,
) -> LocalGatewayProcess | None:
    """Start the local Gateway child using ALREADY-RESOLVED credentials.

    Plan 9.96, Task 5 Step 3/4: this function no longer re-resolves provider
    credentials or the shared secret from .env.gateway/keyring/environment —
    the caller (the authorized launch gate) resolved them exactly once and
    passes the resulting immutable objects in directly. This function builds
    a short-lived HMAC-signed GatewayChildManifest bound to the caller's
    workspace/security-snapshot digests and passes bind_host/bind_port as
    explicit CLI arguments — never through OPTIMUS_LOCAL_GATEWAY_BIND_HOST/
    PORT — closing the standalone bind seam from the parent side.

    ``tool_environ`` is the Gateway tool configuration (Tavily, domain allowlist,
    tool Redis URL, OSV, registry base URLs, call caps) the launch gate validated
    (``LaunchCandidate.gateway_tool_environ``); it goes into the child env as
    given, and ``.env.gateway`` is not read again here (#680).

    #465 (ADR-036): a Gateway already listening is reused only after it proves ``expected_identity``; anything else raises
    `LocalInfrastructureError` with the reason, and the listener is left running. Returns None for a reused Gateway.
    The registered prompt check returns whether the turn is borrowing a freshly authenticated listener.
    #726 (ADR-063): an ordinary startup whose child exits before readiness refuses if there is no compatible listener.
    """
    host, port = _gateway_destination(gateway_url)
    if not _is_loopback(host):
        return None

    gateway_key = api_key or shared_secret

    def confirm_listener() -> bool:
        verify_local_gateway(
            gateway_url,
            api_key=gateway_key,
            hmac_key=manifest_hmac_key,
            expected=expected_identity,
            log=log,
        )
        return True

    def register_check(check: Callable[[], bool]) -> None:
        if on_reuse is not None and expected_identity is not None and gateway_key:
            on_reuse(check)

    if _tcp_reachable(host, port):
        confirm_listener()
        register_check(confirm_listener)
        return None  # a compatible Gateway, from an earlier session or another workspace; don't own it

    if provider_credentials is None:
        log(
            "optimus-agent: no compatible local gateway credentials found "
            "(run `optimus-trust setup-credentials`); leaving Gateway pre-flight to fail closed."
        )
        return None
    for warning in provider_credentials.warnings:
        log(warning)

    provider_secrets = provider_credentials.secrets
    if provider_secrets is None or not shared_secret:
        log(
            "optimus-agent: no compatible local gateway credentials found "
            "(run `optimus-trust setup-credentials`); leaving Gateway pre-flight to fail closed."
        )
        return None

    child_env: dict[str, str] = {
        "OPTIMUS_LOCAL_GATEWAY_PROVIDER": provider_secrets.provider,
        "OPTIMUS_LOCAL_GATEWAY_SHARED_SECRET": shared_secret,
        **provider_secrets.as_gateway_child_env(),
        **tool_environ,
    }
    if otlp_endpoint:
        child_env["OTEL_EXPORTER_OTLP_ENDPOINT"] = otlp_endpoint
    for key in _SYSTEM_ENV_KEYS:
        value = system_env.get(key, "")
        if value:
            child_env[key] = value

    # Plan 12.8 (ADR-032): the configuration found under the authorized config root, approved by the launch gate. The
    # Gateway composes the same literal itself; the manifest must bind it.
    accounting_dir = accounting = None
    if usage_accounting and config_root is not None:
        accounting_dir, accounting = _launch_accounting(config_root, approved_accounting_config)
    memory_dir, memory_index = (None, None) if config_root is None else gateway_memory_index(config_root, approved_memory_index, log=log)
    store_dir, memory_store = (None, None) if config_root is None else gateway_memory_store(config_root, approved_memory_store, log=log)
    if expected_identity is not None:
        for name, literal, file in (
            ("memory_index", memory_index, "memory-index.json"),
            ("memory_store", memory_store, "memory-store.json"),
        ):
            # This launch already told its Gateway's identity to every client, so the Gateway could only be refused afterwards,
            # as a mismatch that blames some other running Gateway (#726).
            if not gateway_identity.carries(expected_identity, name, literal, hmac_key=manifest_hmac_key):
                raise LocalInfrastructureError(
                    code="MEMORY_CONFIG_CHANGED",
                    user_message=f"The {gateway_identity.FIELD_LABELS[name]} configuration ({file}) changed or could not be read while "
                    "this agent was starting. Check the file and start again. If you changed it on purpose, run optimus-trust approve "
                    "first.",
                )
    manifest = build_gateway_child_manifest(
        workspace_digest=workspace_digest,
        security_snapshot_digest=security_snapshot_digest,
        provider=provider_secrets.provider,
        base_url=provider_secrets.base_url,
        bind_host=host,
        bind_port=port,
        provider_api_key=provider_secrets.model_provider_api_key,
        shared_secret=shared_secret,
        hmac_key=manifest_hmac_key,
        policy_version=policy_version,
        model_registry=model_registry,
        stage_c_envelope=stage_c_envelope,
        accounting=accounting,
        memory_index=memory_index,
        memory_store=memory_store,
        # Plan 12.17 Task 2: an enabled Gateway refuses to start unless the launch signed its dependency policy.
        dependency_policy=dependency_manifest_literal(tool_environ, manifest_hmac_key),
    )
    serialized_manifest = serialize_gateway_child_manifest(manifest)

    log_path = runtime_root / "local-gateway.log"
    try:
        runtime_root.mkdir(parents=True, exist_ok=True)
        log_file = open(log_path, "ab")  # noqa: SIM115 - a failed open has its own answer; the finally below closes it
    except OSError as exc:
        log(f"optimus-agent: could not prepare local gateway log file ({exc}); leaving Gateway pre-flight to fail closed.")
        return None

    process = None
    owned: LocalGatewayProcess | None = None
    stop_attempted = False
    try:
        try:
            # A named Plan 12.2 test profile is passed by name only: the Gateway composes it from its own
            # reviewed source and refuses unless the signed manifest binds that hash (release supplement V2).
            profile_argv = [] if test_profile is None else ["--plan12-test-profile", test_profile]
            # Plan 12.2 Task 13 (Stage C): the resolved ledger is passed by path; the Gateway composes the
            # envelope itself and refuses unless the signed manifest binds exactly that envelope.
            if stage_c_ledger is not None:
                profile_argv += ["--plan12-stage-c-ledger", str(stage_c_ledger)]
            # ADR-025: the operator's registry override is passed by path; the Gateway composes it itself and refuses unless
            # the signed manifest binds the resulting hash. A test profile never reads it.
            override = None if test_profile is not None or config_root is None else operator_override(config_root)
            if override is not None:
                profile_argv += ["--registry-override", str(override)]
            # Plan 12.4 Design 1: an Auto launch's Gateway composes the Auto registry itself; the signed manifest must bind
            # that hash, so a Gateway composing anything else refuses to start.
            if auto_composition:
                profile_argv.append("--auto-composition")
            if accounting_dir is not None:
                profile_argv += ["--accounting-root", str(accounting_dir)]
            if memory_dir is not None:
                profile_argv += ["--memory-index-root", str(memory_dir)]
            if store_dir is not None:
                profile_argv += ["--memory-store-root", str(store_dir)]
            process = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "optimus_gateway",
                    "--bind-host",
                    host,
                    "--port",
                    str(port),
                    "--manifest",
                    serialized_manifest,
                    *profile_argv,
                ],
                env=child_env,
                stdin=subprocess.DEVNULL,
                stdout=log_file,
                stderr=subprocess.STDOUT,
            )
        except OSError as exc:
            log(f"optimus-agent: could not start local gateway process ({exc}); leaving Gateway pre-flight to fail closed.")
            return None
        finally:
            log_file.close()  # the child holds its own duplicated fd; the parent doesn't need this one
        owned = LocalGatewayProcess(process=process, log_path=log_path)
        log(f"optimus-agent: starting local gateway (pid {process.pid}); logging to {log_path}")

        deadline = time.monotonic() + _GATEWAY_READY_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            if process.poll() is not None:
                log(f"optimus-agent: local gateway exited early (code {process.returncode}); see {log_path}")
                # Two launches can start at once; the loser's child cannot bind. What holds the port is not this launch's.
                if _tcp_reachable(host, port):
                    confirm_listener()
                    register_check(confirm_listener)
                    return None
                if usage_accounting and config_root is not None:
                    # The child reads the accounting file too, and exits when it is not the signed one: say so here (#726).
                    _launch_accounting(config_root, approved_accounting_config)
                if test_profile is not None:
                    return None  # the profile's caller requires its own Gateway and reports that failure
                raise LocalInfrastructureError(
                    code="GATEWAY_CHILD_EXITED_EARLY",
                    user_message=(
                        "The local Gateway exited before it was ready. Check the workspace's .optimus/local-gateway.log "
                        "for the startup error, correct it, and restart the agent."
                    ),
                )
            if _tcp_reachable(host, port):
                confirm_listener()

                def confirm_if_child_exited() -> bool:
                    # A compatible listener can answer before the process that lost the bind has exited.
                    if process is not None and process.poll() is not None:
                        return confirm_listener()
                    return False

                register_check(confirm_if_child_exited)
                return owned
            time.sleep(_POLL_INTERVAL_SECONDS)

        log(f"optimus-agent: local gateway did not become ready in time; see {log_path}")
        stop_attempted = True
        assert owned is not None
        owned.stop()
        return None
    except BaseException as primary:
        if process is None:
            raise
        if owned is None:
            owned = LocalGatewayProcess(process=process, log_path=log_path)
        if not stop_attempted:
            try:
                owned.stop()
            except BaseException as cleanup:
                failure = cleanup_failure([("startup", primary), ("gateway", cleanup)])
                failure.__dict__["_optimus_cleanup_stages"] = ("gateway",)
                if owned.stop_pending or (owned.process is not None and owned.process.poll() is None):
                    failure.__dict__["_optimus_pending_gateway"] = owned
                raise_preserving_failure(failure)
        elif owned.stop_failure is not None:
            primary.__dict__["_optimus_cleanup_stages"] = ("gateway",)
        if owned.stop_pending or (owned.process is not None and owned.process.poll() is None):
            primary.__dict__["_optimus_pending_gateway"] = owned
        raise
