"""Merge objects, functions and globals whose representation is identical.

Monomorphisation gives every instantiation its own vtables and functions, even
when T only ever sits behind a pointer, so the emitted code for `List<A>` and
`List<B>` is the same code under two sets of names. This pass finds every
group of IR entities that are indistinguishable and keeps one of each.

EQUIVALENCE is the coarsest partition in which two members agree on their own
shape and refer to equivalent entities at the same positions. It is computed
by partition refinement (Moore): start from groups keyed by shape alone, then
split by the groups of what each member refers to, until nothing splits. That
reaches cycles — a vtable whose methods allocate that same vtable — which a
bottom-up pass cannot. A shape compares locals and labels up to renaming (an
inlined body names its locals by inline counter), types structurally, and
everything else literally.

RUNTIME IDENTITY is only merged where nothing can observe it:
  * An instance test (`ObjectVtableEquals`) observes identity only among the
    classes that can reach it. Over a union of classes that set is the
    union's class members, which the test carries (`among`): the tested
    class must stay apart from each of them, and is otherwise free to merge
    — `Leaf<A>` and `Leaf<B>` may become one object, as long as no single
    union holds both. A test whose set is open (`among` None: an interface
    subject, an interface or enum member) pins its class: any implementor
    could arrive, and the test would start answering true for it.
  * A complex-enum leaf's identity is its `Object.discriminator`, and match
    dispatch compares `VtableDiscriminator(v)` against leaf ids. Those
    comparisons are the only integers the pass reads as identities; every
    other integer (a `$tag` numbering is either positional or global, and the
    IR cannot say which) compares literally, which can only prevent a merge.
    Leaves of the same enum stay in distinct groups, so every dispatch still
    sees distinct ids after the rewrite. Should a discriminator read ever
    appear outside such a comparison, no leaf merges at all.
  * The entry point is pinned.

REFERENCES are exactly what trim counts as references, and trim has just run,
so nothing reachable only through a literal survives to be missed. Every
string field is classified as a reference, a local, a label or a literal; an
unclassified one is a compiler bug, reported rather than guessed at.

THE FILES. Each file describes its own entities, their shapes and what each
refers to, on its own. Only the partition is the program's, as two files can
hold the same code: it reads the descriptions, never the code. Then each file
drops its own merged entities and redirects its own references.

The first member of each group survives, objects before functions before
globals, each file by file; references to the rest are rewritten to it and the
rest are deleted. Runs last, after
every optimisation has seen each function on its own, and not under
--profile, which must attribute time to the functions the source declares.
"""
from __future__ import annotations

import dataclasses
import hashlib
import re
from enum import Enum
from typing import Any, Callable

import codegen.ops as o
import codegen.param as p
import codegen.typedecl as t
from codegen.application_files import ApplicationFile, each_file, scan_each_file
from codegen.gen import Application
from codegen.ir import Function, Global, Object


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------

def merge_identical_representations(files: list[ApplicationFile], profile: bool) -> list[ApplicationFile]:
    """See module docstring. Under --profile the program is left as written."""
    if profile:
        return files
    names = _names(files)
    graph = _graph(names, scan_each_file(files, lambda application: _file_shapes(application, names)))
    return _rewritten(files, names, graph, _refine(graph))


# ---------------------------------------------------------------------------
# Roles: what a string (or an integer) inside the IR refers to
# ---------------------------------------------------------------------------

OBJ, FUN, GLB = "obj", "fun", "glb"   # node kinds, and the roles naming them
VAR, LABEL = "var", "label"           # local names, compared up to renaming
LIT = "lit"                           # compared as written

# (class, field) → role. Tuple-valued fields apply the role to each element;
# a tuple role applies positionally to each element's items. A string field
# absent from here is unclassified — see the module docstring.
_ROLES: dict[tuple[type, str], Any] = {
    (o.Label, "name"): LABEL,
    (o.Jump, "name"): LABEL,
    (o.JumpIf, "label"): LABEL,
    (o.IfTask, "target"): LABEL,
    (o.SwitchJump, "cases"): (None, LABEL),
    (o.Phi, "sources"): (LABEL, None),
    (o.NewObject, "name"): OBJ,
    (p.ObjectVtableEquals, "class_name"): OBJ,
    (p.ObjectField, "object_name"): OBJ,
    (p.ArrayElement, "object_name"): OBJ,
    (p.FieldOffset, "object_name"): OBJ,
    (p.GlobalFunction, "name"): FUN,
    (p.GlobalVariable, "name"): GLB,
    (p.StaticObjectReference, "name"): GLB,
    (o.Abort, "reason"): LIT,
    (p.RuntimeInvoke, "function"): LIT,
    (p.StructField, "field"): LIT,
    (p.String, "value"): LIT,
    (p.NewStruct, "values"): (LIT, None),
    (p.NewStructTyped, "values"): (LIT, None),
    (p.GlobalFunction, "c_symbol"): LIT,
    (p.ObjectVtableEquals, "extern_symbol"): LIT,
    (p.VirtualFunction, "name"): LIT,
    (p.ObjectField, "field"): LIT,
    (p.ArrayElement, "field"): LIT,
    (p.FieldOffset, "field"): LIT,
    (p.ArrayElement, "length_field"): LIT,
    (p.FunctionField, "part"): LIT,
}


def _role(x: Any, f: str) -> Any:
    # An external function's name is a C symbol, not a reference (as in trim).
    if f == "name" and isinstance(x, p.GlobalFunction) and x.external:
        return LIT
    return _ROLES.get((type(x), f))

# A StackVariable's name is free up to renaming, except for the names whose
# spelling carries meaning to a later stage (ssa_validate's scratch slots,
# the receiver, async lowering's state) — those must agree to merge.
_FIXED_VARS = frozenset({"this", "$state", "$completed_task", "$continuation"})
_SCRATCH_PREFIX = re.compile(r"^\$[a-z]+[_$]")


def _var_kind(name: str) -> str:
    if name in _FIXED_VARS:
        return name
    m = _SCRATCH_PREFIX.match(name)
    return m.group(0) if m else ""


# ---------------------------------------------------------------------------
# The program's names, made before the files are described
# ---------------------------------------------------------------------------

Node = tuple[str, str]   # (kind, name)


@dataclasses.dataclass(frozen=True)
class _Names:
    """Every entity of the program: `nodes`, objects before functions before
    globals, each file by file; and `objects`, by name."""
    nodes: dict[Node, None]
    objects: dict[str, Object]
    # A leaf's discriminator id names the leaf, so a dispatch comparison
    # against it is a reference to that object.
    leaf_by_id: dict[int, str]


def _names(files: list[ApplicationFile]) -> _Names:
    applications = [file.application for file in files]
    objects = {name: object_ for application in applications for name, object_ in application.objects.items()}
    nodes = ([(OBJ, name) for name in objects]
             + [(FUN, name) for application in applications for name in application.functions]
             + [(GLB, name) for application in applications for name in application.globals])
    return _Names(dict.fromkeys(nodes), objects,
                  {object_.discriminator: name for name, object_ in objects.items() if object_.discriminator})


# ---------------------------------------------------------------------------
# One file described: a canonical shape and a reference list per node
# ---------------------------------------------------------------------------

class _Ref:
    """Placeholder token where a reference sits in a shape. Its repr cannot
    be mistaken for a literal: a string token's repr is quoted."""
    def __repr__(self) -> str:
        return "<ref>"


_REF = _Ref()


@dataclasses.dataclass(frozen=True)
class _FileShapes:
    """One file's entities, described: each one's `shape`, and the entities it
    refers to, in order. The rest is what the file asks of the partition:
    objects to pin, sets of objects an instance test must tell apart (see
    `among`), and whether it reads a discriminator outside `== id`."""
    shape: dict[Node, bytes]
    references: dict[Node, tuple[Node, ...]]
    pinned: set[Node]
    separations: list[frozenset[str]]
    stray_discriminator: bool


def _file_shapes(application: Application, names: _Names) -> _FileShapes:
    type_texts: dict[t.Type, str] = {}

    def described_object(object_: Object) -> _Canon:
        canon = _Canon(names, type_texts)
        if object_.is_foreign:
            canon.pinned.add((OBJ, object_.name))
        canon.emit(object_.fields)
        canon.emit(object_.length_field, LIT)
        canon.emit(object_.capacity_field, LIT)
        canon.emit((object_.is_foreign, object_.is_mutable, object_.is_pinnable, object_.is_shareable,
                    object_.discriminator != 0))
        canon.emit(object_.extends, OBJ)
        canon.emit(object_.functions, (LIT, FUN))
        return canon

    def described_function(function: Function) -> _Canon:
        # Parameters are positional; locals are named by first use, and their
        # declarations compare as a set — declaration order means nothing.
        canon = _Canon(names, type_texts)
        canon.tokens.append(tuple((canon.var(name), canon.ty(type_)) for name, type_ in function.params.fields))
        canon.emit(function.foreign_symbol, LIT)
        canon.emit((function.result, function.sync, function.tail, function.bypass_async, function.inline,
                    function.future))
        canon.emit(function.ops)
        for name, _ in function.stack_vars.fields:
            canon.var(name)
        canon.close_sets()
        canon.tokens.append(tuple(sorted(
            (canon.var(name), canon.ty(type_)) for name, type_ in function.stack_vars.fields)))
        return canon

    def described_global(global_: Global) -> _Canon:
        canon = _Canon(names, type_texts)
        # Interned string literals are left out of the GC root set by name.
        canon.emit((global_.type, global_.name.startswith("$strings::")))
        canon.emit(global_.init)
        canon.emit(global_.object_name, OBJ)
        return canon

    described: dict[Node, _Canon] = {
        **{(OBJ, name): described_object(object_) for name, object_ in application.objects.items()},
        **{(FUN, name): described_function(function) for name, function in application.functions.items()},
        **{(GLB, name): described_global(global_) for name, global_ in application.globals.items()}}
    # A shape is held as a 128-bit digest of its tokens' repr: the whole
    # program's token tuples at once would cost more than the IR itself.
    # Types enter by their own equality (see _type_text), so the repr of
    # everything else is at least as discriminating as tuple equality, and a
    # digest can only split what equality joins.
    return _FileShapes(
        shape={node: hashlib.blake2b(repr((node[0], canon.tokens)).encode(), digest_size=16).digest()
               for node, canon in described.items()},
        references={node: tuple(canon.references) for node, canon in described.items()},
        pinned=set().union(*(canon.pinned for canon in described.values())),
        separations=[separation for canon in described.values() for separation in canon.separations],
        stray_discriminator=any(canon.stray_discriminator for canon in described.values()))


def _type_text(value: Any) -> str:
    """A type as text, by its own equality: a repr would also print the fields
    equality ignores (FunctionPointer.sync, a refinement)."""
    if isinstance(value, t.Type):
        fields = ",".join(_type_text(getattr(value, field)) for field in _fields(type(value), compared=True))
        return f"{type(value).__name__}({fields})"
    if isinstance(value, tuple):
        return f"({','.join(_type_text(item) for item in value)})"
    return repr(value)


class _Canon:
    """Flattens one node into tokens. Each class emits a fixed field sequence
    and each container its length first, so the flat form is unambiguous."""

    def __init__(self, names: _Names, type_texts: dict[t.Type, str]):
        self.names = names
        self.type_texts = type_texts   # the file's types as text, each made once
        self.pinned: set[Node] = set()
        self.separations: list[frozenset[str]] = []
        self.stray_discriminator = False
        self.tokens: list = []
        self.references: list[Node] = []
        self.vars: dict[str, tuple] = {}
        self.labels: dict[str, int] = {}
        self.sets: list = []

    def var(self, name: str) -> tuple:
        v = self.vars.get(name)
        if v is None:
            v = self.vars[name] = (len(self.vars), _var_kind(name))
        return v

    def close_sets(self) -> None:
        """Encode the deferred saved_vars sets, once every local has its
        number from an ordered position. One that appears nowhere else is
        numbered by name — deterministic, if more conservative."""
        for x in self.sets:
            for name in sorted(v.name for v in x):
                self.var(name)
        self.tokens.append(tuple(tuple(sorted((self.var(v.name), self.ty(v.type)) for v in x))
                                 for x in self.sets))

    def ty(self, x: t.Type) -> tuple:
        text = self.type_texts.get(x)
        if text is None:
            text = self.type_texts[x] = _type_text(x)
        return ("Y", text)

    def emit(self, x: Any, role: Any = None) -> None:
        if isinstance(x, str):
            self.__string(x, role)
        elif isinstance(x, tuple):
            self.tokens.append(("T", len(x)))
            for item in x:
                if isinstance(role, tuple):
                    for part, r in zip(item, role):
                        self.emit(part, r)
                else:
                    self.emit(item, role)
        elif isinstance(x, (set, frozenset)):
            # saved_vars: an unordered set, so it may not number a local —
            # its iteration order is hash-seeded. Encoded by close_sets.
            self.tokens.append(("S", len(self.sets)))
            self.sets.append(x)
        elif isinstance(x, t.Type):
            self.tokens.append(self.ty(x))
        elif x is None or isinstance(x, (bool, int, float, Enum)):
            self.tokens.append(x)
        elif isinstance(x, p.StackVariable):
            self.tokens.append(("V", self.var(x.name), self.ty(x.type)))
        elif isinstance(x, p.IntegerEqualsConstant) and isinstance(x.value, p.VtableDiscriminator):
            self.tokens.append(p.IntegerEqualsConstant)
            self.tokens.append(p.VtableDiscriminator)
            self.__dataclass(x.value)
            leaf = self.names.leaf_by_id.get(x.const_val)
            if leaf is None:
                self.tokens.append(x.const_val)
            else:
                self.__ref(OBJ, leaf)
        elif dataclasses.is_dataclass(x):
            if isinstance(x, p.VtableDiscriminator):
                self.stray_discriminator = True
            self.tokens.append(type(x))
            self.__dataclass(x)
        else:
            raise TypeError(f"representation_dedup: unexpected IR value {x!r}")

    def __dataclass(self, x: Any) -> None:
        cls = type(x)
        if cls is p.ObjectVtableEquals and x.class_name is not None:
            if x.among is None:
                self.pinned.add((OBJ, x.class_name))
            else:
                self.separations.append(frozenset((x.class_name, *x.among)))
        for f in _fields(cls, compared=True):
            self.emit(getattr(x, f), _role(x, f))

    def __string(self, s: str, role: Any) -> None:
        if role == VAR:
            self.tokens.append(self.var(s))
        elif role == LABEL:
            self.tokens.append(("L", self.labels.setdefault(s, len(self.labels))))
        elif role in (OBJ, FUN, GLB) and (role, s) in self.names.nodes:
            self.__ref(role, s)
        elif role in (OBJ, FUN, GLB, LIT):
            self.tokens.append(s)
        else:
            raise TypeError(f"representation_dedup: unclassified string field holding {s!r}")

    def __ref(self, kind: str, name: str) -> None:
        self.tokens.append(_REF)
        self.references.append((kind, name))


_FIELDS: dict[tuple[type, bool], tuple[str, ...]] = {}


def _fields(cls: type, compared: bool = False) -> tuple[str, ...]:
    """A node class's fields; `compared` keeps only those that take part in
    its equality (a compare=False field such as ObjectField.fresh is a
    refinement of the same value, as for types)."""
    fs = _FIELDS.get((cls, compared))
    if fs is None:
        fs = _FIELDS[cls, compared] = tuple(
            f.name for f in dataclasses.fields(cls) if f.compare or not compared)
    return fs


# ---------------------------------------------------------------------------
# The graph: every file's descriptions, and what must stay apart
# ---------------------------------------------------------------------------

@dataclasses.dataclass(frozen=True)
class _Graph:
    """Every node of the program, its shape and what it refers to; the nodes
    that merge with nothing; and, for each node that has any, the nodes it
    must never share a group with."""
    nodes: list[Node]
    shape: dict[Node, bytes]
    references: dict[Node, tuple[Node, ...]]
    pinned: set[Node]
    conflicts: dict[Node, set[Node]]


def _graph(names: _Names, described: list[_FileShapes]) -> _Graph:
    pinned: set[Node] = {(FUN, "__entrypoint__")}.union(*(file.pinned for file in described))
    if any(file.stray_discriminator for file in described):
        pinned.update((OBJ, name) for name in names.leaf_by_id.values())
    return _Graph(
        nodes=list(names.nodes),
        shape={node: shape for file in described for node, shape in file.shape.items()},
        references={node: references for file in described for node, references in file.references.items()},
        pinned=pinned,
        conflicts=_conflicts(names, [separation for file in described for separation in file.separations]))


def _conflicts(names: _Names, separations: list[frozenset[str]]) -> dict[Node, set[Node]]:
    """Which nodes each node must never share a group with: the other leaves of
    its enum (a dispatch compares their ids), and the other classes of any
    union an instance test separates it within."""
    conflicts: dict[Node, set[Node]] = {}

    def apart(nodes: list[Node]) -> None:
        for node in nodes:
            conflicts.setdefault(node, set()).update(other for other in nodes if other != node)

    by_parent: dict[tuple[str, ...], list[Node]] = {}
    for name, object_ in names.objects.items():
        if object_.discriminator:
            by_parent.setdefault(object_.extends, []).append((OBJ, name))
    for leaves in by_parent.values():
        apart(leaves)
    for separation in separations:
        apart([(OBJ, name) for name in sorted(separation) if name in names.objects])
    return conflicts


# ---------------------------------------------------------------------------
# Partition refinement
# ---------------------------------------------------------------------------

def _refine(graph: _Graph) -> dict[Node, int]:
    """Group id per node: the coarsest partition that agrees on shape, on the
    groups of references, and keeps pinned nodes and sibling leaves apart."""
    groups = _number(graph.nodes, lambda n: ("pinned", n) if n in graph.pinned else graph.shape[n])
    while True:
        while True:
            refined = _number(graph.nodes, lambda n: (
                groups[n], tuple(groups[r] for r in graph.references[n])))
            if len(set(refined.values())) == len(set(groups.values())):
                break
            groups = refined
        separated = _separate_siblings(graph, groups)
        if separated is None:
            return groups
        groups = separated


def _number(nodes: list[Node], key: Callable[[Node], Any]) -> dict[Node, int]:
    ids: dict[Any, int] = {}
    return {n: ids.setdefault(key(n), len(ids)) for n in nodes}


def _separate_siblings(graph: _Graph, groups: dict[Node, int]) -> dict[Node, int] | None:
    """Split any group holding two nodes that must stay apart — two leaves of
    one enum (a dispatch must still see a distinct id per leaf), or two
    classes an instance test tells apart. Each such node goes to the first
    sub-group holding none of its conflicts, in graph order. None when
    nothing splits."""
    members: dict[int, list[Node]] = {}
    for n in graph.nodes:
        if n in graph.conflicts:
            members.setdefault(groups[n], []).append(n)
    split: dict[Node, int] = {}
    for nodes in members.values():
        for n in nodes:
            used = {split[m] for m in graph.conflicts[n] if m in split and groups[m] == groups[n]}
            split[n] = next(i for i in range(len(used) + 1) if i not in used)
    if not any(split.values()):
        return None
    return _number(graph.nodes, lambda n: (groups[n], split.get(n, 0)))


# ---------------------------------------------------------------------------
# Rewrite: keep the first member of each group, redirect the rest to it
# ---------------------------------------------------------------------------

def _rewritten(files: list[ApplicationFile], names: _Names, graph: _Graph,
               groups: dict[Node, int]) -> list[ApplicationFile]:
    survivor: dict[int, Node] = {}
    for node in graph.nodes:
        survivor.setdefault(groups[node], node)
    renames: dict[str, dict[str, str]] = {OBJ: {}, FUN: {}, GLB: {}}
    for node in graph.nodes:
        kept = survivor[groups[node]]
        if kept != node:
            renames[node[0]][node[1]] = kept[1]
    if not any(renames.values()):
        return files
    ids = {object_.discriminator: names.objects[renames[OBJ][name]].discriminator
           for name, object_ in names.objects.items() if object_.discriminator and name in renames[OBJ]}
    renamer = _Renamer(renames, ids)

    def redirected(application: Application) -> Application:
        return Application(
            objects={name: renamer.object(object_) for name, object_ in application.objects.items()
                     if name not in renames[OBJ]},
            functions={name: renamer.function(function) for name, function in application.functions.items()
                       if name not in renames[FUN]},
            globals={name: renamer.global_(global_) for name, global_ in application.globals.items()
                     if name not in renames[GLB]})

    return each_file(files, redirected)


class _Renamer:
    def __init__(self, renames: dict[str, dict[str, str]], ids: dict[int, int]):
        self.renames = renames
        self.ids = ids

    def object(self, obj: Object) -> Object:
        return dataclasses.replace(
            obj,
            extends=tuple(self.name(e, OBJ) for e in obj.extends),
            functions=tuple((slot, self.name(f, FUN)) for slot, f in obj.functions))

    def function(self, fn: Function) -> Function:
        return dataclasses.replace(fn, ops=tuple(self.value(op) for op in fn.ops))

    def global_(self, gv: Global) -> Global:
        return dataclasses.replace(
            gv,
            init=self.value(gv.init),
            object_name=self.name(gv.object_name, OBJ))

    def name(self, s: str | None, kind: str) -> str | None:
        return None if s is None else self.renames[kind].get(s, s)

    def value(self, x: Any) -> Any:
        """Rebuild `x` with every reference redirected; unchanged parts are
        returned as they are."""
        if isinstance(x, tuple):
            items = tuple(self.value(i) for i in x)
            return x if all(a is b for a, b in zip(items, x)) else items
        if not dataclasses.is_dataclass(x) or isinstance(x, (t.Type, p.StackVariable)):
            return x
        cls = type(x)
        changes = {}
        for f in _fields(cls):
            old = getattr(x, f)
            role = _role(x, f)
            new = self.name(old, role) if role in (OBJ, FUN, GLB) else self.value(old)
            if new is not old:
                changes[f] = new
        if isinstance(x, p.IntegerEqualsConstant) and isinstance(x.value, p.VtableDiscriminator):
            leaf_id = self.ids.get(x.const_val, x.const_val)
            if leaf_id != x.const_val:
                changes["const_val"] = leaf_id
        return dataclasses.replace(x, **changes) if changes else x
