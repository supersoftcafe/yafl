"""Lower TraitInstanceStatement to the witness class + `[trait]` record let.

The `instance` statement is a first-class AST node through convergence,
checking, drops and linearity (pyast/statement/instances.py). HERE — after
every user-facing phase — each one lowers to the two statements the back
half of the pipeline (monomorphisation's constraint discharge and redirect,
codegen's static object plan) already understands:

  - a witness CLASS holding the members, implementing the pattern, carrying
    the instance's `where` clause (a member is a vtable slot: it declares no
    generics/wheres of its own; classdef compiles member bodies under a
    transient copy of the owner's clause);
  - a `[trait]` record let (`ambient` attribute when opted in) whose
    declared type is the witness instantiated over the instance's params.

Names are line-derived (path-based naming): nothing user-spellable, stable
across runs. The caller re-converges afterwards so the new statements
resolve like ordinary code.
"""
from __future__ import annotations

import pyast.expression as e
import pyast.statement as s
import pyast.typespec as t
import pyast.utils as u
from pyast.source_files import SourceFile, each_file_reporting


def lower_trait_instances(files: list[SourceFile]) -> tuple[list[SourceFile], bool]:
    """The files with every instance lowered, and whether there was one."""
    def lowered(statement: s.Statement) -> tuple[list[s.Statement], bool]:
        if isinstance(statement, s.TraitInstanceStatement):
            return __lower(statement), True
        return [statement], False

    def lowered_file(statements: list[s.Statement]) -> tuple[list[s.Statement], bool]:
        """One file: each statement on its own, the parts joined in statement
        order, as the port runs them on tasks of their own."""
        parts = [lowered(statement) for statement in statements]
        return [statement for part, _ in parts for statement in part], any(changed for _, changed in parts)

    files, reports = each_file_reporting(files, lowered_file)
    return files, any(reports)


def __lower(inst: s.TraitInstanceStatement) -> list[s.Statement]:
    line_ref = inst.line_ref
    tag = line_ref.hash6()
    ns = inst.name.rpartition('::')[0]
    prefix = f"{ns}::" if ns else ""
    wbare = f"_Instance${tag}"
    witness = s.ClassStatement(
        line_ref, f"{prefix}{wbare}@{tag}", inst.imports, {}, inst.type_params,
        s.DestructureStatement(line_ref, '_', None, {}, (), None, None, []),
        list(inst.statements),
        [inst.pattern], False,
        trait_params=inst.trait_params)
    own_args = tuple(t.NamedSpec(line_ref, p.name.split('@')[0]) for p in inst.type_params)
    value = e.CallExpression(
        line_ref, e.NamedExpression(line_ref, wbare, type_params=own_args),
        e.TupleExpression(line_ref, []))
    attributes: dict[str, e.Expression | None] = {'trait': None}
    if inst.ambient:
        attributes['ambient'] = None
    record = s.LetStatement(
        line_ref, f"{prefix}_instance${tag}@{tag}", inst.imports, attributes,
        inst.type_params, value, t.NamedSpec(line_ref, wbare, own_args),
        trait_params=inst.trait_params)
    return [witness, u.create_constructor(witness), record]
