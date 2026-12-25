"""Plan 12.21 CP1's Python binder: `ast` for occurrences, `symtable` as the check on what each scope binds."""

from __future__ import annotations

import ast
import re
import symtable
import warnings
from bisect import bisect_left, bisect_right
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from functools import cached_property
from typing import Any, Final, NamedTuple

from tools.plan12_memory.m5b_resolver import (
    Elsewhere,
    External,
    Found,
    Target,
    Unknown,
    Unparsed,
    Unsupported,
    Workspace,
    identity_of,
    judged,
    word,
)
from tools.plan12_memory.m5b_score import Place, Site

_DEPTH: Final = 10  # imports followed, or classes climbed, from one name
_WRAPPERS: Final = frozenset({"Optional", "Annotated", "Final", "ClassVar", "Required", "NotRequired", "ReadOnly"})
_FUNCTIONS = ast.FunctionDef | ast.AsyncFunctionDef
_COMPREHENSIONS = ast.ListComp | ast.SetComp | ast.DictComp | ast.GeneratorExp


class Binding(NamedTuple):
    kind: str  # `def`, `class`, `from`, `module`, `annotated`, `assign`, `param`, `other`
    node: Any
    detail: Any = None


@dataclass
class Frame:
    """One scope. `owner` is the dotted path of classes a member of it has, None inside a function."""

    kind: str
    node: Any
    file: PyFile
    owner: str | None
    around: Frame | None = None
    _bindings: dict[str, list[Binding]] | None = None

    @cached_property
    def table(self) -> Any:
        """Python's own symbol table for this scope, built only when a claim depends on it. None when two look the same."""
        return self.file.table if self.around is None else _table(self.around.table, self.node)

    @property
    def bindings(self) -> dict[str, list[Binding]]:
        if self._bindings is None:
            self._bindings = _bindings_of(self.node)
        return self._bindings


@dataclass
class PyFile:
    path: str
    text: str
    tree: ast.Module
    module: Frame = field(init=False)
    classes: dict[int, Klass] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.module = Frame("module", self.tree, self, "")

    @cached_property
    def table(self) -> Any:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            return symtable.symtable(self.text, self.path, "exec")


@dataclass
class Klass:
    file: PyFile
    node: ast.ClassDef
    frames: tuple[Frame, ...]  # the scopes around it
    id: str | None
    frame: Frame
    chain: tuple[list[Klass], list[str]] | None = None
    assigned: dict[str, list[Binding]] | None = None  # `self.x = ...` in its methods


@dataclass(frozen=True)
class Declared:
    """A function, or a group of definitions of one name in one scope."""

    id: str | None


@dataclass(frozen=True)
class Module:
    file: PyFile


@dataclass(frozen=True)
class Folder:
    """A package name whose own file is not in the workspace, or the first part of `import a.b`."""

    dotted: str


@dataclass(frozen=True)
class Instance:
    klass: Klass
    own: bool = False  # `self`


@dataclass(frozen=True)
class Variable:
    frames: tuple[Frame, ...]
    name: str
    bindings: tuple[Binding, ...]


def parse(path: str, data: bytes) -> PyFile:
    text = data.decode("utf-8-sig")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            return PyFile(path, text, ast.parse(text))
    except (SyntaxError, ValueError, MemoryError, RecursionError) as exc:
        raise Unparsed(type(exc).__name__) from exc


def _bindings_of(scope: Any) -> dict[str, list[Binding]]:
    """What one scope's own statements bind, nested scopes apart."""
    found: dict[str, list[Binding]] = {}

    def add(name: str, kind: str, node: Any, detail: Any = None) -> None:
        found.setdefault(name, []).append(Binding(kind, node, detail))

    if isinstance(scope, _FUNCTIONS):
        for index, argument in enumerate((*scope.args.posonlyargs, *scope.args.args)):
            add(argument.arg, "param", argument, index)
        for argument in scope.args.kwonlyargs:
            add(argument.arg, "param", argument)
        for rest in filter(None, (scope.args.vararg, scope.args.kwarg)):
            add(rest.arg, "other", rest)
    pending: list[Any] = list(reversed(scope.body))
    while pending:
        node = pending.pop()
        if isinstance(node, _FUNCTIONS | ast.ClassDef):
            add(node.name, "class" if isinstance(node, ast.ClassDef) else "def", node)
            pending += node.decorator_list
            continue
        if isinstance(node, ast.Lambda):
            continue
        if isinstance(node, _COMPREHENSIONS):  # only `:=` inside one binds here
            for item in ast.walk(node):
                if isinstance(item, ast.NamedExpr):
                    add(item.target.id, "other", item)
            continue
        if isinstance(node, ast.Import):
            for alias in node.names:
                add(alias.asname or alias.name.partition(".")[0], "module", node, alias)
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                add(alias.asname or alias.name, "from", node, alias)
        elif isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            add(node.targets[0].id, "assign", node, node.value)
            pending.append(node.value)
            continue
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            add(node.target.id, "annotated", node, node.annotation)
            pending.append(node.value)
            continue
        elif isinstance(node, ast.Global | ast.Nonlocal):
            for name in node.names:
                add(name, "global" if isinstance(node, ast.Global) else "nonlocal", node)
        elif isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
            add(node.id, "other", node)
        elif isinstance(node, ast.ExceptHandler | ast.MatchAs | ast.MatchStar) and node.name:
            add(node.name, "other", node)
        elif isinstance(node, ast.MatchMapping) and node.rest:
            add(node.rest, "other", node)
        if node is not None:
            pending += reversed(list(ast.iter_child_nodes(node)))
    return found


def _table(parent: Any, node: Any) -> Any:
    if parent is None:
        return None
    kind = "class" if isinstance(node, ast.ClassDef) else "function"
    found = []
    pending = list(parent.get_children())
    while pending:
        table = pending.pop()
        named = str(getattr(table.get_type(), "value", table.get_type()))
        if named == kind and table.get_name() == node.name and table.get_lineno() == node.lineno:
            found.append(table)
        elif named == "type parameters":
            pending += table.get_children()
    return found[0] if len(found) == 1 else None


class PythonBinder:
    def __init__(self, workspace: Workspace, target: Target) -> None:
        self.workspace = workspace
        self.target = target
        self.packages = {path.rpartition("/")[0] for path in workspace.names if path.endswith("/__init__.py")}
        self.dotted = re.compile(rb"\.(?:\s|\\|#[^\n]*\n)*" + re.escape(target.name.encode()) + rb"(?!\w)")
        self._following: list[tuple[str, str]] = []

    # --- files, classes and their chains --------------------------------------------------------------------------

    def file(self, path: str) -> PyFile | None:
        if path not in self.workspace.held:
            data = self.workspace.read(path)
            try:
                self.workspace.held[path] = parse(path, data) if data is not None else None
            except Unparsed, UnicodeDecodeError:
                self.workspace.held[path] = None
        found = self.workspace.held[path]
        return found if isinstance(found, PyFile) else None

    def declaration(self) -> tuple[list[int], str]:
        file = self.file(self.target.path)
        if file is None:
            return [], ""
        frames: tuple[Frame, ...] = (file.module,)
        owner: Klass | None = None
        for part in filter(None, self.target.owner.split(".")):
            nodes = [binding.node for binding in frames[-1].bindings.get(part, ()) if binding.kind == "class"]
            if not nodes:
                return [], ""
            owner = self.klass(file, nodes[0], frames)
            frames = (*frames, owner.frame)
        lines = [binding.node.lineno for binding in frames[-1].bindings.get(self.target.name, ()) if binding.kind in ("def", "class")]
        above = [klass for klass in (self.chain(owner)[0] if owner else ()) if self.target.name in klass.frame.bindings]
        return lines, f"{above[0].id}.{self.target.name}" if above and lines else ""

    def klass(self, file: PyFile, node: ast.ClassDef, frames: tuple[Frame, ...]) -> Klass:
        if id(node) not in file.classes:
            owner = frames[-1].owner
            path = None if owner is None else f"{owner}.{node.name}".lstrip(".")
            frame = Frame("class", node, file, path, frames[-1])
            file.classes[id(node)] = Klass(file, node, frames, None if path is None else f"{file.path}::{path}", frame)
        return file.classes[id(node)]

    def chain(self, klass: Klass) -> tuple[list[Klass], list[str]]:
        """The readable classes above one, and the names of those that could not be read. `object` alone needs no reading."""
        if klass.chain is None:
            klass.chain = ([], [])  # a class above itself adds nothing
            read: list[Klass] = []
            unread: list[str] = []
            for base in klass.node.bases:
                node = base.value if isinstance(base, ast.Subscript) else base
                found = self.expression(klass.frames, node)
                if isinstance(found.ref, Klass) and not found.doubt:
                    above = self.chain(found.ref)
                    read += [found.ref, *above[0]]
                    unread += above[1]
                elif not (isinstance(node, ast.Name) and node.id == "object" and isinstance(found.ref, External)):
                    unread.append(ast.unparse(node)[:80])
            unread += [ast.unparse(item.value)[:80] for item in klass.node.keywords if item.arg == "metaclass"]
            klass.chain = (read, unread)
        return klass.chain

    def guarded(self, found: Found, klass: Klass, name: str) -> Found:
        """The supertype guard for one member of one class."""
        read, unread = self.chain(klass)
        for above in read:
            if name in above.frame.bindings or name in self.assigned(above):
                return found.doubted(f"{above.id or above.node.name} declares {name} too")
        return found.doubted(f"supertype {unread[0]} was not read", unread[0]) if unread else found

    def assigned(self, klass: Klass) -> dict[str, list[Binding]]:
        """Attributes its methods set on their first parameter."""
        if klass.assigned is None:
            klass.assigned = {}
            for method in klass.node.body:
                if not isinstance(method, _FUNCTIONS) or not (first := [*method.args.posonlyargs, *method.args.args][:1]):
                    continue
                written = {}
                for node in ast.walk(method):
                    if isinstance(node, ast.Assign) and len(node.targets) == 1:
                        written[id(node.targets[0])] = Binding("assign", method, node.value)
                    elif isinstance(node, ast.AnnAssign):
                        written[id(node.target)] = Binding("annotated", method, node.annotation)
                    elif isinstance(node, ast.Attribute) and not isinstance(node.ctx, ast.Load):
                        if isinstance(node.value, ast.Name) and node.value.id == first[0].arg:
                            klass.assigned.setdefault(node.attr, []).append(written.get(id(node), Binding("other", method)))
        return klass.assigned

    # --- what a name or an expression means -----------------------------------------------------------------------

    def modules(self, dotted: str) -> list[str]:
        """Files an absolute import can mean: the path's parts, under a folder that is not itself a package."""
        parts = dotted.replace(".", "/")
        found = [*self.workspace.ending(f"{parts}/__init__.py"), *self.workspace.ending(f"{parts}.py")]
        return [
            path
            for path in found
            if path.removesuffix("/__init__.py").removesuffix(".py").removesuffix(parts).rstrip("/") not in self.packages
        ]

    def module(self, dotted: str) -> Any:
        found = self.modules(dotted)
        if len(found) == 1:
            file = self.file(found[0])
            return Module(file) if file is not None else Unknown(f"{found[0]} could not be read")
        if found:
            return Unknown(f"{len(found)} files can be module {dotted}")
        folder = dotted.replace(".", "/") + "/"
        inside = any(path.startswith(folder) or f"/{folder}" in path for path in self.workspace.names)
        return Folder(dotted) if inside else External(dotted)

    def imported(self, file: PyFile, node: ast.ImportFrom, name: str) -> Found:
        if not node.level:
            return self.member_of_module(self.module(node.module or ""), name)
        parts = file.path.split("/")[: -node.level]
        path = "/".join([*parts, *(node.module or "").split(".")]).rstrip("/")
        listed = [found for found in (f"{path}/__init__.py", f"{path}.py") if found in self.workspace.ending(found)]
        if len(listed) != 1:
            submodule = f"{path}/{name}.py"
            if not listed and submodule in self.workspace.ending(submodule) and (inner := self.file(submodule)) is not None:
                return Found(Module(inner))
            return Found(Unknown(f"no single file for {'.' * node.level}{node.module or ''}"))
        above = self.file(listed[0])
        return self.member_of_module(Module(above) if above is not None else Unknown(f"{listed[0]} could not be read"), name)

    def member_of_module(self, module: Any, name: str) -> Found:
        if isinstance(module, External):
            return Found(External(f"{module}.{name}"))
        if isinstance(module, Folder):
            return Found(self.module(f"{module.dotted}.{name}"))
        if not isinstance(module, Module):
            return Found(module)
        file = module.file
        key = (file.path, name)
        if key in self._following or len(self._following) >= _DEPTH:
            return Found(Unknown("imports that lead back to themselves"))
        self._following.append(key)
        try:
            if name in file.module.bindings:
                return self.bound((file.module,), name)
        finally:
            self._following.pop()
        if file.path.endswith("/__init__.py"):
            folder = file.path.removesuffix("__init__.py")
            for path in (f"{folder}{name}.py", f"{folder}{name}/__init__.py"):
                if path in self.workspace.ending(path) and (inner := self.file(path)) is not None:
                    return Found(Module(inner))
        return Found(Unknown("a star import" if "*" in file.module.bindings else f"{file.path} does not bind {name} itself"))

    def name(self, frames: tuple[Frame, ...], name: str) -> Found:
        """Python's scope rules: the innermost function or module that binds it, and a class body only from directly inside."""
        for depth, frame in enumerate(reversed(frames)):
            if frame.kind == "class" and depth:
                continue
            if frame.kind == "inline":  # a lambda or a comprehension
                if name in frame.bindings:
                    return Found(Variable(frames, name, (Binding("other", frame.node),)))
                continue
            if name not in frame.bindings:
                continue
            kinds = {binding.kind for binding in frame.bindings[name]}
            if frame.kind != "module" and "global" in kinds:
                return self.name(frames[:1], name)
            if "nonlocal" in kinds:
                continue
            found = self.bound(frames[: len(frames) - depth], name)
            if isinstance(found.ref, Unknown) or kinds <= {"other"}:
                return found
            symbol = _symbol(frame.table, name)
            if symbol is None or not (symbol.is_local() or frame.kind == "module"):
                return Found(Unknown("the scope's bindings are not clear"))
            return found
        if "*" in frames[0].bindings:
            return Found(Unknown("a star import may bind it"))
        return Found(External(f"builtins.{name}"))

    def bound(self, frames: tuple[Frame, ...], name: str) -> Found:
        """What the last frame's bindings of a name mean together."""
        frame = frames[-1]
        bindings = frame.bindings[name]
        kinds = {binding.kind for binding in bindings}
        if frame.kind == "module" and _set_elsewhere(frame.file, name):
            return Found(Unknown("a function rebinds it with global"))
        if kinds <= {"def", "class"}:
            if len(bindings) == 1 and kinds == {"class"}:
                return Found(self.klass(frame.file, bindings[0].node, frames))
            return Found(Declared(None if frame.owner is None else f"{frame.file.path}::{f'{frame.owner}.{name}'.lstrip('.')}"))
        if kinds <= {"from", "module"}:
            found = [self._import(frame.file, binding) for binding in bindings]
            if len({identity_of(item.ref) for item in found}) == 1 and identity_of(found[0].ref) is not None or len(found) == 1:
                return found[0]
            return Found(Unknown("several imports bind it"))
        if kinds & {"def", "class", "from", "module"}:
            return Found(Unknown("bound more than once"))
        return Found(Variable(frames, name, tuple(bindings)))

    def _import(self, file: PyFile, binding: Binding) -> Found:
        alias = binding.detail
        if binding.kind == "from":
            return self.imported(file, binding.node, alias.name)
        if alias.asname:
            return Found(self.module(alias.name))
        first = alias.name.partition(".")[0]
        found = self.module(first)
        return Found(Folder(first) if isinstance(found, External) and self.modules(alias.name) else found)

    def expression(self, frames: tuple[Frame, ...], node: ast.expr) -> Found:
        if isinstance(node, ast.Name):
            return self.name(frames, node.id)
        if not isinstance(node, ast.Attribute):
            return Found(Unsupported("the receiver is not a name"))
        base = self.expression(frames, node.value)
        if isinstance(base.ref, Module | Folder | External | Unknown):
            found = self.member_of_module(base.ref, node.attr)
            return found.doubted(base.doubt, base.lost)
        receiver = self.receiver(base)
        if isinstance(receiver.ref, Klass):
            return self.member(receiver.ref, node.attr).doubted(receiver.doubt, receiver.lost)
        if isinstance(receiver.ref, Instance):
            return self.member(receiver.ref.klass, node.attr).doubted(receiver.doubt, receiver.lost)
        return receiver

    def receiver(self, found: Found) -> Found:
        """The value a variable holds, by its one written type or its one `Class(...)`."""
        variable = found.ref
        if isinstance(variable, Declared):
            return Found(Unsupported("the receiver is a function or a property"))
        if not isinstance(variable, Variable):
            return found
        if len(variable.bindings) != 1:
            return Found(Unknown(f"{variable.name} is bound more than once"))
        binding, frames = variable.bindings[0], variable.frames
        frame = frames[-1]
        if frame.kind in ("function", "module") and _narrowed(frame, variable.name):
            return Found(Unknown(f"{variable.name} is narrowed by a type test"))
        if binding.kind == "param":
            annotation = binding.node.annotation
            if annotation is not None:
                return self.typed(frames[:-1], annotation)
            around = frames[-2] if len(frames) > 1 else None
            if binding.detail == 0 and around is not None and around.kind == "class":
                return self._self(frames, frame.node)
            return Found(Unknown(f"{variable.name} has no written type"))
        if binding.kind == "annotated":
            return self.typed(frames, binding.detail)
        if binding.kind == "assign":
            return self.made(frames, binding.detail)
        return Found(Unknown(f"{variable.name} has no written type"))

    def _self(self, frames: tuple[Frame, ...], method: Any) -> Found:
        names = {ast.unparse(item).rpartition(".")[2] for item in method.decorator_list}
        if "staticmethod" in names:
            return Found(Unknown("a static method's parameter has no written type"))
        klass = self.klass(frames[-2].file, frames[-2].node, frames[:-2])
        if "classmethod" in names or method.name in ("__new__", "__init_subclass__", "__class_getitem__"):
            return Found(klass)
        return Found(Instance(klass, own=True))

    def made(self, frames: tuple[Frame, ...], value: Any) -> Found:
        if not isinstance(value, ast.Call):
            return Found(Unknown("the receiver's type is not written"))
        found = self.expression(frames, value.func)
        if isinstance(found.ref, Klass):
            if "__new__" in found.ref.frame.bindings:
                return Found(Unknown(f"{found.ref.node.name} has its own __new__"))
            return Found(Instance(found.ref), found.doubt, found.lost)
        return found if isinstance(found.ref, External) else Found(Unknown("a call's result has no written type here"))

    def typed(self, frames: tuple[Frame, ...], annotation: ast.expr) -> Found:
        """The one class an annotation names, `None` apart."""
        if isinstance(annotation, ast.Constant) and isinstance(annotation.value, str):
            try:
                return self.typed(frames, ast.parse(annotation.value.strip(), mode="eval").body)
            except SyntaxError, ValueError, MemoryError, RecursionError:
                return Found(Unknown("an annotation that does not parse"))
        if isinstance(annotation, ast.BinOp) and isinstance(annotation.op, ast.BitOr):
            sides = [side for side in (annotation.left, annotation.right) if not (isinstance(side, ast.Constant) and side.value is None)]
            return self.typed(frames, sides[0]) if len(sides) == 1 else Found(Unknown("a union of types"))
        if isinstance(annotation, ast.Subscript):
            outer = self.expression(frames, annotation.value)
            last = str(outer.ref).rpartition(".")[2] if isinstance(outer.ref, External) else ""
            if last in _WRAPPERS:
                inner = annotation.slice
                return self.typed(frames, inner.elts[0] if isinstance(inner, ast.Tuple) and inner.elts else inner)
            if last in ("type", "Type"):
                inner_type = self.typed(frames, annotation.slice)
                return (
                    Found(inner_type.ref.klass, inner_type.doubt, inner_type.lost) if isinstance(inner_type.ref, Instance) else inner_type
                )
            if last == "Union":
                return Found(Unknown("a union of types"))
            return self.typed(frames, annotation.value)
        found = self.expression(frames, annotation)
        if isinstance(found.ref, Klass):
            return Found(Instance(found.ref), found.doubt, found.lost)
        if isinstance(found.ref, External) and found.ref in ("typing.Any", "typing.Self", "builtins.object"):
            return Found(Unknown(f"the written type is {str(found.ref).rpartition('.')[2]}"))
        return found if isinstance(found.ref, External | Unknown) else Found(Unknown("the written type is not a class of the workspace"))

    def member(self, klass: Klass, name: str) -> Found:
        """A class's own member of a name, with the supertype guard; an inherited one is never claimed."""
        own, held = klass.frame.bindings.get(name, []), self.assigned(klass).get(name, [])
        read, unread = self.chain(klass)
        if not own and not held:
            for above in read:
                if name in above.frame.bindings or name in self.assigned(above):
                    return Found(Unknown(f"inherited from {above.id or above.node.name}"))
            missing = f", and supertype {unread[0]} was not read" if unread else ""
            return Found(Unknown(f"not declared by {klass.node.name}{missing}"))
        declared = [binding for binding in own if binding.kind in ("def", "class")]
        if declared and (held or len(declared) != len(own)):
            return Found(Unknown(f"{klass.node.name} binds {name} more than once"))
        frames = (*klass.frames, klass.frame)
        if own and all(binding.kind == "annotated" for binding in own):
            return self.guarded(self.typed_member(frames, own[0]), klass, name)
        if own:
            return self.guarded(self.bound(frames, name), klass, name)
        annotated = [binding for binding in held if binding.kind == "annotated"]
        if held[0].kind != "other" and len(held) == 1 or len(annotated) == 1:
            return self.guarded(self.typed_member(frames, (annotated or held)[0]), klass, name)
        return Found(Unknown(f"{klass.node.name} sets {name} without one written type"))

    def certainly_other(self, klass: Klass, name: str) -> bool:
        """Whether a member of this class cannot be the target: every class it can come from was read, and none of them owns the target."""
        if name in klass.frame.bindings or name in self.assigned(klass):
            return self.target.id != f"{klass.id}.{name}"
        read, unread = self.chain(klass)
        return not unread and self.target.id not in {f"{above.id}.{name}" for above in read}

    def typed_member(self, frames: tuple[Frame, ...], binding: Binding) -> Found:
        """An attribute as a receiver. As a member it is a variable, so it is never a function or class of its own."""
        if binding.kind == "annotated":
            inner = frames if not isinstance(binding.node, _FUNCTIONS) else frames[:-1]
            return self.typed(inner, binding.detail)
        method = Frame("function", binding.node, frames[-1].file, None, frames[-1])
        return self.made((*frames, method), binding.detail)

    # --- one file's occurrences -----------------------------------------------------------------------------------

    def possible(self, path: str, data: bytes) -> bool:
        """A member of a class is used by name only after a dot, outside its own file."""
        return not self.target.owner or path == self.target.path or self.dotted.search(data) is not None

    def sites(self, path: str, data: bytes) -> Iterator[Site | Place]:
        held = self.workspace.held.get(path)
        file = held if isinstance(held, PyFile) else parse(path, data)
        scan = _Scan(self, file, data)
        scan.names({self.target.name})
        if scan.aliases:
            scan.names(set(scan.aliases))
        yield from scan.found


def _symbol(table: Any, name: str) -> Any:
    try:
        return table.lookup(name) if table is not None else None
    except KeyError:
        return None


def _set_elsewhere(file: PyFile, name: str) -> bool:
    """Whether some function rebinds a module's name with `global`."""
    if not re.search(rf"^\s*global\b[^\n]*\b{re.escape(name)}\b", file.text, re.MULTILINE):
        return False
    pending = list(file.table.get_children())
    while pending:
        table = pending.pop()
        symbol = _symbol(table, name)
        if symbol is not None and symbol.is_declared_global() and symbol.is_assigned():
            return True
        pending += table.get_children()
    return False


def _narrowed(frame: Frame, name: str) -> bool:
    lines = frame.file.text.splitlines()
    text = "\n".join(lines[frame.node.lineno - 1 : frame.node.end_lineno]) if frame.kind == "function" else frame.file.text
    return re.search(rf"\b(?:isinstance|issubclass|type)\(\s*{re.escape(name)}\s*[,)]|\bmatch\s+{re.escape(name)}\s*:", text) is not None


class _Scan:
    """Walks only the parts of a tree that hold a candidate line."""

    def __init__(self, binder: PythonBinder, file: PyFile, data: bytes) -> None:
        self.binder = binder
        self.data = data
        self.starts = [0, *(found.end() for found in re.finditer(rb"\r\n|\r|\n", data))]
        self.file = file
        self.target = binder.target
        self.lines = re.split(r"\r\n|\r|\n", file.text)  # the parser's line ends, not `splitlines`'s
        self.aliases: set[str] = set()
        self.found: list[Site | Place] = []
        self.wanted: set[str] = set()
        self.at: list[int] = []

    def names(self, wanted: set[str]) -> None:
        self.wanted = wanted
        found = {bisect_right(self.starts, match.start()) for name in wanted for match in word(name).finditer(self.data)}
        self.at = sorted(found)
        for node in self.file.tree.body:
            self.visit(node, (self.file.module,))

    def _holds(self, node: Any) -> bool:
        first = getattr(node, "lineno", None)
        if first is None:
            return True
        for item in getattr(node, "decorator_list", ()):
            first = min(first, item.lineno)
        index = bisect_left(self.at, first)
        return index < len(self.at) and self.at[index] <= node.end_lineno

    def place(self, line: int, column: int) -> Place:
        text = self.lines[line - 1]
        return self.file.path, line, column if text.isascii() else len(text.encode()[:column].decode())

    def judge(self, found: Found, line: int, column: int, basis: str, *, statement: bool = False) -> None:
        self.found.append(judged(self.target, found, identity_of(found.ref), self.place(line, column), basis, statement=statement))

    def elsewhere(self, line: int, column: int) -> None:
        self.found.append(self.place(line, column))

    def visit(self, node: Any, frames: tuple[Frame, ...]) -> None:
        if not self._holds(node):
            return
        self.binder.workspace.check()
        if isinstance(node, _FUNCTIONS):
            self._function(node, frames)
        elif isinstance(node, ast.ClassDef):
            self._class(node, frames)
        elif isinstance(node, ast.Lambda):
            for item in ast.walk(node.args):
                if isinstance(item, ast.arg) and item.arg in self.wanted:
                    self.elsewhere(item.lineno, item.col_offset)
            for default in (*node.args.defaults, *filter(None, node.args.kw_defaults)):
                self.visit(default, frames)
            names = {item.arg for item in ast.walk(node.args) if isinstance(item, ast.arg)}
            self.visit(node.body, (*frames, self._inline(node, names)))
        elif isinstance(node, _COMPREHENSIONS):
            names = {
                item.id
                for part in node.generators
                for item in ast.walk(part.target)
                if isinstance(item, ast.Name) and isinstance(item.ctx, ast.Store)
            }
            inner = (*frames, self._inline(node, names))
            for part in ast.iter_child_nodes(node):
                self.visit(part, inner)
        elif isinstance(node, ast.Import | ast.ImportFrom):
            self._import(node)
        elif isinstance(node, ast.Name):
            self._name(node, frames)
        else:
            if isinstance(node, ast.Attribute) and node.attr in self.wanted and node.attr == self.target.name:
                self._attribute(node, frames)
            elif isinstance(node, ast.keyword) and node.arg in self.wanted:
                self.elsewhere(node.lineno, node.col_offset)
            elif isinstance(node, ast.Global | ast.Nonlocal | ast.MatchClass):
                self._text_names(node, frames)
            for child in ast.iter_child_nodes(node):
                self.visit(child, frames)

    def _inline(self, node: Any, names: set[str]) -> Frame:
        frame = Frame("inline", node, self.file, None)
        frame._bindings = {name: [] for name in names}
        return frame

    def _function(self, node: Any, frames: tuple[Frame, ...]) -> None:
        for part in (*node.decorator_list, *node.type_params, node.returns, *node.args.defaults, *node.args.kw_defaults):
            if part is not None:
                self.visit(part, frames)
        for item in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs, node.args.vararg, node.args.kwarg):
            if item is not None:
                if item.arg in self.wanted:
                    self.elsewhere(item.lineno, item.col_offset)
                if item.annotation is not None:
                    self.visit(item.annotation, frames)
        inner = (*frames, Frame("function", node, self.file, None, frames[-1]))
        for part in node.body:
            self.visit(part, inner)

    def _class(self, node: ast.ClassDef, frames: tuple[Frame, ...]) -> None:
        for part in (*node.decorator_list, *node.type_params, *node.bases, *node.keywords):
            self.visit(part, frames)
        inner = (*frames, self.binder.klass(self.file, node, frames).frame)
        for part in node.body:
            self.visit(part, inner)

    def _import(self, node: Any) -> None:
        for alias in node.names:
            if isinstance(node, ast.Import):
                column = alias.col_offset
                for part in alias.name.split("."):
                    if part in self.wanted:
                        self.elsewhere(alias.lineno, column)
                    column += len(part.encode()) + 1
            elif alias.name == self.target.name and self.target.name in self.wanted:
                found = self.binder.imported(self.file, node, alias.name)
                self.judge(found, alias.lineno, alias.col_offset, "import", statement=True)
                if alias.asname and alias.asname != alias.name:
                    self.aliases.add(alias.asname)

    def _name(self, node: ast.Name, frames: tuple[Frame, ...]) -> None:
        if node.id not in self.wanted:
            return
        found = self.binder.name(frames, node.id)
        if isinstance(found.ref, Variable | Module | Folder):
            found = Found(Elsewhere("a variable or a module"))
        elif isinstance(found.ref, External):
            found = Found(Elsewhere("a builtin or a library's name"))
        self.judge(found, node.lineno, node.col_offset, self._basis(frames, node.id))

    def _basis(self, frames: Sequence[Frame], name: str) -> str:
        for depth, frame in enumerate(reversed(frames)):
            if name in frame.bindings and not (frame.kind == "class" and depth):
                return "import" if any(binding.kind == "from" for binding in frame.bindings[name]) else "lexical"
        return "lexical"

    def _attribute(self, node: ast.Attribute, frames: tuple[Frame, ...]) -> None:
        line, column = node.end_lineno or 0, (node.end_col_offset or 0) - len(node.attr.encode())
        if isinstance(node.value, ast.Call) and isinstance(node.value.func, ast.Name) and node.value.func.id == "super":
            self.judge(Found(Unsupported("super()")), line, column, "own-class")
            return
        base = self.binder.expression(frames, node.value)
        if isinstance(base.ref, Module | Folder):
            self.judge(self.binder.expression(frames, node), line, column, "lexical")
            return
        receiver = self.binder.receiver(base)
        if isinstance(receiver.ref, Klass | Instance):
            klass = receiver.ref.klass if isinstance(receiver.ref, Instance) else receiver.ref
            own = isinstance(base.ref, Variable) and base.ref.bindings[0].kind == "param" and base.ref.bindings[0].node.annotation is None
            found = self.binder.member(klass, node.attr).doubted(receiver.doubt, receiver.lost)
            if (
                isinstance(found.ref, Variable | Instance | External)
                or not receiver.doubt
                and self.binder.certainly_other(klass, node.attr)
            ):
                found = Found(Elsewhere("an attribute"), found.doubt, found.lost)
            self.judge(found, line, column, "own-class" if own else "lexical" if isinstance(base.ref, Klass) else "declared-type")
            return
        self.judge(receiver, line, column, "lexical" if isinstance(base.ref, External) else "declared-type")

    def _text_names(self, node: Any, frames: tuple[Frame, ...]) -> None:
        """Names `ast` keeps as plain text."""
        if isinstance(node, ast.MatchClass):
            for name, pattern in zip(node.kwd_attrs, node.kwd_patterns, strict=True):
                if name in self.wanted and (match := self._before(pattern.lineno, pattern.col_offset, name)) is not None:
                    self.judge(Found(Unsupported("a class pattern's attribute")), *match, "declared-type")
            return
        for name in node.names:
            if name in self.wanted and (match := self._before(node.end_lineno, node.end_col_offset, name)) is not None:
                found = (
                    self.binder.name(frames[:1], name) if isinstance(node, ast.Global) else Found(Elsewhere("an enclosing function's name"))
                )
                if isinstance(found.ref, Variable):
                    found = Found(Elsewhere("a variable"))
                self.judge(found, *match, "lexical")

    def _before(self, line: int, column: int, name: str) -> tuple[int, int] | None:
        for number in range(line, max(0, line - 5), -1):
            text = self.lines[number - 1].encode()
            if found := list(word(name).finditer(text[:column] if number == line else text)):
                return number, found[-1].start()
        return None
