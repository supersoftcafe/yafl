"""MatchPattern, MatchArm and MatchExpression — pattern matching.

A match matches ONE value: its subject, or, with several subjects, the tuple
of them — a tuple of one value is the value itself, so `match(x)` matches `x`,
and if `x` is a tuple, `match(x)` is `match(y = x.y, z = x.z)`. Each arm
matches that value against ONE pattern. An arm's entry list is a tuple
pattern, collapsing the way a tuple does: `(p)` is `p`, `()` matches anything.

A pattern is the same at every depth (MatchPattern):
- `name`, `_` — anything, bound to `name` or to nothing;
- `name: Type`, `_: Type`, `:Type` — a value of that type;
- `name: Type(entry, …)` — and the fields of that type;
- `(entry, …)` — the fields of the value's own type (a tuple's, by position);
- `*v` — a value equal to `v`, a literal or a name; `*lo .. hi` a range, and
  several separated by `|`; after a binding or a type, as `c: Colour*RED`, the
  value is bound and compared.
An entry without `=` takes the next field in declaration order; `field =
pattern` names one; positional entries come first, and a field not listed is
not tested (MatchField).

One code path serves every pattern at every depth: compile (_compile_pattern),
scope (_pattern_scope), check (_pattern_errors), coverage (match_coverage) and
code generation (_pattern_steps), each recursing through the fields.
"""
from __future__ import annotations

import dataclasses
import pyast.rewrite as rw
from dataclasses import dataclass, field
from functools import reduce
from typing import Any, Callable

from parsing.tokenizer import LineRef
from parsing.parselib import Error

import codegen.ops as cg_o
import codegen.param as cg_p
import codegen.typedecl as cg_t

import pyast.expression as e
import pyast.resolver as g
import pyast.statement as s
import pyast.typespec as t
import pyast.hints as h
from pyast import enum_tree, match_coverage, union_repr


# Primitive builtin types that support literal-pattern matching: arbitrary-
# precision Int (bigint), String (str), the fixed-width integers (int8..
# int64 — a char literal is an int32), and the floats. Float comparison is
# allowed generally (as in expressions); NaN compares false to everything,
# so it matches no literal and no range.
_PRIMITIVE_MATCH_INT_TYPES = ("bigint", "int8", "int16", "int32", "int64")
_PRIMITIVE_MATCH_FLOAT_TYPES = ("float32", "float64")

def _is_primitive_match_type(type_name: str) -> bool:
    return (type_name == "str" or type_name in _PRIMITIVE_MATCH_INT_TYPES
            or type_name in _PRIMITIVE_MATCH_FLOAT_TYPES)

def _match_int_precision(type_name: str) -> int:
    """Expected IntegerExpression.precision for an integer-like match subject:
    0 for bigint, else the fixed width (int32 → 32)."""
    return 0 if type_name == "bigint" else int(type_name[3:])

def _float_precision_fits(lit: "e.FloatExpression", type_name: str) -> bool:
    """An unsuffixed float literal (precision 0) narrows to its subject's
    width; a suffixed one must match exactly."""
    return lit.precision in (0, int(type_name[5:]))


# ── Bindings ─────────────────────────────────────────────────────────────────

def _bound(name: str | None) -> bool:
    return bool(name) and name != "_"


def _unique_name(pattern: "MatchPattern") -> str | None:
    """The name a pattern binds under: its own, made unique to the pattern.

    Two arms can bind the same identifier at different types; renaming each
    binding to a name unique to its source location gives each its own typed
    local and its own state-object field. hash6() is derived from line_ref,
    so the result is deterministic across runs and stable across passes.

    Idempotent: a name already carrying the suffix is returned as it is, so
    re-running compile is a no-op and the suffix ast_inline appends to tell
    inlined copies apart survives a second look-up. A pattern that binds
    nothing keeps its (empty) name."""
    if not _bound(pattern.name) or "@arm" in pattern.name:
        return pattern.name
    return f"{pattern.name}@arm{pattern.line_ref.hash6()}"


def _hidden_name(pattern: "MatchPattern") -> str:
    """The binding of a pattern looked inside that names none: a name no
    source can spell, unique to the pattern."""
    return f"$pat@arm{pattern.line_ref.hash6()}"


def _binding_resolver(resolver: g.Resolver, pattern: "MatchPattern",
                      bound_type: t.TypeSpec | None) -> g.Resolver:
    """`resolver` with the pattern's name bound at `bound_type`: a LOCAL let
    under the pattern's unique name, found by that name or by the name as
    written (the first compile pass on a body). No-op when the pattern binds
    nothing or there is no type to bind at."""
    if not _bound(pattern.name) or bound_type is None:
        return resolver
    unique = _unique_name(pattern)

    def find(query: str) -> list:
        if unique == query or g.name_matches(pattern.name, query):
            let = s.LetStatement(pattern.line_ref, unique, None, {}, (), None, bound_type)
            return [g.Resolved(unique, let, g.ResolvedScope.LOCAL)]
        return []
    return g.ResolverData(resolver, find)


# ── Values ───────────────────────────────────────────────────────────────────
# `*v` compares the value with `v`, a literal or a name (a global, a constant,
# a local or a parameter); `*lo .. hi` tests a range; `|` separates
# alternatives. A primitive is compared directly; any other type through its
# own `==` (and `<=`, for a range), in the comparison compile builds as the
# pattern's `test` (_comparison).

@dataclass
class MatchRange:
    """An inclusive `lo .. hi` alternative among a pattern's values — each
    bound a literal or a name. `(*0 | 5 .. 7)` is eq-0 OR in-[5,7]. Quacks
    like the slice of the Expression interface the value machinery uses."""
    line_ref: LineRef
    lo: e.Expression
    hi: e.Expression

    def get_type(self, resolver: g.Resolver) -> t.TypeSpec | None:
        return self.lo.get_type(resolver)

    def compile(self, resolver: g.Resolver, expected_type: t.TypeSpec | None) -> tuple["MatchRange", list[s.Statement], h.Hints]:
        lo, lo_stmts, lo_hints = self.lo.compile(resolver, None)
        hi, hi_stmts, hi_hints = self.hi.compile(resolver, None)
        return dataclasses.replace(self, lo=lo, hi=hi), lo_stmts + hi_stmts, h.merge(lo_hints, hi_hints)

    def check(self, resolver: g.Resolver, expected_type: t.TypeSpec | None) -> list:
        """The bounds' own checks; two literal bounds must also be of one kind
        and width, and not empty. A named bound's type is checked against the
        value compared (_value_fit_errors)."""
        errors = self.lo.check(resolver, None) + self.hi.check(resolver, None)
        if isinstance(self.lo, e.IntegerExpression) and isinstance(self.hi, e.IntegerExpression):
            if self.lo.precision != self.hi.precision:
                errors.append(Error(self.line_ref, "range bounds must be the same integer type"))
            elif self.lo.value > self.hi.value:
                errors.append(Error(self.line_ref,
                    f"empty range: {self.lo.value} .. {self.hi.value} matches nothing"))
            return errors
        if isinstance(self.lo, e.FloatExpression) and isinstance(self.hi, e.FloatExpression):
            # Precision 0 is the unsuffixed literal — it narrows to context.
            if self.lo.precision and self.hi.precision and self.lo.precision != self.hi.precision:
                errors.append(Error(self.line_ref, "range bounds must be the same float type"))
            elif self.lo.value > self.hi.value:
                errors.append(Error(self.line_ref,
                    f"empty range: {self.lo.value} .. {self.hi.value} matches nothing"))
            return errors
        if _is_literal(self.lo) and _is_literal(self.hi):
            errors.append(Error(self.line_ref, "range bounds must both be integers (or chars) or both floats"))
        return errors

    def search_and_replace(self, resolver: g.Resolver, replace: Callable[[g.Resolver, Any], Any]) -> "MatchRange":
        return rw.rebuild(self,
            lo=self.lo.search_and_replace(resolver, replace),
            hi=self.hi.search_and_replace(resolver, replace))


def _is_literal(x) -> bool:
    return isinstance(x, (e.IntegerExpression, e.FloatExpression, e.StringExpression))


def _value_probe(v) -> e.Expression:
    """A value, or a range's lower bound: what says its type."""
    return v.lo if isinstance(v, MatchRange) else v


def _is_primitive_compare(spec: t.TypeSpec | None) -> bool:
    """Whether values are compared with `spec` directly, not through `==`."""
    return isinstance(spec, t.BuiltinSpec) and _is_primitive_match_type(spec.type_name)


def _literal_kind_error(lit, type_name: str, line_ref: LineRef) -> Error | None:
    """Whether one literal (or range of literals) can match a primitive of `type_name`."""
    is_float = type_name in _PRIMITIVE_MATCH_FLOAT_TYPES
    if isinstance(lit, MatchRange):
        if type_name == "str":
            return Error(lit.line_ref, "a range arm needs an integer or float subject")
        if is_float:
            if not (isinstance(lit.lo, e.FloatExpression) and _float_precision_fits(lit.lo, type_name)):
                return Error(lit.line_ref, f"range bound type mismatch: subject is {type_name}")
        elif isinstance(lit.lo, e.IntegerExpression) and lit.lo.precision != _match_int_precision(type_name):
            return Error(lit.line_ref, f"range bound type mismatch: subject is {type_name}")
        return None
    if type_name == "str":
        if not isinstance(lit, e.StringExpression):
            return Error(line_ref, f"literal arm type mismatch: expected string, got {type(lit).__name__}")
        return None
    if is_float:
        if not (isinstance(lit, e.FloatExpression) and _float_precision_fits(lit, type_name)):
            return Error(line_ref, f"literal arm type mismatch: subject is {type_name}")
        return None
    # integer-like: bigint or a fixed-width int (int8..int64). The literal's
    # precision must match the subject's, since there is no implicit
    # Int/Int32 coercion. A char literal is int32, so it matches an Int32
    # subject; a bare `65` is bigint.
    if not isinstance(lit, e.IntegerExpression):
        return Error(line_ref, f"literal arm type mismatch: expected integer, got {type(lit).__name__}")
    if lit.precision != _match_int_precision(type_name):
        return Error(line_ref, f"literal arm type mismatch: subject is {type_name}")
    return None


def _bound_fit_error(x: e.Expression, target: t.TypeSpec, resolver: g.Resolver, line_ref: LineRef) -> Error | None:
    """Whether one literal or name can be compared with a value of `target`."""
    if _is_literal(x):
        if not _is_primitive_compare(target):
            return Error(line_ref, "a literal is compared only with a primitive value")
        return _literal_kind_error(x, target.type_name, line_ref)
    ty = x.get_type(resolver)
    if ty is not None and target.trivially_assignable_from(resolver, ty) is not True:
        return Error(x.line_ref, "this value is not of the type it is compared with")
    return None


def _value_fit_errors(pattern: "MatchPattern", resolver: g.Resolver) -> list[Error]:
    """Each value must be one the pattern's value can be compared with: a
    literal of its primitive, or a name of its type."""
    target = pattern.compare_type
    if target is None:
        if _is_literal(_value_probe(pattern.values[0])):
            return [Error(pattern.line_ref, "a literal pattern needs a primitive of the literal's type here")]
        return [Error(pattern.line_ref, "nothing here can be compared with a value of this type")]
    errors = []
    for v in pattern.values:
        if isinstance(v, MatchRange) and _is_primitive_compare(target) and (
                target.type_name == "str" or (_is_literal(v.lo) and _is_literal(v.hi))):
            found = [_literal_kind_error(v, target.type_name, pattern.line_ref)]
        elif isinstance(v, MatchRange):
            found = [_bound_fit_error(b, target, resolver, pattern.line_ref) for b in (v.lo, v.hi)]
        else:
            found = [_bound_fit_error(v, target, resolver, pattern.line_ref)]
        errors += [err for err in found if err is not None]
    return errors


def _compare_type(pattern: "MatchPattern", resolver: g.Resolver) -> t.TypeSpec | None:
    """The type a pattern's values are compared at: the value's own (or its
    type's), or the one member of a union value that the first value's type
    is — a literal's primitive by name, a name's type by assignment. None
    without values, while a type is unknown, or when no one member fits."""
    base = pattern.type_spec or pattern.value_type
    if not pattern.values or base is None:
        return None
    probe = _value_probe(pattern.values[0])
    if _is_literal(probe):
        if isinstance(base, t.BuiltinSpec):
            return base if _is_primitive_match_type(base.type_name) else None
        lit_type = probe.get_type(resolver)
        if isinstance(base, t.CombinationSpec) and isinstance(lit_type, t.BuiltinSpec):
            return next((m for m in base.repr_members()
                         if isinstance(m, t.BuiltinSpec) and m.type_name == lit_type.type_name), None)
        return None
    ty = probe.get_type(resolver)
    if ty is None:
        return None
    if isinstance(base, t.CombinationSpec):
        fits = [m for m in base.repr_members() if m.trivially_assignable_from(resolver, ty) is True]
        return fits[0] if len(fits) == 1 else None
    return base if base.trivially_assignable_from(resolver, ty) is True else None


def _comparison(pattern: "MatchPattern") -> e.Expression:
    """The test of a value with no primitive comparison, over the pattern's
    binding `x`: `x == a ? true : (lo <= x ? x <= hi : false)`, one
    alternative after another, through the type's own operators. What it
    adds is made up at each value's place: it marks no source text."""
    def call(op: str, lr: LineRef, left: e.Expression, right: e.Expression) -> e.Expression:
        return e.CallExpression(lr, e.NamedExpression(lr, f"`{op}`"), e.TupleExpression(lr, [
            e.TupleEntryExpression.invented(None, left), e.TupleEntryExpression.invented(None, right)]))

    def one(v) -> e.Expression:
        lr = v.line_ref.invented()
        held = e.NamedExpression(lr, pattern.name)
        if isinstance(v, MatchRange):
            return e.TernaryExpression(lr, call("<=", lr, v.lo, held), call("<=", lr, held, v.hi),
                                       e.BoolExpression(lr, False))
        return call("==", lr, held, v)

    *rest, last = pattern.values
    return reduce(lambda acc, v: e.TernaryExpression(v.line_ref.invented(), one(v),
                                                     e.BoolExpression(v.line_ref.invented(), True), acc),
                  reversed(rest), one(last))


# ── Patterns ─────────────────────────────────────────────────────────────────

@dataclass
class MatchPattern:
    """A pattern, at any depth: an arm's, or a field's inside another.

    `value_type` is the type of the value it matches — the subject's, or a
    field's — inferred by compile as a let's type is: what an untyped pattern
    binds at, and what its type, values and fields are checked against.
    `compare_type` is the type its values are compared at (_compare_type), and
    `test` the comparison built for a type with no primitive one
    (_comparison); both are compile's too."""
    line_ref: LineRef
    name: str | None
    type_spec: t.TypeSpec | None
    values: tuple = ()
    fields: tuple["MatchField", ...] = ()
    value_type: t.TypeSpec | None = None
    compare_type: t.TypeSpec | None = None
    test: e.Expression | None = None


@dataclass
class MatchField:
    """One entry of a pattern's field list: `field = pattern` names the field;
    a bare `pattern` (field None) takes the next field in declaration order.

    `read` is the field read itself — `holder.field` on the binding of the
    pattern it belongs to — built by compile once the type is known, so every
    pass treats it as the expression it is: field names resolve, erase and
    substitute exactly as `x.a` written by hand does."""
    line_ref: LineRef
    field: str | None
    pattern: MatchPattern
    read: e.DotExpression | None = None


def _is_wildcard(pattern: MatchPattern) -> bool:
    """A pattern that tests nothing: no type, no values, no fields."""
    return pattern.type_spec is None and not pattern.values and not pattern.fields


def _test_type(pattern: MatchPattern) -> t.TypeSpec | None:
    """The type a pattern tests its value for: the member of a union its
    values are compared at (`*5` on an `Int32|None` is an `Int32`), else its
    own type."""
    base = pattern.type_spec or pattern.value_type
    if pattern.compare_type is not None and isinstance(base, t.CombinationSpec):
        return pattern.compare_type
    return pattern.type_spec


def _own_type(pattern: MatchPattern) -> t.TypeSpec | None:
    """The type a pattern binds, reads fields and compares at: the type it
    tests for, or its value's."""
    return _test_type(pattern) or pattern.value_type


def _needs_test(pattern: MatchPattern) -> bool:
    """Whether a pattern's values are compared through `==` (_comparison)."""
    return bool(pattern.values) and pattern.compare_type is not None and not _is_primitive_compare(pattern.compare_type)


def _field_order(own_type: t.TypeSpec | None, resolver: g.Resolver) -> list[tuple[str, int | None]] | None:
    """The fields a POSITIONAL entry walks, in declaration order — the order
    the value is built in: (field name, tuple index or None). None while the
    type is unresolved, or when it has no fields."""
    match own_type:
        case t.TupleSpec(entries=entries):
            return [(en.name or str(i), i) for i, en in enumerate(entries)]
        case t.ClassSpec(_, cname):
            found = resolver.find_type(cname)
            if len(found) == 1 and isinstance(found[0].statement, s.ClassStatement):
                return [(let.name, None) for let in found[0].statement.parameters.flatten()]
        case t.EnumSpec() as espec:
            root = resolver.find_enum(espec.root_name)
            if root is not None:
                return [(name, None) for name, _ in enum_tree.visible_fields(root, espec.path)]
    return None


def _field_read(f: MatchField, position: int, holder: str, own_type: t.TypeSpec | None,
                resolver: g.Resolver) -> e.DotExpression | None:
    """`holder.field` for entry `f`, the `position`-th positional entry when it
    names no field; None until the fields are known."""
    base = e.NamedExpression(f.line_ref, holder)
    if f.field is not None:
        return e.DotExpression(f.line_ref, base, f.field)
    order = _field_order(own_type, resolver)
    if order is None or position >= len(order):
        return None
    name, index = order[position]
    return e.DotExpression(f.line_ref, base, name, index)


def _with_value_type_params(pattern: MatchPattern, resolver: g.Resolver) -> MatchPattern:
    """A generic variant named without its type arguments (`(link: ChainLink)`
    matching a `Chain<String>`) takes its value's, so its fields read at the
    instantiation (`link.value` is a String, not the enum's T). Only RESOLVED
    arguments are taken: a concrete one, or a placeholder in scope — the
    enclosing generic's own, passing through (`Chain<U>` inside `f<T, U>`),
    which monomorphisation substitutes. Leaving such a pattern bare is not an
    option: mono's identity completion would match the enum template's formal
    names against the host's params and latch the wrong instantiation. An
    unresolved name or a FREE placeholder waits for a later pass."""
    params = getattr(pattern.value_type, "type_params", ()) or ()
    resolved = (bool(params)
                and not any(isinstance(p, t.NamedSpec) for p in params)
                and not any(t.has_free_placeholders(p, resolver) for p in params))
    spec = pattern.type_spec
    if resolved and isinstance(spec, (t.NamedSpec, t.EnumSpec)) and not spec.type_params:
        return dataclasses.replace(pattern, type_spec=dataclasses.replace(spec, type_params=tuple(params)))
    return pattern


def _compile_pattern(pattern: MatchPattern, resolver: g.Resolver) -> tuple[MatchPattern, list[s.Statement], h.Hints]:
    """Compile a pattern: its type, its values and the type they are compared
    at, its unique binding name — a hidden one if it is looked inside or
    compared through `==` and names none — then that comparison, and each
    field read and the pattern it feeds, which takes the read's type as its
    value's."""
    pattern = _with_value_type_params(pattern, resolver)
    type_spec, stmts = pattern.type_spec.compile(resolver) if pattern.type_spec else (None, [])
    value_results = [v.compile(resolver, None) for v in pattern.values]
    stmts = stmts + [st for _, sts, _ in value_results for st in sts]
    hints = h.merge(*(vh for _, _, vh in value_results))
    pattern = dataclasses.replace(pattern, type_spec=type_spec, values=tuple(v for v, _, _ in value_results))
    pattern = dataclasses.replace(pattern, compare_type=_compare_type(pattern, resolver))
    tested = _needs_test(pattern)
    named = pattern if _bound(pattern.name) or not (pattern.fields or tested) else dataclasses.replace(
        pattern, name=_hidden_name(pattern))
    pattern = dataclasses.replace(pattern, name=_unique_name(named))
    holder = _binding_resolver(resolver, pattern, _own_type(pattern))
    if tested:
        test, test_stmts, test_hints = (pattern.test or _comparison(pattern)).compile(holder, None)
        pattern = dataclasses.replace(pattern, test=test)
        stmts = stmts + test_stmts
        hints = h.merge(hints, test_hints)
    if not pattern.fields:
        return pattern, stmts, hints
    fields = []
    for position, f in enumerate(pattern.fields):
        read = f.read or _field_read(f, position, pattern.name, _own_type(pattern), resolver)
        if read is None:
            fields.append(f)
            continue
        read, read_stmts, read_hints = read.compile(holder, None)
        inner = dataclasses.replace(f.pattern, value_type=read.get_type(holder))
        inner, inner_stmts, inner_hints = _compile_pattern(inner, holder)
        fields.append(dataclasses.replace(f, read=read, pattern=inner))
        stmts = stmts + read_stmts + inner_stmts
        hints = h.merge(hints, read_hints, inner_hints)
    return dataclasses.replace(pattern, fields=tuple(fields)), stmts, hints


def _pattern_scope(pattern: MatchPattern, resolver: g.Resolver) -> g.Resolver:
    """`resolver` with every name the pattern binds: its own, at its type (or
    its value's), and each field pattern's."""
    out = _binding_resolver(resolver, pattern, _own_type(pattern))
    for f in pattern.fields:
        out = _pattern_scope(f.pattern, out)
    return out


def _pattern_names(pattern: MatchPattern) -> set[str]:
    own = {pattern.name} if _bound(pattern.name) else set()
    return own.union(*(_pattern_names(f.pattern) for f in pattern.fields))


def _renamed_pattern(pattern: MatchPattern, renames: dict[str, str]) -> MatchPattern:
    fields = tuple(dataclasses.replace(f, pattern=_renamed_pattern(f.pattern, renames)) for f in pattern.fields)
    return dataclasses.replace(pattern, name=renames.get(pattern.name, pattern.name), fields=fields)


def _rewritten_pattern(pattern: MatchPattern, resolver: g.Resolver,
                       replace: Callable[[g.Resolver, Any], Any]) -> Any:
    """`search_and_replace` over a pattern: each field read (under the binding
    it reads) and field pattern, then its types, values and comparison.
    UNCHANGED when nothing moved, per the rw protocol."""
    holder = _binding_resolver(resolver, pattern, _own_type(pattern))
    fields, moved = [], False
    for f in pattern.fields:
        read = rw.opt(f.read, holder, replace)
        inner = _rewritten_pattern(f.pattern, holder, replace)
        if read is rw.UNCHANGED and inner is rw.UNCHANGED:
            fields.append(f)
            continue
        fields.append(dataclasses.replace(f, read=f.read if read is rw.UNCHANGED else read,
                                          pattern=f.pattern if inner is rw.UNCHANGED else inner))
        moved = True
    return rw.rebuild(pattern,
        type_spec=rw.opt(pattern.type_spec, resolver, replace),
        value_type=rw.opt(pattern.value_type, resolver, replace),
        compare_type=rw.opt(pattern.compare_type, resolver, replace),
        values=rw.seq(pattern.values, resolver, replace),
        test=rw.opt(pattern.test, holder, replace),
        fields=tuple(fields) if moved else rw.UNCHANGED)


# ── Pattern checks ───────────────────────────────────────────────────────────

def _pattern_errors(pattern: MatchPattern, resolver: g.Resolver) -> list[Error]:
    """What is wrong with a pattern, at any depth: its type must be one its
    value can hold, and one generated code can tell apart; its values must be
    ones the value, or one member of it, can be compared with; and its fields
    must be right."""
    errors = pattern.type_spec.check(resolver) if pattern.type_spec else []
    value_type = pattern.value_type
    if pattern.type_spec is not None and value_type is not None:
        if not match_coverage.can_match(pattern.type_spec, value_type, resolver):
            errors.append(Error(pattern.line_ref, "this pattern's type can never match the value here"))
        elif (not isinstance(value_type, (t.EnumSpec, t.CombinationSpec))
              and pattern.type_spec.trivially_assignable_from(resolver, value_type) is False):
            errors.append(Error(pattern.line_ref,
                "only a union's type can be tested: this value is not a union, so the pattern's type must accept it all"))
        elif _indistinguishable(pattern.type_spec, value_type, resolver):
            errors.append(Error(pattern.line_ref,
                "a union holding two foreign classes cannot tell them apart"))
    if pattern.values:
        errors += [err for v in pattern.values for err in v.check(resolver, None)]
        if (pattern.type_spec or value_type) is not None:
            errors += _value_fit_errors(pattern, resolver)
        if pattern.test is not None:
            errors += pattern.test.check(_binding_resolver(resolver, pattern, _own_type(pattern)), None)
    return errors + _field_errors(pattern, resolver)


def _indistinguishable(type_spec: t.TypeSpec, value_type: t.TypeSpec, resolver: g.Resolver) -> bool:
    """Whether a pattern names a foreign class its union value cannot tell
    apart. A foreign class carries no vtable of ours: it is recognised as the
    member none of the others' tests claims, which works for one such member
    of a union, not two."""
    def foreign(spec: t.TypeSpec) -> list:
        members = spec.repr_members() if isinstance(spec, t.CombinationSpec) else [spec]
        return [m for m in members if isinstance(m, t.ClassSpec) and union_repr.classspec_is_foreign(m, resolver)]
    return bool(foreign(type_spec)) and len(foreign(value_type)) > 1


def _field_errors(pattern: MatchPattern, resolver: g.Resolver) -> list[Error]:
    """A pattern with fields needs one type with fields; each entry names a
    field of it, once; and each field's pattern is checked in turn."""
    if not pattern.fields:
        return []
    own_type = _own_type(pattern)
    if own_type is None or isinstance(own_type, t.CombinationSpec):
        return [Error(pattern.line_ref, "a pattern with fields needs one type: write `name: Type(…)`")]
    holder = _binding_resolver(resolver, pattern, own_type)
    order = _field_order(own_type, resolver)
    errors: list[Error] = []
    seen: set[str] = set()
    for f in pattern.fields:
        if f.read is None:
            errors.append(Error(f.line_ref, "this value has no fields to match" if order is None
                                else "more positional entries than the type has fields"))
            continue
        errors += f.read.check(holder, None)
        if f.read.name in seen:
            errors.append(Error(f.line_ref, "this field is already matched in this pattern"))
        seen.add(f.read.name)
        errors += _pattern_errors(f.pattern, holder)
    return errors


# ── Arms ─────────────────────────────────────────────────────────────────────

@dataclass
class MatchArm:
    """One arm: the pattern its match's value is matched against, an optional
    `guard` — evaluated after the bindings; a False guard falls through to the
    NEXT arm, and a guarded arm covers nothing — and the body."""
    line_ref: LineRef
    pattern: MatchPattern
    body: e.Expression
    guard: e.Expression | None = None

    def bound_names(self) -> set[str]:
        """Every name the arm's pattern binds, at any depth."""
        return _pattern_names(self.pattern)

    def renamed(self, renames: dict[str, str]) -> "MatchArm":
        """The arm with each bound name in `renames` renamed (the body is the
        caller's: its references are ordinary NamedExpressions)."""
        return dataclasses.replace(self, pattern=_renamed_pattern(self.pattern, renames))

    def body_resolver(self, resolver: g.Resolver) -> g.Resolver:
        """What the arm's body and guard see: every name its pattern binds.
        Every pass that walks an arm body with a scope builds it here."""
        return _pattern_scope(self.pattern, resolver)

    def search_and_replace(self, resolver: g.Resolver, replace: Callable[[g.Resolver, Any], Any]) -> MatchArm:
        pattern = _rewritten_pattern(self.pattern, resolver, replace)
        arm = self if pattern is rw.UNCHANGED else dataclasses.replace(self, pattern=pattern)
        rebuilt = rw.rebuild(arm,
            body=arm.body.search_and_replace(arm.body_resolver(resolver), replace),
            guard=rw.opt(arm.guard, arm.body_resolver(resolver), replace))
        if rebuilt is rw.UNCHANGED:
            return rw.UNCHANGED if pattern is rw.UNCHANGED else arm
        return rebuilt

    def compile(self, resolver: g.Resolver, func_ret_type: t.TypeSpec | None) -> tuple[MatchArm, list[s.Statement], h.Hints]:
        # The body and the guard compile in the scope the pattern had when
        # this pass began; the pattern compiles after them, and the fixpoint
        # carries what it now binds to the body on the next pass. (Compiling
        # the pattern first hands the body a generic variant's fields before
        # the subject's type arguments reach the arm, and an untyped subject
        # then never settles.) Each name is renamed to its unique form, in
        # step with the body's NamedExpressions, which the binding resolver
        # rewrote as the body compiled.
        scope = self.body_resolver(resolver)
        new_body, body_stmts, body_hints = self.body.compile(scope, func_ret_type)
        new_guard, guard_stmts, guard_hints = (self.guard.compile(scope, None)
                                               if self.guard else (None, [], {}))
        pattern, pattern_stmts, pattern_hints = _compile_pattern(self.pattern, resolver)
        arm = dataclasses.replace(self, pattern=pattern, body=new_body, guard=new_guard)
        hints = h.merge(body_hints, pattern_hints, guard_hints)
        return arm, body_stmts + pattern_stmts + guard_stmts, h.without(hints, arm.bound_names())

    def get_body_type(self, resolver: g.Resolver) -> t.TypeSpec | None:
        return self.body.get_type(self.body_resolver(resolver))

    def check(self, resolver: g.Resolver, func_ret_type: t.TypeSpec | None) -> list:
        scope = self.body_resolver(resolver)
        errors = _pattern_errors(self.pattern, resolver) + self.body.check(scope, func_ret_type)
        if self.guard is not None:
            errors += self.guard.check(scope, None)
            gtype = self.guard.get_type(scope)
            if gtype is not None and not (isinstance(gtype, t.BuiltinSpec) and gtype.type_name == "bool"):
                errors.append(Error(self.line_ref, "a match guard must be a Bool"))
            # The else arm must stay total — the match's coverage guarantee
            # rests on it. Guard an ordinary arm before it instead.
            if _is_wildcard(self.pattern):
                errors.append(Error(self.line_ref,
                    "a guard is not allowed on the else arm — put the guarded case in its own arm before it"))
        return errors


# ── Code generation ──────────────────────────────────────────────────────────
# An arm is a sequence of steps, built from its pattern by _pattern_steps and
# emitted by _Emitter.arm: each step computes what it needs (a literal, a field
# read, a binding a field read needs) and tests it; any test failing falls
# through to the next arm. First match wins, with no decision tree and no
# duplicated arm bodies.

@dataclass(frozen=True)
class TestStep:
    """Compute, then test: `guards` are OR-alternatives (an empty list never
    passes), and none passing falls through to the next arm. `guards` None:
    the step only computes."""
    compute: tuple[g.OperationBundle, ...]
    guards: tuple[cg_p.RParam, ...] | None

    def emit(self, em: "_Emitter", label: str, next_label: str) -> None:
        for bundle in self.compute:
            em.add(bundle)
        if self.guards is None:
            return
        for guard in self.guards:
            em.ops(cg_o.JumpIf(label, guard))
        em.ops(cg_o.Jump(next_label), cg_o.Label(label))


@dataclass(frozen=True)
class BranchStep:
    """A pattern its value matches in several ways, each with a value of its
    own (a union pattern over a tagged union, a parent level over sibling
    members): each entry's stages in turn, the first to pass joining the
    others, and `target`, if the pattern binds, defined once by a Phi over the
    entries' values. None passing falls through to the next arm."""
    entries: tuple[union_repr.Entry, ...]
    target: cg_p.StackVar | None

    def emit(self, em: "_Emitter", label: str, next_label: str) -> None:
        sources = []
        for k, entry in enumerate(self.entries):
            hit, miss = f"{label}_hit{k}", f"{label}_miss{k}"
            for n, guards in enumerate(entry.stages):
                passed = hit if n == len(entry.stages) - 1 else f"{label}_{k}_{n}"
                for guard in guards:
                    em.ops(cg_o.JumpIf(passed, guard))
                em.ops(cg_o.Jump(miss), cg_o.Label(passed))
            em.ops(cg_o.Jump(f"{label}_join"), cg_o.Label(miss))
            sources.append((hit, entry.value))
        em.ops(cg_o.Jump(next_label), cg_o.Label(f"{label}_join"))
        if self.target is not None:
            em.ops(cg_o.Phi(target=self.target, sources=tuple(sources)), stack_vars=(self.target,))


def _pattern_steps(em: "_Emitter", pattern: MatchPattern, value: cg_p.RParam, value_type: t.TypeSpec,
                   resolver: g.Resolver, prefix: str):
    """(steps, bindings): the steps that test `value`, of `value_type`, against
    `pattern`, and the bindings it leaves for the arm body.

    A type is tested when the value is a union, through the union's
    representation (union_repr.UnionRepr.entries): the pattern's own, or the
    member its values are compared at. A primitive is compared directly; any
    other value through the pattern's `test`, over its binding. A pattern
    with fields or a test is bound straight away, each field is read off that
    binding, and the field's pattern is matched against the value read,
    recursively. A pattern that tests nothing binds the value as it is."""
    rep = (union_repr.classify(value_type, resolver)
           if isinstance(value_type, (t.EnumSpec, t.CombinationSpec)) else None)
    test_type = _test_type(pattern)
    steps: list = []
    binding = None           # the move binding the value, and the scope it leaves
    branch_scope = None      # the scope a branch's Phi leaves, when it binds the value
    held = value             # the value at the pattern's own type
    if test_type is not None and rep is not None:
        entries = rep.entries(value, test_type, resolver)
        bound_type = rep.bound_type(value_type, test_type, resolver)
        if len(entries) == 1:
            steps += [TestStep((), tuple(guards)) for guards in entries[0].stages]
            held = entries[0].value
            binding = em.bind_subject(pattern, bound_type, held)
        else:
            target = (cg_p.StackVar(bound_type.generate(resolver), _unique_name(pattern))
                      if _bound(pattern.name) else None)
            steps.append(BranchStep(tuple(entries), target))
            branch_scope = _binding_resolver(resolver, pattern, bound_type)
    else:
        binding = em.bind_subject(pattern, _own_type(pattern), value)
    if pattern.values and pattern.test is None:
        bundles, tests = union_repr.primitive_alternative_tests(
            pattern.values, pattern.compare_type.type_name, held, resolver, f"{prefix}lit")
        steps.append(TestStep(tuple(bundles), tuple(tests)))
    if not pattern.fields and pattern.test is None:
        return steps, [binding] if binding is not None else []
    # The test and the fields read the pattern's own binding: bound here,
    # ahead of them, or already by the branch.
    if binding is not None:
        bundle, holder = binding
        steps.append(TestStep((bundle.with_prefix(prefix),), None))
    else:
        holder = branch_scope
    if pattern.test is not None:
        test = pattern.test.generate(holder).with_prefix(f"{prefix}cmp")
        steps.append(TestStep((test,), (test.result_var,)))
    bindings = []
    for j, f in enumerate(pattern.fields):
        read = f.read.generate(holder).with_prefix(f"{prefix}f{j}")
        steps.append(TestStep((read,), None))
        inner_steps, inner_bindings = _pattern_steps(
            em, f.pattern, read.result_var, f.pattern.value_type, holder, f"{prefix}f{j}_")
        steps += inner_steps
        bindings += inner_bindings
    return steps, bindings


@dataclass
class _Emitter:
    """Control-flow scaffolding for one match:

        arm: [steps] -> bindings -> guard -> body -> jump to the shared join
             (a failing step or guard -> the next arm)
        ...
        fallback: Abort (an exhaustive match never reaches it)
        join: Phi over every arm's exit edge
    """
    owner: "MatchExpression"
    resolver: g.Resolver
    result_type: t.TypeSpec | None
    bundles: list = field(default_factory=list)
    arm_results: list = field(default_factory=list)   # (exit_label, value) per arm
    end_label: str = "match_end"
    counter: int = 0

    def ops(self, *operations: cg_o.Op, stack_vars: tuple = ()) -> None:
        self.bundles.append(g.OperationBundle(stack_vars=stack_vars, operations=operations))

    def add(self, bundle: g.OperationBundle) -> None:
        self.bundles.append(bundle)

    def arm(self, arm: MatchArm, steps: list, bindings: g.OperationBundle | None,
            arm_resolver: g.Resolver) -> None:
        """One arm: its steps, then the bindings its body reads, its guard,
        its body, and the label the next arm starts at."""
        idx = self.counter
        self.counter += 1
        next_label = f"match_next_{idx}"
        for n, step in enumerate(steps):
            step.emit(self, f"match_step_{idx}_{n}", next_label)
        prefix = f"arm{idx}"
        if bindings is not None:
            self.add(bindings.with_prefix(prefix))
        self.__guard(arm, arm_resolver, idx, next_label)
        self.__body(arm, arm_resolver, prefix)
        self.ops(cg_o.Label(next_label))

    def fallback(self) -> None:
        """Past every arm: unreachable in a checked, exhaustive match, and an
        explicit Abort — control must not reach the join with the result slot
        uninitialised, and the Abort keeps the path out of the Phi."""
        # Catches compiler errors, costs little to nothing: never remove it.
        self.ops(cg_o.Abort(reason="match fell through all arms"))

    def finish(self, result_var: cg_p.StackVar | None) -> g.OperationBundle:
        """The join: a Phi collecting one source per arm — or a bare label if
        the match has no value, or an Abort if it SHOULD have one but every
        arm transferred control away (e.g. a [tail] recur on every path): a
        fall-through label there would hand the enclosing join a predecessor
        edge its Phi has no source for."""
        if result_var is None:
            self.ops(cg_o.Label(self.end_label))
        elif not self.arm_results:
            self.ops(cg_o.Label(self.end_label),
                     cg_o.Abort(reason="unreachable match join: every arm transferred control"))
        else:
            self.add(g.OperationBundle(
                stack_vars=(result_var,),
                operations=(cg_o.Label(self.end_label),
                            cg_o.Phi(target=result_var, sources=tuple(self.arm_results))),
                result_var=result_var))
        return reduce(lambda a, b: a + b, self.bundles)

    def bind_subject(self, pattern: MatchPattern, bound_type: t.TypeSpec | None,
                     value: cg_p.RParam) -> tuple[g.OperationBundle, g.Resolver] | None:
        """Bind the pattern's name to `value` at `bound_type`; None when it
        binds nothing."""
        if not _bound(pattern.name) or bound_type is None:
            return None
        ctype = bound_type.generate(self.resolver)
        var = cg_p.StackVar(ctype, _unique_name(pattern))
        bundle = g.OperationBundle(stack_vars=(var,), operations=(cg_o.Move(var, value),))
        return bundle, _binding_resolver(self.resolver, pattern, bound_type)

    # -- internals ------------------------------------------------------------

    def __guard(self, arm: MatchArm, arm_resolver: g.Resolver, idx: int, next_label: str) -> None:
        """The arm's `if` guard, evaluated after the bindings: False falls
        through to the next arm. No-op for an unguarded arm."""
        if arm.guard is None:
            return
        gb = arm.guard.generate(arm_resolver).with_prefix(f"arm{idx}guard")
        self.add(gb)
        pass_label = f"match_guardpass_{idx}"
        self.ops(cg_o.JumpIf(pass_label, gb.result_var))
        self.ops(cg_o.Jump(next_label))
        self.ops(cg_o.Label(pass_label))

    def __body(self, arm: MatchArm, arm_resolver: g.Resolver, prefix: str) -> None:
        """The arm body generated TO the shared slot type (so narrow arms widen
        before the join), an exit label naming this arm's Phi edge, and the
        jump to the join — suppressed when the body already ended in a control
        transfer, whose dead jump would give the join a sourceless predecessor
        edge."""
        body_bundle = arm.body.generate_to(arm_resolver, self.result_type).with_prefix(prefix)
        self.add(body_bundle)
        if body_bundle.result_var is not None:
            exit_label = f"{prefix}_exit"
            self.ops(cg_o.Label(exit_label))
            self.arm_results.append((exit_label, body_bundle.result_var))
        last = self.bundles[-1].operations
        if not (last and not last[-1].falls_through()):
            self.ops(cg_o.Jump(self.end_label))


# ── Inference ────────────────────────────────────────────────────────────────

def _arm_hints(resolver: g.Resolver, subject: e.Expression, arms: list[MatchArm]) -> h.Hints:
    """A match over an untyped name: each arm's type is a LOWER hint for it.

    An arm that tests nothing, a bare generic arm, or an arm not resolved yet
    says nothing: the arms alone would name the wrong type."""
    if not isinstance(subject, e.NamedExpression):
        return {}
    datas = resolver.find_data(subject.name)
    if len(datas) != 1 or not h.is_untyped_let(datas[0].statement):
        return {}
    patterns = [arm.pattern for arm in arms]
    if any(p.type_spec is None and not p.values for p in patterns):
        return {}
    types = [p.type_spec for p in patterns if p.type_spec is not None]
    types += [v.get_type(resolver) for p in patterns if p.type_spec is None for v in p.values]
    usable = [_usable_lower(resolver, ty) for ty in types]
    if any(u is None for u in usable):
        return h.unsettled()
    if not all(usable):
        return {}
    return h.merge(*(h.of(datas[0].unique_name, ty, lower=True) for ty in types))


def _usable_lower(resolver: g.Resolver, spec: t.TypeSpec | None) -> bool | None:
    """A resolved arm type that carries its type arguments; None while it
    has not resolved."""
    if spec is None or isinstance(spec, t.NamedSpec):
        return None
    if not isinstance(spec, t.EnumSpec) or spec.type_params:
        return True
    found = resolver.find_type(spec.root_name)
    if not found.complete or len(found) != 1:
        return None
    return not (getattr(found[0].statement, "type_params", ()) or ())


# ── The match ────────────────────────────────────────────────────────────────

@dataclass
class MatchExpression(e.Expression):
    """match(subject, …)\n    arm*

    `subject` is the value matched: the one subject, or the tuple of them."""
    subject: e.Expression
    arms: list[MatchArm]

    def search_and_replace(self, resolver: g.Resolver, replace: Callable[[g.Resolver, Any], Any]) -> e.Expression:
        return rw.rewrite(self, replace, resolver,
            subject=self.subject.search_and_replace(resolver, replace),
            arms=rw.seq(self.arms, resolver, replace))

    def get_type(self, resolver: g.Resolver) -> t.TypeSpec | None:
        # Every arm is a branch: the same rule as a ternary.
        return t.branch_type([arm.get_body_type(resolver) for arm in self.arms], resolver)

    def compile(self, resolver: g.Resolver, expected_type: t.TypeSpec | None) -> tuple[e.Expression, list[s.Statement], h.Hints]:
        subject, subject_stmts, hints = self.subject.compile(resolver, None)
        # Every arm's pattern matches the subject: only this level knows its
        # type, which an untyped pattern (the else arm's, say) binds at.
        value_type = subject.get_type(resolver)
        results = [dataclasses.replace(arm, pattern=dataclasses.replace(arm.pattern, value_type=value_type))
                   .compile(resolver, expected_type) for arm in self.arms]
        arms = [arm for arm, _, _ in results]
        hints = h.merge(hints, *(ah for _, _, ah in results), _arm_hints(resolver, subject, arms))
        return (dataclasses.replace(self, subject=subject, arms=arms),
                subject_stmts + [st for _, sts, _ in results for st in sts], hints)

    def check(self, resolver: g.Resolver, expected_type: t.TypeSpec | None) -> list:
        # The subject is an ordinary expression: check it, so an unresolved
        # subject (e.g. a call to an undefined function) reports its own error
        # here rather than slipping past every check below into a codegen crash.
        errors = self.subject.check(resolver, None)
        value_type = self.subject.get_type(resolver)
        if value_type is None:
            return errors  # the subject's type unknown — its own errors are all there is
        for arm in self.arms:
            errors += arm.check(resolver, expected_type)
        if value_type.is_concrete():
            errors += match_coverage.coverage_warnings(self, value_type, resolver)
        return errors

    def generate_to(self, resolver: g.Resolver, expected_type: t.TypeSpec | None) -> g.OperationBundle:
        # All arms share one result slot, so each arm body is coerced to the
        # slot type *inside* generate (before the join Phi); nothing remains to
        # coerce afterwards.
        return self.generate(resolver, expected_type)

    def generate(self, resolver: g.Resolver, expected_type: t.TypeSpec | None = None) -> g.OperationBundle:
        subject = self.subject.generate(resolver).with_prefix("subj")
        value_type = self.subject.get_type(resolver)
        # `result_type` is the shared slot type. A sink supplies it (the union
        # the arms widen into); otherwise the arms already agree and `get_type`
        # is exact. Each arm body is generated *to* this type.
        result_type = expected_type if expected_type is not None else self.get_type(resolver)
        result_var = cg_p.StackVar(result_type.generate(resolver), "result") if result_type else None
        em = _Emitter(self, resolver, result_type)
        em.add(subject)
        for k, arm in enumerate(self.arms):
            steps, bindings = _pattern_steps(em, arm.pattern, subject.result_var, value_type, resolver, f"pat{k}")
            bundle = reduce(lambda a, b: a + b, [b for b, _ in bindings]) if bindings else None
            em.arm(arm, steps, bundle, arm.body_resolver(resolver))
        em.fallback()
        return em.finish(result_var)
