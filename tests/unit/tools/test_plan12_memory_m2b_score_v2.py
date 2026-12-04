"""Opt-in scorer successor: no historical release or paid calls."""

import hashlib
import json

import pytest

from tools.plan12_memory import m2b_score_v2 as sc


def digest(data):
    return "hex:" + hashlib.sha256(data).hexdigest()


def fact(*groups, answers=None):
    result = {"fact_id": "F", "groups": [list(group) for group in groups], "negated": False}
    if answers is not None:
        result["approved_answers"] = answers
    return result


@pytest.mark.parametrize(
    "answer",
    [
        "Signatures get 25% of optional room, so their share is not a fixed fraction.",
        "Signatures get 25%: the 25% is a ceiling, not a fixed split.",
        "When required files do not fit, the pack is empty and the missing files exceed the budget.",
    ],
)
def test_predeclared_complete_answers_pass_but_undeclared_denials_fail(answer):
    groups = (["empty"], ["missing"], ["exceed"]) if "pack" in answer else (["signatures"], ["25%"])
    rule = fact(*groups, answers=[answer])
    assert sc.check_fact(rule, answer) == sc.PASS
    assert sc.legacy.check_fact(rule, answer) == sc.FAIL  # the original scorer loses all three patterns
    assert sc.check_fact(rule, answer + " The claim is not true.") == sc.FAIL
    assert sc.check_fact(rule, answer.replace("get 25%", "do not get 25%")) == (sc.PASS if "pack" in answer else sc.FAIL)


def test_unconfigured_fact_keeps_original_conservative_behavior():
    assert sc.check_fact(fact(["cache"], ["50"]), "The cache holds 50 entries, but expiry is not fixed.") == sc.FAIL
    assert sc.check_fact(fact(["cache"], ["50"]), "The cache does not hold 50 entries.") == sc.FAIL


@pytest.mark.parametrize("invalid", [[], "answer", [""], ["same", "same"], [1], None])
def test_invalid_predeclared_rules_fail_closed(invalid):
    rule = fact(["cache"], ["50"])
    rule["approved_answers"] = invalid
    assert sc.check_fact(rule, "The cache holds 50 entries.") == sc.FAIL


def test_opt_in_cannot_bypass_locus_or_forbid():
    answer = "`Cache` holds 50 entries, but expiry is not fixed."
    rule = {**fact(["cache"], ["50"], answers=[answer]), "locus": "L", "forbid": ["forbidden"]}
    loci = {"L": {"path": "src/a.py", "names": ["Cache"], "line": 1}}
    assert sc.check_fact(rule, answer, loci) == sc.PASS
    assert sc.check_fact(rule, answer, {"L": {**loci["L"], "names": ["Other"]}}) == sc.FAIL
    forbidden = answer + " forbidden"
    assert sc.check_fact({**rule, "approved_answers": [forbidden]}, forbidden, loci) == sc.FAIL


def _fixture():
    answer = "`Cache` gives signatures 25%; the cap is not a fixed split. When files do not fit, the pack is empty and missing files exceed budget."
    rules = [
        {**fact(["signatures"], ["25%"], answers=[answer]), "fact_id": "F1", "locus": "L"},
        {**fact(["empty"], ["missing"], ["exceed"], answers=[answer]), "fact_id": "F2", "locus": "L"},
    ]
    case = {
        "case_id": "Q1",
        "snapshot": "git:test",
        "checks": {"citations": [], "loci": [{"locus_id": "L", "path": "src/a.py", "names": ["Cache"], "line": 1}], "facts": rules},
    }
    cases = json.dumps({"paid_q": {"cases": [case]}}).encode()
    contract = {
        "schema": sc.SCHEMA,
        "operator_issue": 705,
        "scorer_sha256": sc.SCORER_SHA256,
        "legacy_scorer_sha256": sc.LEGACY_SCORER_SHA256,
        "cases_sha256": digest(cases),
        "release": "future-1",
        "schedule": [{"case_id": "Q1", "arm": "N", "allowance": 1}],
    }
    contract_bytes = json.dumps(contract).encode()
    delivered = "Request content"
    row = {
        "release": "future-1",
        "case_id": "Q1",
        "arm": "N",
        "expected_logical_requests": 1,
        "terminal": "settled",
        "answer_sha256": digest(answer.encode()),
        "sent": [{"finish_reason": "stop", "input_sha256": digest(delivered.encode())}],
    }
    return contract_bytes, cases, row, answer, delivered


def test_future_evaluation_reuses_settlement_checks_and_binds_all_identities():
    contract, cases, row, answer, delivered = _fixture()
    call = dict(
        contract_bytes=contract,
        expected_contract_sha256=digest(contract),
        cases_bytes=cases,
        case_id="Q1",
        arm="N",
        row=row,
        answer=answer,
        delivered_input=delivered,
        read=lambda _: None,
    )
    result = sc.evaluate_row(**call)
    assert result["screen"] == sc.PASS and result["verdict"] == "PENDING_AUDIT"
    assert result["checks"]["fact:F1"] == result["checks"]["fact:F2"] == sc.PASS
    assert result["audit_identity"]["scorer_sha256"] == sc.SCORER_SHA256
    assert result["audit_identity"]["legacy_scorer_sha256"] == sc.LEGACY_SCORER_SHA256
    assert result["audit_identity"]["cases_sha256"] == digest(cases)
    assert result["audit_identity"]["contract_sha256"] == digest(contract)
    assert sc.evaluate_row(**{**call, "row": {**row, "terminal": "failed"}})["verdict"] == "INCOMPLETE"
    assert sc.evaluate_row(**{**call, "delivered_input": "wrong"})["verdict"] == "INCOMPLETE"
    assert sc.evaluate_row(**{**call, "row": {**row, "release": "old"}})["verdict"] == "INCOMPLETE"
    with pytest.raises(ValueError):
        sc.evaluate_row(**{**call, "cases_bytes": cases + b" "})
    altered = json.loads(contract)
    altered["cases_sha256"] = digest(cases + b" ")
    with pytest.raises(ValueError):
        sc.evaluate_row(**{**call, "contract_bytes": json.dumps(altered).encode(), "cases_bytes": cases + b" "})


def test_undeclared_factual_denial_fails_even_if_producer_record_matches():
    contract, cases, row, answer, delivered = _fixture()
    denied = answer + " Signatures do not get 25%."
    row = {**row, "answer_sha256": digest(denied.encode())}
    result = sc.evaluate_row(
        contract_bytes=contract,
        expected_contract_sha256=digest(contract),
        cases_bytes=cases,
        case_id="Q1",
        arm="N",
        row=row,
        answer=denied,
        delivered_input=delivered,
        read=lambda _: None,
    )
    assert result["screen"] == sc.FAIL and result["verdict"] == sc.FAIL


def test_approved_answer_cannot_hide_forbidden_content_in_another_paragraph():
    answer = "Cache holds 50.\n\nThe forbidden detail appears elsewhere."
    rule = {**fact(["cache"], ["50"], answers=[answer]), "forbid": ["forbidden"]}
    assert sc.check_fact(rule, answer) == sc.FAIL


@pytest.mark.parametrize(
    "denial",
    [
        "Signatures do not get 25%.",
        "Signatures cannot get 25%.",
        "Signatures never get 25%.",
    ],
)
def test_undeclared_genuine_denials_fail(denial):
    approved = "Signatures get 25%, not a fixed split."
    assert sc.check_fact(fact(["signatures"], ["25%"], answers=[approved]), denial) == sc.FAIL


def test_unlisted_wording_keeps_conservative_legacy_score():
    rule = fact(["signatures"], ["25%"], answers=["Signatures get 25%, not a fixed split."])
    assert sc.check_fact(rule, "Signatures get 25%.") == sc.PASS
    assert sc.check_fact(rule, "Signatures do not get 25%.") == sc.FAIL
    assert sc.check_fact(rule, "Signatures get 25%, but not always.") == sc.FAIL


def test_unlisted_fallback_preserves_known_legacy_cross_sentence_limitation():
    rule = fact(["signatures"], ["25%"], answers=["Signatures get 25%, not a fixed split."])
    answer = "Signatures get 25%. The claim is not true."
    assert sc.check_fact(rule, answer) == sc.legacy.check_fact(rule, answer) == sc.PASS


def test_future_contract_rejects_malformed_rule_during_verification():
    contract, cases, row, answer, delivered = _fixture()
    altered_cases = json.loads(cases)
    altered_cases["paid_q"]["cases"][0]["checks"]["facts"][0]["approved_answers"] = []
    cases = json.dumps(altered_cases).encode()
    altered_contract = json.loads(contract)
    altered_contract["cases_sha256"] = digest(cases)
    contract = json.dumps(altered_contract).encode()
    with pytest.raises(ValueError, match="predeclared"):
        sc.evaluate_row(
            contract_bytes=contract,
            expected_contract_sha256=digest(contract),
            cases_bytes=cases,
            case_id="Q1",
            arm="N",
            row=row,
            answer=answer,
            delivered_input=delivered,
            read=lambda _: None,
        )


@pytest.mark.parametrize("bad_groups", [[], [[]], [[""]], [["  "]], [[1]]])
def test_future_contract_rejects_invalid_fact_groups(bad_groups):
    contract, cases, row, answer, delivered = _fixture()
    data = json.loads(cases)
    data["paid_q"]["cases"][0]["checks"]["facts"][0]["groups"] = bad_groups
    cases = json.dumps(data).encode()
    obj = json.loads(contract)
    obj["cases_sha256"] = digest(cases)
    contract = json.dumps(obj).encode()
    with pytest.raises(ValueError, match="predeclared"):
        sc.evaluate_row(
            contract_bytes=contract,
            expected_contract_sha256=digest(contract),
            cases_bytes=cases,
            case_id="Q1",
            arm="N",
            row=row,
            answer=answer,
            delivered_input=delivered,
            read=lambda _: None,
        )


@pytest.mark.parametrize("bad_forbid", ["text", [""], ["  "], [1]])
def test_future_contract_rejects_invalid_forbid(bad_forbid):
    contract, cases, row, answer, delivered = _fixture()
    data = json.loads(cases)
    data["paid_q"]["cases"][0]["checks"]["facts"][0]["forbid"] = bad_forbid
    cases = json.dumps(data).encode()
    obj = json.loads(contract)
    obj["cases_sha256"] = digest(cases)
    contract = json.dumps(obj).encode()
    with pytest.raises(ValueError, match="predeclared"):
        sc.evaluate_row(
            contract_bytes=contract,
            expected_contract_sha256=digest(contract),
            cases_bytes=cases,
            case_id="Q1",
            arm="N",
            row=row,
            answer=answer,
            delivered_input=delivered,
            read=lambda _: None,
        )


@pytest.mark.parametrize("suffix", [" ", "\n"])
def test_future_contract_rejects_unselectable_approved_text(suffix):
    contract, cases, row, answer, delivered = _fixture()
    data = json.loads(cases)
    data["paid_q"]["cases"][0]["checks"]["facts"][0]["approved_answers"] = [answer + suffix]
    cases = json.dumps(data).encode()
    obj = json.loads(contract)
    obj["cases_sha256"] = digest(cases)
    contract = json.dumps(obj).encode()
    with pytest.raises(ValueError, match="predeclared"):
        sc.evaluate_row(
            contract_bytes=contract,
            expected_contract_sha256=digest(contract),
            cases_bytes=cases,
            case_id="Q1",
            arm="N",
            row=row,
            answer=answer,
            delivered_input=delivered,
            read=lambda _: None,
        )


def test_hold_authority_is_the_issue_pinned_by_the_future_contract():
    contract, cases, row, answer, delivered = _fixture()
    denied = answer + " Signatures do not get 25%."
    row = {**row, "answer_sha256": digest(denied.encode())}
    args = dict(
        contract_bytes=contract,
        expected_contract_sha256=digest(contract),
        cases_bytes=cases,
        case_id="Q1",
        arm="N",
        row=row,
        answer=denied,
        delivered_input=delivered,
        read=lambda _: None,
    )
    result = sc.evaluate_row(**args)
    hold = {
        "reason": "suspected false screen failure",
        "by": "operator",
        "authority": "https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/705#issuecomment-123",
    }
    audit = {"identity": result["audit_identity"], "operator_hold": hold}
    assert sc.evaluate_row(**args, audit=audit)["verdict"] == "HELD"
    hold["authority"] = "https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/548#issuecomment-123"
    assert sc.evaluate_row(**args, audit=audit)["verdict"] == sc.FAIL


def test_future_schedule_must_not_name_an_unknown_case():
    contract, cases, row, answer, delivered = _fixture()
    obj = json.loads(contract)
    obj["schedule"].append({"case_id": "unknown", "arm": "N", "allowance": 1})
    contract = json.dumps(obj).encode()
    with pytest.raises(ValueError, match="schedule"):
        sc.evaluate_row(
            contract_bytes=contract,
            expected_contract_sha256=digest(contract),
            cases_bytes=cases,
            case_id="Q1",
            arm="N",
            row=row,
            answer=answer,
            delivered_input=delivered,
            read=lambda _: None,
        )


def test_future_contract_rejects_duplicate_fact_ids():
    contract, cases, row, answer, delivered = _fixture()
    data = json.loads(cases)
    facts = data["paid_q"]["cases"][0]["checks"]["facts"]
    facts[1]["fact_id"] = facts[0]["fact_id"]
    cases = json.dumps(data).encode()
    obj = json.loads(contract)
    obj["cases_sha256"] = digest(cases)
    contract = json.dumps(obj).encode()
    with pytest.raises(ValueError, match="predeclared"):
        sc.evaluate_row(
            contract_bytes=contract,
            expected_contract_sha256=digest(contract),
            cases_bytes=cases,
            case_id="Q1",
            arm="N",
            row=row,
            answer=answer,
            delivered_input=delivered,
            read=lambda _: None,
        )


def test_future_contract_rejects_non_object_checks():
    contract, cases, row, answer, delivered = _fixture()
    data = json.loads(cases)
    data["paid_q"]["cases"][0]["checks"] = []
    cases = json.dumps(data).encode()
    obj = json.loads(contract)
    obj["cases_sha256"] = digest(cases)
    contract = json.dumps(obj).encode()
    with pytest.raises(ValueError, match="predeclared"):
        sc.evaluate_row(
            contract_bytes=contract,
            expected_contract_sha256=digest(contract),
            cases_bytes=cases,
            case_id="Q1",
            arm="N",
            row=row,
            answer=answer,
            delivered_input=delivered,
            read=lambda _: None,
        )


@pytest.mark.parametrize("kind", ["case", "locus", "citation"])
def test_future_contract_rejects_duplicate_evidence_ids(kind):
    contract, cases, row, answer, delivered = _fixture()
    data = json.loads(cases)
    case = data["paid_q"]["cases"][0]
    if kind == "case":
        data["paid_q"]["cases"].append(case.copy())
    elif kind == "locus":
        case["checks"]["loci"].append(case["checks"]["loci"][0].copy())
    else:
        case["checks"]["citations"] = [{"requirement_id": "C", "any_of": ["path:src/a.py"]}] * 2
    cases = json.dumps(data).encode()
    obj = json.loads(contract)
    obj["cases_sha256"] = digest(cases)
    contract = json.dumps(obj).encode()
    with pytest.raises(ValueError):
        sc.evaluate_row(
            contract_bytes=contract,
            expected_contract_sha256=digest(contract),
            cases_bytes=cases,
            case_id="Q1",
            arm="N",
            row=row,
            answer=answer,
            delivered_input=delivered,
            read=lambda _: None,
        )
