"""
Sync inference pass.

After inlining and devirtualisation, before task lowering: prove which
functions — and which function VALUES — can never suspend, and record it on
the IR so the task lowering can make a call through a sync value a plain
call (no basic-block split, no resume case, no test of its result).

The fact lives on the function-value type: `FunctionPointer.sync`. Every call is
a call through a function value, so one rule decides every call site:
`op.function.get_type().sync`. `GlobalFunction.sync` / `VirtualFunction.sync`
answer for a constant function value; a StackVariable / ObjectField / GlobalVariable
answers through its type.

The flow
--------
One optimistic dataflow over two kinds of node:

  * a FUNCTION — "may suspend" — and its MAYBE_ASYNC twin: "may suspend
    other than by calling its own function parameters";
  * a function-typed LOCATION — an SSA variable, a parameter (a variable
    fed by its callers), a function result, an object field, a global.

Every node starts sync and can only FALL; a node falls when any of its
sources falls:

  function F     every call's sources (tail calls too: F returns the
                 callee's task); being foreign or hand-built
                 (`bypass_async`) without `sync` makes F fall outright
  maybe_async F  the same, except a call of one of F's own function
                 parameters — called, or handed on to a callee — does not
                 count. F is MAYBE_ASYNC when this holds but F falls: it keeps
                 its suspension points, yet a call of it whose function
                 arguments are all sync returns a value
  GlobalFunction the function it names
  VirtualFunction every implementation (none known = unknown)
  SSA variable   its definitions: Move source, Phi = AND of every incoming
                 value, a direct/virtual call's register = the callees'
                 results
  parameter      the matching argument at every direct call site; a virtual
                 site feeds every implementation
  result of F    every `Return` value
  object field   every store into it program-wide, static initialisers
                 included; base- and derived-class views of one field are
                 one node

A call's sources: for a direct or virtual call, every callee's maybe_async
node and the function arguments handed to it; for any other call, its
function value. A call is sync when all of its sources are — decided per
SITE, so one maybe_async function is sync at some call sites and not others.
"Its own parameter" includes a variable that only ever holds one: the loop
variable a [tail] lowering carries the parameter round in.

Anything the flow cannot see is UNKNOWN and makes its dependent fall
outright: the parameters of an address-taken function (called from sites
the IR cannot enumerate — `trim.address_taken_functions`), a call result
through a non-constant function value, closures read out of aggregates,
arrays and union slots (StructField / ArrayElement / MakeFunction), and fields of
foreign (runtime-owned) objects.

THE FILES. Each node belongs to the file that holds its function, object or
global. A file finds the edges of its own functions, objects and globals, and
hands each to the file its source belongs to. Then the files follow the falls in
rounds, as trim follows references: each follows the falls that arrived in it to
all they reach among its own nodes, and leaves the nodes it meets in other files
to those files, for the next round.

Each node falls at most once, so the walk is linear. Starting
optimistic makes it the GREATEST fixpoint: a recursive function that
reaches no source of suspension is proven sync. A suspension has to start
at a source, so this is sound.

A function the programmer marked `[sync]` (or a hand-built one authored
sync) is trusted and never falls; a may-suspend call inside it keeps the test
of its result, and a running task aborts.

Materialisation: `fn.sync`, `sync` on every GlobalFunction/VirtualFunction
reference, and `FunctionPointer(sync=...)` on every function-typed StackVariable,
ObjectField, GlobalVariable, parameter / stack-variable declaration and object
field declaration.
"""

from __future__ import annotations

import dataclasses
import functools
from typing import Callable

import lowering.trim as trim
from codegen.application_files import (ApplicationFile, each_file, entity_files, program_application, scan_each_file,
                                       scan_each_file_to_list)
from codegen.gen import Application
from codegen.ir import Function, Object
from codegen.ops import Call, Move, Operation, Phi, Return
from codegen.param import (
    GlobalFunction, GlobalVariable, NewStruct, NewStructTyped, NullPointer,
    ObjectField, RValue, StackVariable, StructField, VirtualFunction,
    ZeroOf,
)
from codegen.typedecl import FunctionPointer, Struct, Type


def infer_sync(files: list[ApplicationFile]) -> list[ApplicationFile]:
    """See the module docstring."""
    tables = _tables(files)
    flows = scan_each_file(files, lambda application: _file_flow(application, tables))
    fallen = _fallen_nodes(flows, tables.file_of)

    def is_sync(node: Node) -> bool:
        return node not in fallen[tables.file_of[node[1]]]

    return each_file(files, lambda application: _materialised(application, tables, is_sync))


# ══ function-typed leaves of a type ═════════════════════════════════════════

Path = tuple[str, ...]


def _fun_paths(type_: Type) -> tuple[Path, ...]:
    """The field paths to every function-typed leaf of `type_`: `((),)` for a
    function itself, `(("_0",), ("p", "f"))` for a struct holding two. The
    flag follows the value wherever the type nests it — a closure riding in
    a tuple or a flattened class is still tracked."""
    if isinstance(type_, FunctionPointer):
        return ((),)
    if isinstance(type_, Struct):
        return tuple((name,) + path for name, field_type in type_.fields for path in _fun_paths(field_type))
    return ()


def _retype(type_: Type, is_sync: Callable[[Path], bool]) -> Type:
    """`type_` with each function-typed leaf flagged `is_sync(path)`."""
    if isinstance(type_, FunctionPointer):
        return dataclasses.replace(type_, sync=is_sync(()))
    if isinstance(type_, Struct) and _fun_paths(type_):
        return dataclasses.replace(type_, fields=tuple(
            (name, _retype(field_type, lambda path, name=name: is_sync((name,) + path)))
            for name, field_type in type_.fields))
    return type_


# ══ the nodes ═══════════════════════════════════════════════════════════════

# A node of the flow — plain tuples, the second item the function, object or
# global the node belongs to. A function: ("fn", name), and its maybe_async
# twin ("mfn", name). A function-typed leaf of a location, addressed by its
# field path within the location's type: ("var", function, name, path),
# ("result", function, path), ("field", object, field, path) — the object being
# the class representative — and ("global", name, path).
Node = tuple


@dataclasses.dataclass(frozen=True)
class _Tables:
    """What a file reads of the rest of the program, made before the files
    start: the program view, the functions behind each virtual slot, the
    representative of each field that several classes see, the functions whose
    address is taken, and the position of the file that holds each entity."""
    program: Application
    virtual_implementations: dict[str, tuple[str, ...]]
    field_class: dict[tuple[str, str], tuple[str, str]]
    address_taken: set[str]
    file_of: dict[str, int]

    def field_node(self, object_name: str, field: str, path: Path) -> Node:
        return ("field",) + self.field_class.get((object_name, field), (object_name, field)) + (path,)

    def callees(self, reference: RValue) -> tuple[str, ...] | None:
        """The functions a call through `reference` can reach, or None when
        the IR cannot enumerate them."""
        match reference:
            case GlobalFunction(name=name) if name in self.program.functions:
                return (name,)
            case VirtualFunction(name=name):
                implementations = self.virtual_implementations.get(name, ())
                known = implementations and all(target in self.program.functions for target in implementations)
                return implementations if known else None
        return None

    def sources(self, function_name: str, value: RValue, path: Path) -> list[Node] | None:
        """The nodes the function-typed leaf `path` of `value` reads, or
        None when it is unknown. A null function holds no function: it
        constrains nothing."""
        match value:
            case GlobalFunction() | VirtualFunction() if path == ():
                targets = self.callees(value)
                return None if targets is None else [("fn", target) for target in targets]
            case StackVariable(name=name):
                return [("var", function_name, name, path)]
            case ObjectField(object_name=object_, field=field):
                return [self.field_node(object_, field, path)]
            case GlobalVariable(name=name):
                return [("global", name, path)]
            case StructField(struct=inner, field=field):
                return self.sources(function_name, inner, (field,) + path)
            case NewStruct(values=values) | NewStructTyped(values=values) if path:
                matching = [held for name, held in values if name == path[0]]
                return self.sources(function_name, matching[0], path[1:]) if matching else []
            case NullPointer() | ZeroOf():
                return []
        return None

    def location(self, function_name: str, target: RValue, path: Path) -> Node | None:
        """The node the function-typed leaf `path` of a WRITE lands in, or
        None for a location whose reads are unknown anyway (an array
        element)."""
        match target:
            case StackVariable(name=name):
                return ("var", function_name, name, path)
            case ObjectField(object_name=object_, field=field):
                return self.field_node(object_, field, path)
            case GlobalVariable(name=name):
                return ("global", name, path)
        return None

    def call_sources(self, function_name: str, op: Call, is_own: Callable[[RValue], bool]
                     ) -> list[tuple[list[Node] | None, bool]]:
        """What `op` suspends through: groups of sources (None = unknown),
        each paired with whether it counts against the caller's
        maybe_async node — a group that is just one of the caller's own
        function parameters (`is_own`) does not."""
        targets = self.callees(op.function)
        if targets is None:
            return [(self.sources(function_name, op.function, ()), not is_own(op.function))]
        groups: list[tuple[list[Node] | None, bool]] = [([("mfn", target)], True) for target in targets]
        for target in targets:
            callee = self.program.functions[target]
            if callee.sync:
                continue          # trusted: no argument can make it suspend
            parameters = callee.params.fields[1:]
            function_leaves = [(parameter, path) for parameter, type_ in parameters for path in _fun_paths(type_)]
            if not function_leaves:
                continue
            if not isinstance(op.parameters, NewStruct):
                groups.append((None, True))
                continue
            arguments = {parameter: argument
                         for (_, argument), (parameter, _) in zip(op.parameters.values, parameters)}
            for parameter, path in function_leaves:
                argument = arguments.get(parameter)
                groups.append((None if argument is None else self.sources(function_name, argument, path),
                               not (path == () and argument is not None and is_own(argument))))
        return groups


def _tables(files: list[ApplicationFile]) -> _Tables:
    slots = scan_each_file_to_list(
        files, lambda application: [slot for object_ in application.objects.values() for slot in object_.functions])
    implementations: dict[str, set[str]] = {}
    for virtual_name, global_name in slots:
        implementations.setdefault(virtual_name, set()).add(global_name)
    program = program_application(files)
    return _Tables(program, {name: tuple(sorted(targets)) for name, targets in implementations.items()},
                   _field_classes(program.objects), trim.address_taken_functions(files), entity_files(files))


# ══ a function's own function parameters ════════════════════════════════════

def _param_aliases(function: Function) -> set[str]:
    """The function-typed parameters of `function`, and every variable whose
    every definition is a Move or Phi from one of them — the greatest such
    set, so a loop variable fed by the parameter and by itself qualifies."""
    definitions: dict[str, list[RValue | None]] = {}
    for op in function.ops:
        match op:
            case Move(target=StackVariable(name=name), source=source):
                definitions.setdefault(name, []).append(source)
            case Phi(target=StackVariable(name=name), sources=sources):
                definitions.setdefault(name, []).extend(source for _, source in sources)
            case _:
                for written in op.get_live_vars()[1]:
                    definitions.setdefault(written.name, []).append(None)
    alias = set(definitions) | {parameter for parameter, type_ in function.params.fields
                                if isinstance(type_, FunctionPointer) and parameter not in definitions}
    changed = True
    while changed:
        changed = False
        for name, sources in definitions.items():
            if name in alias and not all(
                    isinstance(source, StackVariable) and source.name in alias for source in sources):
                alias.discard(name)
                changed = True
    return alias


# ══ field classes ═══════════════════════════════════════════════════════════

def _field_classes(objects: dict[str, Object]) -> dict[tuple[str, str], tuple[str, str]]:
    """Union the base- and derived-class views of every field holding a
    function — an `ObjectField` may name either class for the same slot —
    mapping each (object, field) to one representative."""
    parent: dict[tuple[str, str], tuple[str, str]] = {}

    def find(field: tuple[str, str]) -> tuple[str, str]:
        while parent.setdefault(field, field) != field:
            field = parent[field]
        return field

    def fun_fields(object_: Object) -> set[str]:
        return {name for name, type_ in object_.fields.fields if _fun_paths(type_)}

    for object_ in objects.values():
        for field in fun_fields(object_):
            for ancestor in object_.extends:
                if ancestor in objects and field in fun_fields(objects[ancestor]):
                    own, inherited = find((object_.name, field)), find((ancestor, field))
                    if own != inherited:
                        parent[max(own, inherited)] = min(own, inherited)
    return {field: find(field) for field in parent}


# ══ one file's flow ═════════════════════════════════════════════════════════

@dataclasses.dataclass(frozen=True)
class _FileFlow:
    """What one file's functions, objects and globals say of the flow. `edges`:
    what falls when each source does. `falls`: the nodes that fall outright.
    Both by the position of the file the source, or the fallen node, belongs
    to. `pinned`: the nodes of the file's own trusted functions, which never
    fall."""
    edges: dict[int, dict[Node, list[Node]]]
    falls: dict[int, set[Node]]
    pinned: frozenset[Node]


def _file_flow(application: Application, tables: _Tables) -> _FileFlow:
    edges: dict[int, dict[Node, list[Node]]] = {}
    falls: dict[int, set[Node]] = {}

    def fall(node: Node) -> None:
        falls.setdefault(tables.file_of[node[1]], set()).add(node)

    def fall_all(type_: Type, node_of: Callable[[Path], Node]) -> None:
        for path in _fun_paths(type_):
            fall(node_of(path))

    def flow(sources: list[Node] | None, destination: Node | None) -> None:
        """`destination` falls if any of `sources` falls; unknown sources fall
        it now."""
        if destination is None:
            return
        if sources is None:
            fall(destination)
            return
        for source in sources:
            edges.setdefault(tables.file_of[source[1]], {}).setdefault(source, []).append(destination)

    def assign(function_name: str, target: RValue, value: RValue) -> None:
        """Every function-typed leaf of `target` reads the same leaf of
        `value`."""
        for path in _fun_paths(target.get_type()):
            flow(tables.sources(function_name, value, path), tables.location(function_name, target, path))

    def feed_params(callee: str, arguments: RValue, caller: str) -> None:
        target = tables.program.functions[callee]
        if not isinstance(arguments, NewStruct):
            for parameter, type_ in target.params.fields[1:]:
                fall_all(type_, lambda path, parameter=parameter: ("var", callee, parameter, path))
            return
        for (_, argument), (parameter, type_) in zip(arguments.values, target.params.fields[1:]):
            for path in _fun_paths(type_):
                flow(tables.sources(caller, argument, path), ("var", callee, parameter, path))

    def call_edges(function_name: str, op: Call, is_own: Callable[[RValue], bool]) -> None:
        # The function can suspend iff one of its calls can.
        for sources, counts_against_maybe in tables.call_sources(function_name, op, is_own):
            flow(sources, ("fn", function_name))
            if counts_against_maybe:
                flow(sources, ("mfn", function_name))
        targets = tables.callees(op.function)
        if targets is not None:
            for target in targets:
                feed_params(target, op.parameters, function_name)
        if op.register is not None:
            for path in _fun_paths(op.register.get_type()):
                flow(None if targets is None else [("result", target, path) for target in targets],
                     tables.location(function_name, op.register, path))

    def op_edges(function_name: str, op: Operation, is_own: Callable[[RValue], bool]) -> None:
        match op:
            case Call():
                call_edges(function_name, op, is_own)
            case Move(target=target, source=source):
                assign(function_name, target, source)
            case Phi(target=target, sources=sources):
                for _, source in sources:
                    assign(function_name, target, source)
            case Return(value=value):
                for path in _fun_paths(value.get_type()):
                    flow(tables.sources(function_name, value, path), ("result", function_name, path))
            case _:
                # Any other op that defines a variable holding a function
                # is not modelled: unknown.
                for written in op.get_live_vars()[1]:
                    fall_all(written.get_type(), lambda path, name=written.name: ("var", function_name, name, path))

    def function_edges(name: str, function: Function) -> None:
        aliases = functools.cache(lambda: _param_aliases(function))

        def is_own(value: RValue) -> bool:
            return isinstance(value, StackVariable) and value.name in aliases()

        if (function.foreign_symbol is not None or function.bypass_async
                or name == "__entrypoint__"):
            fall(("fn", name))
            fall(("mfn", name))
        if function.foreign_symbol is not None:
            fall_all(function.result, lambda path: ("result", name, path))
        if name in tables.address_taken or function.foreign_symbol is not None or name == "__entrypoint__":
            for parameter, type_ in function.params.fields:
                fall_all(type_, lambda path, parameter=parameter: ("var", name, parameter, path))
        for op in function.ops:
            op_edges(name, op, is_own)

    for name, function in application.functions.items():
        function_edges(name, function)

    for object_ in application.objects.values():
        if object_.is_foreign:
            for field, type_ in object_.fields.fields:
                fall_all(type_, lambda path, name=object_.name, field=field: tables.field_node(name, field, path))

    for global_ in application.globals.values():
        if global_.init is None:
            continue
        if global_.object_name and isinstance(global_.init, NewStruct):
            # A static object instance: its initialiser stores each field.
            for field, value in global_.init.values:
                for path in _fun_paths(value.get_type()):
                    flow(tables.sources("", value, path), tables.field_node(global_.object_name, field, path))
        else:
            assign("", GlobalVariable(global_.type, global_.name), global_.init)

    pinned = frozenset(node for name, function in application.functions.items() if function.sync
                       for node in (("fn", name), ("mfn", name)))
    return _FileFlow(edges, falls, pinned)


# ══ following the falls ═════════════════════════════════════════════════════

@dataclasses.dataclass(frozen=True)
class _FileFalls:
    """One file in the walk, and its position. `dependents`: what falls when
    each of its nodes does. `pinned`: its nodes that never fall. `fallen`: its
    nodes that have fallen. `arriving`: those of its nodes that other files met
    last round, not followed yet. `leaving`: the nodes of other files that it
    met this round, by the position of the file each belongs to."""
    position: int
    dependents: dict[Node, list[Node]]
    pinned: frozenset[Node]
    fallen: frozenset[Node]
    arriving: frozenset[Node]
    leaving: dict[int, set[Node]]


def _fallen_nodes(flows: list[_FileFlow], file_of: dict[str, int]) -> list[frozenset[Node]]:
    """Each file's nodes that fall, in file order."""
    def starting(position: int, own: _FileFlow) -> _FileFalls:
        """A file at the start of the walk, with the edges out of its own
        nodes that every file found, and the falls."""
        dependents: dict[Node, list[Node]] = {}
        for flow in flows:
            for source, destinations in flow.edges.get(position, {}).items():
                dependents.setdefault(source, []).extend(destinations)
        arriving = frozenset().union(*(flow.falls.get(position, ()) for flow in flows)) - own.pinned
        return _FileFalls(position, dependents, own.pinned, frozenset(), arriving, {})

    walks = [starting(position, own) for position, own in enumerate(flows)]
    while any(walk.arriving for walk in walks):
        followed = [_followed(walk, file_of) for walk in walks]
        walks = [_with_arrivals(walk, followed) for walk in followed]
    return [walk.fallen for walk in walks]


def _followed(walk: _FileFalls, file_of: dict[str, int]) -> _FileFalls:
    """`walk` once its arriving nodes are followed to all that fall with them
    within the file."""
    fallen = set(walk.fallen | walk.arriving)
    leaving: dict[int, set[Node]] = {}
    work = list(walk.arriving)
    while work:
        for dependent in walk.dependents.get(work.pop(), ()):
            position = file_of[dependent[1]]
            if position != walk.position:
                leaving.setdefault(position, set()).add(dependent)
            elif dependent not in fallen and dependent not in walk.pinned:
                fallen.add(dependent)
                work.append(dependent)
    return dataclasses.replace(walk, fallen=frozenset(fallen), arriving=frozenset(), leaving=leaving)


def _with_arrivals(walk: _FileFalls, followed: list[_FileFalls]) -> _FileFalls:
    """`walk` with its nodes that the files met this round, but for those that
    have fallen already or never do, arriving for the next."""
    met = frozenset().union(*(other.leaving.get(walk.position, ()) for other in followed))
    return dataclasses.replace(walk, arriving=met - walk.fallen - walk.pinned)


# ══ recording the answers ═══════════════════════════════════════════════════

def _materialised(application: Application, tables: _Tables, is_sync: Callable[[Node], bool]) -> Application:
    """One file's functions and objects with every answer written on them."""
    def retype_struct(struct: Struct, node_of: Callable[[str, Path], Node]) -> Struct:
        """Each field's function leaves flagged from `node_of(field, path)`."""
        return dataclasses.replace(struct, fields=tuple(
            (name, _retype(type_, lambda path, name=name: is_sync(node_of(name, path))))
            for name, type_ in struct.fields))

    def call_is_sync(function_name: str, op: Call) -> bool:
        """Whether every group of the call's sources is sync. Which groups
        count against maybe_async plays no part, so no parameter is "own"."""
        return all(sources is not None and all(is_sync(source) for source in sources)
                   for sources, _ in tables.call_sources(function_name, op, lambda _value: False))

    def materialise(function: Function) -> Function:
        def replacer(value: RValue) -> RValue:
            match value:
                case GlobalFunction() | VirtualFunction():
                    targets = tables.callees(value)
                    return dataclasses.replace(value, sync=targets is not None and all(
                        is_sync(("fn", target)) for target in targets))
                case StackVariable(name=name) if _fun_paths(value.type):
                    return dataclasses.replace(value, type=_retype(
                        value.type, lambda path: is_sync(("var", function.name, name, path))))
                case ObjectField(object_name=object_, field=field) if _fun_paths(value.type):
                    return dataclasses.replace(value, type=_retype(
                        value.type, lambda path: is_sync(tables.field_node(object_, field, path))))
                case GlobalVariable(name=name) if _fun_paths(value.type):
                    return dataclasses.replace(value, type=_retype(
                        value.type, lambda path: is_sync(("global", name, path))))
            return value

        def var_node(name: str, path: Path) -> Node:
            return ("var", function.name, name, path)

        def materialise_op(op: Operation) -> Operation:
            new = op.replace_params(replacer)
            # A direct or virtual callee answers for THIS call site: a
            # maybe_async callee handed only sync functions returns a value.
            if isinstance(op, Call) and isinstance(new.function, (GlobalFunction, VirtualFunction)):
                new = dataclasses.replace(new, function=dataclasses.replace(
                    new.function, sync=call_is_sync(function.name, op)))
            return new

        return dataclasses.replace(
            function,
            sync=is_sync(("fn", function.name)),
            params=retype_struct(function.params, var_node),
            stack_vars=retype_struct(function.stack_vars, var_node),
            ops=tuple(materialise_op(op) for op in function.ops))

    def materialise_object(object_: Object) -> Object:
        return dataclasses.replace(object_, fields=retype_struct(
            object_.fields, lambda field, path: tables.field_node(object_.name, field, path)))

    return dataclasses.replace(
        application,
        functions={name: materialise(function) for name, function in application.functions.items()},
        objects={name: materialise_object(object_) for name, object_ in application.objects.items()})
