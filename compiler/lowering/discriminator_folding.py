"""Fold vtable-discriminator reads of locally-constructed objects.

Union dispatch over pointer-repr members compares
`VtableDiscriminator(value)` — `value->vtable->discriminator` — against arm
leaves' registry ids. When `value` chases (through single-read SSA copies) to
a `NewObject` in the same function, the discriminator is a per-class
compile-time constant (`Object.discriminator`): the read folds to that
integer, `known_tags` then hardens the comparison and jump in the same
fixpoint round, and the object's remaining uses collapse to plain field
reads — which is exactly what `stack_promotion` needs to delete the
allocation outright. Case-of-known-constructor for vtable-tagged variants.
"""
from __future__ import annotations

import dataclasses

from codegen.application_files import ApplicationFile, each_function, program_application
from codegen.ir import Function
from codegen.ops import NewObject
from codegen.param import RValue, StackVariable, VtableDiscriminator, Integer
from lowering.ssa_defs import single_defs, MAX_CHASE


def resolve_known_discriminators(files: list[ApplicationFile]) -> list[ApplicationFile]:
    program = program_application(files)

    def resolved(function: Function) -> Function:
        classes = {op.register.name: op.name for op in function.ops
                   if isinstance(op, NewObject) and isinstance(op.register, StackVariable)}
        if not classes:
            return function
        defs = single_defs(function)

        def class_of(param: RValue, depth: int = MAX_CHASE) -> str | None:
            if depth <= 0 or not isinstance(param, StackVariable):
                return None
            if param.name in classes:
                return classes[param.name]
            source = defs.get(param.name)
            return class_of(source, depth - 1) if source is not None else None

        def replacer(param: RValue) -> RValue:
            if isinstance(param, VtableDiscriminator):
                class_name = class_of(param.value)
                entity = program.objects.get(class_name) if class_name is not None else None
                if entity is not None and entity.discriminator != 0:
                    return Integer(entity.discriminator, 32)
            return param

        return dataclasses.replace(function, ops=tuple(op.replace_params(replacer) for op in function.ops))

    return each_function(files, resolved)
