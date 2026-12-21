"""Decide each branch on a constant literal discovery can compute (#165).

Stage 1 of literal discovery (lowering/literal_discovery.py) runs calls, and
takes a call's arguments from the function's constants: its single-assignment
Moves and its constructions. A value joined by a Phi is not one of them, so a
constant that flows through a branch reaches no call. Here each JumpIf whose
condition the same constants decide becomes an unconditional Jump (taken) or
goes (never taken); the arm no longer reached is stripped, which leaves its
join a Phi of one edge. Such a Phi is a copy of that edge's value, and
becomes the Move it is, which stage 1 reads as a constant. So stage 1 runs
again after this, until nothing changes (compiler.py).

A condition the constants cannot decide, because it reads something the
interpreter does not model or something only the program knows, stays as it
is: nothing is decided ahead of the program.
"""
from __future__ import annotations

import dataclasses

from codegen.application_files import ApplicationFile, each_file_reporting, program_application
from codegen.gen import Application
from codegen.ops import Jump, JumpIf, Operation
import lowering.literal_discovery as ld


def resolve_constant_branches(files: list[ApplicationFile]) -> tuple[list[ApplicationFile], bool]:
    """Each function's branches on constants decided; and whether any was. A
    constant may come from any file, so the machine reads the whole program."""
    machine = ld.Machine(program_application(files))
    decided_files, changes = each_file_reporting(files, lambda application: _resolved(machine, application))
    return decided_files, any(changes)


def _resolved(machine: ld.Machine, app: Application) -> tuple[Application, bool]:
    """One file's functions with their branches on constants decided; and
    whether any was."""
    functions, changed = {}, False
    for name, fn in app.functions.items():
        if ld.skipped(name) or not any(isinstance(op, JumpIf) for op in fn.ops):
            functions[name] = fn
            continue
        consts = ld.Constants(machine, list(fn.ops))
        ops: list[Operation] = []
        decided = False
        for op in fn.ops:
            cond = _decided(machine, consts, op) if isinstance(op, JumpIf) else None
            if cond is None:
                ops.append(op)
                continue
            decided = True
            if cond != op.invert:
                ops.append(Jump(op.label))
        if decided:
            changed = True
            fn = ld.single_edge_copies(dataclasses.replace(fn, ops=tuple(ops)).strip_unused_operations())
        functions[name] = fn
    return (dataclasses.replace(app, functions=functions) if changed else app), changed


def _decided(machine: ld.Machine, consts: ld.Constants, op: JumpIf) -> bool | None:
    """Whether the branch's condition holds, when the constants decide it."""
    try:
        v = machine.eval(op.condition, consts)
    except ld.Stop:
        return None
    return v != 0 if isinstance(v, int) else None

