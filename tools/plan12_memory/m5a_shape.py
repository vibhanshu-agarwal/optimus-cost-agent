"""Plan 12.17 Task 6: the one shape checker shared by the gold-side twin round and the evaluator's qualification guard.

A spec is JSON:

- `{"type": "string" | "integer" | "number" | "boolean" | "null"}`; `integer` excludes booleans, `number` is any non-boolean
  number;
- `{"type": "object", "required": {name: spec}, "optional": {name: spec}, "rest": spec}`; no other field is allowed. Without
  `rest` an unnamed field is a departure; with it, every key that is not a named field is a data key whose value matches
  `rest` (an object holding both format fields and data keys); its branch path is `{}` like a map's;
- `{"type": "map", "values": spec}`: an object whose keys are data (never named in a finding);
- `{"type": "array", "items": spec}`;
- `{"type": "tuple", "items": [spec, ...]}`: an array of exactly that length, one spec per position;
- `{"any_of": [spec, ...]}`: alternatives of distinct base types, so a value matches at most one;
- `{"type": "any"}`: any JSON value, for a part whose shape no public rule fixes; it says nothing about the value, has no
  branch, and is never an `any_of` alternative.

Field names are `[A-Za-z0-9_-]+`; data keys belong under a map. Findings name spec paths (`$.a`, `$.a[]`, `$.a[0]`, `$.a{}`,
`$.a|null`) and type names only, as a sorted set, never a value, a data key or an array length: the qualification guard runs on the gold. Standard library only, so its blob stays fixed while the evaluator
changes; the twin's parity verdict and the evaluation manifest pin that blob.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

_SCALARS = ("string", "integer", "number", "boolean", "null")
_KINDS = (*_SCALARS, "object", "map", "array", "tuple", "any")
_NAME = re.compile(r"[A-Za-z0-9_-]+")


def _base(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return "unsupported"


def _kind(spec: dict[str, Any]) -> str:
    return "any_of" if "any_of" in spec else spec["type"]


def _matches_base(kind: str, base: str) -> bool:
    if kind in ("object", "map"):
        return base == "object"
    if kind in ("array", "tuple"):
        return base == "array"
    if kind == "number":
        return base in ("integer", "number")
    return kind == base


def check_spec(spec: Any, path: str = "$") -> list[str]:
    """Problems with the spec itself; an invalid spec is refused before it judges any value."""
    if not isinstance(spec, dict):
        return [f"{path}: a spec is an object"]
    if "any_of" in spec:
        if set(spec) != {"any_of"} or not isinstance(spec["any_of"], list) or len(spec["any_of"]) < 2:
            return [f"{path}: any_of holds two or more alternatives and nothing else"]
        problems = [p for i, alt in enumerate(spec["any_of"]) for p in check_spec(alt, f"{path}|{i}")]
        if problems:
            return problems
        bases = [_kind(alt) for alt in spec["any_of"]]
        families = [
            "object" if b in ("object", "map") else "array" if b in ("array", "tuple") else "number" if b in ("integer", "number") else b
            for b in bases
        ]
        if "any_of" in bases or "any" in bases or len(set(families)) != len(families):
            return [f"{path}: any_of alternatives must be of distinct base types and not nested"]
        return []
    kind = spec.get("type")
    if kind not in _KINDS:
        return [f"{path}: unknown type"]
    allowed = {"type"} | {"object": {"required", "optional", "rest"}, "map": {"values"}, "array": {"items"}, "tuple": {"items"}}.get(
        kind, set()
    )
    if set(spec) - allowed:
        return [f"{path}: unexpected spec fields for {kind}"]
    if kind == "object":
        required, optional = spec.get("required", {}), spec.get("optional", {})
        if not isinstance(required, dict) or not isinstance(optional, dict) or set(required) & set(optional):
            return [f"{path}: required and optional are disjoint objects"]
        if not all(_NAME.fullmatch(name) for name in (*required, *optional)):
            return [f"{path}: a field name is not [A-Za-z0-9_-]+ (data keys belong under a map)"]
        problems = [p for name, sub in (*required.items(), *optional.items()) for p in check_spec(sub, f"{path}.{name}")]
        return problems + (check_spec(spec["rest"], f"{path}{{}}") if "rest" in spec else [])
    if kind == "map":
        return check_spec(spec.get("values"), f"{path}{{}}") if "values" in spec else [f"{path}: map needs values"]
    if kind == "array":
        return check_spec(spec.get("items"), f"{path}[]") if "items" in spec else [f"{path}: array needs items"]
    if kind == "tuple":
        items = spec.get("items")
        if not isinstance(items, list) or not items:
            return [f"{path}: tuple needs a non-empty items list"]
        return [p for i, sub in enumerate(items) for p in check_spec(sub, f"{path}[{i}]")]
    return []


def _alternative(value: Any, spec: dict[str, Any]) -> tuple[int, dict[str, Any]] | None:
    base = _base(value)
    for i, alt in enumerate(spec["any_of"]):
        if _matches_base(_kind(alt), base):
            return i, alt
    return None


def conforms(value: Any, spec: dict[str, Any], path: str = "$") -> list[str]:
    """Every way `value` departs from `spec` (wrong type, missing required field, unknown field, wrong tuple length), as a
    sorted set: a failure repeated across elements is one finding, so no finding counts elements."""
    return sorted(set(_departures(value, spec, path)))


def _departures(value: Any, spec: dict[str, Any], path: str) -> list[str]:
    if "any_of" in spec:
        hit = _alternative(value, spec)
        if hit is None:
            return [f"{path}: {_base(value)} matches no alternative"]
        return _departures(value, hit[1], f"{path}|{_kind(hit[1])}")
    kind, base = spec["type"], _base(value)
    if kind == "any":
        return []
    if not _matches_base(kind, base):
        return [f"{path}: expected {kind}, found {base}"]
    if kind == "object":
        required, optional = spec.get("required", {}), spec.get("optional", {})
        problems = [f"{path}.{name}: missing" for name in sorted(required) if name not in value]
        rest = spec.get("rest")
        if rest is None:
            problems += [f"{path}: unknown field" for name in value if name not in required and name not in optional][:1]
        for name in sorted(value):
            sub = required.get(name, optional.get(name))
            if sub is not None:
                problems += _departures(value[name], sub, f"{path}.{name}")
            elif rest is not None:
                problems += _departures(value[name], rest, f"{path}{{}}")
        return problems
    if kind == "map":
        problems = [f"{path}: a map key is not a string" for key in value if not isinstance(key, str)][:1]
        return problems + [p for key in sorted(value) for p in _departures(value[key], spec["values"], f"{path}{{}}")]
    if kind == "array":
        return [p for item in value for p in _departures(item, spec["items"], f"{path}[]")]
    if kind == "tuple":
        if len(value) != len(spec["items"]):
            return [f"{path}: tuple length differs"]
        return [p for i, (item, sub) in enumerate(zip(value, spec["items"], strict=True)) for p in _departures(item, sub, f"{path}[{i}]")]
    return []


def _branches(spec: dict[str, Any], path: str = "$") -> set[str]:
    """Every branch a populated set of values must exercise."""
    if "any_of" in spec:
        return {f"{path}|{_kind(alt)}" for alt in spec["any_of"]} | {
            b for alt in spec["any_of"] for b in _branches(alt, f"{path}|{_kind(alt)}")
        }
    kind = spec["type"]
    if kind == "object":
        fields = {**spec.get("required", {}), **spec.get("optional", {})}
        own = {f"{path}.{name}{mark}" for name in spec.get("optional", {}) for mark in ("", "!absent")}
        if "rest" in spec:
            own |= {f"{path}{{}}"} | _branches(spec["rest"], f"{path}{{}}")
        return own | {b for name, sub in fields.items() for b in _branches(sub, f"{path}.{name}")}
    if kind == "map":
        return {f"{path}{{}}"} | _branches(spec["values"], f"{path}{{}}")
    if kind == "array":
        return {f"{path}[]"} | _branches(spec["items"], f"{path}[]")
    if kind == "tuple":
        return {b for i, sub in enumerate(spec["items"]) for b in _branches(sub, f"{path}[{i}]")}
    return set()


def _hits(value: Any, spec: dict[str, Any], path: str, seen: set[str]) -> None:
    if "any_of" in spec:
        hit = _alternative(value, spec)
        if hit is not None:
            label = f"{path}|{_kind(hit[1])}"
            seen.add(label)
            _hits(value, hit[1], label, seen)
        return
    kind = spec["type"]
    if kind == "object" and isinstance(value, dict):
        optional = spec.get("optional", {})
        for name, sub in {**spec.get("required", {}), **optional}.items():
            if name in value:
                if name in optional:
                    seen.add(f"{path}.{name}")
                _hits(value[name], sub, f"{path}.{name}", seen)
            elif name in optional:
                seen.add(f"{path}.{name}!absent")
        if "rest" in spec:
            named = {**spec.get("required", {}), **optional}
            data = [item for key, item in value.items() if key not in named]
            if data:
                seen.add(f"{path}{{}}")
            for item in data:
                _hits(item, spec["rest"], f"{path}{{}}", seen)
    elif kind == "map" and isinstance(value, dict) and value:
        seen.add(f"{path}{{}}")
        for item in value.values():
            _hits(item, spec["values"], f"{path}{{}}", seen)
    elif kind == "array" and isinstance(value, list) and value:
        seen.add(f"{path}[]")
        for item in value:
            _hits(item, spec["items"], f"{path}[]", seen)
    elif kind == "tuple" and isinstance(value, list) and len(value) == len(spec["items"]):
        for i, (item, sub) in enumerate(zip(value, spec["items"], strict=True)):
            _hits(item, sub, f"{path}[{i}]", seen)


def unexercised(values: Iterable[Any], spec: dict[str, Any]) -> list[str]:
    """Branches no value in `values` exercises: each optional field present and absent (`!absent`), each array and map
    non-empty, each `any_of` alternative."""
    seen: set[str] = set()
    for value in values:
        _hits(value, spec, "$", seen)
    return sorted(_branches(spec) - seen)
