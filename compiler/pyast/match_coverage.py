"""Match coverage: what a match's arms leave unmatched, and which arms can
never be reached (port: bootstrap/frontend/match_coverage.yafl).

A value's SPACE is what the arms must cover between them:
- a tuple's is the product of its fields' spaces;
- a union's or an enum's is its variants (an enum member of a union stands
  for each of its variants, since an arm may name some of them);
- a primitive's is each literal the arms name at that place, and the rest;
- anything else is a single value.

A pattern COVERS part of the space of the value it matches:
- a pattern that tests nothing covers all of it;
- a literal covers its own value (a range covers nothing: it is not
  enumerated);
- a type covers the variants it accepts, provided the patterns of its fields
  cannot fail — each covers its whole space — and nothing otherwise;
- a tuple pattern on a tuple covers the product of what its entries cover.

A pattern may also MATCH more than it covers: a literal or a field pattern
can fail on a value its type admits. Each unguarded arm takes what it covers
from what is left; an arm none of whose possible matches is left is
unreachable, and what is left at the end is missing.
"""
from __future__ import annotations

import itertools
from dataclasses import dataclass, field

from parsing.parselib import Error

import pyast.resolver as g
import pyast.typespec as t


# The values of a primitive that no literal at that place names.
REST = "$rest"


@dataclass
class Space:
    """The keys of a value's space in canonical order, a printable label for
    each, and those no value inhabits (an uncovered one is not missing).
    `components` are a product's factors, one per tuple field."""
    keys: list
    labels: dict
    uninhabited: set = field(default_factory=set)
    components: list | None = None


def _is_wildcard(pattern) -> bool:
    return pattern.type_spec is None and not pattern.literals and not pattern.fields


def _is_tuple_pattern(pattern) -> bool:
    """A pattern reading the fields of its value's own type, with no type of
    its own: `(a, b)`, `(left = l)`."""
    return pattern.type_spec is None and not pattern.literals and bool(pattern.fields)


def _entry_patterns(pattern, tuple_type: t.TupleSpec) -> list:
    """For a tuple pattern on a tuple, the pattern each field is matched
    against, in field order; None for a field it does not list."""
    out = [None] * len(tuple_type.entries)
    for f in pattern.fields:
        found = f.read.tuple_entry(tuple_type.entries) if f.read is not None else None
        if found is not None:
            out[found[0]] = f.pattern
    return out


def _literal_key(lit) -> tuple | None:
    """A literal's key in a primitive's space; None for a range, and for a NaN
    float, which equals nothing."""
    from pyast.match import MatchRange, literal_kind
    if isinstance(lit, MatchRange) or lit.value != lit.value:
        return None
    return (literal_kind(lit), lit.value)


def space(value_type: t.TypeSpec, patterns: list, resolver: g.Resolver) -> Space | None:
    """The space of a value of `value_type` that `patterns` are matched
    against, or None while it cannot be enumerated yet."""
    if isinstance(value_type, t.TupleSpec):
        components = []
        for i, entry in enumerate(value_type.entries):
            at_i = [_entry_patterns(p, value_type)[i] for p in patterns if _is_tuple_pattern(p)]
            component = space(entry.type, [p for p in at_i if p is not None], resolver)
            if component is None:
                return None
            components.append(component)
        keys = list(itertools.product(*(c.keys for c in components)))
        labels = {k: ", ".join(c.labels[part] for c, part in zip(components, k)) for k in keys}
        uninhabited = {k for k in keys if any(part in c.uninhabited for c, part in zip(components, k))}
        return Space(keys, labels, uninhabited, components)
    if isinstance(value_type, t.EnumSpec):
        leaves = sorted(value_type.valid_leaf_names)
        return Space(leaves, {leaf: leaf for leaf in leaves})
    if isinstance(value_type, t.CombinationSpec):
        variants = union_variants(value_type, resolver)
        if variants is None:
            return None
        return Space(list(variants), {k: name for k, (name, _spec, _member) in variants.items()},
                     {k for k, (_n, spec, _m) in variants.items()
                      if isinstance(spec, t.EnumSpec) and not spec.valid_leaf_names})
    keys = list(dict.fromkeys(key for p in patterns for lit in p.literals
                              if (key := _literal_key(lit)) is not None))
    labels = {k: f'"{k[1]}"' if k[0] == "str" else str(k[1]) for k in keys}
    labels[REST] = "any other value" if keys else "any value"
    return Space(keys + [REST], labels)


def covered(pattern, value_type: t.TypeSpec, sp: Space, resolver: g.Resolver) -> set:
    """The keys of `sp` — the space of `value_type` — that `pattern` covers."""
    if pattern.literals:
        if isinstance(value_type, (t.EnumSpec, t.CombinationSpec)):
            return set()                       # a union's space has no literal keys
        return {key for lit in pattern.literals if (key := _literal_key(lit)) in sp.labels}
    if _is_wildcard(pattern):
        return set(sp.keys)
    if _is_tuple_pattern(pattern) and isinstance(value_type, t.TupleSpec):
        parts = [set(c.keys) if p is None else covered(p, entry.type, c, resolver)
                 for p, entry, c in zip(_entry_patterns(pattern, value_type), value_type.entries, sp.components)]
        return {k for k in sp.keys if all(part in got for part, got in zip(k, parts))}
    if not all(f.read is not None and irrefutable(f.pattern, resolver) for f in pattern.fields):
        return set()
    if pattern.type_spec is None:
        return set(sp.keys)
    return type_covers(pattern.type_spec, value_type, sp, resolver)


def possible(pattern, value_type: t.TypeSpec, sp: Space, resolver: g.Resolver) -> set:
    """The keys of `sp` that `pattern` may match: what it covers, and also what
    its literals or field patterns may match without covering it."""
    if pattern.literals:
        if isinstance(value_type, (t.EnumSpec, t.CombinationSpec)):
            from pyast.match import _literal_target
            target = _literal_target(pattern, value_type, resolver)
            return type_covers(target, value_type, sp, resolver) if target is not None else set()
        if any(_literal_key(lit) is None for lit in pattern.literals):
            return set(sp.keys)                # a range may match any value
        return covered(pattern, value_type, sp, resolver)
    if _is_tuple_pattern(pattern) and isinstance(value_type, t.TupleSpec):
        parts = [set(c.keys) if p is None else possible(p, entry.type, c, resolver)
                 for p, entry, c in zip(_entry_patterns(pattern, value_type), value_type.entries, sp.components)]
        return {k for k in sp.keys if all(part in got for part, got in zip(k, parts))}
    if pattern.type_spec is None:
        return set(sp.keys)
    return type_covers(pattern.type_spec, value_type, sp, resolver)


def type_covers(type_spec: t.TypeSpec, value_type: t.TypeSpec, sp: Space, resolver: g.Resolver) -> set:
    """The keys of `sp` a pattern of `type_spec` accepts, by type alone: the
    variants it is assignable from (an interface covers its implementors), or
    everything when the value is not a union and the type accepts it."""
    if isinstance(type_spec, t.CombinationSpec):
        return set().union(*(type_covers(m, value_type, sp, resolver) for m in type_spec.repr_members()))
    if isinstance(value_type, t.EnumSpec):
        return set(type_spec.valid_leaf_names) & set(sp.keys) if isinstance(type_spec, t.EnumSpec) else set()
    if isinstance(value_type, t.CombinationSpec):
        variants = union_variants(value_type, resolver) or {}
        return {k for k in sp.keys if k in variants
                and type_spec.trivially_assignable_from(resolver, variants[k][1]) is True}
    return set(sp.keys) if type_spec.trivially_assignable_from(resolver, value_type) is True else set()


def can_match(type_spec: t.TypeSpec, value_type: t.TypeSpec, resolver: g.Resolver) -> bool:
    """Whether a pattern of `type_spec` can match some value of `value_type`:
    it accepts one of a union's variants (a parent level accepts each of its
    sibling members), or, for any other value, the two types are related one
    way or the other. While either is unresolved, it can."""
    if isinstance(value_type, (t.EnumSpec, t.CombinationSpec)):
        sp = space(value_type, [], resolver)
        return sp is None or bool(type_covers(type_spec, value_type, sp, resolver))
    return (value_type.trivially_assignable_from(resolver, type_spec) is not False
            or type_spec.trivially_assignable_from(resolver, value_type) is not False)


def irrefutable(pattern, resolver: g.Resolver) -> bool:
    """Whether a pattern matches every value of its value's type: no literal
    (its primitive always has values it does not name), no type narrower than
    the value's, and every field's pattern irrefutable in turn."""
    if pattern.literals:
        return False
    if pattern.type_spec is not None and (
            pattern.value_type is None
            or pattern.type_spec.trivially_assignable_from(resolver, pattern.value_type) is not True):
        return False
    return all(f.read is not None and irrefutable(f.pattern, resolver) for f in pattern.fields)


def _walk(arms, value_type: t.TypeSpec, resolver: g.Resolver):
    """(space, [(arm, whether it is reachable)], keys left at the end) — each
    unguarded arm in turn taking what it covers from what is left — or None
    while the space cannot be enumerated."""
    sp = space(value_type, [arm.pattern for arm in arms], resolver)
    if sp is None:
        return None
    left = set(sp.keys)
    steps = []
    for arm in arms:
        reachable = bool(possible(arm.pattern, value_type, sp, resolver) & left)
        taken = set() if arm.guard is not None else covered(arm.pattern, value_type, sp, resolver) & left
        steps.append((arm, reachable))
        left -= taken
    return sp, steps, left


def coverage_errors(match, value_type: t.TypeSpec, resolver: g.Resolver) -> list[Error]:
    """An error for each unreachable arm, and one listing what no arm covers."""
    walked = _walk(match.arms, value_type, resolver)
    if walked is None:
        return []
    sp, steps, left = walked
    errors = [Error(arm.line_ref, "unreachable arm: everything it matches is matched before it")
              for arm, reachable in steps if not reachable]
    missing = [k for k in sp.keys if k in left and k not in sp.uninhabited]
    if missing:
        shown = " | ".join(sp.labels[k] for k in missing[:4])
        more = "" if len(missing) <= 4 else f" (+{len(missing) - 4} more)"
        errors.append(Error(match.line_ref, f"non-exhaustive match; missing: {shown}{more}"))
    return errors


def union_variants(subj_type: t.CombinationSpec, resolver: g.Resolver):
    """A union's space: each member, except that an ENUM member stands for its
    variants, one entry each — an arm may name some of them (`EOFError` within
    `String|IOError`). Keyed by the member's scoped id (and `/variant` for an
    enum's), in canonical member order; each entry is (printable name, the type
    an arm must accept, the member's printable name). repr_members, not raw
    .types: the canonical member set folds nested unions and variants subsumed
    by their own enum. None until every member resolves."""
    out = {}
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
                out[f"{uid}/{leaf}"] = (leaf, leaf_spec, name)
        else:
            out[uid] = (name, member, name)
    return out
