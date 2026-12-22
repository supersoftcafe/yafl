from __future__ import annotations

import dataclasses

import lowering.literal_discovery as ld
import lowering.trim
from codegen.application_files import (ApplicationFile, added_to_program, each_file, each_file_reporting,
                                       program_application)
from codegen.gen import Application
from codegen.typedecl import DataPointer
from codegen.ir import Function, Global
from codegen.ops import NewObject, Move
from codegen.param import RValue, StackVariable, GlobalVariable, ObjectField, NewStruct, Integer, String

# The start of a promoted static's name; static_name_start completes it.
_PROMOTED_PREFIX = "$si$"


def _promote_one_function(fn: Function, app: Application) -> tuple[Function, list[Global], list[Global]]:
    """Stage 2 of literal discovery (lowering/literal_discovery.py): each
    construction whose value is a literal becomes a static global, and the
    construction a load of it.

    The constructions are literal discovery's: an unpinned NewObject whose
    stores are all fresh initialisation stores, every one of them constant —
    other constructions included, so a whole graph goes static, children
    first, in op order. Its emitter writes the statics: never a pinned
    object, never a [pinnable] one unless its class is [shareable] (an array
    is trimmed to its length first, as compaction would). Answers the
    function, the statics it made and the literals they read."""
    machine = ld.Machine(app)
    consts = ld.Constants(machine, list(fn.ops))
    known: dict[int, str] = {}
    statics: list[Global] = []
    literals: list[Global] = []
    promoted: dict[str, RValue] = {}
    # The statics are named after the function, `$si$<digest>$N`, N its own
    # count (Function.statics_made), carried from round to round.
    counter = [fn.statics_made]
    prefix = ld.static_name_start(_PROMOTED_PREFIX, fn.name)
    for name in consts.builds:
        start = counter[0]
        emitter = ld.Emitter(machine, counter, known, prefix)
        try:
            value = emitter.value(consts[name], DataPointer(), False)
        except ld.Stop:
            counter[0] = start
            continue
        known.update(emitter.names)
        statics.extend(global_ for global_ in emitter.globals.values() if global_.name not in emitter.literals)
        literals.extend(global_ for global_ in emitter.globals.values() if global_.name in emitter.literals)
        promoted[name] = value
    if not promoted:
        return fn, [], []
    ops = []
    for op in fn.ops:
        if isinstance(op, NewObject) and isinstance(op.register, StackVariable) and op.register.name in promoted:
            ops.append(Move(op.register, promoted[op.register.name]))
        elif (isinstance(op, Move) and isinstance(op.target, ObjectField)
              and isinstance(op.target.pointer, StackVariable) and op.target.pointer.name in promoted):
            continue
        else:
            ops.append(op)
    return dataclasses.replace(fn, ops=tuple(ops), statics_made=counter[0]), statics, literals


def promote_static_objects(files: list[ApplicationFile]) -> tuple[list[ApplicationFile], bool]:
    """Promote NewObject constructions with all-static fields to static
    globals: each in its function's file, and the literals they read in the
    program's own; and whether there was any. A static's fields may read any
    file's globals, so the machine reads the whole program."""
    program = program_application(files)

    def promoted(app: Application) -> tuple[Application, tuple[dict[str, Global], bool]]:
        """One file with its constructions promoted, the literals they read,
        and whether there was any."""
        new_functions: dict[str, Function] = {}
        statics: dict[str, Global] = {}
        literals: dict[str, Global] = {}
        for name, function in app.functions.items():
            new_function, made, read = _promote_one_function(function, program)
            new_functions[name] = new_function
            statics.update({global_.name: global_ for global_ in made})
            literals.update({global_.name: global_ for global_ in read})
        made = {name: global_ for name, global_ in statics.items() if name not in app.globals}
        return (dataclasses.replace(app, functions=new_functions, globals={**app.globals, **made}),
                (literals, bool(statics)))

    promoted_files, reports = each_file_reporting(files, promoted)
    literals = [global_ for read, _any in reports for global_ in read.values()]
    return added_to_program(promoted_files, globals=literals), any(found for _read, found in reports)


def convert_static_objects_pass(files: list[ApplicationFile]) -> tuple[list[ApplicationFile], bool]:
    """One iteration of: promote constructions → settle globals whose
    initialiser is now a constant → trim; and whether it promoted or settled
    any, so that another may find more."""
    files, promoted = promote_static_objects(files)
    files, settled = ld.settle_globals(files)
    return lowering.trim.removed_unused_stuff(files), promoted or settled


def _resolved_constants(val: RValue, machine: "ld.Machine", emitter: "ld.Emitter") -> RValue:
    """`val` with each global it reads replaced by that global's constant
    (literal discovery's reading of it); Stop when one has none."""
    match val:
        case GlobalVariable():
            return emitter.value(machine.global_value(val.name), val.type, True)
        case NewStruct():
            return NewStruct(tuple((n, _resolved_constants(v, machine, emitter)) for n, v in val.values))
        case Integer() | String():
            return val
    raise ld.Stop(ld.OPAQUE)


def resolve_flat_struct_global_inits(files: list[ApplicationFile]) -> list[ApplicationFile]:
    """Resolve GlobalVariable refs in flat-struct global inits to their constants."""
    machine = ld.Machine(program_application(files))

    def resolved(global_: Global) -> Global:
        if global_.object_name is not None or not isinstance(global_.init, NewStruct):
            return global_
        emitter = ld.Emitter(machine, [0], {}, ld.static_name_start(_PROMOTED_PREFIX, global_.name))
        try:
            return dataclasses.replace(global_, init=_resolved_constants(global_.init, machine, emitter))
        except ld.Stop:
            return global_

    return each_file(files, lambda application: dataclasses.replace(
        application, globals={name: resolved(global_) for name, global_ in application.globals.items()}))
