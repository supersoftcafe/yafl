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


def __do_inlining(function: Function, others: dict[str, Function], recursive: frozenset[str],
                  should_inline: Callable[[Function], bool], tag: str) -> Function:
    """Inline eligible call sites within `function`. The structural guards (must be a
    direct call to an internal global function with struct arguments, not
    `recursive` — trim.recursive_functions, which covers a self-call — not
    musttail, target non-empty and not `[future]`) are fixed; the policy
    `should_inline(target)` decides *which* eligible targets to pull in — the
    size cutoff, or `[inline(always)]`. `function` is never an inlining SINK
    if it is `__entrypoint__` or `bypass_async`: async_lower passes those through untouched, so a suspending
    body inlined into them would never get its state machine."""
    new_operations: list[Operation] = []
    new_variables: list[tuple[str, Type]] = []

    # __entrypoint__ / bypass_async functions are emitted as-is by async_lower
    # (no IS_TASK insertion, no state machine), so nothing may be inlined into
    # them — a suspending callee would be left un-lowered at codegen.
    if function.name == "__entrypoint__" or function.bypass_async:
        return function

    def replace_with_body(operation: Operation, unique_id: str):
        if (not isinstance(operation, Call) or
                not isinstance(operation.function, GlobalFunction) or
                not isinstance(operation.parameters, NewStruct) or
                operation.function.name in recursive or operation.musttail or
                operation.function.name not in others or
                not (target := others[operation.function.name]).ops or
                # A [future] body is the unit a worker runs: inlined, its
                # entry yield would hand the rest of the CALLER over instead.
                target.future or
                # The size cutoff / `[inline(always)]` decision.
                not should_inline(target)):
            new_operations.append(operation)
            return # Not a candidate for inlining

        # Each parameter and local of the callee becomes a local with a unique name
        variable_mapping: dict[str, StackVariable] = {
            name: StackVariable(type, f"inl{unique_id}${name}")
            for name, type in (target.params + target.stack_vars).fields}
        renames: dict[str, str] =\
            {name: variable.name for name, variable in variable_mapping.items()} |\
            {label.name: f"inl{unique_id}${label.name}" for label in target.ops if isinstance(label, Label)}
        new_variables.extend((variable.name, variable.type) for variable in variable_mapping.values())

        # Capture 'this'
        if operation.function.object:
            new_operations.append(Move(variable_mapping[target.params.fields[0][0]], operation.function.object))

        # Convert each call parameter to a Move into the parameter variables.
        for (_, value), (parameter_name, _) in zip(operation.parameters.values, target.params.fields[1:]):
            new_operations.append(Move(variable_mapping[parameter_name], value))

        end_label = f"inl{unique_id}end"
        end_jump = Jump(end_label)
        # How the splice ends, decided from the callee rather than by
        # re-reading what was emitted: when its first Return is its last
        # operation, that Return is its only one and control falls out of it — no Jump,
        # and no Label. Otherwise every Return jumps to the Label after the body.
        # A callee with several Returns whose value the caller keeps meets
        # them in a Phi there: one Move per Return would define the register
        # once per Return, and the caller is in SSA form. Each Return then
        # becomes a Label of its own, the edge the Phi names, and the Jump.
        first_return = next((index for index, target_operation in enumerate(target.ops)
                             if isinstance(target_operation, Return)), None)
        falls_out = first_return == len(target.ops) - 1
        joins = (operation.register is not None
                 and sum(isinstance(target_operation, Return) for target_operation in target.ops) > 1)
        sources: list[tuple[str, RValue]] = []

        # Insert the target code, renaming every variable use
        for target_operation in target.ops:
            if isinstance(target_operation, Return) and joins:
                edge = f"{end_label}${len(sources)}"
                sources.append((edge, target_operation.value.rename_vars(renames)))
                new_operations.append(Label(edge))
                new_operations.append(end_jump)
            elif isinstance(target_operation, Return):
                # Replace every return with a Move and jump to an end label
                if operation.register:
                    new_operations.append(Move(operation.register, target_operation.value.rename_vars(renames)))
                if not falls_out:
                    new_operations.append(end_jump)
            elif isinstance(target_operation, Call) and target_operation.musttail:
                # Replace every musttail=True with musttail=False
                new_operations.append(dataclasses.replace(target_operation, musttail=False).rename_vars(renames))
            else:
                # Just rename the variable references
                new_operations.append(target_operation.rename_vars(renames))

        if first_return is not None and not falls_out:
            new_operations.append(Label(end_label))  # The Returns' jump target
        if joins:
            new_operations.append(Phi(operation.register, tuple(sources)))

    for index, old_operation in enumerate(function.ops):
        replace_with_body(old_operation, f"{tag}${index}")
    stack_variables = function.stack_vars + Struct(fields=tuple(new_variables))
    return dataclasses.replace(function, ops=tuple(new_operations), stack_vars=stack_variables)


def inline_small_functions(application: Application, inline_always: bool = True, epoch: int = 0,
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
    recursive = trim.recursive_functions(application)
    functions: dict[str, Function] = {
        name: __do_inlining(function, application.functions, recursive, policy, f"s{epoch}")
        for name, function in application.functions.items()}
    return dataclasses.replace(application, functions=functions)

