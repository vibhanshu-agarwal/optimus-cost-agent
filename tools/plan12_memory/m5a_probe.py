"""Plan 12.17 Task 1: the opening Spring/Maven probe and the Central crawl.

    python -m tools.plan12_memory.m5a_probe --phase rehearsal --contract <contract> --output <fresh-output>
    python -m tools.plan12_memory.m5a_probe --phase probe --contract <contract> --receipt <probe-receipt> --output <fresh>
    python -m tools.plan12_memory.m5a_probe --phase capture --contract <contract> --receipt <capture-receipt> \
        --probe-output <probe output> --output <fresh>

`probe` asks the five released hosts for the documented Initializr capabilities and dependency metadata, two generated Maven
descriptors from fixed selectors, one unknown selector, the Cloud and Config BOMs with their SHA-1 sidecars, the Cloud
publication list, the official Spring support pages, and the OSV batch and singleton positive and empty shapes. It accepts no
workspace input and runs no build. Each descriptor must declare exactly the starters Initializr's own dependency metadata
names. `capture` walks the receipt's pinned roots (the ones the probe's verified evidence names) and the two descriptors with
the shared walker, fetching only from `repo1.maven.org` and admitting a POM only after its sidecar verifies. `rehearsal` runs
both phases end to end through the same code with only the network replaced by synthetic replies, and says so in its records.

Every send passes one guard: HTTPS, an exact host from the phase's released list, no redirects, no proxies, a send cap, a
deadline that also bounds reading the reply, a per-send byte limit and (capture) a start rate. A live phase runs every offline
check first, then validates its one-use receipt (phase, contract, source commit and file digests on a clean tree, caps and the
output directory it was released for) and consumes it before the first send. A refused call is `UNRUN`; an attempted source
that does not qualify is `UNKNOWN`; the record is written even when the run is cut short, with the reason.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final
from urllib.parse import urlencode, urlsplit

from context_engine.dependency import ModelUnavailable, walk_maven_closure
from context_engine.maven_model import Coordinate, CoordinateRejected, PomModel, PomRejected, parse_coordinate, project_pom

CONTRACT_SCHEMA: Final = "plan12-memory-m5a.probe-contract.v1"
RECEIPT_SCHEMA: Final = "plan12-memory-m5a.release-receipt.v1"
PROBE_SCHEMA: Final = "plan12-memory-m5a.initializr-probe.v1"
CAPTURE_SCHEMA: Final = "plan12-memory-m5a.capture.v1"
BOOT_RULE: Final = "newest-stable-patch-on-line"
PROBE_HOSTS: Final = ("api.osv.dev", "docs.spring.io", "repo1.maven.org", "spring.io", "start.spring.io")
CAPTURE_HOSTS: Final = ("repo1.maven.org",)
PROBE_CAPS: Final = {"max_sends": 16, "max_seconds": 90.0, "min_interval_seconds": 0.0}
CAPTURE_CAPS: Final = {"max_sends": 800, "max_seconds": 900.0, "min_interval_seconds": 0.25}
SOURCE_FILES: Final = ("tools/plan12_memory/m5a_probe.py", "src/context_engine/maven_model.py", "src/context_engine/dependency.py")
INITIALIZR_JSON: Final = "application/vnd.initializr.v2.2+json"
CENTRAL: Final = "https://repo1.maven.org/maven2"
USER_AGENT: Final = "Mozilla/5.0 (compatible; metadata-probe/1)"
REQUIRED_ROOTS: Final = (
    "org.springframework.boot:spring-boot-starter-parent",
    "org.springframework.boot:spring-boot-dependencies",
    "org.springframework.boot:spring-boot-starter-web",
    "org.springframework.cloud:spring-cloud-dependencies",
    "org.springframework.cloud:spring-cloud-starter-config",
)
EXPECTED_CHECKS: Final = {
    "initializr": ("capabilities", "dependency_metadata", "web_descriptor", "cloud_descriptor", "unknown_selector"),
    "central": ("boms_and_sidecars", "publication_list"),
    "spring": ("cloud_support_page", "boot_requirements_page"),
    "osv": ("batch", "single_positive", "single_empty"),
}
# Frontier reasons that describe the public graph itself; anything else (checksum, transport, status, cap) is a capture fault.
STATIC_STOPS: Final = frozenset(
    {
        "version_range",
        "uncertain_precedence",
        "dynamic_version",
        "unresolved_interpolation",
        "unresolved_optional",
        "unknown_scope",
        "system_scope",
        "unsupported_type",
        "missing_version",
        "relocated",
        "unmanaged_conflict",
        "status_404",
        "parent_cycle",
        "import_cycle",
    }
)
DESCRIPTOR_PROPERTIES: Final = frozenset({"java.version", "spring-cloud.version"})
REPO_ROOT: Final = Path(__file__).resolve().parents[2]
_STABLE: Final = re.compile(r"\d+\.\d+\.\d+(?:\.RELEASE)?")
_SHA1: Final = re.compile(r"[0-9a-f]{40}")
MAX_BODY: Final = 4 * 1024 * 1024
MAX_SIDECAR: Final = 4 * 1024


class Refused(SystemExit):
    """An input, receipt or custody condition the driver will not go past (nothing is sent)."""


class Stop(Exception):
    """The guard refused or lost a send: cap, deadline, destination, size or transport. `reason` is a stable code."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def utc() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical(value: Any) -> bytes:
    return (json.dumps(value, sort_keys=True, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def write_record(path: Path, value: Any) -> str:
    data = canonical(value)
    path.write_bytes(data)
    if path.read_bytes() != data or canonical(json.loads(data)) != data:  # exact sorted-key read-back
        raise Refused(f"read-back mismatch: {path}")
    return sha256(data)


# --- contract and receipts ------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Contract:
    digest: str
    boot_line: str
    java: str
    web_capabilities: tuple[str, ...]
    cloud_capabilities: tuple[str, ...]
    unknown_capability: str
    osv_positive: Coordinate
    osv_empty: Coordinate
    control_roots: tuple[Coordinate, ...]


def load_contract(path: Path) -> Contract:
    raw = path.read_bytes()
    data = json.loads(raw)
    keys = {
        "schema",
        "boot_line",
        "boot_rule",
        "java",
        "web_capabilities",
        "cloud_capabilities",
        "unknown_capability",
        "osv_positive",
        "osv_empty",
        "control_roots",
        "notes",
    }
    if not isinstance(data, dict) or set(data) != keys or data["schema"] != CONTRACT_SCHEMA or data["boot_rule"] != BOOT_RULE:
        raise Refused("contract: unexpected shape")
    if not re.fullmatch(r"\d+\.\d+", data["boot_line"]) or not re.fullmatch(r"\d+", data["java"]):
        raise Refused("contract: boot_line or java")
    for name in ("web_capabilities", "cloud_capabilities"):
        if not data[name] or not all(isinstance(item, str) and re.fullmatch(r"[a-z0-9-]+", item) for item in data[name]):
            raise Refused(f"contract: {name}")
    if not re.fullmatch(r"[a-z0-9-]+", data["unknown_capability"]):
        raise Refused("contract: unknown_capability")
    if not isinstance(data["control_roots"], list) or not data["control_roots"]:
        raise Refused("contract: control_roots")
    try:
        return Contract(
            digest=sha256(raw),
            boot_line=data["boot_line"],
            java=data["java"],
            web_capabilities=tuple(data["web_capabilities"]),
            cloud_capabilities=tuple(data["cloud_capabilities"]),
            unknown_capability=data["unknown_capability"],
            osv_positive=parse_coordinate(data["osv_positive"]),
            osv_empty=parse_coordinate(data["osv_empty"]),
            control_roots=tuple(parse_coordinate(item) for item in data["control_roots"]),
        )
    except CoordinateRejected as error:
        raise Refused(f"contract: {error}") from None


def source_identity(root: Path = REPO_ROOT) -> dict[str, Any]:
    def git(*args: str) -> str:
        return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=True, timeout=60).stdout.strip()

    return {
        "head": f"git:{git('rev-parse', 'HEAD')}",
        "dirty": bool(git("status", "--porcelain")),  # untracked files count too
        "files": {name: f"hex:{sha256((root / name).read_bytes())}" for name in SOURCE_FILES},
    }


def check_receipt(
    path: Path, phase: str, contract: Contract, source: Mapping[str, Any], output: Path, extra: Mapping[str, Any]
) -> dict[str, Any]:
    """Validate a live phase's release receipt against everything it binds, then consume it (one use). Call it last."""
    receipt = json.loads(path.read_bytes())
    caps = PROBE_CAPS if phase == "probe" else CAPTURE_CAPS
    hosts = PROBE_HOSTS if phase == "probe" else CAPTURE_HOSTS
    expected = {
        "schema": RECEIPT_SCHEMA,
        "phase": phase,
        "contract_sha256": f"hex:{contract.digest}",
        "source_head": source["head"],
        "source_files": source["files"],
        "hosts": list(hosts),
        "max_sends": caps["max_sends"],
        "max_seconds": caps["max_seconds"],
        "min_interval_seconds": caps["min_interval_seconds"],
        "output": output.resolve().as_posix(),
        **extra,
    }
    mismatched = sorted(key for key, value in expected.items() if receipt.get(key) != value)
    if mismatched:
        raise Refused(f"receipt does not bind this run: {mismatched}")
    for key in ("receipt_id", "released_by", "release_quote", "released_utc"):
        if not isinstance(receipt.get(key), str) or not re.fullmatch(r"[^\x00-\x1f]{1,400}", receipt[key]):
            raise Refused(f"receipt: {key}")
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", receipt["receipt_id"]):
        raise Refused("receipt: receipt_id")
    if source["dirty"]:
        raise Refused("a live phase runs only from a clean checkout")
    marker = path.parent / f"{receipt['receipt_id']}.consumed"  # keyed by id: a copied receipt is the same receipt
    try:
        with marker.open("x", encoding="utf-8") as handle:
            handle.write(f"{phase} {output.resolve().as_posix()} {utc()}\n")
    except FileExistsError:
        raise Refused("receipt already consumed") from None
    return receipt


# --- the send guard ---------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Reply:
    status: int
    content_type: str
    body: bytes
    location: str | None = None


# method, url, headers, body, deadline (monotonic seconds), byte limit
Transport = Callable[[str, str, Mapping[str, str], bytes | None, float, int], Reply]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:  # a redirect is a reply, never a second send
        return None


def http_transport(clock: Callable[[], float] = time.monotonic) -> Transport:
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}), _NoRedirect, urllib.request.HTTPSHandler(context=ssl.create_default_context())
    )

    def read(response: Any, deadline: float, limit: int) -> bytes:
        chunks: list[bytes] = []
        size = 0
        while True:
            if clock() >= deadline:
                raise Stop("deadline")
            chunk = response.read1(65536)  # returns what has arrived: a slow drip cannot hold one read past the deadline
            if not chunk:
                body = b"".join(chunks)
                declared = response.headers.get("content-length") if response.headers else None
                if declared is not None and declared.isdigit() and int(declared) != len(body):
                    raise Stop("transport_IncompleteRead")  # a cut body is never a reply
                return body
            size += len(chunk)
            if size > limit:
                raise Stop("body_too_large")
            chunks.append(chunk)

    def send(method: str, url: str, headers: Mapping[str, str], body: bytes | None, deadline: float, limit: int) -> Reply:
        request = urllib.request.Request(url, data=body, headers=dict(headers), method=method)
        try:
            timeout = max(0.1, min(10.0, deadline - clock()))
            try:
                response = opener.open(request, timeout=timeout)
            except urllib.error.HTTPError as error:  # a non-2xx status is a reply; its body is read under the same bounds
                response = error
            with response:
                status = response.status if hasattr(response, "status") else response.code
                headers_ = response.headers
                return Reply(
                    status,
                    headers_.get("content-type", "") if headers_ else "",
                    read(response, deadline, limit),
                    headers_.get("location") if headers_ else None,
                )
        except Stop:
            raise
        except Exception as error:  # every transport failure is a stop with its type, never an escape
            raise Stop(f"transport_{type(error).__name__}") from None

    return send


@dataclass
class Guard:
    transport: Transport
    hosts: tuple[str, ...]
    max_sends: int
    max_seconds: float
    min_interval: float
    bodies: Path
    clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep
    sends: int = 0
    exchanges: list[dict[str, Any]] = field(default_factory=list)
    _started: float | None = None
    _last: float | None = None

    def send(self, method: str, url: str, *, accept: str, body: bytes | None = None, purpose: str, limit: int = MAX_BODY) -> Reply:
        parts = urlsplit(url)
        if parts.scheme != "https" or parts.hostname not in self.hosts or parts.port or parts.username or parts.netloc != parts.hostname:
            raise Stop("destination_refused")
        now = self.clock()
        self._started = now if self._started is None else self._started
        if self.sends >= self.max_sends:
            raise Stop("send_cap")
        if self._last is not None and now - self._last < self.min_interval:
            self.sleep(self.min_interval - (now - self._last))
            now = self.clock()
        deadline = self._started + self.max_seconds
        if now >= deadline:
            raise Stop("deadline")
        self.sends += 1
        self._last = now
        record: dict[str, Any] = {
            "n": self.sends,
            "purpose": purpose,
            "method": method,
            "url": url,
            "accept": accept,
            "request_sha256": f"hex:{sha256(body)}" if body else None,
            "started_utc": utc(),
        }
        self.exchanges.append(record)
        headers = {"accept": accept, "user-agent": USER_AGENT}
        if body is not None:
            headers["content-type"] = "application/json"
        try:
            reply = self.transport(method, url, headers, body, deadline, limit)
        except Stop as stop:
            record["outcome"] = stop.reason
            raise
        if len(reply.body) > limit:
            record["outcome"] = "body_too_large"
            raise Stop("body_too_large")
        digest = sha256(reply.body)
        (self.bodies / digest).write_bytes(reply.body)
        record.update(
            outcome="reply", status=reply.status, content_type=reply.content_type, body_sha256=f"hex:{digest}", bytes=len(reply.body)
        )
        if reply.location:
            record["location"] = reply.location
        return reply


# --- the probe --------------------------------------------------------------------------------------------------------------


def _json(reply: Reply) -> Any:
    if reply.status != 200:
        raise ValueError(f"status {reply.status}")
    return json.loads(reply.body)


def _generate(contract: Contract, boot: str, artifact: str, capabilities: tuple[str, ...]) -> str:
    query = {
        "type": "maven-project",
        "language": "java",
        "bootVersion": boot,
        "javaVersion": contract.java,
        "groupId": "com.example",
        "artifactId": artifact,
        "name": artifact,
        "packageName": "com.example.fixture",
        "packaging": "jar",
        "dependencies": ",".join(capabilities),
    }
    return "https://start.spring.io/pom.xml?" + urlencode(query)


def central_path(identity: Coordinate, suffix: str) -> str:
    group = identity.group.replace(".", "/")
    return f"{CENTRAL}/{group}/{identity.artifact}/{identity.version}/{identity.artifact}-{identity.version}{suffix}"


def model_identity(model: PomModel) -> tuple[str | None, str, str | None]:
    return (
        model.group or (model.parent.group if model.parent else None),
        model.artifact,
        model.version or (model.parent.version if model.parent else None),
    )


def needle_present(text: str, needle: str) -> bool:
    """A version-like needle on a boundary: `4.1` matches `4.1.x` but not `3.4.1` or `4.10`."""
    return re.search(rf"(?<![\w.]){re.escape(needle)}(?![0-9])", text) is not None


def _resolve(raw: str, model: PomModel, identity: Coordinate) -> str:
    """A BOM version written as a literal, `${project.version}` or one of the model's own properties; anything else refuses."""
    known = {"project.version": identity.version, "version": identity.version, **dict(model.properties)}
    value = known.get(raw[2:-1], raw) if raw.startswith("${") and raw.endswith("}") else raw
    return parse_coordinate(f"{identity.group}:{identity.artifact}:{value}").version


def run_probe(contract: Contract, guard: Guard) -> dict[str, Any]:
    checks: dict[str, dict[str, Any]] = {}
    facts: dict[str, Any] = {}

    def check(source: str, name: str, test: Callable[[], Any], *, needs: tuple[tuple[str, Any], ...] = ()) -> Any:
        missing = [label for label, value in needs if not value]
        if missing:
            checks.setdefault(source, {})[name] = {"result": "UNRUN", "why": f"prerequisite did not pass: {', '.join(missing)}"}
            return None
        try:
            value = test()
        except Stop as stop:
            checks.setdefault(source, {})[name] = {
                "result": "UNRUN" if stop.reason in ("send_cap", "deadline") else "FAIL",
                "why": stop.reason,
            }
            return None
        except Exception as error:  # any other failure is this check's, recorded, never an escape
            checks.setdefault(source, {})[name] = {"result": "FAIL", "why": f"{type(error).__name__}: {error}"[:300]}
            return None
        checks.setdefault(source, {})[name] = {"result": "PASS", "value": value}
        return value

    def capabilities() -> dict[str, Any]:
        data = _json(guard.send("GET", "https://start.spring.io/", accept=INITIALIZR_JSON, purpose="initializr capabilities"))
        offered = [item["id"] for item in data["bootVersion"]["values"]]
        stable = [boot for boot in offered if boot.startswith(contract.boot_line + ".") and _STABLE.fullmatch(boot)]
        if not stable:
            raise ValueError(f"no stable {contract.boot_line}.x offered: {offered}")
        javas = [item["id"] for item in data["javaVersion"]["values"]]
        if contract.java not in javas:
            raise ValueError(f"java {contract.java} not offered: {javas}")
        ids = {item["id"] for group in data["dependencies"]["values"] for item in group["values"]}
        missing = sorted(set(contract.web_capabilities + contract.cloud_capabilities) - ids)
        if missing:
            raise ValueError(f"capabilities not offered: {missing}")
        if contract.unknown_capability in ids:
            raise ValueError("the unknown selector is offered")
        boot = max(stable, key=lambda text: tuple(int(part) for part in text.split(".")[:3]))
        return {"boot": boot, "rule": BOOT_RULE, "offered_boot": offered, "java_offered": javas}

    found = check("initializr", "capabilities", capabilities)
    boot = found["boot"] if found else None

    def metadata() -> dict[str, Any]:
        url = "https://start.spring.io/dependencies?" + urlencode({"bootVersion": boot})
        data = _json(guard.send("GET", url, accept=INITIALIZR_JSON, purpose="initializr dependency metadata"))
        cloud = data["boms"]["spring-cloud"]
        if (cloud["groupId"], cloud["artifactId"]) != ("org.springframework.cloud", "spring-cloud-dependencies"):
            raise ValueError("spring-cloud BOM identity")
        train = cloud["version"]
        parse_coordinate(f"org.springframework.cloud:spring-cloud-dependencies:{train}")
        rows = {}
        for name in contract.web_capabilities + contract.cloud_capabilities:
            row = data["dependencies"][name]
            parse_coordinate(f"{row['groupId']}:{row['artifactId']}:0")  # the source table's identity, grammar-checked
            rows[name] = {
                "groupId": row["groupId"],
                "artifactId": row["artifactId"],
                "scope": row.get("scope", "compile"),
                "bom": row.get("bom"),
            }
        return {"cloud_train": train, "capability_rows": rows}

    meta = check("initializr", "dependency_metadata", metadata, needs=(("capabilities", boot),))
    train = meta["cloud_train"] if meta else None
    rows: dict[str, dict[str, Any]] = meta["capability_rows"] if meta else {}

    def descriptor(artifact: str, capabilities: tuple[str, ...], expect_cloud: bool) -> dict[str, Any]:
        reply = guard.send(
            "GET", _generate(contract, boot or "", artifact, capabilities), accept="application/xml", purpose=f"descriptor {artifact}"
        )
        if reply.status != 200:
            raise ValueError(f"status {reply.status}")
        model = project_pom(reply.body)
        parent = model.parent
        if parent is None or (parent.group, parent.artifact, parent.version) != (
            "org.springframework.boot",
            "spring-boot-starter-parent",
            boot,
        ):
            raise ValueError("descriptor parent is not the selected Boot starter parent")
        runtime = {(item.group, item.artifact) for item in model.dependencies if item.scope in (None, "compile", "runtime")}
        table = {(rows[name]["groupId"], rows[name]["artifactId"]) for name in capabilities}
        if runtime != table:  # the plan: compare the descriptor's starters against the source table
            raise ValueError(f"descriptor starters {sorted(runtime)} differ from the metadata rows {sorted(table)}")
        imports = [(i.group, i.artifact, i.version) for i in model.dependency_management if i.scope == "import"]
        properties = dict(model.properties)
        if expect_cloud:
            if imports != [("org.springframework.cloud", "spring-cloud-dependencies", "${spring-cloud.version}")]:
                raise ValueError(f"descriptor BOM imports: {imports}")
            if properties.get("spring-cloud.version") != train:
                raise ValueError("descriptor Cloud train differs from the dependency metadata")
        elif imports:
            raise ValueError("web descriptor imports a BOM")
        return {"body_sha256": f"hex:{sha256(reply.body)}", "artifact": artifact, "starters": sorted(":".join(item) for item in table)}

    needs_meta = (("capabilities", boot), ("dependency_metadata", meta))
    facts["web_descriptor"] = check(
        "initializr", "web_descriptor", lambda: descriptor("web-fixture", contract.web_capabilities, False), needs=needs_meta
    )
    facts["cloud_descriptor"] = check(
        "initializr",
        "cloud_descriptor",
        lambda: descriptor("cloud-fixture", contract.web_capabilities + contract.cloud_capabilities, True),
        needs=needs_meta,
    )

    def unknown_selector() -> dict[str, Any]:
        reply = guard.send(
            "GET",
            _generate(contract, boot or "", "unknown-fixture", (contract.unknown_capability,)),
            accept="application/json",
            purpose="unknown selector",
        )
        if not 400 <= reply.status < 500 or contract.unknown_capability.encode() not in reply.body:
            raise ValueError(f"unknown selector was not refused attributably (status {reply.status})")
        return {"status": reply.status}

    check("initializr", "unknown_selector", unknown_selector, needs=(("capabilities", boot),))

    def verified(identity: Coordinate, purpose: str) -> PomModel:
        pom = guard.send("GET", central_path(identity, ".pom"), accept="application/xml", purpose=f"{purpose} pom")
        if pom.status != 200:
            raise ValueError(f"pom status {pom.status}")
        sidecar = guard.send(
            "GET", central_path(identity, ".pom.sha1"), accept="text/plain", purpose=f"{purpose} sha1 sidecar", limit=MAX_SIDECAR
        )
        if sidecar.status != 200:
            raise ValueError(f"sidecar status {sidecar.status}")
        declared = sidecar.body.decode("ascii", "replace").split()[:1]
        if (
            not declared
            or not _SHA1.fullmatch(declared[0].lower())
            or declared[0].lower() != hashlib.sha1(pom.body, usedforsecurity=False).hexdigest()
        ):
            raise ValueError("sidecar does not verify")
        model = project_pom(pom.body)
        if model_identity(model) != (identity.group, identity.artifact, identity.version):
            raise ValueError("POM identity differs from the requested coordinate")
        return model

    def central() -> dict[str, Any]:
        cloud = parse_coordinate(f"org.springframework.cloud:spring-cloud-dependencies:{train}")
        bom = verified(cloud, "cloud bom")
        imports = [
            item for item in bom.dependency_management if item.artifact == "spring-cloud-config-dependencies" and item.scope == "import"
        ]
        if len(imports) != 1 or not imports[0].version:
            raise ValueError("cloud BOM does not import exactly one config BOM")
        config = parse_coordinate(f"org.springframework.cloud:spring-cloud-config-dependencies:{_resolve(imports[0].version, bom, cloud)}")
        config_bom = verified(config, "config bom")
        starters = {}
        for name in contract.cloud_capabilities:
            managed = [
                item
                for item in config_bom.dependency_management
                if (item.group, item.artifact) == (rows[name]["groupId"], rows[name]["artifactId"])
            ]
            if len(managed) != 1 or not managed[0].version:
                raise ValueError(f"config BOM does not manage {rows[name]['artifactId']} once")
            starters[f"{rows[name]['groupId']}:{rows[name]['artifactId']}"] = _resolve(managed[0].version, config_bom, config)
        return {"cloud_bom": str(cloud), "config_bom": str(config), "cloud_starters": starters}

    def publication() -> dict[str, Any]:
        url = f"{CENTRAL}/org/springframework/cloud/spring-cloud-dependencies/maven-metadata.xml"
        reply = guard.send("GET", url, accept="application/xml", purpose="central publication list")
        if reply.status != 200 or f"<version>{train}</version>".encode() not in reply.body:
            raise ValueError("train not in the publication list")
        return {"train_published": train}

    pins = check("central", "boms_and_sidecars", central, needs=(("dependency_metadata", meta),))
    check("central", "publication_list", publication, needs=(("dependency_metadata", meta),))
    if boot and train and pins:
        boot_rows = [
            f"{row['groupId']}:{row['artifactId']}:{boot}" for row in rows.values() if row["groupId"] == "org.springframework.boot"
        ]
        facts["pinned_roots"] = list(
            dict.fromkeys(
                [
                    f"org.springframework.boot:spring-boot-starter-parent:{boot}",
                    f"org.springframework.boot:spring-boot-dependencies:{boot}",
                    f"org.springframework.boot:spring-boot-starter-web:{boot}",
                    *boot_rows,
                    f"org.springframework.cloud:spring-cloud-dependencies:{train}",
                    *(f"{name}:{version}" for name, version in pins["cloud_starters"].items()),
                    *(str(root) for root in contract.control_roots),
                ]
            )
        )

    def page(url: str, needles: tuple[str, ...], purpose: str) -> dict[str, Any]:
        reply = guard.send("GET", url, accept="text/html", purpose=purpose)
        text = reply.body.decode("utf-8", "replace")
        present = [needle for needle in needles if needle_present(text, needle)]
        if reply.status != 200 or len(present) != len(needles):
            raise ValueError(f"status {reply.status}; needles present {present} of {list(needles)}")
        return {"url": url, "needles_present": present, "observation": "needles present only; no support fact is inferred"}

    train_line = ".".join(train.split(".")[:2]) if train else ""
    check(
        "spring",
        "cloud_support_page",
        lambda: page("https://spring.io/projects/spring-cloud/", (train_line, contract.boot_line), "spring cloud support"),
        needs=(("dependency_metadata", meta),),
    )
    check(
        "spring",
        "boot_requirements_page",
        lambda: page("https://docs.spring.io/spring-boot/system-requirements.html", ("Java " + contract.java,), "boot requirements"),
    )

    def osv_body(identity: Coordinate) -> dict[str, Any]:
        return {"package": {"ecosystem": "Maven", "name": f"{identity.group}:{identity.artifact}"}, "version": identity.version}

    def osv_batch() -> dict[str, Any]:
        body = json.dumps({"queries": [osv_body(contract.osv_positive), osv_body(contract.osv_empty)]}).encode()
        data = _json(guard.send("POST", "https://api.osv.dev/v1/querybatch", accept="application/json", body=body, purpose="osv batch"))
        results = data["results"]
        if not isinstance(results, list) or len(results) != 2:
            raise ValueError("batch results are not one ordered slot per query")
        ids = [item["id"] for item in results[0]["vulns"]]
        if not ids or results[1] not in ({}, {"vulns": []}) or "next_page_token" in results[0]:
            raise ValueError("batch positive/empty shape")
        return {"positive_ids": sorted(ids), "empty_slot": results[1]}

    def osv_single(identity: Coordinate, positive: bool) -> dict[str, Any]:
        body = json.dumps(osv_body(identity)).encode()
        data = _json(
            guard.send("POST", "https://api.osv.dev/v1/query", accept="application/json", body=body, purpose=f"osv single {positive}")
        )
        if positive:
            ids = [item["id"] for item in data["vulns"]]
            if not ids:
                raise ValueError("singleton positive is empty")
            return {"ids": sorted(ids)}
        if data != {}:
            raise ValueError(f"singleton empty shape: {sorted(data)}")
        return {"empty": True}

    check("osv", "batch", osv_batch)
    check("osv", "single_positive", lambda: osv_single(contract.osv_positive, True))
    check("osv", "single_empty", lambda: osv_single(contract.osv_empty, False))

    verdicts = {}
    for source, names in EXPECTED_CHECKS.items():
        results = [checks.get(source, {}).get(name, {"result": "UNRUN"})["result"] for name in names]
        verdicts[source] = "PASS" if set(results) == {"PASS"} else "UNRUN" if set(results) == {"UNRUN"} else "UNKNOWN"
    return {"boot": boot, "cloud_train": train, "checks": checks, "verdicts": verdicts, "facts": facts}


# --- the capture ------------------------------------------------------------------------------------------------------------


class CentralReader:
    """Exact-model reader: workspace descriptors from the probe, everything else from Central after its sidecar verifies.

    A failed identity is never fetched twice. A status other than 200 or 404 (rate limit, refusal, server error), the cap or
    the deadline stops the whole crawl: no further send is made.
    """

    def __init__(self, guard: Guard, workspace: Mapping[Coordinate, bytes]) -> None:
        self.guard = guard
        self.workspace = dict(workspace)
        self.models: list[dict[str, Any]] = []
        self.stopped: str | None = None
        self.failed: dict[Coordinate, Exception] = {}

    def __call__(self, identity: Coordinate) -> PomModel:
        if identity in self.workspace:
            return project_pom(self.workspace[identity])
        if identity in self.failed:
            raise self.failed[identity]
        if self.stopped:
            raise ModelUnavailable(self.stopped)
        try:
            return self._fetch(identity)
        except (ModelUnavailable, PomRejected) as error:
            self.failed[identity] = error
            raise

    def _stop(self, reason: str) -> ModelUnavailable:
        self.stopped = reason
        return ModelUnavailable(reason)

    def _fetch(self, identity: Coordinate) -> PomModel:
        try:
            pom = self.guard.send("GET", central_path(identity, ".pom"), accept="application/xml", purpose="crawl pom")
            if pom.status == 404:
                raise ModelUnavailable("status_404")
            if pom.status != 200:
                raise self._stop(f"status_{pom.status}")
            sidecar = self.guard.send(
                "GET", central_path(identity, ".pom.sha1"), accept="text/plain", purpose="crawl sha1", limit=MAX_SIDECAR
            )
        except Stop as stop:
            if stop.reason in ("send_cap", "deadline") or stop.reason.startswith("transport_"):
                raise self._stop(stop.reason) from None
            raise ModelUnavailable(stop.reason) from None
        if sidecar.status not in (200, 404):
            raise self._stop(f"status_{sidecar.status}")
        declared = sidecar.body.decode("ascii", "replace").split()[:1] if sidecar.status == 200 else []
        actual = hashlib.sha1(pom.body, usedforsecurity=False).hexdigest()
        if not declared or declared[0].lower() != actual:  # nothing is admitted before its checksum
            raise ModelUnavailable("checksum")
        model = project_pom(pom.body)
        if model_identity(model) != (identity.group, identity.artifact, identity.version):
            raise ModelUnavailable("identity_mismatch")
        self.models.append(
            {"coordinate": str(identity), "pom_sha256": f"hex:{sha256(pom.body)}", "sha1": f"hex:{actual}", "bytes": len(pom.body)}
        )
        return model


def workspace_roots(probe: Mapping[str, Any], bodies: Path, pinned: tuple[Coordinate, ...]) -> dict[Coordinate, bytes]:
    """The two generated descriptors, admitted only when Initializr passed and they select nothing but pinned roots.

    A descriptor contributes selection only: its parent must be a pinned root exactly, its management only imports that
    resolve (through its own allowlisted properties) to pinned roots exactly, and its runtime dependencies only pinned
    group:artifacts without explicit versions, so every version comes from the pinned, verified parent and BOMs.
    """
    if probe["verdicts"].get("initializr") != "PASS":
        return {}
    pinned_set = set(pinned)
    pinned_keys = {root.key for root in pinned}
    found: dict[Coordinate, bytes] = {}
    for name in ("web_descriptor", "cloud_descriptor"):
        fact = probe["facts"][name]
        data = (bodies / fact["body_sha256"].removeprefix("hex:")).read_bytes()
        if f"hex:{sha256(data)}" != fact["body_sha256"]:
            raise Refused(f"{name}: body digest")
        model = project_pom(data)
        properties = dict(model.properties)

        def refuse(why: str, descriptor: str = name) -> Refused:
            return Refused(f"{descriptor}: {why}: generated descriptors add no crawl authority")

        if set(properties) - DESCRIPTOR_PROPERTIES:
            raise refuse(f"unexpected properties {sorted(set(properties) - DESCRIPTOR_PROPERTIES)}")
        parent = model.parent
        if parent is None or parse_coordinate(f"{parent.group}:{parent.artifact}:{parent.version}") not in pinned_set:
            raise refuse("parent is not a pinned root")
        for item in model.dependency_management:
            version = properties.get(item.version[2:-1], "") if item.version and item.version.startswith("${") else item.version
            if (item.scope, item.type) != ("import", "pom") or parse_coordinate(
                f"{item.group}:{item.artifact}:{version}"
            ) not in pinned_set:
                raise refuse(f"managed entry {item.group}:{item.artifact} is not an import of a pinned root")
        for item in model.dependencies:
            if item.scope not in (None, "compile", "runtime"):
                continue
            if item.version is not None or (item.group, item.artifact) not in pinned_keys:
                raise refuse(f"runtime dependency {item.group}:{item.artifact} is not a pinned root selected without a version")
        found[parse_coordinate(f"com.example:{model.artifact}:{model.version}")] = data
    return found


def workspace_digests(workspace: Mapping[Coordinate, bytes]) -> dict[str, str]:
    return {str(key): f"hex:{sha256(value)}" for key, value in sorted(workspace.items(), key=lambda item: str(item[0]))}


def run_capture(roots: tuple[Coordinate, ...], workspace: Mapping[Coordinate, bytes], guard: Guard) -> dict[str, Any]:
    reader = CentralReader(guard, workspace)
    all_roots = (*workspace, *roots)
    result = walk_maven_closure(all_roots, reader)
    per_root = {}
    root_faults = []
    for root in all_roots:
        part = walk_maven_closure((root,), lambda identity: _replay(reader, workspace, identity))
        per_root[str(root)] = {
            "nodes": len(part.nodes),
            "edges": len(part.edges),
            "conflicts": [{"key": ":".join(c.key), "versions": list(c.versions)} for c in part.conflicts],
            "frontier": [{"reason": f.reason, "subject": f.subject} for f in part.frontier],
            "notes": list(part.notes),
            "pruned": len(part.pruned),
            "complete": part.complete,
        }
        if not part.nodes:
            root_faults.append(str(root))
        if root in workspace:  # every starter a descriptor selected must resolve to a pinned root
            direct = {edge.target for edge in part.edges if edge.source == root}
            if not direct <= set(roots):
                root_faults.append(f"{root} selected {sorted(str(t) for t in direct - set(roots))}")
    faults = sorted({f.reason for f in result.frontier} - STATIC_STOPS)
    complete = not reader.stopped and not faults and not root_faults
    return {
        "models": reader.models,
        "models_read": [str(identity) for identity in result.models_read],
        "frontier": [{"reason": f.reason, "subject": f.subject, "path": list(f.path)} for f in result.frontier],
        "per_root": per_root,
        "pruned_below_conflicts": [str(identity) for identity in result.pruned],
        "stopped": reader.stopped,
        "faults": faults,
        "root_faults": root_faults,
        "verdict": "PASS" if complete else "PARTIAL",
    }


def _replay(reader: CentralReader, workspace: Mapping[Coordinate, bytes], identity: Coordinate) -> PomModel:
    """Per-root summaries replay the captured bytes only: no further sends."""
    if identity in workspace:
        return project_pom(workspace[identity])
    if identity in reader.failed:
        raise reader.failed[identity]
    for model in reader.models:
        if model["coordinate"] == str(identity):
            return project_pom((reader.guard.bodies / model["pom_sha256"].removeprefix("hex:")).read_bytes())
    raise ModelUnavailable("not_captured")


# --- rehearsal: the same code, synthetic replies for the contract's selectors -------------------------------------------------


def rehearsal_transport(contract: Contract) -> Transport:
    boot = f"{contract.boot_line}.0"
    train = "2099.0.0"
    sb, sc = "org.springframework.boot", "org.springframework.cloud"
    starter = {cap: (sb, "spring-boot-starter-webmvc") for cap in contract.web_capabilities}
    starter |= {cap: (sc, "spring-cloud-starter-config") for cap in contract.cloud_capabilities}

    def pom(gav: str, *, parent: str = "", managed: str = "", deps: str = "", props: str = "") -> bytes:
        g, a, v = gav.split(":")
        out = '<?xml version="1.0" encoding="UTF-8"?><project xmlns="http://maven.apache.org/POM/4.0.0"><modelVersion>4.0.0</modelVersion>'
        if parent:
            pg, pa, pv = parent.split(":")
            out += f"<parent><groupId>{pg}</groupId><artifactId>{pa}</artifactId><version>{pv}</version><relativePath/></parent>"
        out += f"<groupId>{g}</groupId><artifactId>{a}</artifactId><version>{v}</version>"
        out += f"<properties>{props}</properties>" if props else ""
        out += f"<dependencyManagement><dependencies>{managed}</dependencies></dependencyManagement>" if managed else ""
        out += f"<dependencies>{deps}</dependencies>" if deps else ""
        return (out + "</project>").encode()

    def dep(gav: str, scope: str = "", kind: str = "") -> str:
        g, a, *v = gav.split(":")
        return (
            f"<dependency><groupId>{g}</groupId><artifactId>{a}</artifactId>"
            + (f"<version>{v[0]}</version>" if v else "")
            + (f"<type>{kind}</type>" if kind else "")
            + (f"<scope>{scope}</scope>" if scope else "")
            + "</dependency>"
        )

    central = {
        f"{sb}:spring-boot-dependencies:{boot}": pom(
            f"{sb}:spring-boot-dependencies:{boot}",
            managed=dep(f"{sb}:spring-boot-starter-web:{boot}") + dep(f"{sb}:spring-boot-starter-webmvc:{boot}") + dep("org.lib:core:2"),
        ),
        f"{sb}:spring-boot-starter-parent:{boot}": pom(
            f"{sb}:spring-boot-starter-parent:{boot}", parent=f"{sb}:spring-boot-dependencies:{boot}"
        ),
        f"{sb}:spring-boot-starter-web:{boot}": pom(
            f"{sb}:spring-boot-starter-web:{boot}", deps=dep(f"{sb}:spring-boot-starter-webmvc:{boot}")
        ),
        f"{sb}:spring-boot-starter-webmvc:{boot}": pom(f"{sb}:spring-boot-starter-webmvc:{boot}", deps=dep("org.lib:core:1")),
        f"{sc}:spring-cloud-dependencies:{train}": pom(
            f"{sc}:spring-cloud-dependencies:{train}",
            props="<spring-cloud-config.version>4.9.0</spring-cloud-config.version>",
            managed=dep(f"{sc}:spring-cloud-config-dependencies:${{spring-cloud-config.version}}", scope="import", kind="pom"),
        ),
        f"{sc}:spring-cloud-config-dependencies:4.9.0": pom(
            f"{sc}:spring-cloud-config-dependencies:4.9.0", managed=dep(f"{sc}:spring-cloud-starter-config:${{project.version}}")
        ),
        f"{sc}:spring-cloud-starter-config:4.9.0": pom(f"{sc}:spring-cloud-starter-config:4.9.0", deps=dep("org.lib:core:2")),
        "org.lib:core:1": pom("org.lib:core:1"),
        "org.lib:core:2": pom("org.lib:core:2"),
        **{str(root): pom(str(root)) for root in contract.control_roots},
    }

    def descriptor(artifact: str, capabilities: list[str]) -> bytes:
        cloud = any(cap in contract.cloud_capabilities for cap in capabilities)
        props = f"<java.version>{contract.java}</java.version>" + (f"<spring-cloud.version>{train}</spring-cloud.version>" if cloud else "")
        deps = "".join(dep(":".join(starter[cap])) for cap in capabilities if cap in starter)
        deps += dep(f"{sb}:spring-boot-starter-webmvc-test", scope="test")
        managed = dep(f"{sc}:spring-cloud-dependencies:${{spring-cloud.version}}", scope="import", kind="pom") if cloud else ""
        return pom(
            f"com.example:{artifact}:0.0.1-SNAPSHOT",
            parent=f"{sb}:spring-boot-starter-parent:{boot}",
            managed=managed,
            deps=deps,
            props=props,
        )

    def send(method: str, url: str, headers: Mapping[str, str], body: bytes | None, deadline: float, limit: int) -> Reply:
        parts = urlsplit(url)
        query = dict(item.split("=", 1) for item in parts.query.split("&") if "=" in item)
        capabilities = [cap for cap in query.get("dependencies", "").split("%2C") if cap]
        if parts.hostname == "start.spring.io" and parts.path == "/":
            values = [{"id": cap} for cap in starter]
            boots = [{"id": boot}, {"id": f"{contract.boot_line}.1-SNAPSHOT"}]
            data = {
                "bootVersion": {"values": boots},
                "javaVersion": {"values": [{"id": contract.java}]},
                "dependencies": {"values": [{"values": values}]},
            }
            return Reply(200, INITIALIZR_JSON, json.dumps(data).encode())
        if parts.hostname == "start.spring.io" and parts.path == "/dependencies":
            rows = {
                cap: {"groupId": g, "artifactId": a, "scope": "compile"} | ({"bom": "spring-cloud"} if g == sc else {})
                for cap, (g, a) in starter.items()
            }
            data = {
                "boms": {"spring-cloud": {"groupId": sc, "artifactId": "spring-cloud-dependencies", "version": train}},
                "dependencies": rows,
            }
            return Reply(200, INITIALIZR_JSON, json.dumps(data).encode())
        if parts.hostname == "start.spring.io" and parts.path == "/pom.xml":
            if contract.unknown_capability in capabilities:
                return Reply(
                    400, "application/json", json.dumps({"message": f"Unknown dependency '{contract.unknown_capability}'"}).encode()
                )
            return Reply(200, "application/xml", descriptor(query["artifactId"], capabilities))
        if parts.hostname == "repo1.maven.org":
            if parts.path.endswith("maven-metadata.xml"):
                return Reply(
                    200,
                    "text/xml",
                    f"<metadata><versioning><versions><version>{train}</version></versions></versioning></metadata>".encode(),
                )
            for gav, model_bytes in central.items():
                if parts.path == central_path(parse_coordinate(gav), ".pom").removeprefix("https://repo1.maven.org"):
                    return Reply(200, "text/xml", model_bytes)
                if parts.path == central_path(parse_coordinate(gav), ".pom.sha1").removeprefix("https://repo1.maven.org"):
                    return Reply(200, "text/plain", hashlib.sha1(model_bytes, usedforsecurity=False).hexdigest().encode())
            return Reply(404, "text/plain", b"not found")
        if parts.hostname == "spring.io":
            return Reply(200, "text/html", f"<table><tr><td>{train[:6]}.x</td><td>{contract.boot_line}.x</td></tr></table>".encode())
        if parts.hostname == "docs.spring.io":
            return Reply(200, "text/html", f"<p>Java {contract.java} or later</p>".encode())
        if parts.hostname == "api.osv.dev":
            request = json.loads(body or b"{}")
            positive = {"vulns": [{"id": "GHSA-0000-rehearsal"}]}
            if parts.path == "/v1/querybatch":
                return Reply(200, "application/json", json.dumps({"results": [positive, {}]}).encode())
            name = request["package"]["name"] + ":" + request["version"]
            return Reply(200, "application/json", json.dumps(positive if name == str(contract.osv_positive) else {}).encode())
        return Reply(404, "text/plain", b"")

    return send


def proposed_roots(probe: Mapping[str, Any]) -> tuple[Coordinate, ...]:
    """The roots the probe's verified evidence names; the capture receipt must pin exactly these."""
    names = probe["facts"].get("pinned_roots")
    if not names:
        raise Refused("the probe named no roots: capture cannot be released")
    return tuple(parse_coordinate(name) for name in names)


# --- driver -------------------------------------------------------------------------------------------------------------------


def fresh(path: Path, *, create: bool = True) -> Path:
    if path.exists() and any(path.iterdir()):
        raise Refused(f"output must be fresh: {path}")
    if create:
        (path / "bodies").mkdir(parents=True, exist_ok=True)
    return path


def check_roots(roots: tuple[Coordinate, ...]) -> None:
    keys = [root.key for root in roots]
    missing = [name for name in REQUIRED_ROOTS if tuple(name.split(":")) not in keys]
    if missing or len(set(roots)) != len(roots):
        raise Refused(f"capture roots must pin each required root once: missing {missing}")


def guard_for(phase: str, transport: Transport, output: Path) -> Guard:
    caps = PROBE_CAPS if phase == "probe" else CAPTURE_CAPS
    hosts = PROBE_HOSTS if phase == "probe" else CAPTURE_HOSTS
    return Guard(
        transport, hosts, int(caps["max_sends"]), float(caps["max_seconds"]), float(caps["min_interval_seconds"]), output / "bodies"
    )


def _finish(path: Path, record: dict[str, Any], guard: Guard, aborted: str | None) -> str:
    record.update(finished_utc=utc(), sends=guard.sends, exchanges=guard.exchanges, aborted=aborted, source_after=source_identity())
    record["source_stable"] = record["source_after"] == record["source_before"]
    return write_record(path, record)


def phase_probe(
    contract: Contract, output: Path, transport: Transport, receipt: Mapping[str, Any] | None, source: Mapping[str, Any], mode: str
) -> dict[str, Any]:
    guard = guard_for("probe", transport, output)
    record: dict[str, Any] = {
        "schema": PROBE_SCHEMA,
        "mode": mode,
        "contract_sha256": f"hex:{contract.digest}",
        "receipt_id": receipt["receipt_id"] if receipt else None,
        "source_before": source,
        "started_utc": utc(),
    }
    aborted = None
    try:
        record.update(run_probe(contract, guard))
    except BaseException as error:  # the record is written whatever cut the run short
        aborted = type(error).__name__
        raise
    finally:
        record["probe_sha256"] = f"hex:{_finish(output / 'initializr-probe.json', record, guard, aborted)}"
    return record


def prepare_capture(
    contract: Contract, probe_dir: Path, roots: tuple[Coordinate, ...], mode: str
) -> tuple[dict[str, Any], dict[Coordinate, bytes]]:
    """Every offline gate of the capture, run before its receipt is consumed."""
    probe = json.loads((probe_dir / "initializr-probe.json").read_bytes())
    if probe.get("mode") != mode:
        raise Refused(f"a {mode} capture needs a {mode} probe record")
    if probe.get("aborted") or probe.get("source_stable") is not True:
        raise Refused("the probe record aborted or its source changed during the run")
    if probe.get("contract_sha256") != f"hex:{contract.digest}":
        raise Refused("the probe ran under another contract")
    if probe["verdicts"]["central"] != "PASS":
        raise Refused("capture needs Central's passed probe verdict")
    if roots != proposed_roots(probe):
        raise Refused("the roots differ from the roots the probe's evidence names")
    check_roots(roots)
    return probe, workspace_roots(probe, probe_dir / "bodies", roots)


def phase_capture(
    contract: Contract,
    output: Path,
    transport: Transport,
    roots: tuple[Coordinate, ...],
    probe_dir: Path,
    workspace: Mapping[Coordinate, bytes],
    receipt: Mapping[str, Any] | None,
    source: Mapping[str, Any],
    mode: str,
) -> dict[str, Any]:
    guard = guard_for("capture", transport, output)
    record: dict[str, Any] = {
        "schema": CAPTURE_SCHEMA,
        "mode": mode,
        "contract_sha256": f"hex:{contract.digest}",
        "probe_sha256": f"hex:{sha256((probe_dir / 'initializr-probe.json').read_bytes())}",
        "receipt_id": receipt["receipt_id"] if receipt else None,
        "roots": [str(root) for root in roots],
        "workspace_roots": workspace_digests(workspace),
        "source_before": source,
        "started_utc": utc(),
    }
    aborted = None
    try:
        record.update(run_capture(roots, workspace, guard))
    except BaseException as error:
        aborted = type(error).__name__
        record["verdict"] = "PARTIAL"
        raise
    finally:
        _finish(output / "capture.json", record, guard, aborted)
    return record


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m tools.plan12_memory.m5a_probe")
    parser.add_argument("--phase", choices=("rehearsal", "probe", "capture"), required=True)
    parser.add_argument("--contract", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--receipt", type=Path)
    parser.add_argument("--probe-output", type=Path)
    args = parser.parse_args(argv)
    contract = load_contract(args.contract)
    source = source_identity()
    if args.phase == "rehearsal":
        output = fresh(args.output)
        transport = rehearsal_transport(contract)
        probe = phase_probe(contract, fresh(output / "probe"), transport, None, source, "rehearsal")
        roots = proposed_roots(probe)
        _, workspace = prepare_capture(contract, output / "probe", roots, "rehearsal")
        capture = phase_capture(
            contract, fresh(output / "capture"), transport, roots, output / "probe", workspace, None, source, "rehearsal"
        )
        summary = {
            "probe": probe["verdicts"],
            "capture": capture["verdict"],
            "probe_sends": probe["sends"],
            "capture_sends": capture["sends"],
        }
    elif args.phase == "probe":
        if not args.receipt:
            raise Refused("probe needs its receipt")
        output = fresh(args.output, create=False)
        transport = http_transport()
        receipt = check_receipt(args.receipt, "probe", contract, source, output, {})
        probe = phase_probe(contract, fresh(output), transport, receipt, source, "live")
        summary = {"probe": probe["verdicts"], "sends": probe["sends"], "boot": probe["boot"], "cloud_train": probe["cloud_train"]}
    else:
        if not args.receipt or not args.probe_output:
            raise Refused("capture needs its receipt and the probe output")
        roots = tuple(parse_coordinate(item) for item in json.loads(args.receipt.read_bytes()).get("roots", []))
        _, workspace = prepare_capture(contract, args.probe_output, roots, "live")
        output = fresh(args.output, create=False)
        probe_digest = f"hex:{sha256((args.probe_output / 'initializr-probe.json').read_bytes())}"
        transport = http_transport()
        extra = {"probe_sha256": probe_digest, "roots": [str(r) for r in roots], "workspace_roots": workspace_digests(workspace)}
        receipt = check_receipt(args.receipt, "capture", contract, source, output, extra)
        capture = phase_capture(contract, fresh(output), transport, roots, args.probe_output, workspace, receipt, source, "live")
        summary = {
            "capture": capture["verdict"],
            "sends": capture["sends"],
            "models": len(capture["models"]),
            "frontier": len(capture["frontier"]),
        }
    print(json.dumps(summary, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
