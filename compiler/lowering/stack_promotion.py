"""Promote non-escaping heap objects to per-field stack locals.

A `NewObject` creates a blank heap instance which the following ops fill in
by field stores; if the object's pointer never leaves the function, the heap
allocation — and every GC cost attached to it: the allocation itself, tracing,
write barriers on the initialising stores — buys nothing. Immutability makes
the proof easy: with no aliasing writes, a non-escaping object is fully
described by its local construction.

A promoted object dissolves into ONE LOCAL PER FIELD (`reg$field`), not a
struct: field stores and reads become plain Moves and StackVariable reads, so the
object scalarises immediately with no downstream folding required, and no
LValue machinery beyond what exists.

ESCAPES (any one disqualifies the candidate register):
  - returned, used as a call / parallel-call argument, or merged in a Phi;
  - its BARE POINTER consumed anywhere (stored into another object's field,
    packed into a NewStruct, captured — reading a field of it is fine, the
    pointer itself travelling is not);
  - saved across a suspension (v1);
  - an op shape the analysis doesn't model (anything beyond Move / JumpIf /
    SwitchJump reading it) — the whole escape question lives in
    `lowering/escapes.py`, shared with `fast_stores`;
  - a multiply-defined register, an arrayed/mutable/foreign class, or a
    sized NewObject.

Runs between phi_removal and async_lower: the per-field locals are
multi-write by nature (conditional construction paths), so this stage lives
on the non-SSA side of the pipeline.
"""
from __future__ import annotations

import dataclasses

from codegen.application_files import ApplicationFile, each_function, program_application
from codegen.gen import Application
from codegen.ir import Function
from codegen.ops import Operation, Move, NewObject
from codegen.param import (
    RValue, StackVariable, ObjectField, ZeroOf, NullPointer, Integer,
)
from codegen import typedecl as t
from lowering.escapes import op_publishes


def __payload_fields(obj) -> tuple[tuple[str, t.Type], ...] | None:
    """The class's payload (fields minus the vtable header), or None when the
    shape isn't promotable. A [pinnable] object is never promoted: the
    runtime's late write assumes its target is a heap object."""
    if (obj is None or obj.length_field is not None or obj.is_mutable or obj.is_foreign
            or obj.is_pinnable):
        return None
    fields = tuple((n, ft) for n, ft in obj.fields.fields if n != "type")
    if any(isinstance(ft, t.Array) for _, ft in fields):
        return None
    return fields


def __zero_of(ft: t.Type) -> RValue:
    if isinstance(ft, t.DataPointer):
        return NullPointer()
    if isinstance(ft, t.Int):
        return Integer(0, ft.precision)
    return ZeroOf(ft)


def __candidates(fn: Function, app: Application) -> dict[str, tuple[tuple[str, t.Type], ...]]:
    news: dict[str, tuple[tuple[str, t.Type], ...]] = {}
    defs: dict[str, int] = {}
    for op in fn.ops:
        for sv in op.get_live_vars()[1]:
            defs[sv.name] = defs.get(sv.name, 0) + 1
        if isinstance(op, NewObject) and isinstance(op.register, StackVariable) and op.size is None:
            payload = __payload_fields(app.objects.get(op.name))
            if payload is not None:
                news[op.register.name] = payload

    return {name: payload for name, payload in news.items()
            if defs.get(name) == 1
            and not any(op_publishes(op, name) for op in fn.ops)}


def promote_to_stack(files: list[ApplicationFile]) -> list[ApplicationFile]:
    program = program_application(files)

    def promoted_in(function: Function) -> Function:
        promoted = __candidates(function, program)
        if not promoted:
            return function

        field_types = {(name, field): field_type
                       for name, payload in promoted.items() for field, field_type in payload}

        def field_local(name: str, field: str) -> StackVariable:
            return StackVariable(field_types[(name, field)], f"{name}${field}")

        def rewrite(param: RValue) -> RValue:
            if (isinstance(param, ObjectField) and isinstance(param.pointer, StackVariable)
                    and param.pointer.name in promoted and param.index is None):
                return field_local(param.pointer.name, param.field)
            return param

        new_ops: list[Operation] = []
        for op in function.ops:
            if (isinstance(op, NewObject) and isinstance(op.register, StackVariable)
                    and op.register.name in promoted):
                # NewObject zero-fills; the field locals must match so a
                # partially-initialised read stays defined.
                for field, field_type in promoted[op.register.name]:
                    new_ops.append(Move(field_local(op.register.name, field), __zero_of(field_type)))
                continue
            if (isinstance(op, Move) and isinstance(op.target, ObjectField)
                    and isinstance(op.target.pointer, StackVariable)
                    and op.target.pointer.name in promoted and op.target.index is None):
                new_ops.append(Move(
                    field_local(op.target.pointer.name, op.target.field),
                    op.source.replace_params(rewrite)))
                continue
            new_ops.append(op.replace_params(rewrite))

        kept = tuple((name, field_type) for name, field_type in function.stack_vars.fields if name not in promoted)
        extra = tuple((f"{name}${field}", field_type)
                      for name, payload in promoted.items() for field, field_type in payload)
        return dataclasses.replace(function, ops=tuple(new_ops), stack_vars=t.Struct(kept + extra))

    return each_function(files, promoted_in)
