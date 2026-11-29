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

from codegen.gen import Application
from codegen.ir import Function
from codegen.ops import Jump, JumpIf, Move, Op, Phi
from codegen.param import StackVar
import lowering.literal_discovery as ld


def resolve_constant_branches(app: Application) -> tuple[Application, bool]:
    """Each function's branches on constants decided; and whether any was."""
    machine = ld.Machine(app)
    functions, changed = {}, False
    for name, fn in app.functions.items():
        if not any(isinstance(op, JumpIf) for op in fn.ops):
            functions[name] = fn
            continue
        consts = ld.Constants(machine, list(fn.ops))
        ops: list[Op] = []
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
            fn = _copies(dataclasses.replace(fn, ops=tuple(ops)).strip_unused_operations())
        functions[name] = fn
    return (dataclasses.replace(app, functions=functions) if changed else app), changed


def _decided(machine: ld.Machine, consts: ld.Constants, op: JumpIf) -> bool | None:
    """Whether the branch's condition holds, when the constants decide it."""
    try:
        v = machine.eval(op.condition, consts)
    except ld.Stop:
        return None
    return v != 0 if isinstance(v, int) else None


def _copies(fn: Function) -> Function:
    """Each run of Phis of one edge (a block with one predecessor left) as
    the Moves they are. Phis read their sources together, so a run is turned
    into Moves only when none of its sources reads one of its targets."""
    ops = list(fn.ops)
    out: list[Op] = []
    i = 0
    while i < len(ops):
        if not isinstance(ops[i], Phi):
            out.append(ops[i])
            i += 1
            continue
        j = i
        while j < len(ops) and isinstance(ops[j], Phi):
            j += 1
        run = ops[i:j]
        targets = {p.target.name for p in run if isinstance(p.target, StackVar)}
        reads = {x.name for p in run for _, v in p.sources for x in v.flatten() if isinstance(x, StackVar)}
        if all(len(p.sources) == 1 for p in run) and not targets & reads:
            out.extend(Move(p.target, p.sources[0][1]) for p in run)
        else:
            out.extend(run)
        i = j
    return dataclasses.replace(fn, ops=tuple(out))
