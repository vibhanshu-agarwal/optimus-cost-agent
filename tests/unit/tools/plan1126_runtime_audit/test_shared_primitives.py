"""Equivalence and policy controls for the shared Plan 11.26 audit primitives."""

from __future__ import annotations

import ast
import hashlib
from types import SimpleNamespace

import pytest

from tools import run_plan1126_runtime_audit as audit_cli
from tools.plan1126_runtime_audit import (
    cancellation,
    delivery_characterization,
    inventory,
    model,
    provenance,
    queue_policy,
    semantic_errors,
    session_lease,
    shutdown,
    telemetry,
)


def test_audit_digest_policies_preserve_exact_bytes_and_rejection() -> None:
    class Unsupported:
        def __str__(self) -> str:
            return "café"

    strict_byte_digest = hashlib.sha256(rb'{"a":"caf\u00e9","z":[1,2]}').hexdigest()
    strict_callers = (
        semantic_errors._digest,
        session_lease._digest,
        cancellation._canonical_digest,
        delivery_characterization._canonical_digest,
        shutdown._canonical_digest,
    )
    for digest in strict_callers:
        assert digest({"z": [1, 2], "a": "café"}) == strict_byte_digest
        assert digest({"a": "café", "z": [1, 2]}) == strict_byte_digest
        with pytest.raises(TypeError, match="not JSON serializable"):
            digest({"a": Unsupported(), "z": [1, 2]})

    for digest in (queue_policy._digest, telemetry._digest):
        assert digest({"z": [1, 2], "a": Unsupported()}) == strict_byte_digest


def test_lower_hex_audit_callers_reuse_the_model_predicate() -> None:
    assert provenance._is_hex is model._is_hex
    assert session_lease._is_hex is model._is_hex
    assert audit_cli._is_lower_hex is model._is_hex


@pytest.mark.parametrize(
    ("value", "length", "expected"),
    [
        ("01af", 4, True),
        ("01aF", 4, False),
        ("g", 1, False),
        ("a", 2, False),
        (b"a", 1, False),
        (None, 0, False),
        ("", 0, True),
        ("", -1, False),
    ],
)
def test_lower_hex_audit_predicates_preserve_edge_cases(value, length, expected) -> None:
    for check in (model._is_hex, provenance._is_hex, session_lease._is_hex, audit_cli._is_lower_hex):
        assert check(value, length) is expected


def test_audit_citations_delegate_without_reinterpreting_fields(monkeypatch) -> None:
    site = SimpleNamespace(path="src/a.py", line=17, symbol="src.a.work", reference="bound:detail")
    assert cancellation._point_citation(site) == delivery_characterization._citation(site) == ("src/a.py:17:src.a.work:bound:detail")

    def render(path: str, line: int, symbol: str, reference: str | None) -> str:
        assert (path, line, symbol, reference) == ("src/a.py", 17, "src.a.work", "bound:detail")
        return "shared citation"

    for module, cite in (
        (cancellation, cancellation._point_citation),
        (delivery_characterization, delivery_characterization._citation),
    ):
        monkeypatch.setattr(module, "format_point_citation", render, raising=False)
        assert cite(site) == "shared citation"


def _inventory_visitors():
    args = {"path": "src/a.py", "source": "", "scope": model.BaselineScope.MERGED}
    return (
        inventory._Visitor(**args),
        inventory._DeliveryVisitor(**args, external_class_fields={}, external_method_phases={}),
    )


def test_audit_symbols_delegate_with_their_original_stack_conventions(monkeypatch) -> None:
    assert semantic_errors._symbol("src/a.py", []) == "src.a"
    assert semantic_errors._symbol("src/a.py", [""]) == "src.a."
    assert semantic_errors._symbol("src/a.py", ["outer", "inner"]) == "src.a.outer.inner"
    for visitor in _inventory_visitors():
        assert visitor.symbol == "src.a"
        visitor.function_stack[:] = [("", None)]
        assert visitor.symbol == "src.a"
        visitor.function_stack[:] = [("outer", "outer comment"), ("inner", None)]
        assert visitor.symbol == "src.a.outer.inner"

    def render(path: str, functions) -> str:
        assert path == "src/a.py"
        return repr(tuple(functions))

    monkeypatch.setattr(semantic_errors, "format_symbol", render, raising=False)
    monkeypatch.setattr(inventory, "format_symbol", render, raising=False)
    assert semantic_errors._symbol("src/a.py", [""]) == "('',)"
    for visitor in _inventory_visitors():
        visitor.function_stack[:] = [("", None)]
        assert visitor.symbol == "()"


def test_audit_invariant_accessors_delegate_and_preserve_innermost_none(monkeypatch) -> None:
    for visitor in _inventory_visitors():
        assert visitor.invariant is None
        visitor.function_stack[:] = [("outer", "outer comment")]
        assert visitor.invariant == "outer comment"
        visitor.function_stack.append(("inner", None))
        assert visitor.invariant is None

    monkeypatch.setattr(inventory, "_current_invariant", lambda stack: stack[0][1], raising=False)
    for visitor in _inventory_visitors():
        visitor.function_stack[:] = [("outer", "outer invariant"), ("inner", None)]
        assert visitor.invariant == "outer invariant"


@pytest.mark.parametrize(
    ("expression", "expected"),
    [("name", "name"), ("name.child.leaf", "name.child.leaf"), ("a().b", "b"), ("a[0].b.c", "b.c"), ("a()", ""), ("a[0]", "")],
)
def test_retained_dotted_name_paths_keep_the_same_ast_result(expression: str, expected: str) -> None:
    node = ast.parse(expression, mode="eval").body
    for resolve in (cancellation._dotted, queue_policy._attribute_name, telemetry._attribute_name):
        assert resolve(node) == expected
