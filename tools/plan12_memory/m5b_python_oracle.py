"""Plan 12.21 probe: what mypy binds each Python name to.

An occurrence's identity comes from mypy's semantic binding, or for `x.name` from the checked type of `x`. mypy keeps no expression for an
annotation, so a name there is looked up in mypy's own symbol tables by Python's scope rules. Whatever none of these settle is left out
and the scorer counts it as unscored. mypy trusts annotations, so this measures typed bindings, not runtime ones. Corpus code is analysed
and never run: no configuration but an explicit empty one, no plugins, no cache.

Output: `declarations` (id -> path, owner, name, kind, lines) and `bindings` (path -> [line, column, targets, form]), where a target is a
declaration id, or `other:<what>` for anything that is not a function, class or method declared in the corpus. `form` is `definition`,
`import`, `import-alias`, `declaration`, `keyword`, `type`, `own-class`, `static` (a bare or module- or class-qualified name) or `receiver`.
"""

from __future__ import annotations

import ast
import os
import sys
import warnings
from bisect import bisect_left
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

from mypy import build, nodes
from mypy import types as mypy_types
from mypy.config_parser import parse_config_file
from mypy.modulefinder import BuildSource
from mypy.options import Options

from tools.plan12_memory.m5b_tokens import python_tokens

Position = tuple[int, int]
Definition = ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef


def module_name(path: str) -> str:
    parts = path.removesuffix(".py").split("/")
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


_NOT_SYNTAX = frozenset({"node", "info", "def_var", "original_def", "var", "type", "unanalyzed_type", "_fullname", "analyzed_types"})


def _walk(root: Any) -> Iterator[Any]:
    """Every syntax node under a mypy tree. mypy's own traverser is compiled and cannot be extended, so this follows each node's
    attributes, except those that point at what a name means instead of at what is written."""
    seen: set[int] = set()
    stack = [root]
    while stack:
        item = stack.pop()
        if isinstance(item, list | tuple):
            stack.extend(item)
        elif isinstance(item, dict):
            stack.extend(item.values())
        elif isinstance(item, nodes.Node) and id(item) not in seen and not isinstance(item, nodes.TypeInfo):
            seen.add(id(item))
            yield item
            names = {name for kind in type(item).__mro__ for name in getattr(kind, "__mypyc_attrs__", ())}
            stack.extend(getattr(item, name, None) for name in names - _NOT_SYNTAX if name != "names")


def parsed(text: str) -> ast.Module:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return ast.parse(text)


def declared(path: str, tree: ast.Module) -> tuple[dict[str, dict[str, Any]], dict[int, str]]:
    """Functions and classes whose owners are classes only, which is what `path::Owner.name` can name; and the id on each line."""
    found: dict[str, dict[str, Any]] = {}
    lines: dict[int, str] = {}

    def collect(body: Sequence[ast.stmt], owner: tuple[str, ...]) -> None:
        for node in _statements(body):
            if not isinstance(node, Definition):
                continue
            identity = f"{path}::{'.'.join((*owner, node.name))}"
            kind = "class" if isinstance(node, ast.ClassDef) else "method" if owner else "function"
            parts = {"path": path, "owner": ".".join(owner), "name": node.name, "kind": kind, "lines": []}
            found.setdefault(identity, parts)["lines"].append(node.lineno)
            lines[node.lineno] = identity
            if isinstance(node, ast.ClassDef):
                collect(node.body, (*owner, node.name))

    collect(tree.body, ())
    return found, lines


class Oracle:
    def __init__(self, root: Path, sources: Sequence[str], result: Any) -> None:
        self.result = result
        self.modules = {module_name(path): path for path in sources}
        self.text = {path: (root / path).read_text(encoding="utf-8") for path in sources}
        self.trees: dict[str, ast.Module] = {}
        self.declarations: dict[str, dict[str, Any]] = {}
        self.by_line: dict[tuple[str, int], str] = {}
        self.defined: dict[int, tuple[str, int]] = {}
        for path, text in self.text.items():
            self.trees[path] = parsed(text)
            found, lines = declared(path, self.trees[path])
            self.declarations |= found
            self.by_line |= {(path, line): identity for line, identity in lines.items()}
            for node in _walk(result.files[module_name(path)]):  # by identity, because a local definition has no usable full name
                if isinstance(node, nodes.FuncDef | nodes.ClassDef):
                    self.defined[id(node if isinstance(node, nodes.FuncDef) else node.info)] = (path, node.line)

    # --- mypy nodes to identities ---------------------------------------------------------------------------------

    def identity(self, node: Any) -> str | None:
        if isinstance(node, nodes.Decorator):
            node = node.func
        if isinstance(node, nodes.OverloadedFuncDef):
            node = node.items[0]
            node = node.func if isinstance(node, nodes.Decorator) else node
        if node is None:
            return None
        place = self.defined.get(id(node))
        if place is not None:
            return self.by_line.get(place) or f"other:local definition at {place[0]}:{place[1]}"
        return f"other:{type(node).__name__} {getattr(node, 'fullname', '') or getattr(node, 'name', '')}"

    def member(self, receiver: Any, name: str) -> set[str] | None:
        """What `name` is on a checked type; None when any part of the type is not known."""
        kind = mypy_types.get_proper_type(receiver)
        if isinstance(kind, mypy_types.UnionType):
            found: set[str] = set()
            for item in kind.items:
                if isinstance(mypy_types.get_proper_type(item), mypy_types.NoneType):
                    continue
                part = self.member(item, name)
                if part is None:
                    return None
                found |= part
            return found or None
        info = self._info(kind)
        if info is None:
            return None
        symbol = info.get(name)
        if symbol is None and isinstance(kind, mypy_types.FunctionLike | mypy_types.TypeType) and info.metaclass_type is not None:
            symbol = info.metaclass_type.type.get(name)
        identity = self.identity(symbol.node) if symbol is not None else None
        return {identity} if identity is not None else None

    @staticmethod
    def _info(kind: Any) -> Any:
        if isinstance(kind, mypy_types.TypeType):
            kind = mypy_types.get_proper_type(kind.item)
        if isinstance(kind, mypy_types.FunctionLike):
            return kind.type_object() if kind.is_type_obj() else kind.fallback.type
        if isinstance(kind, mypy_types.TypeVarType):
            return Oracle._info(mypy_types.get_proper_type(kind.upper_bound))
        if isinstance(kind, mypy_types.TupleType):
            return kind.partial_fallback.type
        if isinstance(kind, mypy_types.LiteralType | mypy_types.TypedDictType):
            return kind.fallback.type
        return kind.type if isinstance(kind, mypy_types.Instance) else None

    def expression(self, node: Any) -> set[str] | None:
        if isinstance(node, nodes.SuperExpr):
            for info in node.info.mro[1:] if node.info is not None and not node.call.args else []:
                if node.name in info.names:
                    identity = self.identity(info.names[node.name].node)
                    return {identity} if identity is not None else None
            return None
        if node.node is not None:
            identity = self.identity(node.node)
            return {identity} if identity is not None else None
        if not isinstance(node, nodes.MemberExpr):
            return None
        receiver = self.result.types.get(node.expr)
        found = self.member(receiver, node.name) if receiver is not None else None
        owner = node.expr.node if isinstance(node.expr, nodes.NameExpr) else None
        if found is None and isinstance(owner, nodes.Var) and owner.is_self and owner.info:
            symbol = owner.info.get(node.name)
            identity = self.identity(symbol.node) if symbol is not None else None
            return {identity} if identity is not None else None
        return found

    def module_member(self, module: str, name: str) -> Any:
        """The node a module gives a name, or a submodule of that name."""
        tree = self.result.files.get(module)
        symbol = tree.names.get(name) if tree is not None else None
        return symbol.node if symbol is not None else self.result.files.get(f"{module}.{name}")

    # --- one file -------------------------------------------------------------------------------------------------

    def bindings(self, path: str) -> list[list[Any]]:
        found = {
            (node.line, node.column, node.end_line, node.end_column): node
            for node in _walk(self.result.files[module_name(path)])
            if isinstance(node, nodes.NameExpr | nodes.MemberExpr | nodes.SuperExpr)
        }
        visitor = _Occurrences(self, path, found)
        visitor.visit(self.trees[path])
        lines = self.text[path].splitlines(keepends=True)
        rows = [[line, _characters(lines, line, column), sorted(targets), form] for (line, column), (targets, form) in visitor.rows.items()]
        return sorted(rows)


def _statements(body: Sequence[ast.stmt]) -> Iterator[ast.stmt]:
    """A scope's own statements, those under `if`, `try`, `with`, loops and `match` included."""
    for node in body:
        yield node
        if isinstance(node, Definition):
            continue
        for name in ("body", "orelse", "finalbody"):
            yield from _statements(getattr(node, name, None) or [])
        for part in (*getattr(node, "handlers", ()), *getattr(node, "cases", ())):
            yield from _statements(part.body)


def _characters(lines: Sequence[str], line: int, column: int) -> int:
    """`ast` counts UTF-8 bytes; tokens count characters."""
    text = lines[line - 1]
    return column if text.isascii() else len(text.encode("utf-8")[:column].decode("utf-8"))


def _bytes(lines: Sequence[str], line: int, column: int) -> int:
    return len(lines[line - 1][:column].encode("utf-8"))


class _Scope:
    def __init__(self, node: ast.AST, info: Any = None) -> None:
        self.info = info  # the class's TypeInfo, None for a function
        self.imports: dict[str, tuple[str, str | None]] = {}
        self.bound: set[str] = set()
        if isinstance(node, ast.ClassDef):
            return
        arguments = node.args  # type: ignore[attr-defined]
        for argument in (*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs, arguments.vararg, arguments.kwarg):
            if argument is not None:
                self.bound.add(argument.arg)


class _Occurrences(ast.NodeVisitor):
    """Every occurrence `ast` shows, joined to mypy's expression at the same place."""

    def __init__(self, oracle: Oracle, path: str, expressions: dict[Any, Any]) -> None:
        self.oracle = oracle
        self.path = path
        self.module = module_name(path)
        self.expressions = expressions
        self.rows: dict[Position, tuple[set[str], str]] = {}
        self.scopes: list[_Scope] = []
        self.moved: dict[int, Position] = {}  # mypy gives an f-string's value the position of its brace
        self.lines = oracle.text[path].splitlines(keepends=True)
        self.tokens = python_tokens(oracle.text[path])
        self.places = [(token.line, token.column) for token in self.tokens]

    def _add(self, line: int | None, column: int | None, targets: set[str] | None, form: str) -> None:
        if targets and line is not None and column is not None:
            self.rows.setdefault((line, column), (targets, form))

    def _named(self, node: Any, skip: int, targets: Sequence[set[str] | None], form: str) -> None:
        """The names that follow a statement's keyword, whose places `ast` does not give."""
        first = bisect_left(self.places, (node.lineno, _characters(self.lines, node.lineno, node.col_offset))) + skip
        for token, found in zip(self.tokens[first:], targets, strict=False):
            self._add(token.line, _bytes(self.lines, token.line, token.column), found, form)

    def _last(self, line: int, column: int, name: str, targets: set[str] | None, form: str) -> None:
        """The last `name` that starts before a place."""
        index = bisect_left(self.places, (line, _characters(self.lines, line, column)))
        for token in reversed(self.tokens[:index]):
            if token.text == name:
                self._add(token.line, _bytes(self.lines, token.line, token.column), targets, form)
                return

    # imports and definitions

    def _absolute(self, node: ast.ImportFrom) -> str:
        if not node.level:
            return node.module or ""
        package = self.module.split(".")
        drop = node.level - (1 if self.path.endswith("/__init__.py") else 0)
        base = package[: len(package) - drop] if drop else package
        return ".".join([*base, *([node.module] if node.module else [])])

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        module = self._absolute(node)
        self._named(node, 1, [{f"other:module {module}"}] * len((node.module or "").split(".") if node.module else ()), "import")
        for alias in node.names:
            identity = self.oracle.identity(self.oracle.module_member(module, alias.name)) or f"other:import {module}.{alias.name}"
            if identity.startswith("other:import ") and module in self.oracle.modules:
                continue  # a corpus module without that name: not settled
            self._add(alias.lineno, alias.col_offset, {identity}, "import")
            if alias.asname:
                self._add(alias.end_lineno, (alias.end_col_offset or 0) - len(alias.asname.encode()), {identity}, "import-alias")
            if self.scopes:
                self.scopes[-1].imports[alias.asname or alias.name] = (module, alias.name)

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            column = alias.col_offset
            for part in alias.name.split("."):
                self._add(alias.lineno, column, {f"other:module {alias.name}"}, "import")
                column += len(part.encode()) + 1
            if alias.asname:
                self._add(
                    alias.end_lineno,
                    (alias.end_col_offset or 0) - len(alias.asname.encode()),
                    {f"other:module {alias.name}"},
                    "import-alias",
                )
            if self.scopes:
                self.scopes[-1].imports[alias.asname or alias.name.split(".")[0]] = (
                    alias.name if alias.asname else alias.name.split(".")[0],
                    None,
                )

    def _definition(self, node: Any, info: Any) -> None:
        own = self.oracle.by_line.get((self.path, node.lineno)) or "other:local definition"
        self._named(node, 2 if isinstance(node, ast.AsyncFunctionDef) else 1, [{own}], "definition")
        for part in node.decorator_list:
            self.visit(part)
        for parameter in getattr(node, "type_params", ()):
            self.visit(parameter)
        if isinstance(node, ast.ClassDef):
            for part in (*node.bases, *node.keywords):
                self.visit(part)
        else:
            self._annotations(node)
            for default in (*node.args.defaults, *(item for item in node.args.kw_defaults if item is not None)):
                self.visit(default)
        scope = _Scope(node, info)
        if info is None:
            scope.bound |= {item.id for item in ast.walk(node) if isinstance(item, ast.Name) and isinstance(item.ctx, ast.Store)}
            scope.bound |= {item.name for item in _statements(node.body) if isinstance(item, Definition)}
        if self.scopes:
            self.scopes[-1].bound.add(node.name)
        self.scopes.append(scope)
        for statement in node.body:
            self.visit(statement)
        self.scopes.pop()

    def _annotations(self, node: Any) -> None:
        arguments = node.args
        for argument in (*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs, arguments.vararg, arguments.kwarg):
            if argument is not None:
                self._add(argument.lineno, argument.col_offset, {"other:parameter"}, "declaration")
                if argument.annotation is not None:
                    self._type(argument.annotation)
        if node.returns is not None:
            self._type(node.returns)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._definition(node, None)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._definition(node, None)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._definition(node, self._class_info(node))

    def _class_info(self, node: ast.ClassDef) -> Any:
        for item in self.oracle.result.files[self.module].names.values():
            if (found := _nested(item.node, node.lineno, self.module)) is not None:
                return found
        return False  # a class inside a function: its names are not kept, and it is still not a function

    def visit_Lambda(self, node: ast.Lambda) -> None:
        for argument in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs, node.args.vararg, node.args.kwarg):
            if argument is not None:
                self._add(argument.lineno, argument.col_offset, {"other:parameter"}, "declaration")
        self.generic_visit(node)

    # types

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        self.visit(node.target)
        self._type(node.annotation)
        if node.value is not None:
            self.visit(node.value)

    def _type(self, node: ast.expr) -> None:
        for item in ast.walk(node):
            if isinstance(item, ast.Name | ast.Attribute):
                self._typed(item)

    def _typed(self, node: ast.Name | ast.Attribute) -> None:
        found = self._lookup(node)
        identity = self.oracle.identity(found) if found is not None else None
        targets = {identity} if identity is not None else None
        column = node.col_offset if isinstance(node, ast.Name) else (node.end_col_offset or 0) - len(node.attr.encode())
        self._add(node.end_lineno, column, targets, "type")

    def _lookup(self, node: ast.expr) -> Any:
        if isinstance(node, ast.Attribute):
            owner = self._lookup(node.value)
            if isinstance(owner, nodes.MypyFile):
                return self.oracle.module_member(owner.fullname, node.attr)
            symbol = owner.names.get(node.attr) if isinstance(owner, nodes.TypeInfo) else None
            return symbol.node if symbol is not None else None
        if not isinstance(node, ast.Name):
            return None
        for depth, scope in enumerate(reversed(self.scopes)):
            if scope.info is None or scope.info is False:
                if node.id in scope.imports:
                    module, name = scope.imports[node.id]
                    return self.oracle.result.files.get(module) if name is None else self.oracle.module_member(module, name)
                if node.id in scope.bound:
                    return None  # a local that mypy does not keep
            elif depth == 0 and node.id in scope.info.names:
                return scope.info.names[node.id].node
        for module in (self.module, "builtins"):
            symbol = self.oracle.result.files[module].names.get(node.id)
            if symbol is not None:
                return symbol.node
        return None

    # expressions

    def _expression(self, node: ast.Name | ast.Attribute) -> None:
        start = self.moved.get(id(node), (node.lineno, node.col_offset))
        found = self.expressions.get((*start, node.end_lineno, node.end_col_offset))
        targets = self.oracle.expression(found) if found is not None else None
        form = self._form(node, found)
        if targets is None and isinstance(node.ctx, ast.Load) and found is not None and getattr(found, "node", None) is None:
            symbol = self._lookup(node)  # `cast(T, x)`, aliases and type arguments: mypy reads them as types
            if isinstance(symbol, nodes.TypeInfo | nodes.TypeAlias):
                targets, form = {identity} if (identity := self.oracle.identity(symbol)) else None, "type"
        column = node.col_offset if isinstance(node, ast.Name) else (node.end_col_offset or 0) - len(node.attr.encode())
        self._add(node.end_lineno, column, targets, form)

    def _form(self, node: ast.Name | ast.Attribute, found: Any) -> str:
        if isinstance(node, ast.Name):
            return "static"
        if isinstance(found, nodes.SuperExpr) or isinstance(node.value, ast.Name) and node.value.id in ("self", "cls"):
            return "own-class"
        owner = getattr(getattr(found, "expr", None), "node", None)
        return "static" if isinstance(owner, nodes.MypyFile | nodes.TypeInfo | nodes.TypeAlias) else "receiver"

    def visit_Name(self, node: ast.Name) -> None:
        self._expression(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        self.visit(node.value)
        self._expression(node)

    def visit_keyword(self, node: ast.keyword) -> None:
        if node.arg is not None:
            self._add(node.lineno, node.col_offset, {"other:keyword argument"}, "keyword")
        self.visit(node.value)

    def visit_FormattedValue(self, node: ast.FormattedValue) -> None:
        self.moved[id(node.value)] = (node.lineno, node.col_offset)
        self.generic_visit(node)

    # names that `ast` keeps as plain text

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
        if node.name is not None:
            self._last(node.body[0].lineno, node.body[0].col_offset, node.name, {"other:exception name"}, "declaration")
        self.generic_visit(node)

    def visit_Global(self, node: ast.Global) -> None:
        names = self.oracle.result.files[self.module].names
        found = [self.oracle.identity(names[name].node) if name in names else None for name in node.names]
        self._named(node, 1, [{identity} if identity else None for identity in found], "declaration")

    def visit_Nonlocal(self, node: ast.Nonlocal) -> None:
        self._named(node, 1, [{"other:enclosing function's name"}] * len(node.names), "declaration")

    def visit_TypeVar(self, node: ast.TypeVar) -> None:
        self._add(node.lineno, node.col_offset, {"other:type parameter"}, "declaration")
        if node.bound is not None:
            self._type(node.bound)

    def visit_MatchAs(self, node: ast.MatchAs) -> None:
        if node.name is not None:
            self._last(node.end_lineno, node.end_col_offset, node.name, {"other:captured name"}, "declaration")
        self.generic_visit(node)

    def visit_MatchStar(self, node: ast.MatchStar) -> None:
        if node.name is not None:
            self._last(node.end_lineno, node.end_col_offset, node.name, {"other:captured name"}, "declaration")

    def visit_MatchClass(self, node: ast.MatchClass) -> None:
        kind = self._lookup(node.cls)
        for name, pattern in zip(node.kwd_attrs, node.kwd_patterns, strict=True):
            symbol = kind.get(name) if isinstance(kind, nodes.TypeInfo) else None
            identity = self.oracle.identity(symbol.node) if symbol is not None else None
            self._last(pattern.lineno, pattern.col_offset, name, {identity} if identity else None, "keyword")
        self.generic_visit(node)


def _nested(node: Any, line: int, module: str) -> Any:
    """The TypeInfo of the class statement on a line, looking through classes of this module."""
    if not isinstance(node, nodes.TypeInfo) or node.module_name != module:
        return None
    if node.defn.line == line:
        return node
    for item in node.names.values():
        if item.node is not node and isinstance(item.node, nodes.TypeInfo) and item.node.fullname.startswith(node.fullname + "."):
            if (found := _nested(item.node, line, module)) is not None:
                return found
    return None


def extract(root: Path, sources: Sequence[str], scratch: Path, *, search_path: Sequence[str] = ()) -> dict[str, Any]:
    """`sources` are the corpus's `.py` paths, relative to `root`, whose first folder is each package."""
    scratch.mkdir(parents=True, exist_ok=True)
    empty = scratch / "empty-mypy.ini"
    empty.write_bytes(b"[mypy]\n")
    options = Options()
    parse_config_file(options, lambda: None, str(empty), stdout=sys.stderr, stderr=sys.stderr)
    options.python_version = sys.version_info[:2]
    options.platform = sys.platform
    options.python_executable = sys.executable
    options.mypy_path = [str(root), *search_path]
    options.export_types = True
    options.preserve_asts = True
    options.check_untyped_defs = True
    options.ignore_missing_imports = True
    options.follow_imports = "silent"
    options.namespace_packages = True
    options.explicit_package_bases = True
    options.incremental = False
    options.cache_dir = os.devnull
    if options.plugins:
        raise ValueError("the oracle runs without plugins")
    result = build.build([BuildSource(str(root / path), module_name(path)) for path in sources], options)
    oracle = Oracle(root, sources, result)
    return {
        "declarations": oracle.declarations,
        "bindings": {path: oracle.bindings(path) for path in sources},
        "errors": len(result.errors),
    }
