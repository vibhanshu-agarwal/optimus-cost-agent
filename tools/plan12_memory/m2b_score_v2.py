"""Future paid-Q evaluator with predeclared whole-answer fact rules.

A comparison author must choose and independently review every complete accepted answer before the
contract is sealed. Unlisted wording keeps the historical conservative screen, including its known
lexical limitations; a screen PASS still requires support audit. The contract digest must come from a repository-visible pre-release record established independently
before answers exist. A caller must verify that custody and use a new release before evaluation; this
function cannot prove when the supplied digest was recorded or prevent an unauthorized replay. It
does not launch or authorize a paid call. Whole-answer declarations intentionally have low recall.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Final

from tools.plan12_memory import m2b_score as legacy

PASS = legacy.PASS
FAIL = legacy.FAIL
SCHEMA: Final = "plan12-memory.predeclared-scoring.v1"
SCORER_SHA256: Final = "hex:" + hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
LEGACY_SCORER_SHA256: Final = "hex:" + hashlib.sha256(Path(legacy.__file__).read_bytes()).hexdigest()


def _sha(data: bytes) -> str:
    return "hex:" + hashlib.sha256(data).hexdigest()


def check_fact(fact: Mapping[str, Any], text: str, loci: Mapping[str, Mapping[str, Any]] = {}) -> str:  # noqa: B006
    """Match an exact full selected answer, then retain all group, locus and forbidden-extra checks.

    Facts without the opt-in use the historical sentence-wide negation rule. Each approved answer
    is a pre-reviewed complete positive assertion; declaring it is not itself a support audit.
    """
    if "approved_answers" not in fact:
        return legacy.check_fact(fact, text, loci)
    answers = fact["approved_answers"]
    if (
        not isinstance(answers, list)
        or not answers
        or not all(isinstance(a, str) and a.strip() for a in answers)
        or len(set(answers)) != len(answers)
        or fact.get("negated")
        or "of" in fact
    ):
        return FAIL
    if text not in answers:
        # The historical screen does not recognize "cannot". For opt-in facts, deny
        # carrying sentences using it before falling back to the historical check.
        if any(
            re.search(r"\bcannot\b", sentence, re.I)
            and any(legacy.has_phrase(item, sentence) for group in fact["groups"] for item in group)
            for sentence in legacy.sentences(text)
        ):
            return FAIL
        return legacy.check_fact(fact, text, loci)
    if any(legacy.has_phrase(item, text) for item in fact.get("forbid", [])):
        return FAIL
    positive = dict(fact, negated=True)
    return PASS if any(legacy._fact_in(positive, unit, loci) for unit in legacy.paragraphs(text)) else FAIL  # noqa: SLF001


def _unique_ids(items: Any, key: str) -> None:
    if not isinstance(items, list):
        raise ValueError("invalid predeclared evidence list")
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get(key), str) or not item[key].strip() or item[key] in seen:
            raise ValueError("invalid or duplicate predeclared evidence id")
        seen.add(item[key])


def evaluate_row(
    *,
    contract_bytes: bytes,
    expected_contract_sha256: str,
    cases_bytes: bytes,
    case_id: str,
    arm: str,
    row: Mapping[str, Any],
    answer: str | None,
    delivered_input: str | None,
    read: legacy.Read,
    audit: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Evaluate one row under an independently pinned future contract and sealed case bytes.

    The expected contract digest must be obtained from the existing pre-release custody, never
    calculated from the submitted bytes at scoring time. Reuse the legacy producer/settlement,
    schedule, citation, forbidden-content and support-audit checks; bind both scorer identities.
    """
    if _sha(contract_bytes) != expected_contract_sha256:
        raise ValueError("future scoring contract is not the independently pinned bytes")
    contract = json.loads(contract_bytes)
    if not isinstance(contract, dict):
        raise ValueError("future scoring contract must be an object")
    if (
        contract.get("schema") != SCHEMA
        or contract.get("scorer_sha256") != SCORER_SHA256
        or contract.get("legacy_scorer_sha256") != LEGACY_SCORER_SHA256
        or contract.get("cases_sha256") != _sha(cases_bytes)
    ):
        raise ValueError("future scoring contract, scorer or cases mismatch")
    release = contract.get("release")
    issue = contract.get("operator_issue")
    if type(issue) is not int or issue <= 0:
        raise ValueError("future scoring contract requires an operator issue")
    authority = re.compile(rf"https://github\.com/vibhanshu-agarwal/optimus-cost-agent/issues/{issue}#issuecomment-\d+")
    schedule = contract.get("schedule")
    if not isinstance(release, str) or not release or not isinstance(schedule, list) or not schedule:
        raise ValueError("future scoring contract requires a release and schedule")
    allowances = {}
    for item in schedule:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("case_id"), str)
            or not item["case_id"]
            or not isinstance(item.get("arm"), str)
            or not item["arm"]
            or type(item.get("allowance")) is not int
            or item["allowance"] not in (0, 1)
        ):
            raise ValueError("invalid future schedule")
        key = (item["case_id"], item["arm"])
        if key in allowances:
            raise ValueError("duplicate future schedule row")
        allowances[key] = item["allowance"]
    try:
        raw_cases = json.loads(cases_bytes)["paid_q"]["cases"]
        _unique_ids(raw_cases, "case_id")
    except (KeyError, TypeError) as exc:
        raise ValueError("invalid predeclared cases") from exc
    cases = legacy.verify_cases(
        cases_bytes,
        u_equals_b=False,
        outline_available=False,
        sealed=contract["cases_sha256"],
        allowance=lambda _: allowances,
        authority=authority,
    )
    if any(name not in cases.by_id for name, _ in allowances):
        raise ValueError("future schedule names an unknown case")
    for declared_case in cases.by_id.values():
        try:
            checks = declared_case["checks"]
            if not isinstance(checks, dict) or not isinstance(checks.get("facts"), list):
                raise ValueError("invalid predeclared fact rule")
            _unique_ids(checks.get("loci", []), "locus_id")
            _unique_ids(checks.get("citations"), "requirement_id")
            loci = {locus["locus_id"]: locus for locus in checks.get("loci", [])}
            seen_fact_ids: set[str] = set()
            for fact in checks["facts"]:
                if not isinstance(fact, dict) or not isinstance(fact.get("fact_id"), str) or not fact["fact_id"].strip():
                    raise ValueError("invalid predeclared fact rule")
                if fact["fact_id"] in seen_fact_ids:
                    raise ValueError("duplicate predeclared fact id")
                seen_fact_ids.add(fact["fact_id"])
                if "approved_answers" not in fact:
                    continue
                answers = fact["approved_answers"]
                groups = fact["groups"]
                forbid = fact.get("forbid", [])
                if (
                    not isinstance(groups, list)
                    or not groups
                    or not all(
                        isinstance(group, list) and group and all(isinstance(item, str) and item.strip() for item in group)
                        for group in groups
                    )
                    or not isinstance(forbid, list)
                    or not all(isinstance(item, str) and item.strip() for item in forbid)
                ):
                    raise ValueError("invalid predeclared fact rule")
                if (
                    not isinstance(answers, list)
                    or not answers
                    or any(
                        not isinstance(answer, str) or legacy.select(answer) != answer or check_fact(fact, answer, loci) != PASS
                        for answer in answers
                    )
                ):
                    raise ValueError("invalid predeclared fact rule")
        except (KeyError, TypeError) as exc:
            raise ValueError("invalid predeclared fact rule") from exc
    case = cases.by_id.get(case_id)
    if case is None:
        raise ValueError("case absent from sealed cases")
    result = legacy.score_row(case, arm, row, answer, read, cases=cases, release=release, delivered_input=delivered_input)
    if result.get("kind") != "answer" or "screen" not in result:
        return result
    text = legacy.select(answer)
    assert text is not None and answer is not None and delivered_input is not None
    checks = legacy.score_answer(case, text, read)
    loci = {locus["locus_id"]: locus for locus in case["checks"].get("loci", [])}
    for rule in case["checks"]["facts"]:
        checks[f"fact:{rule['fact_id']}"] = check_fact(rule, text, loci)
    screen = legacy.verdict(checks)
    identity = legacy.audit_identity(
        case,
        arm,
        release=release,
        answer=answer,
        cases_sha256=cases.sha256,
        input_sha256=row["sent"][0]["input_sha256"],
        pack_sha256=row.get("pack_sha256"),
    )
    identity["scorer_sha256"] = SCORER_SHA256
    identity["legacy_scorer_sha256"] = LEGACY_SCORER_SHA256
    identity["contract_sha256"] = expected_contract_sha256
    final, status = legacy.answer_verdict(screen, audit, identity, legacy.material_claims(case), cases.authority)
    if final == PASS and not legacy._claims_quoted(audit, delivered_input):  # noqa: SLF001
        final, status = legacy.PENDING_AUDIT, "a supported claim quotes nothing the model received"
    return {
        "case_id": case_id,
        "arm": arm,
        "kind": "answer",
        "checks": checks,
        "screen": screen,
        "audit": status,
        "audit_identity": identity,
        "verdict": final,
    }
