"""Test-only helpers that keep the Plan 11.26 audit tests affordable (#785, #783). Production never imports this."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping
from typing import Any

import pytest
from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError

from tools.plan1126_runtime_audit import measurement
from tools.plan1126_runtime_audit.source import GitCommitSource

# SHA-256 over (schema content, payload content) of every pair the real validator found clean in this process.
_CLEAN: set[str] = set()


def _content(value: object) -> str | None:
    """Canonical JSON text, or None when JSON cannot carry the value exactly (a tuple, a non-string key, NaN)."""
    try:
        encoded = json.dumps(value, sort_keys=True, separators=(",", ":"))
    except (TypeError, ValueError):
        return None
    return encoded if json.loads(encoded) == value else None


def _verdict_key(schema: Mapping[str, Any], payload: object) -> str | None:
    schema_text, payload_text = _content(schema), _content(payload)
    if schema_text is None or payload_text is None:
        return None
    return hashlib.sha256(f"{schema_text}\0{payload_text}".encode()).hexdigest()


class SchemaVerdicts:
    """Stands in for `Draft202012Validator`. A verdict is a pure function of schema and payload content, so a pair
    already found clean is not validated again. Only clean verdicts are kept: every other pair, failing ones
    included, goes through the real validator. Each request is recorded, hit or miss."""

    def __init__(self) -> None:
        self.requests: list[str | None] = []
        self.real_validations = 0

    def __call__(self, schema: Mapping[str, Any]) -> _Validator:
        return _Validator(self, schema)

    def assert_requested(self, schema: Mapping[str, Any], payload: object) -> None:
        key = _verdict_key(schema, payload)
        assert key is not None and key in self.requests, "this payload was never schema-validated"


class _Validator:
    def __init__(self, verdicts: SchemaVerdicts, schema: Mapping[str, Any]) -> None:
        self._verdicts, self._schema = verdicts, schema

    def iter_errors(self, payload: object) -> Iterable[ValidationError]:
        key = _verdict_key(self._schema, payload)
        self._verdicts.requests.append(key)
        if key in _CLEAN:
            return iter(())
        self._verdicts.real_validations += 1
        errors = list(Draft202012Validator(self._schema).iter_errors(payload))
        if key is not None and not errors:
            _CLEAN.add(key)
        return iter(errors)


def cli_schema_verdicts(monkeypatch: pytest.MonkeyPatch) -> SchemaVerdicts:
    """Memoise the in-process CLI's schema verdicts for one test. Fresh-process CLI tests never use this."""
    from tools import run_plan1126_runtime_audit as cli

    verdicts = SchemaVerdicts()
    monkeypatch.setattr(cli, "Draft202012Validator", verdicts)
    return verdicts


def loaded_host_git_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    """#783: a saturated host can exceed the production 10 s bound; a hung git is still bounded."""
    monkeypatch.setattr(GitCommitSource, "_GIT_TIMEOUT_SECONDS", 120.0)


# `gc.get_objects()`, the pending-task scan, skips frozen objects, so each scan visits only what the schedule created.
# A task pending before the schedule is in its baseline and never reported, so freezing hides no leak.
_FREEZE_SCHEDULE = """
import gc
from tools.plan1126_runtime_audit import shutdown
_schedule = shutdown._run_schedule
def _frozen_schedule(*args):
    gc.freeze()
    try:
        return _schedule(*args)
    finally:
        gc.unfreeze()
shutdown._run_schedule = _frozen_schedule
"""
_CHILD_IMPORT = "from tools.plan1126_runtime_audit.measurement import run_child_measurement\n"


def freeze_heap_in_measurement_child(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run the H5 schedule of a fresh measurement child over a frozen heap. A parent fixture cannot reach the child."""
    assert measurement._CHILD.count(_CHILD_IMPORT) == 1
    monkeypatch.setattr(measurement, "_CHILD", measurement._CHILD.replace(_CHILD_IMPORT, _CHILD_IMPORT + _FREEZE_SCHEDULE))
