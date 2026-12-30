"""Match coverage: the warnings a simple match earns — the variants its arms
leave unmatched, and the arms that can never be reached (port:
bootstrap/frontend/match_coverage.yafl).

Only a match the check can follow is checked: one over a union, an enum or an
interface whose arms are each unguarded and compare nothing, and are the else
arm or a type test whose field patterns cannot fail. Its value's SPACE is its
variants (an enum member of a union stands for each of its variants, since
an arm may name some of them, and an interface for itself and each class the
arms name); each arm takes the variants its type accepts from what is left. An
arm that takes nothing is unreachable, and what is left at the end is missing.

Any other match — an arm that compares a value, tests a field's type or has
a guard — is not checked: whether it is complete cannot be told in general,
and a value no arm matches stops the program at the match's final abort.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from parsing.parselib import Error

import pyast.resolver as g
import pyast.typespec as t
from pyast import union_repr


@dataclass
class Space:
    """The variants of a value, in canonical order, a printable label for
    each, those no value inhabits (an uncovered one is not missing), and, but
    for an enum's, the type a pattern must accept to take each."""
    keys: list
    labels: dict
    uninhabited: set = field(default_factory=set)
    types: dict = field(default_factory=dict)


def coverage_warnings(match, value_type: t.TypeSpec, resolver: g.Resolver) -> list[Error]:
    """A warning for each unreachable arm, and one listing the variants no
    arm takes — for a match the check can follow, and nothing otherwise."""
    def followed(arm, resolver: g.Resolver) -> bool:
        """An arm the check can follow: unguarded, comparing nothing, and with
        field patterns that cannot fail — the else arm or a plain type test."""
        pattern = arm.pattern
        return (arm.guard is None and not pattern.values
                and fields_irrefutable(pattern, resolver))

    if not isinstance(value_type, (t.EnumSpec, t.CombinationSpec)):
        return []
    if not all(followed(arm, resolver) for arm in match.arms):
        return []
    sp = space(value_type, [arm.pattern.type_spec for arm in match.arms], resolver)
    if sp is None:
        return []
    left = set(sp.keys)
    warnings = []
    for arm in match.arms:
        pattern = arm.pattern
        taken = set(sp.keys) if pattern.type_spec is None else type_covers(pattern.type_spec, value_type, sp, resolver)
        if not taken & left:
            warnings.append(Error.warning(arm.line_ref,
                "unreachable arm: everything it matches is matched before it", "unreachable-arm"))
        left -= taken
    missing = [k for k in sp.keys if k in left and k not in sp.uninhabited]
    if missing:
        shown = " | ".join(sp.labels[k] for k in missing[:4])
        more = "" if len(missing) <= 4 else f" (+{len(missing) - 4} more)"
        warnings.append(Error.warning(match.line_ref, f"non-exhaustive match; missing: {shown}{more}",
                                      "non-exhaustive-match"))
    return warnings


def space(value_type: t.TypeSpec, patterns: list, resolver: g.Resolver) -> Space | None:
    """The variants of a union or enum value matched against types `patterns`,
    or None while they cannot be enumerated yet."""
    if isinstance(value_type, t.EnumSpec):
        leaves = sorted(value_type.valid_leaf_names)
        return Space(leaves, {leaf: leaf for leaf in leaves})
    variants = union_variants(value_type, patterns, resolver)
    if variants is None:
        return None
    return Space(list(variants), {k: name for k, (name, _spec) in variants.items()},
                 {k for k, (_n, spec) in variants.items()
                  if isinstance(spec, t.EnumSpec) and not spec.valid_leaf_names},
                 {k: spec for k, (_n, spec) in variants.items()})


def type_covers(type_spec: t.TypeSpec, value_type: t.TypeSpec, sp: Space, resolver: g.Resolver) -> set:
    """The variants of `sp` — the space of `value_type` — a pattern of
    `type_spec` accepts: those it is assignable from (an interface covers its
    implementors)."""
    if isinstance(type_spec, t.CombinationSpec):
        return set().union(*(type_covers(m, value_type, sp, resolver) for m in type_spec.repr_members()))
    if isinstance(value_type, t.EnumSpec):
        return set(type_spec.valid_leaf_names) & set(sp.keys) if isinstance(type_spec, t.EnumSpec) else set()
    return {k for k in sp.keys if type_spec.trivially_assignable_from(resolver, sp.types[k]) is True}


def can_match(type_spec: t.TypeSpec, value_type: t.TypeSpec, resolver: g.Resolver) -> bool:
    """Whether a pattern of `type_spec` can match some value of `value_type`:
    it accepts one of a union's variants (a parent level accepts each of its
    sibling members), or, for any other value, the two types are related one
    way or the other. While either is unresolved, it can."""
    if isinstance(value_type, (t.EnumSpec, t.CombinationSpec)):
        sp = space(value_type, [type_spec], resolver)
        return sp is None or bool(type_covers(type_spec, value_type, sp, resolver))
    return (value_type.trivially_assignable_from(resolver, type_spec) is not False
            or type_spec.trivially_assignable_from(resolver, value_type) is not False)


def irrefutable(pattern, resolver: g.Resolver) -> bool:
    """Whether a pattern matches every value of its value's type: no values
    compared, no type narrower than the value's, and every field's pattern
    irrefutable in turn."""
    if pattern.values:
        return False
    if pattern.type_spec is not None and (
            pattern.value_type is None
            or pattern.type_spec.trivially_assignable_from(resolver, pattern.value_type) is not True):
        return False
    return fields_irrefutable(pattern, resolver)


def fields_irrefutable(pattern, resolver: g.Resolver) -> bool:
    """Whether every field's pattern is irrefutable, each field read."""
    return all(f.read is not None and irrefutable(f.pattern, resolver) for f in pattern.fields)


def union_variants(subj_type: t.CombinationSpec, patterns: list, resolver: g.Resolver):
    """A union's space: each member, except that an ENUM member stands for its
    variants, one entry each — an arm may name some of them (`EOFError` within
    `String|IOError`) — and an INTERFACE for itself and for each of `patterns`
    that narrows it. Keyed by the member's scoped id (and `/variant` for an
    enum's, or an interface's), in canonical member order; each entry is
    (printable name, the type an arm must accept). repr_members, not raw
    .types: the canonical member set folds nested unions and variants subsumed
    by their own enum. None until every member, and each such pattern, resolves."""
    out = {}
    named = [part for pattern in patterns
             for part in (pattern.repr_members() if isinstance(pattern, t.CombinationSpec) else (pattern,))]
    for member in subj_type.repr_members():
        uid = t.scoped_unique_id(member, resolver)
        if uid is None:
            return None
        name = getattr(member, "name", uid)
        if isinstance(member, t.EnumSpec) and len(member.valid_leaf_names) > 1:
            for leaf in sorted(member.valid_leaf_names):
                leaf_spec = t.enum_variant(member, leaf, resolver)
                if leaf_spec is None:
                    return None
                out[f"{uid}/{leaf}"] = (leaf, leaf_spec)
        else:
            out[uid] = (name, member)
            for part in named:
                if union_repr.narrows(part, member, resolver):
                    part_uid = t.scoped_unique_id(part, resolver)
                    if part_uid is None:
                        return None
                    out[f"{uid}/{part_uid}"] = (part.name, part)
    return out
