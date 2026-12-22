from __future__ import annotations

import dataclasses

import lowering.literal_discovery as ld
import lowering.trim
from codegen.application_files import (ApplicationFile, added_to_program, each_file, each_file_reporting, on_program,
                                       program_application)
from codegen.gen import Application
from codegen.typedecl import DataPointer
from codegen.ir import Function, Global
from codegen.ops import Operation, NewObject, Move, JumpIf, Call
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


def promote_static_objects(files: list[ApplicationFile]) -> list[ApplicationFile]:
    """Promote NewObject constructions with all-static fields to static
    globals: each in its function's file, and the literals they read in the
    program's own. A static's fields may read any file's globals, so the
    machine reads the whole program."""
    program = program_application(files)

    def promoted(app: Application) -> tuple[Application, dict[str, Global]]:
        new_functions: dict[str, Function] = {}
        statics: dict[str, Global] = {}
        literals: dict[str, Global] = {}
        for name, function in app.functions.items():
            new_function, made, read = _promote_one_function(function, program)
            new_functions[name] = new_function
            statics.update({global_.name: global_ for global_ in made})
            literals.update({global_.name: global_ for global_ in read})
        made = {name: global_ for name, global_ in statics.items() if name not in app.globals}
        return dataclasses.replace(app, functions=new_functions, globals={**app.globals, **made}), literals

    promoted_files, literals = each_file_reporting(files, promoted)
    return added_to_program(promoted_files, globals=[global_ for read in literals for global_ in read.values()])


# ── Single-use global inlining ────────────────────────────────────────────────

def _globals_read_by_rparam(val: RValue) -> set[str]:
    """The globals `val` reads."""
    return {p.name for p in val.flatten() if isinstance(p, GlobalVariable)}


def _globals_read_by_op(op: Operation) -> set[str]:
    """The globals `op` reads. Writes are not counted: a static object is a
    constant, so no op writes one, and single use is about its readers."""
    return {p.name for p in op.all_params() if isinstance(p, GlobalVariable)}


def _count_global_refs(app: Application) -> tuple[dict[str, int], dict[str, str]]:
    """Reference counts per global name, AND the first function whose ops mention
    each name — both from ONE sweep.

    The first-referencing map exists so `inline_single_use_globals` does not have
    to re-scan the whole application per candidate global. That search was
    `globals x functions x ops`, with a fresh set built per op by
    `_globals_read_by_op`, and it dominated compilation: measured on the
    self-host, the four `convert_static_objects_pass` rounds were 1777s of a
    2586s compile (69%). This sweep already visits every op, so recording the
    first function costs nothing extra and makes the lookup O(1).

    Each function's ops are counted on their own and the counts merged in
    function order, as the port counts each on a task of its own.
    """
    counts: dict[str, int] = {}
    first_fn: dict[str, str] = {}

    def _add(name: str) -> None:
        counts[name] = counts.get(name, 0) + 1

    def counted(function: Function) -> dict[str, int]:
        found: dict[str, int] = {}
        for op in function.ops:
            for name in _globals_read_by_op(op):
                found[name] = found.get(name, 0) + 1
        return found

    for fn_name, fn in app.functions.items():
        for name, count in counted(fn).items():
            counts[name] = counts.get(name, 0) + count
            # FIRST in iteration order — the same function the old
            # per-candidate scan would have stopped at.
            if name not in first_fn:
                first_fn[name] = fn_name

    for g in app.globals.values():
        if g.init:
            for name in _globals_read_by_rparam(g.init):
                _add(name)
        if g.lazy_init_flag:
            _add(g.lazy_init_flag)

    return counts, first_fn


def _build_value_map(ops) -> dict[str, RValue]:
    """Build a map from StackVariable name to its source for singly-assigned vars."""
    counts: dict[str, int] = {}
    values: dict[str, RValue] = {}
    for op in ops:
        if isinstance(op, Move) and isinstance(op.target, StackVariable):
            n = op.target.name
            counts[n] = counts.get(n, 0) + 1
            values[n] = op.source
    return {k: v for k, v in values.items() if counts[k] == 1}


def _trace_to_global(val: RValue, value_map: dict[str, RValue]) -> str | None:
    """Trace val through StackVariable copies to a GlobalVariable name, or None."""
    if isinstance(val, GlobalVariable):
        return val.name
    if isinstance(val, StackVariable):
        src = value_map.get(val.name)
        return None if src is None else _trace_to_global(src, value_map)
    return None


def _is_trivial_copy_fn(fn: Function, source_name: str, target_name: str) -> bool:
    """Return True if fn does nothing but copy the source global to the target global."""
    for op in fn.ops:
        if isinstance(op, (Call, NewObject, JumpIf)):
            return False

    value_map = _build_value_map(fn.ops)
    target_writes = [
        op for op in fn.ops
        if isinstance(op, Move) and isinstance(op.target, GlobalVariable)
        and op.target.name == target_name
    ]
    if len(target_writes) != 1:
        return False

    traced = _trace_to_global(target_writes[0].source, value_map)
    return traced == source_name


def inline_single_use_globals(app: Application) -> Application:
    """Inline static globals that are used only once as the source of a trivial lazy-init copy."""
    ref_counts, ref_fn_of = _count_global_refs(app)

    # Map lazy-init function name -> (target global name, target Global)
    lazy_init_targets: dict[str, tuple[str, Global]] = {
        g.lazy_init_function: (name, g)
        for name, g in app.globals.items()
        if g.lazy_init_function
    }

    # Static globals: have object_name set, no lazy_init_function
    static_globals = {
        name: g for name, g in app.globals.items()
        if g.object_name is not None and g.lazy_init_function is None
    }

    to_remove_globals: set[str] = set()
    to_remove_functions: set[str] = set()
    updated_globals: dict[str, Global] = {}

    for si_name, si_global in static_globals.items():
        if ref_counts.get(si_name, 0) != 1:
            continue

        # The single function that references this global — from the index
        # built alongside the counts, not a fresh sweep per candidate.
        ref_fn_name = ref_fn_of.get(si_name)

        if ref_fn_name is None or ref_fn_name not in lazy_init_targets:
            continue

        target_name, target_global = lazy_init_targets[ref_fn_name]

        if not _is_trivial_copy_fn(app.functions[ref_fn_name], si_name, target_name):
            continue

        # Fold: make the target global itself the static object global
        updated_globals[target_name] = dataclasses.replace(
            target_global,
            object_name=si_global.object_name,
            init=si_global.init,
            lazy_init_function=None,
            lazy_init_flag=None
        )
        to_remove_globals.add(si_name)
        to_remove_functions.add(ref_fn_name)

    if not updated_globals:
        return app

    return dataclasses.replace(app,
        globals={
            name: updated_globals.get(name, g)
            for name, g in app.globals.items()
            if name not in to_remove_globals
        },
        functions={
            name: fn for name, fn in app.functions.items()
            if name not in to_remove_functions
        },
    )


def convert_static_objects_pass(files: list[ApplicationFile]) -> list[ApplicationFile]:
    """One iteration of: promote constructions → settle globals whose
    initialiser is now a constant → inline single-use globals → trim."""
    files = promote_static_objects(files)
    files = ld.settle_globals(files)
    files = on_program(files, inline_single_use_globals)
    return lowering.trim.removed_unused_stuff(files)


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
        if global_.object_name is not None or global_.lazy_init_function or not isinstance(global_.init, NewStruct):
            return global_
        emitter = ld.Emitter(machine, [0], {}, ld.static_name_start(_PROMOTED_PREFIX, global_.name))
        try:
            return dataclasses.replace(global_, init=_resolved_constants(global_.init, machine, emitter))
        except ld.Stop:
            return global_

    return each_file(files, lambda application: dataclasses.replace(
        application, globals={name: resolved(global_) for name, global_ in application.globals.items()}))
