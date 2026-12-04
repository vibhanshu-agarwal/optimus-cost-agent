"""The audit tests' schema-verdict memo never blinds them (#785)."""

from __future__ import annotations

import copy
import json
import subprocess
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from tests.unit.tools.plan1126_runtime_audit import audit_support
from tests.unit.tools.plan1126_runtime_audit.audit_support import SchemaVerdicts
from tools.plan1126_runtime_audit import measurement, source
from tools.plan1126_runtime_audit.source import GitCommitSource

_ROOT = Path(__file__).resolve().parents[4]
_SCHEMA = _ROOT / "tests" / "fixtures" / "plan1126_runtime_audit" / "audit-artifact.schema.json"


@pytest.fixture(autouse=True)
def _own_memo(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(audit_support, "_CLEAN", set())


def test_only_the_exact_clean_pair_is_remembered() -> None:
    schema, payload = {"items": {"type": "integer"}}, [1, 2]
    verdicts = SchemaVerdicts()
    for _ in range(2):
        assert list(verdicts(schema).iter_errors(payload)) == []
    assert verdicts.real_validations == 1 and len(verdicts.requests) == 2
    assert list(verdicts({"items": {"type": "string"}}).iter_errors(payload))
    for bad in ([1, "2"], [1, 2.5]):
        for _ in range(2):  # a failing pair is validated again every time
            before = verdicts.real_validations
            assert [error.message for error in verdicts(schema).iter_errors(bad)] == [
                error.message for error in Draft202012Validator(schema).iter_errors(bad)
            ]
            assert verdicts.real_validations == before + 1


@pytest.mark.parametrize("clean, different", [([[1]], [(1,)]), ({"1": 1}, {1: 1}), ([1], [True])])
def test_a_value_json_would_flatten_never_shares_a_clean_verdict(clean, different) -> None:
    verdicts = SchemaVerdicts()
    assert list(verdicts({}).iter_errors(clean)) == []
    list(verdicts({}).iter_errors(different))
    assert verdicts.real_validations == 2


def test_a_request_never_made_is_reported() -> None:
    with pytest.raises(AssertionError, match="never schema-validated"):
        SchemaVerdicts().assert_requested({}, {})


def test_the_real_sealed_artifact_validates_and_one_corrupted_row_does_not() -> None:
    schema = json.loads(_SCHEMA.read_text(encoding="utf-8"))
    sealed = json.loads((_ROOT / "reports" / "plan-11-26-acp-runtime-audit.json").read_text(encoding="utf-8"))
    verdicts = SchemaVerdicts()
    assert list(verdicts(schema).iter_errors(sealed)) == []
    corrupted = copy.deepcopy(sealed)
    [h9] = [record for record in corrupted["evidence_records"] if record["hypothesis_id"] == "H9"]
    h9["admission_observations"]["rows"][12345]["complete"] = "yes"
    assert list(verdicts(schema).iter_errors(corrupted))
    assert verdicts.real_validations == 2


def test_the_frozen_child_program_only_adds_the_freeze(monkeypatch: pytest.MonkeyPatch) -> None:
    plain = measurement._CHILD
    audit_support.freeze_heap_in_measurement_child(monkeypatch)
    assert measurement._CHILD.replace(audit_support._FREEZE_SCHEDULE, "") == plain
    compile(measurement._CHILD, "<measurement child>", "exec")


def test_the_loaded_host_bound_reaches_git_and_leaves_production_at_ten_seconds(monkeypatch: pytest.MonkeyPatch) -> None:
    assert GitCommitSource._GIT_TIMEOUT_SECONDS == 10.0
    bounds = []
    real_run = subprocess.run

    def recording(*args, **kwargs):
        bounds.append(kwargs["timeout"])
        return real_run(*args, **kwargs)

    monkeypatch.setattr(source.subprocess, "run", recording)
    audit_support.loaded_host_git_timeout(monkeypatch)
    GitCommitSource("HEAD", repository=_ROOT)
    assert bounds == [120.0]


def test_seeded_tool_failure_for_issue_785() -> None:
    raise AssertionError("seeded tool failure (issue 785)")
