from __future__ import annotations

import dataclasses
from typing import Callable

import pyast.statement as s
import pyast.expression as e

import pyast.resolver as g
import pyast.typespec as t
import lowering.trim as trim
from codegen.typedecl import Type, Struct
from codegen.ops import Call, Operation, Move, Label, Return, Jump, Phi
from codegen.gen import Application
from codegen.param import GlobalFunction, NewStruct, RValue, StackVariable
from codegen.ir import Function, InlineMode

from langtools import checked_cast
from pyast.statement import ImportGroup


CUTOFF_COMPLEXITY = 5


def __do_inlining(fn: Function, others: dict[str, Function], recursive: frozenset[str],
                  should_inline: Callable[[Function], bool], tag: str) -> Function:
    """Inline eligible call sites within `fn`. The structural guards (must be a
    direct call to an internal global function with struct args, not
    `recursive` — trim.recursive_functions, which covers a self-call — not
    musttail, target non-empty and not `[future]`) are fixed; the policy
    `should_inline(target)` decides *which* eligible targets to pull in — the
    size cutoff, or `[inline(always)]`. `fn` is never an inlining SINK if it is `__entrypoint__` or
    `bypass_async`: async_lower passes those through untouched, so a suspending
    body inlined into them would never get its state machine."""
    new_ops: list[Operation] = []
    new_vars: list[tuple[str, Type]] = []

    # __entrypoint__ / bypass_async functions are emitted as-is by async_lower
    # (no IS_TASK insertion, no state machine), so nothing may be inlined into
    # them — a suspending callee would be left un-lowered at codegen.
    if fn.name == "__entrypoint__" or fn.bypass_async:
        return fn

    def replace_op_with_func(op: Operation, unique_id: str):
        if (not isinstance(op, Call) or
                not isinstance(op.function, GlobalFunction) or
                not isinstance(op.parameters, NewStruct) or
                op.function.name in recursive or op.musttail or
                op.function.name not in others or
                not (target := others[op.function.name]).ops or
                # A [future] body is the unit a worker runs: inlined, its
                # entry yield would hand the rest of the CALLER over instead.
                target.future or
                # The size cutoff / `[inline(always)]` decision.
                not should_inline(target)):
            new_ops.append(op)
            return # Not a candidate for inlining

        # For each param and stack_var, create a new stack_var with a unique name
        variable_mapping: dict[str, StackVariable] =\
            {name: StackVariable(type, f"inl{unique_id}${name}") for name, type in (target.params + target.stack_vars).fields}
        renames: dict[str, str] =\
            {name: sv.name for name, sv in variable_mapping.items()} |\
            {label.name: f"inl{unique_id}${label.name}" for label in target.ops if isinstance(label, Label)}
        new_vars.extend((sv.name, sv.type) for sv in variable_mapping.values())

        # Capture 'this'
        if op.function.object:
            new_ops.append(Move(variable_mapping[target.params.fields[0][0]], op.function.object))

        # Convert each call parameter to a Move into the parameter variables.
        for (_, value), (param_name, _) in zip(op.parameters.values, target.params.fields[1:]):
            new_ops.append(Move(variable_mapping[param_name], value))

        end_label = f"inl{unique_id}end"
        end_jump = Jump(end_label)
        # How the splice ends, decided from the callee rather than by
        # re-reading what was emitted: when its first Return is its last op,
        # that Return is its only one and control falls out of it — no Jump,
        # and no Label. Otherwise every Return jumps to the Label after the body.
        # A callee with several Returns whose value the caller keeps meets
        # them in a Phi there: one Move per Return would define the register
        # once per Return, and the caller is in SSA form. Each Return then
        # becomes a Label of its own, the edge the Phi names, and the Jump.
        first_return = next((i for i, t in enumerate(target.ops) if isinstance(t, Return)), None)
        falls_out = first_return == len(target.ops) - 1
        joins = (op.register is not None
                 and sum(isinstance(target_op, Return) for target_op in target.ops) > 1)
        sources: list[tuple[str, RValue]] = []

        # Insert the target code, renaming every variable use
        for target_op in target.ops:
            if isinstance(target_op, Return) and joins:
                edge = f"{end_label}${len(sources)}"
                sources.append((edge, target_op.value.rename_vars(renames)))
                new_ops.append(Label(edge))
                new_ops.append(end_jump)
            elif isinstance(target_op, Return):
                # Replace every return with a Move and jump to an end label
                if op.register:
                    new_ops.append(Move(op.register, target_op.value.rename_vars(renames)))
                if not falls_out:
                    new_ops.append(end_jump)
            elif isinstance(target_op, Call) and target_op.musttail:
                # Replace every musttail=True with musttail=False
                new_ops.append(dataclasses.replace(target_op, musttail=False).rename_vars(renames))
            else:
                # Just rename the variable references
                new_ops.append(target_op.rename_vars(renames))

        if first_return is not None and not falls_out:
            new_ops.append(Label(end_label))  # The Returns' jump target
        if joins:
            new_ops.append(Phi(op.register, tuple(sources)))

    for index, old_op in enumerate(fn.ops):
        replace_op_with_func(old_op, f"{tag}${index}")
    stack_vars = fn.stack_vars+Struct(fields=tuple(new_vars))
    return dataclasses.replace(fn, ops=tuple(new_ops), stack_vars=stack_vars)


def inline_small_functions(app: Application, inline_always: bool = True, epoch: int = 0,
                           cutoff: int = CUTOFF_COMPLEXITY) -> Application:
    # Inline a small function (under the cutoff) always; inline an
    # `[inline(always)]` target regardless of size only when `inline_always` is
    # set (-O3), so a chain of marked stream `next` stages fuses into its
    # consumer; never inline an `[inline(never)]` target. The recursion/musttail
    # guards in the engine still apply (loops/tail back-edges preserved, not
    # unrolled).
    def policy(target: Function) -> bool:
        if target.inline is InlineMode.NEVER:
            return False
        return (len(target.ops) < cutoff
                or (inline_always and target.inline is InlineMode.ALWAYS))
    recursive = trim.recursive_functions(app)
    functions: dict[str, Function] = {name: __do_inlining(func, app.functions, recursive, policy, f"s{epoch}") for name, func in app.functions.items()}
    return dataclasses.replace(app, functions=functions)

