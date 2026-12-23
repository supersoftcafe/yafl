from __future__ import annotations

import langtools
from itertools import groupby
from functools import reduce
import dataclasses
import functools

import pyast.resolver as g
import pyast.expression as e
import pyast.typespec as t
import pyast.statement as s
import parsing.parselib as p

import codegen.ops as cg_o
import codegen.param as cg_p
import codegen.typedecl as cg_t
import codegen.ir as cg_ir


def create_slots_from_members(cls: s.ClassStatement) -> list[s.ClassFunctionSlot]:
    def to_slot(x: s.DataStatement) -> s.ClassFunctionSlot:
        slots = {x.name} if isinstance(x, s.LetStatement) or (isinstance(x, s.FunctionStatement) and x.body is not None) else set()
        slot = s.ClassFunctionSlot(x.name, x.get_type(), slots)
        return slot
    all_members = cls.parameters.flatten() + cls.statements
    result = [to_slot(x) for x in all_members if isinstance(x.get_type(), t.CallableSpec)]
    return result


def override_inherited_slots(
        resolver: g.Resolver,
        base_slots: list[s.ClassFunctionSlot],
        parent_slots: list[s.ClassFunctionSlot]
) -> list[s.ClassFunctionSlot]:
    # Anything that the provided slot overrides is added to its set of things it provides an implementation for
    def find_inheritance_matches(slot: s.ClassFunctionSlot) -> s.ClassFunctionSlot:
        names = {y
            for x in parent_slots
            if g.match_member_name(slot.name, x.name) and t.trivially_assignable_equals(resolver, x.type, slot.type)
            for y in x.provides | {x.name}}
        result = dataclasses.replace(slot, provides=slot.provides | names)
        return result
    base_enhanced = [find_inheritance_matches(x) for x in base_slots]
    exclusion_set = {y for x in base_enhanced for y in x.provides}
    parent_filtered = [x for x in parent_slots if x.name not in exclusion_set]
    # Return a list of all slots refined so that the overridden ones are not visible
    return base_enhanced + parent_filtered


def parent_mapping(
        resolver: g.Resolver,
        parent: s.ClassStatement,
        parent_type: t.TypeSpec,
        mapping: dict[str, t.TypeSpec]
) -> dict[str, t.TypeSpec]:
    """`parent`'s type parameters bound to the arguments of `parent_type` (how
    a class names it in its implements list), those arguments rewritten by
    `mapping` into the terms of the class a member lookup started from."""
    if not (isinstance(parent_type, t.ClassSpec) and parent.type_params and parent_type.type_params):
        return {}
    return {p.name: t.substitute_placeholders(a, mapping, resolver)
            for p, a in zip(parent.type_params, parent_type.type_params)}


def may_override(resolver: g.Resolver, own_type: t.TypeSpec | None, inherited_type: t.TypeSpec | None) -> bool:
    """Whether a class member of `own_type` may override an inherited member of
    `inherited_type`, both written in the class's terms. False only when both
    are typed and the types definitely differ — an overload, not an override."""
    if own_type is None or inherited_type is None:
        return True
    return t.trivially_assignable_equals(resolver, inherited_type, own_type) is not False


def fragile_base_captures(
        resolver: g.Resolver,
        base_slots: list[s.ClassFunctionSlot],
        parent_classes: list[s.ClassStatement]
) -> list[tuple[s.ClassFunctionSlot, str, list[str]]]:
    """Base slots that override two or more methods declared by a SINGLE
    immediate parent — the fragile-base hazard worth flagging: that one parent
    has a set of very-similar functions which a broad override silently
    subsumes, so widening the override changes what several of them dispatch
    to. Overriding one method each across DIFFERENT parents (a diamond, or two
    interfaces declaring the same method) is normal and does not warn — the
    count is per immediate parent, over that parent's OWN declared methods
    (one level up). Returns (base_slot, parent_name, captured method names).
    (Ruling 2026-07-04: warn, and name the parent.)"""
    out: list[tuple[s.ClassFunctionSlot, str, list[str]]] = []
    for slot in base_slots:
        for parent in parent_classes:
            captured = sorted({x.name for x in create_slots_from_members(parent)
                               if g.match_member_name(slot.name, x.name)
                               and t.trivially_assignable_equals(resolver, x.type, slot.type)})
            if len(captured) > 1:
                out.append((slot, parent.name, captured))
    return out


def invert_and_merge_slots(slots: list[s.ClassFunctionSlot]) -> dict[str, set[str]]:
    def invert(slot: s.ClassFunctionSlot) -> dict[str, set[str]]:
        return {name: {slot.name} for name in slot.provides}
    def merge(a: dict[str, set[str]], b: dict[str, set[str]]) -> dict[str, set[str]]:
        return a | b | {name: a[name] | b[name] for name in a.keys() & b.keys()}
    result = reduce(merge, [invert(slot) for slot in slots], {})
    return result


def find_parents_or_error(
        child: s.ClassStatement,
        resolver: g.Resolver
) -> list[tuple[t.TypeSpec, s.ClassStatement|p.Error]]:
    """The types `child` says it inherits from, each with its declaration, or
    with the error that keeps it from being a parent. For its own compile and
    check: `resolver` is the scope `child` is written in."""
    def find_parent_or_error(written: t.TypeSpec) -> tuple[t.TypeSpec, s.ClassStatement|p.Error]:
        parent = _declaration_or_error(written, resolver)
        if isinstance(parent, p.Error):
            return written, parent
        # Preserve the written type's parameters (compiled to resolve aliases like NamedSpec)
        # so _all_parents retains parameterization info for monomorphization.
        compiled_parameters = tuple(parameter.compile(resolver)[0] for parameter in written.type_params)
        resolved = t.ClassSpec(written.line_ref, parent.name, compiled_parameters)
        cycle = _cycle_through(child, parent, resolver)
        if cycle is None:
            return resolved, parent
        names = " : ".join(f"`{g.bare_name(name)}`" for name in cycle)
        return resolved, p.Error(written.line_ref, f"Circular inheritance: {names}")

    return [find_parent_or_error(written) for written in child.implements]


def known_parents(
        child: s.ClassStatement,
        resolver: g.Resolver
) -> list[tuple[t.ClassSpec, s.ClassStatement]]|None:
    """The parents of `child`, for any scope; None until `child` has compiled,
    as the names it wrote mean nothing outside its own. One its check reports,
    a name that did not resolve or an interface that inherits from `child` in
    its turn, is no parent: so every walk over these ends."""
    if child._all_parents is None and child.implements:
        return None
    found = [(resolved, _declaration_or_error(resolved, resolver))
             for resolved in child.implements if isinstance(resolved, t.ClassSpec)]
    return [(resolved, parent) for resolved, parent in found
            if isinstance(parent, s.ClassStatement) and _cycle_through(child, parent, resolver) is None]


def _declaration_or_error(written: t.TypeSpec, resolver: g.Resolver) -> s.ClassStatement|p.Error:
    if not isinstance(written, t.NamedSpec) and not isinstance(written, t.ClassSpec):
        return p.Error(written.line_ref, "Class cannot inherit from this type")
    found = resolver.find_type(written.name)
    if not found:
        return p.Error(written.line_ref, f"Could not find class named \"{written.name}\"")
    if len(found) > 1:
        return p.Error(written.line_ref, f"Found too many classes named \"{written.name}\"")
    statement = found[0].statement
    if not isinstance(statement, s.ClassStatement):
        return p.Error(written.line_ref, f"Found non-class named \"{written.name}\"")
    return statement


def _cycle_through(child: s.ClassStatement, parent: s.ClassStatement, resolver: g.Resolver) -> list[str]|None:
    """The names on the way from `child` back to itself through `parent`; None
    when `parent` does not lead back. Only names an ancestor's own compile has
    resolved are followed: the others mean nothing here."""
    def path_to_child(path: list[str], ancestor: s.ClassStatement) -> list[str]|None:
        longer = path + [ancestor.name]
        if ancestor.name == child.name:
            return longer
        if ancestor.name in path:
            return None     # a cycle further up, without `child`: an error there
        further = (_declaration_or_error(resolved, resolver)
                   for resolved in ancestor.implements if isinstance(resolved, t.ClassSpec))
        paths = (path_to_child(longer, declaration) for declaration in further
                 if isinstance(declaration, s.ClassStatement))
        return next((found for found in paths if found is not None), None)

    return path_to_child([child.name], parent)


def create_thunk(class_name: str, let: s.LetStatement, resolver: g.Resolver) -> cg_ir.Function:
    xtype = langtools.checked_cast(t.CallableSpec, let.get_type())
    param_type = langtools.checked_cast(cg_t.Struct, xtype.parameters.generate(resolver))
    param_vars = [cg_p.StackVariable(ft, fn) for fn, ft in param_type.fields]
    xthis = cg_t.Struct((("this", cg_t.DataPointer()),))
    result_type = xtype.result.generate(resolver)
    result_var = cg_p.StackVariable(result_type, "result")
    locals = cg_t.Struct((("result", result_type),))
    op_call = cg_o.Call(
        cg_p.ObjectField(cg_t.FunctionPointer(), cg_p.StackVariable(cg_t.DataPointer(), "this"), class_name, let.name, None),
        cg_p.NewStruct(tuple((sv.name, sv) for sv in param_vars)),
        result_var)
    op_return = cg_o.Return(result_var)
    thunk = cg_ir.Function(let.name, xthis + param_type, result_type, locals, (op_call, op_return))
    return thunk
