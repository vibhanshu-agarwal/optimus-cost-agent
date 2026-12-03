"""Plan 12.15 (m2c-v1): G2 and the paid Q launcher, reached through m2b_launch's own commands with an m2c config.

- G2, zero paid: `python -m tools.plan12_memory.m2b_launch --phase gate --config reports/plan12-memory-m2c/gate-config.json --output ...`
- Q, under its own release: `... --phase paid --config reports/plan12-memory-m2c/q-config.json --release <release.json> --output ...`

What changes from M2b, and nothing else: the arms are N, U and F (B aliases U); U packs at the route's legacy budget and F at the staged
shipped policy (C, T and the legacy floor L); the four paid cases run in the plan's G2 orders; the paid release is the sealed base schedule
(QB1 and QB2, six sends) or, under its own release, the optional one (F on QB3 and QB4, two sends). Q follows a qualification and a G2
whose reports are verified from their bytes and recomputed, and which tested the same source, candidate and cases (plan Task 3).

The M2b phase, its schedule, bounds and outputs are unchanged. Records hold digests and counts, never source or request text.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import subprocess
from collections.abc import Mapping, Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any, Final

from optimus.config.gateway import OptimusGatewaySettings
from optimus.gateway.client import GatewayClient
from optimus_model_policy import RegistrySnapshot
from optimus_model_policy.binding import MAX_ROUTE_ATTEMPTS, trusted_snapshot
from optimus_model_policy.registry import CACHE_WRITE_INPUT_MULTIPLIER
from tools.plan12_memory import m2b_evaluate as ev
from tools.plan12_memory import m2b_launch as m2b
from tools.plan12_memory import m2b_paid as paid
from tools.plan12_memory import m2b_score as sc

LaunchRefused = m2b.LaunchRefused
CONTRACT: Final = "reports/plan12-memory-m2c/evaluation-contract.json"
CASES: Final = "reports/plan12-memory-m2c/cases.json"
SEALED_CASES_SHA256: Final = (
    "hex:0f4e7b4e3591592e732f6fc9815b3cba112db7853443c1ec5754f0168ccd526c"  # pragma: allowlist secret - a content digest
)
M2B_CASES: Final = m2b.CASES  # the over-ceiling probe (QO1) comes from Plan 12.14's sealed cases, read from their own sealed bytes
PROBE_CASE: Final = "QO1"  # a direct summary of a file over C: with the outline dormant, a visible refusal and no send
PROBE_STOP: Final = "REQUIRED_WORKSPACE_FILE_TOO_LARGE"
ISSUE_COMMENT: Final = re.compile(r"https://github\.com/vibhanshu-agarwal/optimus-cost-agent/issues/673#issuecomment-\d+")
ARMS: Final = ("N", "U", "F")
G2_ORDERS: Final = {"QB1": ("N", "U", "F"), "QB2": ("F", "U", "N"), "QB3": ("U", "F", "N"), "QB4": ("N", "F", "U")}  # the plan's table
RELEASES: Final = {"base": (("QB1", "QB2"), ARMS), "optional": (("QB3", "QB4"), ("F",))}  # release -> (cases, arms run)
G2_COUNTS: Final = (12, 8, 4)  # rows, sends, forced refusals
RELEASE_SENDS: Final = {"base": 6, "optional": 2}
RELEASE_CAPS: Final = {"base": Decimal("0.75"), "optional": Decimal("0.25")}  # the plan's maximum dollars per release
RELEASE_SCHEMA: Final = "plan12-memory-m2c.release.v1"
G2_SCHEMA: Final = "plan12-memory-m2c.gate-g2.v1"
PAID_SCHEMA: Final = "plan12-memory-m2c.paid-attempts.v1"
PINNED_FILES: Final = (
    "tools/plan12_memory/m2b_paid.py",
    "tools/plan12_memory/m2b_launch.py",
    "tools/plan12_memory/m2c_launch.py",
    "tools/plan12_memory/m2b_score.py",
    "tools/plan12_memory/m2b_evaluate.py",
    CASES,
)
TESTED_SOURCE: Final = ("src", "tools/plan12_memory")  # what a later head may not change for a report to still bind it


# --- the schedule and the bounds -------------------------------------------------------------------------------------------------


def schedule(release: str) -> list[tuple[str, str, int]]:
    """(case_id, arm, position) in run order: G2 runs every case in the plan's order; a paid release runs its own cases' rows, in that order."""
    cases, arms = (tuple(G2_ORDERS), ARMS) if release == "g2" else RELEASES[release]
    order = [(case_id, arm) for case_id in cases for arm in G2_ORDERS[case_id] if arm in arms]
    return [(case_id, arm, position) for position, (case_id, arm) in enumerate(order, start=1)]


def allowances(cases: Sequence[Mapping[str, Any]]) -> dict[tuple[str, str], int]:
    """One send for each (case, arm) the sealed cases do not declare a forced refusal: QB3 and QB4 refuse in N and U (required over L)."""
    return {(case["case_id"], arm): 0 if case["forced_refusal"][arm] else 1 for case in cases for arm in ARMS}


def counts(cases: Sequence[Mapping[str, Any]], release: str) -> tuple[int, int, int]:
    rows = schedule(release)
    allowed = allowances(cases)
    sends = sum(allowed[(case_id, arm)] for case_id, arm, _ in rows)
    return len(rows), sends, len(rows) - sends


def per_attempt_usd(tariff: paid.Tariff | None = None, *, input_cap: int = paid.INPUT_CAP, output_cap: int = paid.OUTPUT_CAP) -> Decimal:
    """The worst reachable cost of one physical attempt at Q's caps: the whole input at the cache-write price, the whole output at the
    output price; a cache-read discount is never assumed (plan: Evaluation and releases). The tariff is read at the call, not at import."""
    tariff = paid.D3_TARIFF if tariff is None else tariff
    return (
        Decimal(input_cap) * tariff.input_usd_per_million * CACHE_WRITE_INPUT_MULTIPLIER
        + Decimal(output_cap) * tariff.output_usd_per_million
    ) / Decimal(1_000_000)


def bounds(cases: Sequence[Mapping[str, Any]], q_config: Mapping[str, Any], release: str) -> paid.Ceiling:
    """A release's ceiling from the sealed configuration, validated against the schedule, the tariff, the route's attempt bound and the
    plan's maximum: sends as scheduled, two physical attempts each, the recomputed per-attempt bound, and dollars within the cap."""
    spec = (q_config.get("releases") or {}).get(release)
    if not isinstance(spec, Mapping):
        raise LaunchRefused(f"the sealed configuration names no {release} release")
    problems: list[str] = []
    sends = counts(cases, release)[1]
    if MAX_ROUTE_ATTEMPTS != 2:
        problems.append(f"the route allows {MAX_ROUTE_ATTEMPTS} physical attempts per send, not the plan's two")
    per = per_attempt_usd()
    attempts = sends * MAX_ROUTE_ATTEMPTS
    usd = per * attempts
    if (spec.get("sends"), spec.get("attempts_max")) != (sends, attempts) or sends != RELEASE_SENDS[release]:
        problems.append(
            f"{release}: {spec.get('sends')} sends and {spec.get('attempts_max')} attempts sealed, {sends} and {attempts} scheduled"
        )
    if Decimal(str(spec.get("per_attempt_usd"))) != per or Decimal(str(spec.get("usd_max"))) != usd:
        problems.append(f"{release}: the sealed USD bounds are not {per} an attempt and {usd} in all")
    if usd > RELEASE_CAPS[release]:
        problems.append(f"{release}: USD {usd} exceeds the approved maximum {RELEASE_CAPS[release]}")
    if problems:
        raise LaunchRefused("bounds: " + "; ".join(problems))
    return paid.Ceiling(attempts_max=attempts, usd_max=usd, per_attempt_usd=per)


# --- what a report must have tested ----------------------------------------------------------------------------------------------


def candidate(snapshot: RegistrySnapshot | None = None) -> dict[str, Any]:
    snapshot = snapshot or trusted_snapshot()
    target = snapshot.policy.models[ev.D3_MODEL].context_budget
    return {"registry_hash": m2b._registry(snapshot), "input_target_usd": None if target is None else str(target.input_target_usd)}  # noqa: SLF001


def tested_source(repository: Path, head: str) -> str | None:
    """Why a report's tested commit does not bind this checkout: not a commit of its history, or a product or harness change since."""
    commit = str(head).removeprefix("git:")
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        return "the report names no tested commit"
    if (
        subprocess.run(
            ["git", "-C", str(repository), "merge-base", "--is-ancestor", commit, "HEAD"], capture_output=True, check=False
        ).returncode
        != 0
    ):
        return "the tested commit is not in this checkout's history"
    changed = subprocess.run(
        ["git", "-C", str(repository), "diff", "--name-only", commit, "HEAD", "--", *TESTED_SOURCE],
        capture_output=True,
        text=True,
        check=False,
    )
    if changed.returncode != 0 or changed.stdout.strip():
        return "the product or harness changed since the tested commit"
    return None


def _identities(repository: Path, cases_record: Mapping[str, Any]) -> dict[str, dict[str, list[str]]]:
    return {name: ev.m2c_identities(repository, cases_record, name) for name in ev.M2C_SETS}


def _controls(repository: Path, cases_record: Mapping[str, Any]) -> dict[str, list[str]]:
    """The fresh set's sealed controls, one per cutoff tree, from its hash-verified fixture and the sealed injection."""
    fresh = ev.load_set(repository, cases_record, "fresh", qualification=True)
    return ev.m2c_controls(fresh, cases_record["injections"]["sets"].get("fresh"))


def verify_qualification(repository: Path, spec: Mapping[str, Any], want: Mapping[str, Any]) -> dict[str, Any]:
    """The sealed qualification report, from its bytes: m2c-v1's schema, the sealed cases, this candidate's registry hash and input target,
    a tested commit this checkout's source still is, the fresh set opened once against its durable opening record, and every gate recomputed
    from its complete rows with identities from the fixtures, equal to the report's own and passing."""
    report = m2b.load_artifact(repository, spec)
    try:
        problems = []
        if (report.get("schema"), report.get("contract")) != (ev.M2C_QUALIFICATION_SCHEMA, ev.M2C_CONTRACT):
            problems.append("not an m2c-v1 qualification report")
        if report.get("cases_sha256") != SEALED_CASES_SHA256:
            problems.append("it ran other cases")
        if {key: report.get(key) for key in want} != dict(want):
            problems.append("it tested another candidate")
        source = tested_source(repository, report.get("head", ""))
        if source:
            problems.append(source)
        elif report.get("tree") != "git:" + m2b._git(repository, "rev-parse", f"{report['head'].removeprefix('git:')}^{{tree}}"):  # noqa: SLF001
            problems.append("its recorded tree is not its tested commit's")
        opening = (
            json.loads((repository / spec["opening"]).read_text(encoding="utf-8"))
            if (repository / spec.get("opening", "")).is_file()
            else None
        )
        if (
            report.get("fresh_opened") is not True
            or not opening
            or (opening.get("head"), opening.get("cases_sha256")) != (report.get("head"), report.get("cases_sha256"))
        ):
            problems.append("the fresh set's opening is not on record for this report")
        cases_record = json.loads((repository / CASES).read_bytes())
        gates = ev.m2c_gates(
            report.get("sets") or {},
            cases_record,
            _identities(repository, cases_record),
            report.get("wrong_branch_control"),
            order=report.get("set_order"),
            controls=_controls(repository, cases_record),
        )
        if not gates["passes"] or (report.get("gates") or {}).get("checks") != gates["checks"]:
            problems.append("its gates, recomputed from its rows, do not pass or are not the ones it records")
    except (KeyError, TypeError, ValueError, AttributeError) as failure:
        raise LaunchRefused(f"qualification: the report is malformed ({type(failure).__name__})") from failure
    if problems:
        raise LaunchRefused("qualification: " + "; ".join(problems))
    return report


def verify_g2(
    repository: Path, g2: Mapping[str, Any], gate: Mapping[str, Any], qualification: Mapping[str, Any], want: Mapping[str, Any]
) -> None:
    """The sealed G2 report: m2c-v1's, passing, its schedule's counts, exactly the pinned files and cases, this candidate, and the source the
    qualification tested (no product or harness change between the two)."""
    problems = [] if (g2.get("schema"), g2.get("passes")) == (G2_SCHEMA, True) else ["not a passing m2c-v1 G2 report"]
    digests = gate.get("digests") or {}
    problems.extend(f"it ran another {rel}" for rel in PINNED_FILES if (g2.get("pinned") or {}).get(rel) != digests.get(rel))
    if g2.get("cases_sha256") != SEALED_CASES_SHA256 or tuple(g2.get("counts") or ()) != G2_COUNTS:
        problems.append("it ran other cases or another schedule")
    if {key: g2.get(key) for key in want} != dict(want):
        problems.append("it tested another candidate")
    source = tested_source(repository, g2.get("head", ""))
    if source:
        problems.append(source)
    elif g2.get("head") != qualification.get("head"):  # both tested commits, so their source must be the same
        between = subprocess.run(
            [
                "git",
                "-C",
                str(repository),
                "diff",
                "--name-only",
                str(qualification["head"]).removeprefix("git:"),
                str(g2["head"]).removeprefix("git:"),
                "--",
                *TESTED_SOURCE,
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if between.returncode != 0 or between.stdout.strip():
            problems.append("it tested other source than the qualification")
    if not (
        (g2.get("rehearsal") or {}).get("passes")
        and (g2.get("budget") or {}).get("budget_gates", {}).get("passes")
        and (g2.get("probe") or {}).get("passes")
    ):
        problems.append("its rehearsal, budget pass or over-ceiling probe did not pass")
    if problems:
        raise LaunchRefused("G2: " + "; ".join(problems))


def verify_release(repository: Path, release: Mapping[str, Any], *, out: Path, ledger: Path) -> tuple[dict[str, Any], dict[str, Any], str]:
    """The operator's m2c-v1 release, before anything is provisioned: the clean released head, the contract's exact bytes and its q_launch
    gate, both review comments on #673, a kind this contract releases, the qualification and G2 digests the gate pins, this candidate and
    tariff, a release id never used before, and an output that does not exist yet. An older contract's release is refused."""
    if release.get("schema") != RELEASE_SCHEMA:
        raise LaunchRefused("not an m2c-v1 release (an older contract's release is refused)")
    if m2b._git(repository, "rev-parse", "HEAD") != release.get("head"):  # noqa: SLF001
        raise LaunchRefused("the checkout is not the released head")
    if m2b._git(repository, "status", "--porcelain", "--untracked-files=no"):  # noqa: SLF001
        raise LaunchRefused("the checkout has uncommitted changes")
    data = (repository / CONTRACT).read_bytes()
    if m2b._bytes_sha(data) != release.get("contract_sha256"):  # noqa: SLF001
        raise LaunchRefused("the contract is not the released bytes")
    reviews = release.get("reviews")
    named = [reviews.get(name) for name in ("fable", "codex")] if isinstance(reviews, Mapping) else []
    if len(named) != 2 or not all(isinstance(url, str) and ISSUE_COMMENT.fullmatch(url) for url in named) or named[0] == named[1]:
        raise LaunchRefused("the release does not name both review comments (two distinct #673 comment links)")
    kind = release.get("release")
    if kind not in RELEASES:
        raise LaunchRefused(f"the release names no m2c-v1 release kind ({kind!r})")
    contract = json.loads(data)
    gate = contract.get("q_launch")
    if not isinstance(gate, dict):
        raise LaunchRefused("the contract carries no q_launch gate")
    for name in ("qualification", "g2_report"):
        if release.get(f"{name}_sha256") != (gate.get(name) or {}).get("sha256"):
            raise LaunchRefused(f"the release names another {name} than the gate pins")
    if release.get("candidate") != candidate() or release.get("tariff") != m2b.tariff_record():
        raise LaunchRefused("the release names another candidate or tariff than this checkout's")
    release_id = release.get("release_id")
    if not (isinstance(release_id, str) and re.fullmatch(r"[a-z0-9][a-z0-9-]{5,63}", release_id)):
        raise LaunchRefused("the release has no valid one-use id")
    if (ledger / f"{release_id}.json").exists():
        raise LaunchRefused(f"release {release_id} was already used")
    if out.exists() or release.get("output") != out.relative_to(repository).as_posix():
        raise LaunchRefused("the release's output must be the named, fresh file")
    return contract, gate, kind


def preflight(
    cases: Sequence[Mapping[str, Any]],
    *,
    gate: Mapping[str, Any],
    snapshot: RegistrySnapshot,
    repository: Path,
    q_config: Mapping[str, Any],
    release: str,
) -> paid.Ceiling:
    """The schedule's counts, every pinned file, the registry and the tariff the gate's; then the release's bounds from the sealed config."""
    problems: list[str] = []
    if tuple(gate.get("g2_counts") or ()) != counts(cases, "g2") or counts(cases, "g2") != G2_COUNTS:
        problems.append("the gate's schedule counts are not the cases'")
    digests = gate.get("digests") or {}
    problems.extend(f"the gate does not pin {rel}" for rel in PINNED_FILES if rel not in digests)
    problems.extend(
        f"{rel} is not the gate's"
        for rel, digest in sorted(digests.items())
        if not (repository / rel).is_file() or m2b._file_sha(repository / rel) != digest
    )  # noqa: SLF001
    if m2b._registry(snapshot) != gate.get("registry_hash"):  # noqa: SLF001
        problems.append("the registry is not the gate's")
    if gate.get("tariff") != m2b.tariff_record():
        problems.append("the tariff is not the gate's")
    if problems:
        raise LaunchRefused("preflight: " + "; ".join(problems))
    return bounds(cases, q_config, release)


# --- G2 and Q ---------------------------------------------------------------------------------------------------------------------


def _sealed(repository: Path, rel: str, sha: str) -> list[dict[str, Any]]:
    data = (repository / rel).read_bytes()
    if m2b._bytes_sha(data) != sha:  # noqa: SLF001
        raise LaunchRefused(f"{rel} is not the sealed bytes")
    return json.loads(data)["paid_q"]["cases"]


def composition(snapshot: RegistrySnapshot, shared_secret: str) -> m2b.Composition:
    legacy, staged, _estimate = ev.staged_routes()
    built = m2b.Composition(snapshot, shared_secret, legacy, {}, {}, legacy_arm="U")
    if built.attachment("F").pack_budget != staged:
        raise LaunchRefused("the route's attachment does not carry the staged policy")
    return built


def rehearsal_problems(rehearsal: Mapping[str, Any], budget: Sequence[Mapping[str, Any]], trees: Sequence[Mapping[str, Any]]) -> list[str]:
    """What G2 adds to the shared rehearsal checks: U's and F's sent packs are the budget pass's bytes and an incomplete one is the row's
    expected refusal; N refuses exactly where the cases say; and every memory row's cached prefix carries the session's primed map, so no
    row went out on a cold or unavailable map."""
    rows = {(r["case_id"], r["arm"]): r for r in rehearsal.get("rows") or []}
    measured = {r["case_id"]: r for r in budget}
    map_chars = {t["revision"]: t["map_chars"] for t in trees}
    problems = []
    for case_id in G2_ORDERS:
        for arm, key in (("U", "BU"), ("F", "F")):
            row, report = rows.get((case_id, arm)), (measured.get(case_id) or {}).get("arms", {}).get(key)
            if row is None or report is None:
                problems.append(f"{case_id}/{arm}: no row or no budget measurement")
            elif report["complete"] and not (row["sent"] and row["pack_sha256"] == report["pack_sha256"]):
                problems.append(f"{case_id}/{arm}: the pack is not the budget pass's")
            elif not report["complete"] and (row["sent"] or row["terminal"] != "expected_zero_call"):
                problems.append(f"{case_id}/{arm}: the budget pass measured no complete pack, but the row is {row['terminal']}")
    for (case_id, arm), row in rows.items():
        if (
            arm != "N"
            and row["sent"]
            and (row["cache_prefix_chars"] is None or row["cache_prefix_chars"] <= map_chars.get(_snapshot_of(trees), 0))
        ):
            problems.append(f"{case_id}/{arm}: its cached prefix does not carry the primed map")
    return problems


def _snapshot_of(trees: Sequence[Mapping[str, Any]]) -> str | None:
    return trees[0]["revision"] if trees else None  # every m2c paid case is on the one snapshot (checked when the sessions open)


def probe(case: Mapping[str, Any], built: m2b.Composition, *, gateway: Any) -> dict[str, Any]:
    """F on a direct summary of a file over C: with the outline dormant it must refuse with production's too-large notice, before any send,
    and its pack carries no outline."""
    row = paid.run_one(
        case,
        "F",
        position=0,
        gateway=gateway,
        approved=built.approved(),
        model=built.model_id,
        packer=built.packer(case, "F"),
        binder=built.binder(case, "F"),
        workspace=built.workspace_for(case),
        ceiling=paid.Ceiling(attempts_max=0, usd_max=Decimal(0), per_attempt_usd=per_attempt_usd()),
        allowance=0,
        release="probe",
    )
    memory = built.packers[(case["case_id"], "F")].memory
    manifest = (memory.manifest or {}) if memory is not None else {}
    required = [item["path"] for item in case["required_files"]]
    visible = bool(row["answer"]) and not paid.emitted_answer(row["stop_reason"], row["answer"], required)
    problems = [f"{name}: {value}" for name, value in (("guard refusal", row["guard_refusal"]), ("error", row["error"])) if value]
    if row["logical_requests"] or row["stop_reason"] != PROBE_STOP or not visible:
        problems.append(
            f"{row['logical_requests']} sends, stop {row['stop_reason']!r}, visible notice {visible}; expected 0, {PROBE_STOP!r}, True"
        )
    if manifest.get("outline"):
        problems.append("the pack carries an outline")
    return {
        "case_id": case["case_id"],
        "arm": "F",
        "stop_reason": row["stop_reason"],
        "sends": row["logical_requests"],
        "visible_notice": visible,
        "problems": problems,
        "passes": not problems,
    }


def run_gate(config: Mapping[str, Any], repository: Path, out: Path) -> dict[str, Any]:
    """G2 in one container lifecycle, zero paid, after a verified qualification: the snapshot indexed, one F row smoked, the budget pass on
    the rows' own session and its gates, the over-ceiling probe, then the rehearsal of every row in the plan's order."""
    if not config.get("authorization"):
        raise LaunchRefused("no recorded release for G2 (it provisions the index container)")
    if m2b._git(repository, "status", "--porcelain", "--untracked-files=no"):  # noqa: SLF001 - its report stamps HEAD as the tested source (CP2)
        raise LaunchRefused("G2 needs a clean checkout: its report records HEAD as the source it tested")
    m2b._no_provider_key()  # noqa: SLF001
    cases = _sealed(repository, CASES, SEALED_CASES_SHA256)
    if counts(cases, "g2") != G2_COUNTS:
        raise LaunchRefused(f"the schedule has {counts(cases, 'g2')}, not the frozen {G2_COUNTS}")
    probe_case = next(c for c in _sealed(repository, M2B_CASES, sc.SEALED_CASES_SHA256) if c["case_id"] == PROBE_CASE)
    want = candidate()
    qualification = verify_qualification(repository, config["qualification"], want)
    snapshot = trusted_snapshot()
    head = m2b._git(repository, "rev-parse", "HEAD")  # noqa: SLF001
    report: dict[str, Any] = {
        "schema": G2_SCHEMA,
        "contract": ev.M2C_CONTRACT,
        "head": f"git:{head}",
        "tree": "git:" + m2b._git(repository, "rev-parse", "HEAD^{tree}"),  # noqa: SLF001
        "label": config["label"],
        "cases_sha256": SEALED_CASES_SHA256,
        "qualification_sha256": config["qualification"]["sha256"],
        "pinned": {rel: m2b._file_sha(repository / rel) for rel in PINNED_FILES},
        **want,
        "tariff_id": paid.D3_TARIFF.id,  # noqa: SLF001
        "counts": list(G2_COUNTS),
        "trees": [],
        "passes": False,
    }
    if tested_source(repository, qualification["head"]):
        raise LaunchRefused("G2 must run on the source the qualification tested")
    built = composition(snapshot, secrets.token_hex(32))
    legacy, staged, estimate_request = ev.staged_routes()
    revisions = sorted({case["snapshot"] for case in [*cases, probe_case]})
    if len(revisions) != 1:
        raise LaunchRefused("the paid cases and the probe are not on one snapshot")
    g2_bounds = paid.Ceiling(
        attempts_max=G2_COUNTS[1] * MAX_ROUTE_ATTEMPTS,
        usd_max=per_attempt_usd() * G2_COUNTS[1] * MAX_ROUTE_ATTEMPTS,
        per_attempt_usd=per_attempt_usd(),
    )
    work = repository / config["work_dir"] / "gate"
    try:
        with (
            m2b.provisioned(config, repository, work, built) as (root, memory, settings, settings_file, embedder),
            m2b.loopback_gateway(built.snapshot, built.shared_secret) as (client, provider),
        ):
            m2b.open_sessions(
                revisions,
                repository=repository,
                work=work,
                root=root,
                memory=memory,
                settings=settings,
                settings_file=settings_file,
                embedder=embedder,
                composition=built,
                trees=report["trees"],
            )
            report["smoke"] = m2b.smoke(cases, built, revisions[0], gateway=client, provider=provider)
            if not report["smoke"]["passes"]:
                return report
            turn = built.sessions[revisions[0]].turn()
            rows = ev.m2c_budget_cases(
                cases,
                read=turn._read,
                retriever=turn._retriever,
                repo_map=turn.repo_map(),
                legacy=legacy,
                staged=staged,  # noqa: SLF001
                estimate_request=estimate_request,
            )
            report["budget"] = {
                "budget": {"U": legacy.ceiling, "C": staged.ceiling, "T": staged.target, "L": staged.legacy},
                "rows": rows,
                "budget_gates": ev.m2c_budget_gates(rows),
            }
            if not report["budget"]["budget_gates"]["passes"]:
                return report
            report["probe"] = probe(probe_case, built, gateway=client)
            built.packers.clear()
            if not report["probe"]["passes"]:
                return report
            rehearsal = m2b.rehearse(
                cases,
                built,
                gateway=client,
                provider=provider,
                u_equals_b=False,
                outline_available=False,
                budget_report=None,
                order=schedule("g2"),
                allowances=allowances(cases),
                ceiling=g2_bounds,
            )
            rehearsal["problems"].extend(rehearsal_problems(rehearsal, rows, report["trees"]))
            rehearsal["passes"] = not rehearsal["problems"]
            if rehearsal["sends"] != G2_COUNTS[1]:
                rehearsal["problems"].append(f"{rehearsal['sends']} sends, not {G2_COUNTS[1]}")
                rehearsal["passes"] = False
            report["rehearsal"] = rehearsal
            report["embedding"] = {"embedded": embedder.embedded, "reused": embedder.reused}
            passed = rehearsal["passes"]
        report["passes"] = passed
        return report
    except Exception as failure:
        report["failures"] = m2b.failures(failure)
        report["failed"] = report["failures"][0]
        raise
    finally:
        ev._write(report, out)  # noqa: SLF001


def _durable_claim(path: Path, record: Mapping[str, Any]) -> None:
    """The release's one-use record, created once (never overwritten) and synced before anything is provisioned."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(record, indent=1, sort_keys=True, ensure_ascii=True) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def run_paid(config: Mapping[str, Any], repository: Path, release: Mapping[str, Any], out: Path) -> dict[str, Any]:
    """Q under the operator's m2c-v1 release: the release verified, the qualification and G2 verified from their pinned bytes, the preflight
    with the sealed bounds, the release claimed once, then the sessions, a dry pass compared with G2's sealed rows, and the paid rows."""
    ledger = repository / config["release_ledger"]
    contract, gate, kind = verify_release(repository, release, out=out, ledger=ledger)
    m2b._no_provider_key()  # noqa: SLF001
    q_config = m2b.load_artifact(repository, gate["q_config"])
    if dict(config) != q_config:
        raise LaunchRefused("the run's configuration is not the sealed one the gate pins")
    settings = OptimusGatewaySettings.from_env(os.environ)  # the operator-started Gateway
    if (
        str(settings.gateway_url).rstrip("/") != str(release.get("gateway_url", "")).rstrip("/")
        or str(settings.gateway_url).rstrip("/") != q_config["gateway_url"]
    ):
        raise LaunchRefused("the Gateway is not the released one")
    cases = _sealed(repository, CASES, SEALED_CASES_SHA256)
    want = candidate()
    qualification = verify_qualification(repository, gate["qualification"], want)
    g2 = m2b.load_artifact(repository, gate["g2_report"])
    verify_g2(repository, g2, gate, qualification, want)
    ceiling = preflight(cases, gate=gate, snapshot=trusted_snapshot(), repository=repository, q_config=q_config, release=kind)
    sink = m2b._sink(Path(q_config["sink_dir"]), repository)  # noqa: SLF001
    out.parent.mkdir(parents=True, exist_ok=True)
    for destination in (sink, out.parent):
        m2b._writable(destination)  # noqa: SLF001
    _durable_claim(
        ledger / f"{release['release_id']}.json",
        {
            "release_id": release["release_id"],
            "release": kind,
            "head": release["head"],
            "contract_sha256": release["contract_sha256"],
            "output": release["output"],
        },
    )
    order = schedule(kind)
    wanted = [(case_id, arm) for case_id, arm, _ in order]
    sealed = {**g2["rehearsal"], "rows": [r for key in wanted for r in g2["rehearsal"]["rows"] if (r["case_id"], r["arm"]) == key]}
    built = composition(trusted_snapshot(), settings.optimus_api_key.get_secret_value())
    revisions = sorted({case["snapshot"] for case in cases})
    work = repository / q_config["work_dir"] / "paid"
    with m2b.provisioned(q_config, repository, work, built) as (root, memory, index_settings, settings_file, embedder):
        m2b.open_sessions(
            revisions,
            repository=repository,
            work=work,
            root=root,
            memory=memory,
            settings=index_settings,
            settings_file=settings_file,
            embedder=embedder,
            composition=built,
            trees=[],
        )
        with m2b.loopback_gateway(built.snapshot, built.shared_secret) as (client, provider):
            dry = m2b.rehearse(
                cases,
                built,
                gateway=client,
                provider=provider,
                u_equals_b=False,
                outline_available=False,
                budget_report=None,
                release="dry",
                order=order,
                allowances=allowances(cases),
                ceiling=paid.Ceiling(ceiling.attempts_max, ceiling.usd_max, ceiling.per_attempt_usd),
            )
        expected = m2b.compare(sealed, dry)
        built.packers.clear()
        evidence = m2b.Evidence(built, cases, expected=[row for row in dry["rows"] if row["sent"]])
        header = {
            "contract": ev.M2C_CONTRACT,
            "release_id": release["release_id"],
            "release_kind": kind,
            "head": f"git:{release['head']}",
            **want,
            "bounds": {
                "attempts_max": ceiling.attempts_max,
                "usd_max": str(ceiling.usd_max),
                "per_attempt_usd": str(ceiling.per_attempt_usd),
            },
        }
        return paid.run(
            cases,
            u_equals_b=False,
            outline_available=False,
            gateway=GatewayClient(settings=settings),
            approved=built.approved(),
            model=built.model_id,
            packer_for=built.packer,
            binder_for=built.binder,
            workspace_for=built.workspace_for,
            ceiling=ceiling,
            write=paid.write_json(out),
            write_answers=paid.write_json(sink / "answers.json"),
            release=release["release_id"],
            write_input=m2b.input_sink(sink),
            expected_inputs=expected,
            observe_context=evidence.observe,
            row_evidence=evidence,
            order=order,
            allowances=allowances(cases),
            schema=PAID_SCHEMA,
            header=header,
        )


def verify_cases(data: bytes) -> sc.VerifiedCases:
    """The scorer's view of the m2c-v1 cases: their sealed digest, the m2c schedule's allowances and operator holds on #673."""
    return sc.verify_cases(
        data, u_equals_b=False, outline_available=False, sealed=SEALED_CASES_SHA256, allowance=allowances, authority=ISSUE_COMMENT
    )
