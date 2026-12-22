"""Eager global initialisation.

`lower_lazy_lets` promotes every global that cannot be a C static to `[lazy]`:
a `Lazy$T` stub whose reads go through `lazy_fetch$T`, whose first call may
suspend in `lazy_acquire` (another task may be initialising the same global).
Sync inference must then treat every reader, and every caller of a reader, as
possibly suspending — most of the program.

Lazy initialisation exists for globals whose safe initialisation ORDER cannot
be determined, not to defer work. This pass finds the globals whose order can:

  * the dependencies of a global are the lazy globals its initialiser can
    reach — through direct calls, function values, the vtable of every object
    it names, and the data of every static global it names (the same reference
    model the dead-code pass walks, from codegen/references.py);
  * a global on a dependency cycle (a self-dependency included) stays `[lazy]`;
  * so does one whose initialiser can reach a runtime-owned (foreign) object:
    function values stored in memory the model cannot see are the one flow it
    does not follow, so its dependencies cannot be proven complete;
  * every other global is EAGER: it is initialised before `main`, in dependency
    order, by a synthesised `__start__` that forces each stub in turn and then
    calls `main`. The entry point calls `__start__` in `main`'s place.
    Reads of an eager global become a plain load of the stub's value, with no
    gate and no suspension point.

Forcing goes through the ordinary fetch, so an initialiser that itself
suspends (IO, a still-lazy global) is awaited by async lowering as in any
function. A global that depends on a lazy global that is later in no cycle
with it is still eager: the fetch of the lazy one simply runs on demand.

Runs once, after the first dead-code pass and before inlining, while every
read is still a visible `lazy_fetch` call on a named stub.
"""
from __future__ import annotations

import dataclasses

import langtools
from codegen import references
from codegen.application_files import (ApplicationFile, added_to_program, each_function, program_application,
                                       scan_each_file, scan_each_file_to_list)
from codegen.gen import Application
from codegen.ir import Function
from codegen.ops import Call, Move, Operation, Return
from codegen.param import GlobalFunction, GlobalVariable, NewStruct, ObjectField, StackVariable
from codegen.typedecl import DataPointer, Struct, Type

START = "__start__"
_FETCH_PREFIX = "lazy_fetch$"
_STUB_PREFIX = "Lazy$"


def _lazy_stubs(files: list[ApplicationFile]) -> list[str]:
    return sorted(scan_each_file_to_list(files, lambda application: [
        name for name, global_ in application.globals.items()
        if global_.object_name is not None and global_.object_name.startswith(_STUB_PREFIX)]))


def _reachable_stubs(files: list[ApplicationFile], app: Application, stubs: list[str]) -> dict[str, frozenset[str]]:
    """For each stub, the stubs its initialiser can reach, itself included if
    it can reach itself. One pass over the condensation of the reference graph,
    each component's reach a bitmask of stub indices. Each file finds the edges
    out of its own entities; `app` is the program they lead into."""
    stub_bit = {name: 1 << i for i, name in enumerate(stubs)}
    opaque_bit = 1 << len(stubs)   # reaches a foreign object: dependencies unprovable

    def targets(found: references.References) -> list[str]:
        return (["f:" + name for name in found.functions if name in app.functions]
                + ["g:" + name for name in found.globals if name in app.globals]
                + ["o:" + name for name in found.objects if name in app.objects])

    def edges_in(application: Application) -> dict[str, list[str]]:
        return {**{"f:" + name: targets(references.function_references(function))
                   for name, function in application.functions.items()},
                # A stub's closure is a dependency's own business.
                **{"g:" + name: [] if name in stub_bit else targets(references.global_references(global_))
                   for name, global_ in application.globals.items()},
                **{"o:" + name: targets(references.object_references(object_))
                   for name, object_ in application.objects.items()}}

    edges = {node: found for file in scan_each_file(files, edges_in) for node, found in file.items()}
    own = {**{"g:" + name: bit for name, bit in stub_bit.items()},
           **{"o:" + name: opaque_bit for name, object_ in app.objects.items() if object_.is_foreign}}

    mask: dict[str, int] = {}
    for scc in langtools.strongly_connected_components(sorted(edges), edges):
        members = set(scc)
        m = 0
        for v in scc:
            m |= own.get(v, 0)
            for w in edges[v]:
                if w not in members:
                    m |= mask[w]
        for v in scc:
            mask[v] = m

    result: dict[str, frozenset[str]] = {}
    for name in stubs:
        roots = references.global_references(app.globals[name]).functions
        m = 0
        for fn in roots:
            m |= mask.get("f:" + fn, 0)
        result[name] = (frozenset(stubs) if m & opaque_bit    # unprovable: depends on everything,
                        else frozenset(s for s in stubs if m & stub_bit[s]))  # so on itself
    return result


def _eager_order(files: list[ApplicationFile], app: Application) -> list[str]:
    """The globals to initialise at startup, each after everything it depends on."""
    stubs = _lazy_stubs(files)
    if not stubs:
        return []
    reach = _reachable_stubs(files, app, stubs)   # an unprovable global reaches itself: a cycle
    order: list[str] = []
    for scc in langtools.strongly_connected_components(stubs, reach):
        if len(scc) == 1 and scc[0] not in reach[scc[0]]:
            order.append(scc[0])
    return order


def _is_fetch_of(op, eager: set[str]) -> bool:
    return (isinstance(op, Call) and not op.musttail and op.register is not None
            and isinstance(op.function, GlobalFunction)
            and op.function.name.startswith(_FETCH_PREFIX)
            and isinstance(op.function.object, GlobalVariable)
            and op.function.object.name in eager)


def make_globals_eager(files: list[ApplicationFile]) -> list[ApplicationFile]:
    """Every eager global read as a plain load of its stub's value, and forced
    in order by `__start__`, which the program's own file holds, before
    `main`. Which globals are eager depends on every file's reads."""
    program = program_application(files)
    order = _eager_order(files, program)
    if not order:
        return files
    eager = set(order)

    def loaded(op: Operation) -> Operation:
        """The read of an eager global: a plain load of the stub's value."""
        if not _is_fetch_of(op, eager):
            return op
        stub = op.function.object
        return Move(op.register, ObjectField(program.functions[op.function.name].result, stub,
                                             program.globals[stub.name].object_name, "value", None))

    entry_point = program.functions["__entrypoint__"]
    main_call = entry_point.ops[0]
    assert isinstance(main_call, Call) and isinstance(main_call.function, GlobalFunction)

    def rewritten(function: Function) -> Function:
        # The entry point calls `__start__` in main's place.
        if function.name == entry_point.name:
            return dataclasses.replace(function, ops=(
                dataclasses.replace(main_call, function=GlobalFunction(START)),) + function.ops[1:])
        return dataclasses.replace(function, ops=tuple(loaded(op) for op in function.ops))

    start = _start_function(program, order, program.functions[main_call.function.name])
    return added_to_program(each_function(files, rewritten), functions=[start])


def _start_function(program: Application, order: list[str], main: Function) -> Function:
    """`__start__`: force each eager global in order, then `main`."""
    forced: list[tuple[str, Type]] = []
    ops: list[Operation] = []
    for index, stub in enumerate(order):
        fetch = GlobalFunction(_FETCH_PREFIX + program.globals[stub].object_name[len(_STUB_PREFIX):],
                               GlobalVariable(DataPointer(), stub))
        value = StackVariable(program.functions[fetch.name].result, f"$init{index}")
        forced.append((value.name, value.type))
        ops.append(Call(fetch, NewStruct(()), value, impure=True))
    result = StackVariable(main.result, "$result")
    ops.append(Call(GlobalFunction(main.name), NewStruct(()), result))
    ops.append(Return(result))
    return Function(
        name=START,
        params=Struct((("this", DataPointer()),)),
        result=main.result,
        stack_vars=Struct(tuple(forced) + (("$result", main.result),)),
        ops=tuple(ops),
        comment="initialise eager globals, then main",
    )
