"""Plan 12.15 Task 3: the m2c-v1 launcher (G2 and Q) without a container or a provider: its schedule and bounds, the release, the
qualification and G2 it must follow, the one-use claim and the scorer's identity."""

from __future__ import annotations

import hashlib
import json
import subprocess
from decimal import Decimal
from pathlib import Path

import pytest

from tools.plan12_memory import m2b_evaluate as ev
from tools.plan12_memory import m2b_launch as m2b
from tools.plan12_memory import m2b_paid as paid
from tools.plan12_memory import m2b_score as sc
from tools.plan12_memory import m2c_launch as m2c

ROOT = Path(__file__).resolve().parents[3]
CASES = json.loads((ROOT / m2c.CASES).read_text(encoding="utf-8"))["paid_q"]["cases"]
Q_CONFIG = json.loads((ROOT / "reports/plan12-memory-m2c/q-config.json").read_text(encoding="utf-8"))
FABLE = "https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/673#issuecomment-1"
CODEX = "https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/673#issuecomment-2"


# --- schedule and bounds ---------------------------------------------------------------------------------------------------------


def test_the_sealed_cases_are_the_contracts_bytes():
    assert m2b._bytes_sha((ROOT / m2c.CASES).read_bytes()) == m2c.SEALED_CASES_SHA256  # noqa: SLF001


def test_the_schedules_are_the_plans_orders_and_counts():
    assert [(c, a) for c, a, _ in m2c.schedule("g2")] == [(c, a) for c in ("QB1", "QB2", "QB3", "QB4") for a in m2c.G2_ORDERS[c]]
    assert m2c.counts(CASES, "g2") == m2c.G2_COUNTS == (12, 8, 4)
    assert [(c, a) for c, a, _ in m2c.schedule("base")] == [
        ("QB1", "N"),
        ("QB1", "U"),
        ("QB1", "F"),
        ("QB2", "F"),
        ("QB2", "U"),
        ("QB2", "N"),
    ]
    assert [(c, a) for c, a, _ in m2c.schedule("optional")] == [("QB3", "F"), ("QB4", "F")]
    assert (m2c.counts(CASES, "base"), m2c.counts(CASES, "optional")) == ((6, 6, 0), (2, 2, 0))
    allowed = m2c.allowances(CASES)
    assert [allowed[("QB3", arm)] for arm in m2c.ARMS] == [0, 0, 1] and all(allowed[(c, a)] == 1 for c in ("QB1", "QB2") for a in m2c.ARMS)


def test_the_per_attempt_bound_is_recomputed_from_the_tariff_and_caps():
    assert m2c.per_attempt_usd() == Decimal("0.04608")  # 65,536 x 0.50 x 1.25 + 2,048 x 2.50, per million
    dearer = paid.Tariff("x", Decimal("1.00"), Decimal("2.50"))
    assert m2c.per_attempt_usd(dearer) == Decimal("0.08704")


@pytest.mark.parametrize("release, attempts, usd", [("base", 12, "0.55296"), ("optional", 4, "0.18432")])
def test_the_sealed_bounds_hold_and_reserve_exactly_the_release(release, attempts, usd):
    ceiling = m2c.bounds(CASES, Q_CONFIG, release)
    assert (ceiling.attempts_max, ceiling.usd_max) == (attempts, Decimal(usd))
    for _ in range(attempts // 2):  # each send reserves and settles two worst-case attempts
        ceiling.reserve()
        ceiling.settle([{"cost_usd": str(ceiling.per_attempt_usd)}, {"cost_usd": str(ceiling.per_attempt_usd)}])
    with pytest.raises(paid.CapRefused):  # the attempt and dollar limits stop the next send
        ceiling.reserve()


@pytest.mark.parametrize(
    "change, match",
    [
        (lambda s: {**s, "sends": 7}, "sends"),
        (lambda s: {**s, "attempts_max": 14}, "attempts"),
        (lambda s: {**s, "usd_max": "0.60"}, "USD bounds"),
        (lambda s: {**s, "per_attempt_usd": "0.04"}, "USD bounds"),
    ],
)
def test_bounds_that_are_not_the_schedules_are_refused(change, match):
    config = json.loads(json.dumps(Q_CONFIG))
    config["releases"]["base"] = change(config["releases"]["base"])
    with pytest.raises(m2c.LaunchRefused, match=match):
        m2c.bounds(CASES, config, "base")


def test_a_dearer_tariff_over_the_cap_and_another_attempt_bound_are_refused(monkeypatch):
    monkeypatch.setattr(paid, "D3_TARIFF", paid.Tariff("x", Decimal("1.00"), Decimal("2.50")))
    monkeypatch.setattr(m2c.paid, "D3_TARIFF", paid.D3_TARIFF)
    config = json.loads(json.dumps(Q_CONFIG))
    config["releases"]["base"].update(per_attempt_usd="0.08704", usd_max="1.04448")
    with pytest.raises(m2c.LaunchRefused, match="exceeds the approved maximum"):
        m2c.bounds(CASES, config, "base")
    monkeypatch.setattr(m2c, "MAX_ROUTE_ATTEMPTS", 3)
    with pytest.raises(m2c.LaunchRefused, match="physical attempts"):
        m2c.bounds(CASES, Q_CONFIG, "base")


# --- the tested source -----------------------------------------------------------------------------------------------------------


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout.strip()


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "reports").mkdir()
    (repo / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.invalid")
    _git(repo, "config", "user.name", "t")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "a")
    return repo


def _commit(repo: Path, rel: str, text: str) -> str:
    (repo / rel).parent.mkdir(parents=True, exist_ok=True)
    (repo / rel).write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", rel)
    return "git:" + _git(repo, "rev-parse", "HEAD")


def test_a_report_binds_while_only_records_change_and_not_after_a_source_change(tmp_path):
    repo = _repo(tmp_path)
    tested = "git:" + _git(repo, "rev-parse", "HEAD")
    _commit(repo, "reports/q.json", "{}\n")
    assert m2c.tested_source(repo, tested) is None
    _commit(repo, "src/a.py", "x = 2\n")
    assert m2c.tested_source(repo, tested) == "the product or harness changed since the tested commit"
    assert m2c.tested_source(repo, "git:" + "0" * 40) == "the tested commit is not in this checkout's history"
    assert m2c.tested_source(repo, "abc") == "the report names no tested commit"


# --- the release -----------------------------------------------------------------------------------------------------------------


def _released(tmp_path: Path, monkeypatch, **changes):
    repo = _repo(tmp_path)
    contract = {
        "q_launch": {"qualification": {"sha256": "hex:q"}, "g2_report": {"sha256": "hex:g"}, "q_config": {"path": "q", "sha256": "hex:c"}}
    }
    _commit(repo, m2c.CONTRACT, json.dumps(contract))
    monkeypatch.setattr(m2c, "candidate", lambda snapshot=None: {"registry_hash": "hex:r", "input_target_usd": "0.012288"})
    release = {
        "schema": m2c.RELEASE_SCHEMA,
        "head": _git(repo, "rev-parse", "HEAD"),
        "contract_sha256": m2b._bytes_sha((repo / m2c.CONTRACT).read_bytes()),  # noqa: SLF001
        "reviews": {"fable": FABLE, "codex": CODEX},
        "release": "base",
        "qualification_sha256": "hex:q",
        "g2_report_sha256": "hex:g",
        "candidate": {"registry_hash": "hex:r", "input_target_usd": "0.012288"},
        "tariff": m2b.tariff_record(),
        "release_id": "q-base-0001",
        "output": "reports/plan12-memory-m2c/paid-attempts.json",
        **changes,
    }
    return repo, release


def test_a_complete_release_verifies(tmp_path, monkeypatch):
    repo, release = _released(tmp_path, monkeypatch)
    _contract, gate, kind = m2c.verify_release(repo, release, out=repo / release["output"], ledger=repo / "reports/releases")
    assert kind == "base" and gate["g2_report"]["sha256"] == "hex:g"


@pytest.mark.parametrize(
    "changes, match",
    [
        ({"schema": "plan12-memory-m2b.release.v1"}, "older contract"),
        ({"head": "0" * 40}, "released head"),
        ({"contract_sha256": "hex:0"}, "contract is not"),
        ({"reviews": {"fable": FABLE.replace("673", "548"), "codex": CODEX}}, "review comments"),
        ({"reviews": {"fable": FABLE, "codex": FABLE}}, "review comments"),
        ({"release": "everything"}, "release kind"),
        ({"g2_report_sha256": "hex:other"}, "another g2_report"),
        ({"candidate": {"registry_hash": "hex:old", "input_target_usd": None}}, "candidate or tariff"),
        ({"release_id": "x"}, "one-use id"),
        ({"output": "reports/other.json"}, "fresh file"),
    ],
)
def test_each_release_defect_is_refused(tmp_path, monkeypatch, changes, match):
    repo, release = _released(tmp_path, monkeypatch, **changes)
    with pytest.raises(m2c.LaunchRefused, match=match):
        m2c.verify_release(repo, release, out=repo / "reports/plan12-memory-m2c/paid-attempts.json", ledger=repo / "reports/releases")


def test_a_used_release_id_an_existing_output_and_a_dirty_checkout_are_refused(tmp_path, monkeypatch):
    repo, release = _released(tmp_path, monkeypatch)
    out, ledger = repo / release["output"], repo / "reports/releases"
    m2c._durable_claim(ledger / "q-base-0001.json", {"release_id": "q-base-0001"})  # noqa: SLF001
    with pytest.raises(m2c.LaunchRefused, match="already used"):
        m2c.verify_release(repo, release, out=out, ledger=ledger)
    with pytest.raises(FileExistsError):  # a claim is created once and never overwritten
        m2c._durable_claim(ledger / "q-base-0001.json", {})  # noqa: SLF001
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("{}", encoding="utf-8")
    with pytest.raises(m2c.LaunchRefused, match="fresh file"):
        m2c.verify_release(repo, {**release, "release_id": "q-base-0002"}, out=out, ledger=ledger)
    (repo / "src" / "a.py").write_text("dirty\n", encoding="utf-8")
    with pytest.raises(m2c.LaunchRefused, match="uncommitted"):
        m2c.verify_release(repo, release, out=out, ledger=ledger)


def test_the_paid_run_claims_its_release_before_provisioning_and_never_twice(tmp_path, monkeypatch):
    repo, release = _released(tmp_path, monkeypatch)
    config = {**Q_CONFIG, "release_ledger": "reports/releases", "sink_dir": str(tmp_path / "sink")}
    for name, value in (("OPTIMUS_GATEWAY_URL", config["gateway_url"]), ("OPTIMUS_API_KEY", "k")):
        monkeypatch.setenv(name, value)
    for name in m2b.PROVIDER_KEY_NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(
        m2b, "load_artifact", lambda repository, spec: config if spec.get("path") == "q" else {"rehearsal": {"passes": True, "rows": []}}
    )
    monkeypatch.setattr(m2c, "_sealed", lambda *a: CASES)
    monkeypatch.setattr(m2c, "verify_qualification", lambda *a: {})
    monkeypatch.setattr(m2c, "verify_g2", lambda *a: None)
    monkeypatch.setattr(m2c, "preflight", lambda *a, **k: m2c.bounds(CASES, Q_CONFIG, "base"))
    monkeypatch.setattr(m2c, "composition", lambda *a: None)
    claim = repo / "reports/releases/q-base-0001.json"
    claimed = []

    def provisioned(*a, **k):
        claimed.append(claim.exists())
        raise RuntimeError("stop before indexing")

    monkeypatch.setattr(m2b, "provisioned", provisioned)

    def run():
        return m2c.run_paid(config, repo, {**release, "gateway_url": config["gateway_url"]}, repo / release["output"])

    with pytest.raises(RuntimeError):
        run()
    assert claimed == [True], "the release was claimed before anything was provisioned"
    with pytest.raises(m2c.LaunchRefused, match="already used"):
        run()
    assert claimed == [True], "a used release provisions nothing"
    with pytest.raises(m2c.LaunchRefused, match="not the released one"):
        m2c.run_paid(
            config, repo, {**release, "release_id": "q-base-0002", "gateway_url": "http://127.0.0.1:9999"}, repo / release["output"]
        )


# --- the qualification and G2 it follows -----------------------------------------------------------------------------------------


def _qualification(repo: Path, monkeypatch, **changes) -> tuple[dict, dict]:
    from tests.unit.tools.test_plan12_memory_m2c_qualification import CONTROLS, WB_OK, _identities, _record, _sets

    record = {**_record(), "schema": ev.M2C_CASES_SCHEMA}
    data = json.dumps(record).encode()
    (repo / m2c.CASES).parent.mkdir(parents=True, exist_ok=True)
    (repo / m2c.CASES).write_bytes(data)
    monkeypatch.setattr(m2c, "SEALED_CASES_SHA256", m2b._bytes_sha(data))  # noqa: SLF001
    monkeypatch.setattr(m2c, "_identities", lambda repository, cases_record: _identities())
    monkeypatch.setattr(m2c, "_controls", lambda repository, cases_record: dict(CONTROLS))
    head = "git:" + _git(repo, "rev-parse", "HEAD")
    sets = _sets()
    order = list(ev.M2C_SETS)
    report = {
        "schema": ev.M2C_QUALIFICATION_SCHEMA,
        "contract": "m2c-v1",
        "cases_sha256": m2c.SEALED_CASES_SHA256,
        "registry_hash": "hex:r",
        "input_target_usd": "0.012288",
        "head": head,
        "tree": "git:" + _git(repo, "rev-parse", "HEAD^{tree}"),
        "fresh_opened": True,
        "sets": sets,
        "set_order": order,
        "wrong_branch_control": WB_OK,
        "gates": ev.m2c_gates(sets, record, _identities(), WB_OK, order=order, controls=CONTROLS),
    }
    report.update(changes)
    ev._write(report, repo / "reports/q.json")  # noqa: SLF001 -- the production writer, which sorts the sets' keys (Codex, #673)
    (repo / "reports/opening.json").write_text(json.dumps({"head": head, "cases_sha256": m2c.SEALED_CASES_SHA256}), encoding="utf-8")
    spec = {"path": "reports/q.json", "sha256": m2b._file_sha(repo / "reports/q.json"), "opening": "reports/opening.json"}  # noqa: SLF001
    return spec, {"registry_hash": "hex:r", "input_target_usd": "0.012288"}


def test_a_passing_qualification_verifies_from_its_bytes(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    spec, want = _qualification(repo, monkeypatch)
    assert m2c.verify_qualification(repo, spec, want)["fresh_opened"]


@pytest.mark.parametrize(
    "changes, match",
    [
        ({"schema": "plan12-memory-m2b.qualification.v1"}, "not an m2c-v1"),
        ({"cases_sha256": "hex:0"}, "other cases"),
        ({"input_target_usd": "0.008192"}, "another candidate"),
        ({"fresh_opened": False}, "opening"),
        ({"head": "git:" + "0" * 40}, "not in this checkout's history"),
        ({"gates": {"checks": {}, "passes": True}}, "recomputed"),
        ({"tree": "git:" + "1" * 40}, "recorded tree"),
    ],
)
def test_a_stale_substituted_or_inconsistent_qualification_is_refused(tmp_path, monkeypatch, changes, match):
    repo = _repo(tmp_path)
    spec, want = _qualification(repo, monkeypatch, **changes)
    with pytest.raises(m2c.LaunchRefused, match=match):
        m2c.verify_qualification(repo, spec, want)


def test_a_partial_or_failing_set_and_malformed_or_swapped_bytes_are_refused(tmp_path, monkeypatch):
    from tests.unit.tools.test_plan12_memory_m2c_qualification import _row, _sets

    repo = _repo(tmp_path)
    partial = _sets()
    partial["fresh"]["partial"] = True
    spec, want = _qualification(repo, monkeypatch, sets=partial)
    with pytest.raises(m2c.LaunchRefused, match="recomputed"):
        m2c.verify_qualification(repo, spec, want)
    failing = _sets(replay_fresh=[_row("probe", "F1", ["R1"], f=[])])
    spec, want = _qualification(repo, monkeypatch, sets=failing)
    with pytest.raises(m2c.LaunchRefused, match="recomputed"):
        m2c.verify_qualification(repo, spec, want)
    spec, want = _qualification(repo, monkeypatch, sets={"fresh": {"rows": [{"role": "probe"}]}})
    with pytest.raises(m2c.LaunchRefused, match="malformed"):
        m2c.verify_qualification(repo, spec, want)
    spec, want = _qualification(repo, monkeypatch)
    (repo / "reports/q.json").write_text("{}", encoding="utf-8")
    with pytest.raises(m2c.LaunchRefused, match="not the gate's bytes"):
        m2c.verify_qualification(repo, spec, want)


def _g2(repo: Path, **changes) -> tuple[dict, dict]:
    pinned = {rel: f"hex:{i}" for i, rel in enumerate(m2c.PINNED_FILES)}
    g2 = {
        "schema": m2c.G2_SCHEMA,
        "passes": True,
        "pinned": pinned,
        "cases_sha256": m2c.SEALED_CASES_SHA256,
        "counts": list(m2c.G2_COUNTS),
        "registry_hash": "hex:r",
        "input_target_usd": "0.012288",
        "head": "git:" + _git(repo, "rev-parse", "HEAD"),
        "rehearsal": {"passes": True},
        "budget": {"budget_gates": {"passes": True}},
        "probe": {"passes": True},
        **changes,
    }
    return g2, {"digests": pinned}


def test_g2_binds_the_qualifications_source_candidate_and_cases(tmp_path):
    repo = _repo(tmp_path)
    want = {"registry_hash": "hex:r", "input_target_usd": "0.012288"}
    qualification = {"head": "git:" + _git(repo, "rev-parse", "HEAD")}
    g2, gate = _g2(repo)
    m2c.verify_g2(repo, g2, gate, qualification, want)
    for change, match in (
        ({"passes": False}, "passing"),
        ({"counts": [36, 25, 11]}, "another schedule"),
        ({"registry_hash": "hex:old"}, "another candidate"),
        ({"probe": {"passes": False}}, "over-ceiling probe"),
        ({"pinned": {}}, "ran another"),
    ):
        bad, gate = _g2(repo, **change)
        with pytest.raises(m2c.LaunchRefused, match=match):
            m2c.verify_g2(repo, bad, gate, qualification, want)
    later = _commit(repo, "src/a.py", "x = 3\n")
    moved, gate = _g2(repo, head=later)
    with pytest.raises(m2c.LaunchRefused, match="other source than the qualification|changed since"):
        m2c.verify_g2(repo, moved, gate, qualification, want)


def test_the_preflight_refuses_another_file_registry_or_tariff(tmp_path, monkeypatch):
    from optimus_model_policy.binding import trusted_snapshot

    digests = {rel: m2b._file_sha(ROOT / rel) for rel in m2c.PINNED_FILES}  # noqa: SLF001
    gate = {
        "g2_counts": list(m2c.G2_COUNTS),
        "digests": digests,
        "registry_hash": m2b._registry(trusted_snapshot()),
        "tariff": m2b.tariff_record(),
    }  # noqa: SLF001
    assert (
        m2c.preflight(CASES, gate=gate, snapshot=trusted_snapshot(), repository=ROOT, q_config=Q_CONFIG, release="base").attempts_max == 12
    )
    for change, match in (
        ({"digests": {**digests, m2c.CASES: "hex:0"}}, "is not the gate's"),
        ({"registry_hash": "hex:0"}, "registry"),
        ({"tariff": {}}, "tariff"),
        ({"g2_counts": [36, 25, 11]}, "counts"),
    ):
        with pytest.raises(m2c.LaunchRefused, match=match):
            m2c.preflight(CASES, gate={**gate, **change}, snapshot=trusted_snapshot(), repository=ROOT, q_config=Q_CONFIG, release="base")


# --- G2's own checks -------------------------------------------------------------------------------------------------------------


def _rehearsal_row(case_id, arm, *, sent=True, pack="hex:p", terminal="settled", prefix=500):
    return {
        "case_id": case_id,
        "arm": arm,
        "sent": sent,
        "pack_sha256": pack if arm != "N" else None,
        "terminal": terminal,
        "cache_prefix_chars": prefix if sent else None,
    }


def _budget_row(case_id, *, u_complete=True, f_complete=True):
    return {
        "case_id": case_id,
        "arms": {
            "BU": {"complete": u_complete, "pack_sha256": f"hex:{case_id}-u"},
            "F": {"complete": f_complete, "pack_sha256": f"hex:{case_id}-f"},
        },
    }


def _good():
    rows, budget = [], []
    for case_id in m2c.G2_ORDERS:
        over = case_id in {"QB3", "QB4"}
        budget.append(_budget_row(case_id, u_complete=not over))
        for arm in m2c.G2_ORDERS[case_id]:
            refused = over and arm in {"N", "U"}
            rows.append(
                _rehearsal_row(
                    case_id,
                    arm,
                    sent=not refused,
                    pack=f"hex:{case_id}-{arm.lower()}",
                    terminal="expected_zero_call" if refused else "settled",
                )
            )
    return {"rows": rows}, budget, [{"revision": "git:s", "map_chars": 400}]


def test_g2_checks_the_budget_packs_the_overflow_refusals_and_the_primed_map():
    rehearsal, budget, trees = _good()
    assert m2c.rehearsal_problems(rehearsal, budget, trees) == []
    wrong = json.loads(json.dumps(rehearsal))
    wrong["rows"][2]["pack_sha256"] = "hex:other"  # QB1/F
    assert m2c.rehearsal_problems(wrong, budget, trees) == ["QB1/F: the pack is not the budget pass's"]
    sent_u = json.loads(json.dumps(rehearsal))
    sent_u["rows"][6].update(sent=True, terminal="settled", cache_prefix_chars=500)  # QB3/U sent though U cannot hold the whole file
    assert "QB3/U: the budget pass measured no complete pack, but the row is settled" in m2c.rehearsal_problems(sent_u, budget, trees)
    cold = json.loads(json.dumps(rehearsal))
    cold["rows"][1]["cache_prefix_chars"] = 300  # QB1/U went out on a prefix without the primed map
    assert m2c.rehearsal_problems(cold, budget, trees) == ["QB1/U: its cached prefix does not carry the primed map"]


# --- scoring identity ------------------------------------------------------------------------------------------------------------


def test_the_scorer_reads_the_m2c_cases_their_allowances_and_holds_on_673():
    cases = m2c.verify_cases((ROOT / m2c.CASES).read_bytes())
    assert cases.sha256 == m2c.SEALED_CASES_SHA256 and cases.allowance[("QB3", "U")] == 0 and cases.allowance[("QB1", "U")] == 1
    with pytest.raises(ValueError, match="sealed cases"):
        m2c.verify_cases((ROOT / m2b.CASES).read_bytes())
    case = cases.by_id["QB1"]
    identity = sc.audit_identity(case, "F", release="q-base-0001", answer="a", cases_sha256=cases.sha256)
    hold = {"identity": identity, "operator_hold": {"reason": "suspected false fail", "by": "operator", "authority": FABLE}}
    assert sc.answer_verdict(sc.FAIL, hold, identity, sc.material_claims(case), cases.authority)[0] == sc.HELD
    m2b_hold = {**hold, "operator_hold": {**hold["operator_hold"], "authority": FABLE.replace("673", "548")}}
    assert sc.answer_verdict(sc.FAIL, m2b_hold, identity, sc.material_claims(case), cases.authority)[0] == sc.FAIL
    other = sc.audit_identity(case, "F", release="q-base-0002", answer="a", cases_sha256=cases.sha256)
    assert sc.answer_verdict(sc.PASS, {"identity": other}, identity, sc.material_claims(case), cases.authority) == (
        sc.PENDING_AUDIT,
        "mismatched",
    )


# --- dispatch --------------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("phase", ["gate", "paid"])
def test_an_m2c_config_runs_the_m2c_launcher_and_a_refusal_raises(tmp_path, monkeypatch, phase):
    (tmp_path / "config.json").write_text(json.dumps({"contract": "m2c-v1"}), encoding="utf-8")
    (tmp_path / "release.json").write_text("{}", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(m2b, "run_gate", lambda *a: pytest.fail("the M2b gate ran an m2c config"))
    monkeypatch.setattr(m2b, "run_paid", lambda *a: pytest.fail("the M2b launcher ran an m2c config"))

    def refuse(*a):
        raise m2c.LaunchRefused("refused")

    monkeypatch.setattr(m2c, "run_gate", refuse)
    monkeypatch.setattr(m2c, "run_paid", refuse)
    with pytest.raises(m2c.LaunchRefused):
        m2b.main(["--phase", phase, "--config", "config.json", "--output", "out.json", "--release", "release.json"])


def test_g2_refuses_without_its_release_before_anything_starts(tmp_path, monkeypatch):
    monkeypatch.setattr(m2b, "provisioned", lambda *a, **k: pytest.fail("provisioned without a release"))
    with pytest.raises(m2c.LaunchRefused, match="no recorded release"):
        m2c.run_gate({"authorization": ""}, ROOT, tmp_path / "g2.json")


def test_g2_refuses_an_unclean_tree_before_anything_starts(tmp_path, monkeypatch):
    """Plan 12.15 CP2 (Fable 5.2, should-fix 2): G2's report stamps HEAD as the tested source, so uncommitted changes refuse it first."""
    real = m2b._git  # noqa: SLF001
    monkeypatch.setattr(
        m2b, "_git", lambda repository, *args: " M src/optimus/a.py" if args[:1] == ("status",) else real(repository, *args)
    )
    monkeypatch.setattr(m2b, "provisioned", lambda *a, **k: pytest.fail("provisioned from an unclean tree"))
    with pytest.raises(m2c.LaunchRefused, match="clean checkout"):
        m2c.run_gate({"authorization": "operator, test"}, ROOT, tmp_path / "g2.json")


def test_the_digests_this_module_pins_exist():
    assert all((ROOT / rel).is_file() for rel in m2c.PINNED_FILES)
    assert hashlib.sha256((ROOT / m2c.CASES).read_bytes()).hexdigest() == m2c.SEALED_CASES_SHA256.removeprefix("hex:")
