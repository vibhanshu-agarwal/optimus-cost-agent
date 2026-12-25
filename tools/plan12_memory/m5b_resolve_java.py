"""Plan 12.21 CP1's Java binder: tree-sitter for declarations, scopes and imports. No JVM and no class files.

A name is looked up as the language does, innermost scope first. Each enclosing type whose supertypes are not all read casts a doubt,
because an inherited member could be what the name means.
"""

from __future__ import annotations

import re
from bisect import bisect_right
from collections.abc import Iterator
from dataclasses import dataclass, field
from functools import cache
from typing import Any, Final

from tools.plan12_memory.m5b_resolver import Elsewhere, External, Found, Target, Unknown, Unsupported, Workspace, identity_of, judged, word
from tools.plan12_memory.m5b_score import Place, Site

_TYPES: Final = {
    "class_declaration": "",
    "interface_declaration": "",
    "enum_declaration": "java.lang.Enum",
    "record_declaration": "java.lang.Record",
    "annotation_type_declaration": "java.lang.annotation.Annotation",
}
_METHODS: Final = frozenset({"method_declaration", "annotation_type_element_declaration"})
_CALLABLES: Final = frozenset({"method_declaration", "constructor_declaration", "compact_constructor_declaration"})
_FIELDS: Final = frozenset({"field_declaration", "constant_declaration"})
_VAGUE: Final = "a type parameter or a local type"


@cache
def _parser() -> Any:
    import tree_sitter  # noqa: PLC0415 - optional package
    import tree_sitter_java  # noqa: PLC0415

    return tree_sitter.Parser(tree_sitter.Language(tree_sitter_java.language()))


def _text(node: Any) -> str:
    return node.text.decode("utf-8", "replace")


@dataclass
class JavaFile:
    path: str
    data: bytes
    root: Any
    package: str = ""
    imports: dict[str, list[str]] = field(default_factory=dict)  # simple name -> dotted names
    statics: dict[str, list[str]] = field(default_factory=dict)  # member -> dotted types
    wildcards: list[str] = field(default_factory=list)
    static_wildcards: list[str] = field(default_factory=list)
    types: dict[str, JavaType] = field(default_factory=dict)  # top-level
    by_body: dict[int, JavaType] = field(default_factory=dict)


@dataclass
class JavaType:
    file: JavaFile
    node: Any  # the declaration, or an anonymous class's `object_creation_expression` or enum constant
    body: Any
    path: str | None  # `Outer.Inner`, None for a local or anonymous type
    name: str
    outer: JavaType | None
    supers: list[Any]
    implicit: str
    methods: dict[str, list[tuple[int, bool, int]]] = field(default_factory=dict)  # name -> (parameters, varargs, line)
    fields: dict[str, Any] = field(default_factory=dict)  # name -> its written type, None when it has none to follow
    inner: dict[str, JavaType] = field(default_factory=dict)
    generated: set[str] = field(default_factory=set)  # a record's accessors
    chain: tuple[list[JavaType], list[str]] | None = None

    @property
    def id(self) -> str | None:
        return None if self.path is None else f"{self.file.path}::{self.path}"


@dataclass(frozen=True)
class Method:
    owner: JavaType
    name: str

    @property
    def id(self) -> str | None:
        return None if self.owner.id is None else f"{self.owner.id}.{self.name}"


@dataclass(frozen=True)
class Value:
    """Something of a written type, in the scope that wrote it."""

    type: Any
    file: JavaFile


def _body_types(node: Any) -> list[Any]:
    """Written supertypes of a declaration."""
    found = []
    for child in node.children:
        if child.type == "superclass":
            found += child.named_children
        elif child.type in ("super_interfaces", "extends_interfaces"):
            found += [item for part in child.named_children for item in part.named_children]
    return found


def _parameters(node: Any) -> tuple[int, bool]:
    listed = node.child_by_field_name("parameters")
    items = [item for item in listed.named_children if item.type in ("formal_parameter", "spread_parameter")] if listed is not None else []
    return len(items), any(item.type == "spread_parameter" for item in items)


def _declarators(node: Any) -> Iterator[tuple[str, Any, Any]]:
    """Each variable a declaration names, with its written type (None for an array written after the name) and its value."""
    written = node.child_by_field_name("type")
    for item in node.children_by_field_name("declarator"):
        named = item.child_by_field_name("name")
        yield _text(named), None if item.child_by_field_name("dimensions") is not None else written, item.child_by_field_name("value")


def _parameter(item: Any) -> tuple[str, Any]:
    if item.type == "spread_parameter":
        named = next((child.child_by_field_name("name") for child in item.named_children if child.type == "variable_declarator"), None)
        return (_text(named) if named is not None else ""), None
    named = item.child_by_field_name("name")
    return (_text(named) if named is not None else ""), None if item.child_by_field_name(
        "dimensions"
    ) is not None else item.child_by_field_name("type")


def parse(path: str, data: bytes) -> JavaFile:
    file = JavaFile(path, data, _parser().parse(data).root_node)
    for node in file.root.named_children:
        if node.type == "package_declaration":
            file.package = _dotted(node.named_children[-1]) or ""
        elif node.type == "import_declaration":
            _import(file, node)
        elif node.type in _TYPES:
            found = _type(file, node, None, "")
            file.types.setdefault(found.name, found)
    return file


def _import(file: JavaFile, node: Any) -> None:
    dotted = next((_dotted(child) for child in node.named_children if child.type in ("identifier", "scoped_identifier")), None)
    if dotted is None:
        return
    static = any(child.type == "static" for child in node.children)
    if any(child.type == "asterisk" for child in node.named_children):
        (file.static_wildcards if static else file.wildcards).append(dotted)
        return
    owner, _, name = dotted.rpartition(".")
    if static:
        file.statics.setdefault(name, []).append(owner)
    else:
        file.imports.setdefault(name, []).append(dotted)


def _type(file: JavaFile, node: Any, outer: JavaType | None, path: str | None) -> JavaType:
    name = _text(node.child_by_field_name("name"))
    whole = None if path is None else f"{path}.{name}".lstrip(".")
    found = JavaType(file, node, node.child_by_field_name("body"), whole, name, outer, _body_types(node), _TYPES[node.type])
    if node.type == "record_declaration":
        for item in node.child_by_field_name("parameters").named_children:
            if item.type in ("formal_parameter", "spread_parameter"):
                field_name, written = _parameter(item)
                found.fields[field_name] = written
                found.generated.add(field_name)
    _members(found)
    return found


def _members(found: JavaType) -> None:
    body = found.body
    if body is None:
        return
    found.file.by_body[body.id] = found
    pending = list(body.named_children)
    while pending:
        node = pending.pop(0)
        if node.type == "enum_body_declarations":
            pending = [*node.named_children, *pending]
        elif node.type in _METHODS:
            count, spread = _parameters(node)
            named = node.child_by_field_name("name")
            found.methods.setdefault(_text(named), []).append((count, spread, named.start_point[0] + 1))
        elif node.type in _FIELDS:
            for name, written, _value in _declarators(node):
                found.fields[name] = written
        elif node.type == "enum_constant":
            found.fields[_text(node.child_by_field_name("name"))] = None
        elif node.type in _TYPES:
            inner = _type(found.file, node, found, found.path)
            found.inner.setdefault(inner.name, inner)


def _dotted(node: Any) -> str | None:
    """`a.b.C` for a name written as one, None for anything else."""
    if node.type in ("identifier", "type_identifier"):
        return _text(node)
    if node.type in ("scoped_identifier", "scoped_type_identifier"):
        parts = [_dotted(child) for child in node.named_children if "annotation" not in child.type]
    elif node.type == "field_access":
        parts = [_dotted(node.child_by_field_name("object")), _dotted(node.child_by_field_name("field"))]
    else:
        return None
    return ".".join(part for part in parts if part) if all(parts) else None


class JavaBinder:
    def __init__(self, workspace: Workspace, target: Target) -> None:
        self.workspace = workspace
        self.target = target
        self.fqn = ""
        self.kind = ""
        self.top: JavaType | None = None
        self.folder = target.path.rpartition("/")[0]

    # --- files, types and their chains ----------------------------------------------------------------------------

    def file(self, path: str) -> JavaFile | None:
        if path not in self.workspace.held:
            data = self.workspace.read(path)
            self.workspace.held[path] = parse(path, data) if data is not None else None
        return self.workspace.held[path]

    def declaration(self) -> tuple[list[int], str]:
        file = self.file(self.target.path)
        parts = self.target.qualified.split(".")
        found = file.types.get(parts[0]) if file is not None else None
        for part in parts[1:-1]:
            found = found.inner.get(part) if found is not None else None
        if file is None or found is None:
            return [], ""
        self.top = file.types[parts[0]]
        self.fqn = f"{file.package}.{parts[0]}".lstrip(".")
        name = parts[-1]
        kind = found if len(parts) == 1 else found.inner.get(name)
        lines = [line for _count, _spread, line in found.methods.get(name, ())] if len(parts) > 1 else []
        if kind is not None:
            lines.append(kind.node.child_by_field_name("name").start_point[0] + 1)
        self.kind = "both" if kind is not None and len(lines) > 1 else "type" if kind is not None else "method"
        above = [item for item in self.chain(found)[0] if name in item.methods] if self.kind == "method" else []
        return sorted(lines), f"{above[0].id}.{name}" if above else ""

    def top_level(self, dotted: str, at: JavaFile) -> Any:
        """The one top-level type of a full name, None when no file has it."""
        package, _, name = dotted.rpartition(".")
        paths = self.workspace.ending(dotted.replace(".", "/") + ".java")
        found: dict[str, JavaType] = {}
        for path in dict.fromkeys([*paths, at.path, self.target.path]):
            file = at if path == at.path else self.file(path)
            if file is not None and file.package == package and name in file.types:
                found[path] = file.types[name]
        if len(found) > 1:
            return Unknown(f"{len(found)} files declare {dotted}")
        return next(iter(found.values()), None)

    def named(self, dotted: str, at: JavaFile) -> Found:
        """A type by its full name, member types included."""
        parts = dotted.split(".")
        for end in range(len(parts), 0, -1):
            found = self.top_level(".".join(parts[:end]), at)
            if found is None:
                continue
            result = Found(found)
            for part in parts[end:]:
                result = self.member_type(result, part)
            return result
        return Found(External(dotted))

    def chain(self, kind: JavaType) -> tuple[list[JavaType], list[str]]:
        """The readable types above one, and the names of those that were not read. `java.lang.Object` alone needs no reading."""
        if kind.chain is None:
            kind.chain = ([], [])  # a type above itself adds nothing
            read: list[JavaType] = []
            unread = [kind.implicit] if kind.implicit else []
            for written in kind.supers:
                found = self.type(written, kind.file)
                if isinstance(found.ref, JavaType) and not found.doubt:
                    above = self.chain(found.ref)
                    read += [found.ref, *above[0]]
                    unread += above[1]
                elif not (isinstance(found.ref, External) and found.ref == "java.lang.Object" and not found.doubt):
                    unread.append(_text(written).partition("<")[0][:80])
            kind.chain = (read, unread)
        return kind.chain

    def guarded(self, found: Found, kind: JavaType, name: str, space: str) -> Found:
        """The supertype guard: `space` is where a supertype could hold the name, `methods`, `fields` or `inner`."""
        read, unread = self.chain(kind)
        for above in read:
            if name in getattr(above, space) or space == "methods" and name in above.generated:
                return found.doubted(f"{above.id or above.name} declares {name} too")
        return found.doubted(f"supertype {unread[0]} was not read", unread[0]) if unread else found

    # --- types ----------------------------------------------------------------------------------------------------

    def enclosing(self, node: Any, file: JavaFile) -> Iterator[JavaType]:
        """The types whose bodies hold a place, innermost first, local and anonymous ones included."""
        at = node.parent
        while at is not None:
            if at.id in file.by_body:
                yield file.by_body[at.id]
            elif at.type in ("class_body", "interface_body", "enum_body", "annotation_type_body"):
                yield self._unnamed(at, file)
            at = at.parent

    def _unnamed(self, body: Any, file: JavaFile) -> JavaType:
        node = body.parent
        if node.type in _TYPES:
            found = _type(file, node, None, None)
        elif node.type == "enum_constant":
            outer = next(self.enclosing(node, file), None)
            found = JavaType(file, node, body, None, "", None, [], (outer.name if outer else "an enum") + "'s own supertypes")
            _members(found)
        else:
            written = node.child_by_field_name("type")
            found = JavaType(file, node, body, None, "", None, [written] if written is not None else [], "")
            _members(found)
        file.by_body[body.id] = found
        return found

    def type(self, node: Any, file: JavaFile) -> Found:
        """What a written type names."""
        if node.type == "generic_type":
            return self.type(node.named_children[0], file)
        if node.type == "annotated_type":
            return self.type(node.named_children[-1], file)
        if node.type == "scoped_type_identifier":
            parts = [child for child in node.named_children if "annotation" not in child.type]
            return self.qualified_type(parts[0], parts[-1], file)
        if node.type == "type_identifier":
            return self.simple_type(_text(node), node, file)
        return Found(External(_text(node)[:80]))

    def qualified_type(self, first: Any, last: Any, file: JavaFile) -> Found:
        outer = self.type(first, file)
        if not isinstance(outer.ref, External):
            return self.member_type(outer, _text(last))
        dotted = _dotted(first)
        found = self.named(f"{dotted}.{_text(last)}", file) if dotted is not None else Found(Unsupported("a type inside a generic type"))
        return found.doubted(outer.doubt, outer.lost)

    def member_type(self, outer: Found, name: str) -> Found:
        if not isinstance(outer.ref, JavaType):
            return Found(External(f"{outer.ref}.{name}"), outer.doubt, outer.lost) if isinstance(outer.ref, External) else outer
        if name in outer.ref.inner:
            return Found(outer.ref.inner[name], outer.doubt, outer.lost)
        found = self.guarded(Found(Unknown(f"{outer.ref.name} does not declare a type {name}")), outer.ref, name, "inner")
        return found.doubted(outer.doubt, outer.lost)

    def simple_type(self, name: str, node: Any, file: JavaFile) -> Found:
        doubts: list[tuple[str, str]] = []

        def settled(found: Found) -> Found:
            for doubt in sorted(doubts, key=lambda item: bool(item[1])):
                found = found.doubted(*doubt)
            return found

        at = node.parent
        while at is not None:
            parameters = at.child_by_field_name("type_parameters") if at.type in _CALLABLES or at.type in _TYPES else None
            if parameters is not None and any(
                _text(item.named_children[0]) == name for item in parameters.named_children if item.type == "type_parameter"
            ):
                return settled(Found(Elsewhere(_VAGUE)))
            if at.type in ("block", "switch_block_statement_group", "constructor_body"):
                if any(item.type in _TYPES and _text(item.child_by_field_name("name")) == name for item in at.named_children):
                    return settled(Found(Elsewhere(_VAGUE)))
            if at.type.endswith("_body") and at.type != "constructor_body" and at.type != "module_body":
                kind = file.by_body.get(at.id) or self._unnamed(at, file)
                if name in kind.inner:
                    return settled(Found(kind.inner[name]))
                read, unread = self.chain(kind)
                above = {item.inner[name].id: item.inner[name] for item in read if name in item.inner}
                if above:
                    found = Found(next(iter(above.values())) if len(above) == 1 else Unknown(f"several supertypes declare {name}"))
                    return settled(found.doubted(f"supertype {unread[0]} was not read", unread[0]) if unread else found)
                doubt = self.guarded(Found(), kind, name, "inner")
                if doubt.doubt:
                    doubts.append((doubt.doubt, doubt.lost))
                if kind.name == name and kind.outer is None:
                    return settled(Found(kind))
            at = at.parent
        if name in file.imports:
            dotted = set(file.imports[name])
            return settled(self.named(dotted.pop(), file) if len(dotted) == 1 else Found(Unknown(f"several imports of {name}")))
        if name in file.types:
            return settled(Found(file.types[name]))
        for owner in file.statics.get(name, ()):  # a static import can bring in a member type
            found = self.named(owner, file)
            if isinstance(found.ref, JavaType) and name in found.ref.inner:
                return settled(Found(found.ref.inner[name], found.doubt, found.lost))
        own = self.top_level(f"{file.package}.{name}".lstrip("."), file)
        if own is not None:
            return settled(Found(own))
        for package in file.wildcards:
            if (wide := self.named(f"{package}.{name}", file)) and isinstance(wide.ref, JavaType | Unknown):
                return settled(Found(wide.ref, f"import {package}.* may bind it"))
        for owner in file.static_wildcards:
            wide = self.named(f"{owner}.{name}", file)
            if isinstance(wide.ref, JavaType):
                return settled(Found(wide.ref, f"import static {owner}.* may bind it"))
        known = name == "Object" or not file.wildcards
        return settled(Found(External(f"java.lang.{name}" if known else name)))

    # --- variables and receivers ----------------------------------------------------------------------------------

    def variable(self, name: str, node: Any, file: JavaFile) -> Found | None:
        """The variable a simple name means here; None when it is not one."""
        doubt: list[tuple[str, str]] = []
        below, at = node, node.parent
        while at is not None:
            found = self._local(name, below, at, file)
            if found is not None:
                for item in doubt:
                    found = found.doubted(*item)
                return found
            if at.type.endswith("_body") and at.type not in ("constructor_body", "module_body"):
                kind = file.by_body.get(at.id) or self._unnamed(at, file)
                if name in kind.fields:
                    written = kind.fields[name]
                    held = (
                        Found(Value(written, kind.file)) if written is not None else Found(Unknown(f"{name} has no written type to follow"))
                    )
                    for item in doubt:
                        held = held.doubted(*item)
                    return held
                read, unread = self.chain(kind)
                above = next((item for item in read if item.fields.get(name) is not None), None)
                if above is not None and not unread:
                    held = Found(Value(above.fields[name], above.file))
                    for item in doubt:
                        held = held.doubted(*item)
                    return held
                if (guard := self.guarded(Found(), kind, name, "fields")).doubt:
                    doubt.append((guard.doubt, guard.lost))
            below, at = at, at.parent
        if name in file.statics:
            for owner in file.statics[name]:
                found_type = self.named(owner, file)
                if isinstance(found_type.ref, JavaType) and found_type.ref.fields.get(name) is not None:
                    return Found(Value(found_type.ref.fields[name], found_type.ref.file), found_type.doubt, found_type.lost)
            return Found(Unknown(f"{name} is imported statically"))
        self._doubts = doubt
        return None

    def _local(self, name: str, below: Any, at: Any, file: JavaFile) -> Found | None:
        kind = at.type
        if kind in ("block", "switch_block_statement_group", "constructor_body", "switch_rule"):
            for item in at.named_children:
                if item.start_byte >= below.start_byte:
                    break
                if item.type == "local_variable_declaration" and (found := self._declared(name, item, file)) is not None:
                    return found
        elif kind == "for_statement":
            for item in at.children_by_field_name("init"):
                if item.type == "local_variable_declaration" and (found := self._declared(name, item, file)) is not None:
                    return found
        elif kind == "enhanced_for_statement" and below != at.child_by_field_name("value"):
            if _text(at.child_by_field_name("name")) == name:
                return self._written(name, at.child_by_field_name("type"), None, file)
        elif kind == "try_with_resources_statement":
            for item in at.child_by_field_name("resources").named_children:
                named = item.child_by_field_name("name") if item.type == "resource" else None
                if (
                    named is not None
                    and _text(named) == name
                    and item.start_byte < below.start_byte
                    or named is not None
                    and _text(named) == name
                    and below.type == "resource_specification"
                ):
                    return self._written(name, item.child_by_field_name("type"), item.child_by_field_name("value"), file)
        elif kind == "catch_clause":
            for item in at.named_children:
                if item.type == "catch_formal_parameter" and _text(item.child_by_field_name("name")) == name:
                    types: list[Any] = next((part.named_children for part in item.named_children if part.type == "catch_type"), [])
                    return Found(Value(types[0], file)) if len(types) == 1 else Found(Unknown("a union of types"))
        elif kind == "lambda_expression":
            listed = at.child_by_field_name("parameters")
            for item in [listed] if listed.type == "identifier" else listed.named_children:
                if item.type == "identifier" and _text(item) == name:
                    return Found(Unknown(f"{name} has no written type"))
                if item.type in ("formal_parameter", "spread_parameter") and _parameter(item)[0] == name:
                    return self._written(name, _parameter(item)[1], None, file)
        elif kind in _CALLABLES:
            if re.search(rb"\b(?:instanceof|case)\b[^;{}&|:]*?\b" + re.escape(name.encode()) + rb"\b(?!\s*[.(<])", at.text):
                return Found(Unknown(f"a pattern may bind {name}"))
            listed = at.child_by_field_name("parameters")
            for item in listed.named_children if listed is not None else ():
                if item.type in ("formal_parameter", "spread_parameter") and _parameter(item)[0] == name:
                    return self._written(name, _parameter(item)[1], None, file)
        return None

    def _declared(self, name: str, node: Any, file: JavaFile) -> Found | None:
        for held, written, value in _declarators(node):
            if held == name:
                return self._written(name, written, value, file)
        return None

    def _written(self, name: str, written: Any, value: Any, file: JavaFile) -> Found:
        if written is None:
            return Found(External("an array"))
        if _text(written) == "var":
            if value is not None and value.type == "object_creation_expression" and value.named_children[-1].type != "class_body":
                return Found(Value(value.child_by_field_name("type"), file))
            return Found(Unknown(f"{name} has no written type"))
        return Found(Value(written, file))

    def value_type(self, found: Found) -> Found:
        """The type a variable's written type names, as a receiver."""
        if not isinstance(found.ref, Value):
            return found
        kind = self.type(found.ref.type, found.ref.file).doubted(found.doubt, found.lost)
        return Found(Unknown(str(kind.ref)), kind.doubt, kind.lost) if isinstance(kind.ref, Elsewhere) else kind

    def receiver(self, node: Any, file: JavaFile) -> tuple[Found, str]:
        """The type whose member is taken, and the basis: through a value, a type or the class itself."""
        if (
            node.type == "parenthesized_expression"
            and len(node.named_children) == 1
            and node.named_children[0].type in ("identifier", "this")
        ):
            return self.receiver(node.named_children[0], file)
        if node.type == "this":
            return Found(next(self.enclosing(node, file), None) or Unknown("no enclosing type")), "own-class"
        if node.type == "super":
            return Found(Unsupported("super")), "own-class"
        if node.type in ("type_identifier", "scoped_type_identifier", "generic_type"):
            return self.type(node, file), "lexical"
        if node.type == "identifier":
            name = _text(node)
            found = self.variable(name, node, file)
            if found is not None:
                return self.value_type(found), "declared-type"
            doubts = self._doubts
            kind = self.simple_type(name, node, file)
            for item in doubts:
                kind = kind.doubted(*item)
            return kind, "lexical"
        if node.type == "field_access":
            return self._field_receiver(node, file)
        return Found(Unsupported("the receiver is not a variable or a type")), "declared-type"

    def _field_receiver(self, node: Any, file: JavaFile) -> tuple[Found, str]:
        before, named = node.child_by_field_name("object"), node.child_by_field_name("field")
        name = _text(named)
        if named.type in ("this", "super"):
            if named.type == "super":
                return Found(Unsupported("super")), "own-class"
            outer = next((kind for kind in self.enclosing(node, file) if kind.name == _text(before)), None)
            return Found(outer or Unknown("no enclosing type")), "own-class"
        base, basis = self.receiver(before, file)
        if isinstance(base.ref, JavaType):
            if name in base.ref.fields:
                written = base.ref.fields[name]
                if written is None:
                    return Found(Unknown(f"{name} has no written type to follow")), "declared-type"
                held = Found(Value(written, base.ref.file)).doubted(base.doubt, base.lost)
                return self.value_type(self.guarded(held, base.ref, name, "fields")), "declared-type"
            if basis == "lexical":
                return self.member_type(base, name), "lexical"
            return self.guarded(Found(Unknown(f"{base.ref.name} does not declare {name}")), base.ref, name, "fields"), "declared-type"
        if isinstance(base.ref, External) and basis == "lexical" and (dotted := _dotted(node)) is not None:
            return self.named(dotted, file).doubted(base.doubt, base.lost), "lexical"
        return base, "declared-type"

    # --- members --------------------------------------------------------------------------------------------------

    def method(self, kind: JavaType, name: str, count: int | None) -> Found:
        """A type's own method that takes this many arguments (None: not a call), with the supertype guard."""
        if name in kind.generated and name not in kind.methods:
            return Found(Elsewhere("a record's accessor"))
        if name not in kind.methods:
            read, unread = self.chain(kind)
            above = next((item for item in read if name in item.methods), None)
            if above is not None:
                other = not unread and self.target.id not in {f"{item.id}.{name}" for item in read}
                return Found((Elsewhere if other else Unknown)(f"inherited from {above.id or above.name}"))
            if unread:
                return Found(Unknown(f"not declared by {kind.name or 'the anonymous class'}, and supertype {unread[0]} was not read"))
            return Found(Unsupported(f"{kind.name} does not declare {name}"))
        found = Found(Method(kind, name))
        if count is not None and not any(count == size or spread and count >= size - 1 for size, spread, _line in kind.methods[name]):
            found = Found(Unsupported(f"no {name} of {kind.name} takes {count} arguments"))
        return self.guarded(found, kind, name, "methods")

    def unqualified(self, node: Any, name: str, count: int | None, file: JavaFile) -> tuple[Found, str]:
        doubts: list[tuple[str, str]] = []

        def settled(found: Found) -> Found:
            for item in doubts:
                found = found.doubted(*item)
            return found

        for kind in self.enclosing(node, file):
            if name in kind.methods or name in kind.generated:
                return settled(self.method(kind, name, count)), "own-class"
            guard = self.guarded(Found(), kind, name, "methods")
            if guard.doubt:
                doubts.append((guard.doubt, guard.lost))
        owners = set(file.statics.get(name, ()))
        if len(owners) == 1:
            return settled(self._static(self.named(owners.pop(), file), name, count)), "import"
        if owners:
            return Found(Unknown(f"several static imports of {name}")), "import"
        for owner in file.static_wildcards:
            found = self._static(self.named(owner, file), name, count)
            if isinstance(found.ref, Method):
                return settled(found.doubted(f"import static {owner}.* may bind it")), "import"
        if doubts:
            return Found(Unknown(doubts[0][0])), "own-class"
        return Found(External("a wildcard static import") if file.static_wildcards else Unknown("no declaration in scope")), "own-class"

    def _static(self, owner: Found, name: str, count: int | None) -> Found:
        if not isinstance(owner.ref, JavaType):
            return owner
        return self.method(owner.ref, name, count).doubted(owner.doubt, owner.lost)

    # --- one file's occurrences -----------------------------------------------------------------------------------

    def possible(self, path: str, data: bytes) -> bool:
        return True

    def sites(self, path: str, data: bytes) -> Iterator[Site | Place]:
        held = self.workspace.held.get(path)
        file = held if isinstance(held, JavaFile) else parse(path, data)
        broken = file.root.has_error
        starts = [0, *(found.end() for found in re.finditer(rb"\r\n|\r|\n", data))]
        for match in word(self.target.name).finditer(data):
            self.workspace.check()
            node = file.root.descendant_for_byte_range(match.start(), match.end())
            if node is None or node.type not in ("identifier", "type_identifier") or _text(node) != self.target.name:
                continue
            line = bisect_right(starts, match.start())
            place = (path, line, len(data[starts[line - 1] : match.start()].decode("utf-8", "replace")))
            found, basis, statement = self.occurrence(node, file)
            row = judged(self.target, found, identity_of(found.ref), place, basis, statement=statement)
            if broken and isinstance(row, Site) and row.status == "resolved":
                row = row._replace(status="ambiguous", detail="the parser could not follow all of this file")
            yield row

    def occurrence(self, node: Any, file: JavaFile) -> tuple[Found, str, bool]:
        """What one name token means, the basis for it, and whether an import statement holds it."""
        parent, name = node.parent, self.target.name
        if (statement := self._import_above(node)) is not None:
            return self._imported(node, statement, file), "import", True
        if node.type == "type_identifier":
            return self._type_use(node, parent, file), self._type_basis(name, node, file), False
        kind = parent.type
        elsewhere = Found(Elsewhere("a declaration or a variable")), "lexical", False
        if kind in ("annotation", "marker_annotation") or kind == "scoped_identifier" and self._annotation(parent):
            return self._annotation_name(node, parent, file), self._type_basis(name, node, file), False
        if kind == "scoped_identifier" or kind == "package_declaration":
            return elsewhere
        if kind == "method_invocation" and node == parent.child_by_field_name("name"):
            count = sum(
                item.type not in ("line_comment", "block_comment") for item in parent.child_by_field_name("arguments").named_children
            )
            before = parent.child_by_field_name("object")
            if before is None:
                return *self.unqualified(node, name, count, file), False
            return *self._called(before, count, file), False
        if kind == "method_reference" and node != parent.named_children[0]:
            return *self._called(parent.named_children[0], None, file), False
        if kind == "element_value_pair" and node == parent.child_by_field_name("key"):
            named = parent.parent.parent.child_by_field_name("name")
            owner = self.simple_type(_text(named), named, file) if named.type == "identifier" else self.named(_dotted(named) or "", file)
            return self._static(owner, name, None), "lexical", False
        if kind == "field_access" and node == parent.child_by_field_name("field"):
            if self.kind == "method":
                return elsewhere
            found, basis = self._field_receiver(parent, file)
            return (found, "lexical", False) if basis == "lexical" else elsewhere
        if self.kind == "method" or not self._is_expression(node, parent):
            return elsewhere
        variable = self.variable(name, node, file)
        if variable is not None:
            return elsewhere
        found, _basis = self.receiver(node, file)
        return found, self._type_basis(name, node, file), False

    def _called(self, before: Any, count: int | None, file: JavaFile) -> tuple[Found, str]:
        receiver, basis = self.receiver(before, file)
        return self._static(receiver, self.target.name, count), basis

    @staticmethod
    def _is_expression(node: Any, parent: Any) -> bool:
        """Whether an identifier is a name being used; one that a declaration or a label writes is not."""
        if parent.type in ("method_invocation", "field_access"):
            return node == parent.child_by_field_name("object")
        return parent.type == "method_reference" and node == parent.named_children[0]

    @staticmethod
    def _annotation(node: Any) -> bool:
        while node.type == "scoped_identifier":
            node = node.parent
        return node.type in ("annotation", "marker_annotation")

    def _annotation_name(self, node: Any, parent: Any, file: JavaFile) -> Found:
        if parent.type != "scoped_identifier":
            return self.simple_type(self.target.name, node, file)
        if node != parent.child_by_field_name("name"):
            return self.simple_type(self.target.name, node, file)
        scope = parent.child_by_field_name("scope")
        first = self.simple_type(_text(scope), scope, file) if scope.type == "identifier" else self.named(_dotted(scope) or "", file)
        if isinstance(first.ref, JavaType):
            return self.member_type(first, self.target.name)
        return self.named(_dotted(parent) or "", file)

    def _type_use(self, node: Any, parent: Any, file: JavaFile) -> Found:
        if (
            parent.type == "scoped_type_identifier"
            and node != [child for child in parent.named_children if "annotation" not in child.type][0]
        ):
            return self.type(parent, file)
        if parent.type == "type_parameter" and node == parent.named_children[0]:
            return Found(Elsewhere(_VAGUE))
        if parent.type == "object_creation_expression" and parent.named_children[0] != node and parent.children[0].type != "new":
            return Found(Unsupported("an inner class made through a value"))
        return self.simple_type(self.target.name, node, file)

    def _type_basis(self, name: str, node: Any, file: JavaFile) -> str:
        qualified = (
            node.parent.type in ("scoped_type_identifier", "field_access", "scoped_identifier") and node != node.parent.named_children[0]
        )
        return "import" if not qualified and (name in file.imports or name in file.statics) else "lexical"

    @staticmethod
    def _import_above(node: Any) -> Any:
        while node is not None and node.type in ("identifier", "scoped_identifier"):
            node = node.parent
        return node if node is not None and node.type == "import_declaration" else None

    def _imported(self, node: Any, statement: Any, file: JavaFile) -> Found:
        """The part of an import's dotted name that ends at this token."""
        parent = node.parent
        whole = parent if parent.type == "scoped_identifier" and node == parent.child_by_field_name("name") else node
        dotted = _dotted(whole) or ""
        static = any(child.type == "static" for child in statement.children)
        wide = any(child.type == "asterisk" for child in statement.named_children)
        if static and not wide and whole.parent == statement:
            owner = self.named(dotted.rpartition(".")[0], file)
            if isinstance(owner.ref, JavaType) and self.target.name in owner.ref.methods:
                return self._static(owner, self.target.name, None)
        found = self.named(dotted, file)
        return Found(Elsewhere("a package or a library's name")) if isinstance(found.ref, External) else found
