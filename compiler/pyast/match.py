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
  value is bound and compared. A comparison is sugar for a guard: `*v` is
  `(x) if x == v`, through whatever `==` (or `<=`) takes the two types.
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

import pyast.expression as e
import pyast.resolver as g
import pyast.statement as s
import pyast.typespec as t
import pyast.hints as h
import pyast.utils as u
from pyast import enum_tree, match_coverage, union_repr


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


_HIDDEN = "$pat@arm"


def binds_written_name(pattern: "MatchPattern") -> bool:
    """Whether a pattern binds a name its source wrote, not a hidden one."""
    return _bound(pattern.name) and not pattern.name.startswith(_HIDDEN)


def _binding_resolver(resolver: g.Resolver, pattern: "MatchPattern",
                      bound_type: t.TypeSpec | None) -> g.Resolver:
    """`resolver` with the pattern's name bound at `bound_type`: a LOCAL let
    under the pattern's unique name, found by that name or by the name as
    written (the first compile pass on a body). No-op when the pattern binds
    nothing. A binding whose type is not known yet (an untyped field binding,
    before the field's type resolves) is bound all the same, at no type, as an
    untyped lambda parameter is: it hides an outer name from the first pass on.
    Otherwise a reference resolves to the outer name meanwhile, and once
    resolved it is never looked up again (#240)."""
    if not _bound(pattern.name):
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
# alternatives. It is sugar for a guard over the pattern's binding, which
# compile builds as the pattern's `test` (comparison): `x == v`, `lo <= x &&
# x <= hi`, resolved as the same calls written by hand would be — the value
# is compared at the type it has there, and nothing is narrowed.

@dataclass
class MatchRange:
    """An inclusive `lo .. hi` alternative among a pattern's values — each
    bound a literal or a name. `(*0 | 5 .. 7)` is eq-0 OR in-[5,7]."""
    line_ref: LineRef
    lo: e.Expression
    hi: e.Expression

    def bound_errors(self) -> list[Error]:
        """Two numeric literal bounds must be of one width, and not empty.
        Everything else about them is the comparison's own check."""
        lo, hi = self.lo, self.hi
        if isinstance(lo, e.IntegerExpression) and isinstance(hi, e.IntegerExpression):
            mixed, kind = lo.precision != hi.precision, "integer"
        elif isinstance(lo, e.FloatExpression) and isinstance(hi, e.FloatExpression):
            # Precision 0 is the unsuffixed literal — it narrows to context.
            mixed, kind = bool(lo.precision and hi.precision and lo.precision != hi.precision), "float"
        else:
            return []
        if mixed:
            return [Error(self.line_ref, f"range bounds must be the same {kind} type")]
        if lo.value > hi.value:
            return [Error(self.line_ref, f"empty range: {lo.value} .. {hi.value} matches nothing")]
        return []


# ── Patterns ─────────────────────────────────────────────────────────────────

@dataclass
class MatchPattern:
    """A pattern, at any depth: an arm's, or a field's inside another.

    `value_type` is the type of the value it matches — the subject's, or a
    field's — inferred by compile as a let's type is: what an untyped pattern
    binds at, and what its type, values and fields are checked against.
    `values` are the comparison as written: compile builds `test` from them
    once (comparison), and from then on `test` is the only copy that has a
    meaning — `values` stay as source, for the formatter and the range checks."""
    line_ref: LineRef
    name: str | None
    type_spec: t.TypeSpec | None
    values: tuple = ()
    fields: tuple["MatchField", ...] = ()
    value_type: t.TypeSpec | None = None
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


def own_type(pattern: MatchPattern) -> t.TypeSpec | None:
    """The type a pattern binds, reads fields and compares at: the type it
    tests for, or its value's."""
    return pattern.type_spec or pattern.value_type


def _own_binding(pattern: MatchPattern, resolver: g.Resolver) -> g.Resolver:
    """The pattern's own binding, at its own type (or its value's)."""
    return _binding_resolver(resolver, pattern, own_type(pattern))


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


def _compile_pattern(pattern: MatchPattern, resolver: g.Resolver) -> tuple[MatchPattern, list[s.Statement], h.Hints]:
    """Compile a pattern: its type, its unique binding name — a hidden one if
    it is looked inside or compared and names none — then the comparison its
    values make, and each field read and the pattern it feeds, which takes the
    read's type as its value's."""
    def with_value_type_params(pattern: MatchPattern, resolver: g.Resolver) -> MatchPattern:
        """A generic variant named without its type arguments (`(link: ChainLink)`
        matching a `Chain<String>`) takes its value's, so its fields read at the
        instantiation (`link.value` is a String, not the enum's T). An interface's
        are for the interface itself, not for a class that implements it. Only SETTLED
        arguments are taken: a concrete one, or a placeholder in scope — the
        enclosing generic's own, passing through (`Chain<U>` inside `f<T, U>`),
        which monomorphisation substitutes. Leaving such a pattern bare is not an
        option: mono's identity completion would match the enum template's formal
        names against the host's parameters and latch the wrong instantiation. An
        unresolved name or a FREE placeholder waits for a later pass."""
        parameters = getattr(pattern.value_type, "type_params", ()) or ()
        settled = bool(parameters) and all(t.is_settled(p, resolver) for p in parameters)
        spec = pattern.type_spec
        if union_repr.is_interface(pattern.value_type, resolver):
            takes = isinstance(spec, t.ClassSpec) and spec.name == pattern.value_type.name
        else:
            takes = isinstance(spec, (t.NamedSpec, t.EnumSpec))
        if settled and takes and not spec.type_params:
            return dataclasses.replace(pattern, type_spec=dataclasses.replace(spec, type_params=tuple(parameters)))
        return pattern

    def field_read(f: MatchField, position: int, holder: str, own_type: t.TypeSpec | None,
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

    def comparison(pattern: "MatchPattern") -> e.Expression:
        """The comparison over the pattern's binding `x`: `x == a ? true : (lo <=
        x ? x <= hi : false)`, one alternative after another. What it adds is made
        up at each value's place: it marks no source text."""
        def call(op: str, line_ref: LineRef, left: e.Expression, right: e.Expression) -> e.Expression:
            return e.CallExpression(line_ref, e.NamedExpression(line_ref, f"`{op}`"), e.TupleExpression(line_ref, [
                e.TupleEntryExpression.invented(None, left), e.TupleEntryExpression.invented(None, right)]))

        def one(v) -> e.Expression:
            line_ref = v.line_ref.invented()
            held = e.NamedExpression(line_ref, pattern.name)
            if isinstance(v, MatchRange):
                return e.TernaryExpression(line_ref, call("<=", line_ref, v.lo, held), call("<=", line_ref, held, v.hi),
                                           e.BoolExpression(line_ref, False))
            return call("==", line_ref, held, v)

        *rest, last = pattern.values
        return reduce(lambda acc, v: e.TernaryExpression(v.line_ref.invented(), one(v),
                                                         e.BoolExpression(v.line_ref.invented(), True), acc),
                      reversed(rest), one(last))

    def hidden_name(pattern: "MatchPattern") -> str:
        """The binding of a pattern looked inside that names none: a name no
        source can spell, unique to the pattern."""
        return f"{_HIDDEN}{pattern.line_ref.hash6()}"

    pattern = with_value_type_params(pattern, resolver)
    type_spec, statements = pattern.type_spec.compile(resolver) if pattern.type_spec else (None, [])
    hints: h.Hints = {}
    pattern = dataclasses.replace(pattern, type_spec=type_spec)
    named = pattern if _bound(pattern.name) or not (pattern.fields or pattern.values) else dataclasses.replace(
        pattern, name=hidden_name(pattern))
    pattern = dataclasses.replace(pattern, name=_unique_name(named))
    holder = _own_binding(pattern, resolver)
    if pattern.values:
        test, test_stmts, test_hints = (pattern.test or comparison(pattern)).compile(holder, None)
        pattern = dataclasses.replace(pattern, test=test)
        statements = statements + test_stmts
        hints = h.merge(hints, test_hints)
    if not pattern.fields:
        return pattern, statements, hints
    fields = []
    for position, f in enumerate(pattern.fields):
        read = f.read or field_read(f, position, pattern.name, own_type(pattern), resolver)
        if read is None:
            fields.append(f)
            continue
        read, read_stmts, read_hints = read.compile(holder, None)
        inner = dataclasses.replace(f.pattern, value_type=read.get_type(holder))
        inner, inner_stmts, inner_hints = _compile_pattern(inner, holder)
        fields.append(dataclasses.replace(f, read=read, pattern=inner))
        statements = statements + read_stmts + inner_stmts
        hints = h.merge(hints, read_hints, inner_hints)
    return dataclasses.replace(pattern, fields=tuple(fields)), statements, hints


def _pattern_scope(pattern: MatchPattern, resolver: g.Resolver) -> g.Resolver:
    """`resolver` with every name the pattern binds: its own, at its type (or
    its value's), and each field pattern's."""
    out = _own_binding(pattern, resolver)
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
    it reads) and field pattern, then its types and comparison — its values
    are source only (MatchPattern). UNCHANGED when nothing moved, per the rw
    protocol."""
    holder = _own_binding(pattern, resolver)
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
        test=rw.opt(pattern.test, holder, replace),
        fields=tuple(fields) if moved else rw.UNCHANGED)


# ── Pattern checks ───────────────────────────────────────────────────────────

def _pattern_errors(pattern: MatchPattern, resolver: g.Resolver) -> list[Error]:
    """What is wrong with a pattern, at any depth: its type must be one its
    value can hold, and one generated code can tell apart; its comparison
    must be one the value can make; and its fields must be right."""
    def field_errors(pattern: MatchPattern, resolver: g.Resolver) -> list[Error]:
        """A pattern with fields needs one type with fields; each entry names a
        field of it, once; and each field's pattern is checked in turn."""
        if not pattern.fields:
            return []
        spec = own_type(pattern)
        if spec is None or isinstance(spec, t.CombinationSpec):
            return [Error(pattern.line_ref, "a pattern with fields needs one type: write `name: Type(…)`")]
        holder = _own_binding(pattern, resolver)
        order = _field_order(spec, resolver)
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

    def indistinguishable(type_spec: t.TypeSpec, value_type: t.TypeSpec, resolver: g.Resolver) -> bool:
        """Whether a pattern names a foreign class its value cannot tell apart. A
        foreign class carries no vtable of ours: it is recognised as the member
        none of the others' tests claims, which works for one such member of a
        union, not two, and not for a class an interface may hold."""
        def members(spec: t.TypeSpec) -> tuple:
            return spec.repr_members() if isinstance(spec, t.CombinationSpec) else (spec,)

        def foreign(spec: t.TypeSpec) -> list:
            return [m for m in members(spec) if isinstance(m, t.ClassSpec) and union_repr.classspec_is_foreign(m, resolver)]
        return any(len(foreign(value_type)) > 1
                   or any(union_repr.narrows(named, member, resolver) for member in members(value_type))
                   for named in foreign(type_spec))

    errors = pattern.type_spec.check(resolver) if pattern.type_spec else []
    value_type = union_repr.told_apart(pattern.value_type, resolver)
    if pattern.type_spec is not None and value_type is not None:
        if not match_coverage.can_match(pattern.type_spec, value_type, resolver):
            errors.append(Error(pattern.line_ref, "this pattern's type can never match the value here"))
        elif (not isinstance(value_type, (t.EnumSpec, t.CombinationSpec))
              and pattern.type_spec.trivially_assignable_from(resolver, value_type) is False):
            errors.append(Error(pattern.line_ref,
                "this value is not a union or an interface, so the pattern's type must accept it all"))
        elif indistinguishable(pattern.type_spec, value_type, resolver):
            errors.append(Error(pattern.line_ref,
                "a foreign class cannot be told apart from the others this value can be"))
    errors += [err for v in pattern.values if isinstance(v, MatchRange) for err in v.bound_errors()]
    if pattern.test is not None:
        errors += pattern.test.check(_own_binding(pattern, resolver), None)
    return errors + field_errors(pattern, resolver)


# ── Arms ─────────────────────────────────────────────────────────────────────

@dataclass
class MatchArm:
    """One arm: the pattern its match's value is matched against, an optional
    `guard` — evaluated after the bindings; a False guard falls through to the
    NEXT arm, and a guarded arm covers nothing — and the body.

    `lets` are the lets written before the guard, `(i) if let h = i / 2; h > 5
    => h`: evaluated after the bindings, before the guard, and seen by the
    guard and the body. (Lets written before the body are the body's own: it
    is a block.)"""
    line_ref: LineRef
    pattern: MatchPattern
    body: e.Expression
    guard: e.Expression | None = None
    lets: list[s.Statement] = field(default_factory=list)

    def bound_names(self) -> set[str]:
        """Every name the arm's pattern binds, at any depth."""
        return _pattern_names(self.pattern)

    def renamed(self, renames: dict[str, str]) -> "MatchArm":
        """The arm with each bound name in `renames` renamed (the body is the
        caller's: its references are ordinary NamedExpressions)."""
        return dataclasses.replace(self, pattern=_renamed_pattern(self.pattern, renames))

    def body_resolver(self, resolver: g.Resolver) -> g.Resolver:
        """What the arm's lets, guard and body see: every name its pattern
        binds, and its lets. Every pass that walks an arm body with a scope
        builds it here."""
        return self.__with_lets(self.lets, _pattern_scope(self.pattern, resolver))

    @staticmethod
    def __with_lets(lets: list[s.Statement], resolver: g.Resolver) -> g.Resolver:
        return g.ResolverData(resolver, s.local_finder(lets)) if lets else resolver

    def search_and_replace(self, resolver: g.Resolver, replace: Callable[[g.Resolver, Any], Any]) -> MatchArm:
        pattern = _rewritten_pattern(self.pattern, resolver, replace)
        arm = self if pattern is rw.UNCHANGED else dataclasses.replace(self, pattern=pattern)
        scope = arm.body_resolver(resolver)
        rebuilt = rw.rebuild(arm,
            lets=rw.seq(arm.lets, scope, replace),
            body=arm.body.search_and_replace(scope, replace),
            guard=rw.opt(arm.guard, scope, replace))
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
        bindings = _pattern_scope(self.pattern, resolver)
        new_lets, lets_globals, lets_hints = s.compile_scoped(self.lets, bindings, func_ret_type)
        scope = self.__with_lets(new_lets, bindings)
        new_body, body_stmts, body_hints = self.body.compile(scope, func_ret_type)
        new_guard, guard_stmts, guard_hints = (self.guard.compile(scope, None)
                                               if self.guard else (None, [], {}))
        pattern, pattern_stmts, pattern_hints = _compile_pattern(self.pattern, resolver)
        arm = dataclasses.replace(self, pattern=pattern, body=new_body, guard=new_guard, lets=new_lets)
        hints = h.merge(lets_hints, body_hints, pattern_hints, guard_hints)
        let_names = {let.name for let in u.binding_lets(new_lets)}
        return (arm, lets_globals + body_stmts + pattern_stmts + guard_stmts,
                h.without(hints, arm.bound_names() | let_names))

    def get_body_type(self, resolver: g.Resolver) -> t.TypeSpec | None:
        return self.body.get_type(self.body_resolver(resolver))

    def check(self, resolver: g.Resolver, func_ret_type: t.TypeSpec | None) -> list:
        scope = self.body_resolver(resolver)
        errors = _pattern_errors(self.pattern, resolver) + self.body.check(scope, func_ret_type)
        errors += [err for let in self.lets for err in let.check(scope, func_ret_type)]
        if self.guard is not None:
            errors += self.guard.check(scope, None)
            gtype = self.guard.get_type(scope)
            if gtype is not None and not (isinstance(gtype, t.BuiltinSpec) and gtype.type_name == "bool"):
                errors.append(Error(self.line_ref, "a match guard must be a Bool"))
        errors += s.local_let_errors(self.lets)
        errors += s.unevaluable_let_errors(self.lets, [], [*([self.guard] if self.guard else []), self.body])
        errors += s.unused_binding_warnings(self.lets, self.lets, [*([self.guard] if self.guard else []), self.body])
        return errors


# ── Code generation ──────────────────────────────────────────────────────────
# An arm is a sequence of steps, built from its pattern by _pattern_steps and
# emitted by _Emitter.arm: each step computes what it needs (a comparison, a
# field read, a binding a field read needs) and tests it; any test failing falls
# through to the next arm. First match wins, with no decision tree and no
# duplicated arm bodies.

@dataclass(frozen=True)
class TestStep:
    """Compute, then test: `guards` are OR-alternatives (an empty list never
    passes), and none passing falls through to the next arm. `guards` None:
    the step only computes."""
    compute: tuple[g.OperationBundle, ...]
    guards: tuple[cg_p.RValue, ...] | None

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
    target: cg_p.StackVariable | None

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


def _pattern_steps(pattern: MatchPattern, value: cg_p.RValue, value_type: t.TypeSpec,
                   resolver: g.Resolver, prefix: str):
    """(steps, bindings): the steps that test `value`, of `value_type`, against
    `pattern`, and the bindings it leaves for the arm body.

    A type is tested when the value is a union or an interface (told_apart),
    through the union's representation (union_repr.UnionRepr.entries). Values
    are compared through the pattern's `test`, over its binding. A pattern with
    fields or a test is bound straight away, each field is read off that
    binding, and the field's pattern is matched against the value read,
    recursively. A pattern that tests nothing binds the value as it is."""
    def bind_subject(bound_type: t.TypeSpec | None, bound: cg_p.RValue):
        """Bind the pattern's name to `bound` at `bound_type`, in `resolver` —
        the scope the pattern sits in, with every enclosing pattern's names;
        None when it binds nothing."""
        if not _bound(pattern.name) or bound_type is None:
            return None
        var = cg_p.StackVariable(bound_type.generate(resolver), _unique_name(pattern))
        bundle = g.OperationBundle(stack_vars=(var,), operations=(cg_o.Move(var, bound),))
        return bundle, _binding_resolver(resolver, pattern, bound_type)

    value_type = union_repr.told_apart(value_type, resolver)
    rep = (union_repr.classify(value_type, resolver)
           if isinstance(value_type, (t.EnumSpec, t.CombinationSpec)) else None)
    steps: list = []
    binding = None           # the move binding the value, and the scope it leaves
    branch_scope = None      # the scope a branch's Phi leaves, when it binds the value
    if pattern.type_spec is not None and rep is not None:
        entries = rep.entries(value, pattern.type_spec, resolver)
        bound_type = rep.bound_type(value_type, pattern.type_spec, resolver)
        if len(entries) == 1:
            steps += [TestStep((), tuple(guards)) for guards in entries[0].stages]
            binding = bind_subject(bound_type, entries[0].value)
        else:
            target = (cg_p.StackVariable(bound_type.generate(resolver), _unique_name(pattern))
                      if _bound(pattern.name) else None)
            steps.append(BranchStep(tuple(entries), target))
            branch_scope = _binding_resolver(resolver, pattern, bound_type)
    else:
        binding = bind_subject(own_type(pattern), value)
    if not pattern.fields and pattern.test is None:
        return steps, [binding] if binding is not None else []
    # The comparison and the fields read the pattern's own binding: bound
    # here, ahead of them, or already by the branch.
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
            f.pattern, read.result_var, f.pattern.value_type, holder, f"{prefix}f{j}_")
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
    result_type: t.TypeSpec | None
    bundles: list = field(default_factory=list)
    arm_results: list = field(default_factory=list)   # (exit_label, value) per arm
    end_label: str = "match_end"
    counter: int = 0

    def ops(self, *operations: cg_o.Operation, stack_vars: tuple = ()) -> None:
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

    def finish(self, result_var: cg_p.StackVariable | None) -> g.OperationBundle:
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

    # -- internals ------------------------------------------------------------

    def __guard(self, arm: MatchArm, arm_resolver: g.Resolver, idx: int, next_label: str) -> None:
        """The arm's `if` guard, evaluated after the bindings and its lets:
        False falls through to the next arm. No-op for an unguarded arm."""
        if arm.guard is None:
            return
        self.add(s.generate_statements(arm.lets, arm_resolver, None, f"arm{idx}lets"))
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
        def arm_hints(resolver: g.Resolver, subject: e.Expression, arms: list[MatchArm]) -> h.Hints:
            """A match over an untyped name: each arm's type is a LOWER hint for it.

            An arm with no type (the else arm, or one that only compares), a bare
            generic arm, or an arm not resolved yet says nothing: the arms alone
            would name the wrong type."""
            def usable_lower(resolver: g.Resolver, spec: t.TypeSpec | None) -> bool | None:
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

            if not isinstance(subject, e.NamedExpression):
                return {}
            datas = resolver.find_data(subject.name)
            if len(datas) != 1 or not h.is_untyped_let(datas[0].statement):
                return {}
            patterns = [arm.pattern for arm in arms]
            if any(p.type_spec is None for p in patterns):
                return {}
            types = [p.type_spec for p in patterns]
            usable = [usable_lower(resolver, ty) for ty in types]
            if any(u is None for u in usable):
                return h.unsettled()
            if not all(usable):
                return {}
            return h.merge(*(h.of(datas[0].unique_name, ty, lower=True) for ty in types))

        subject, subject_stmts, hints = self.subject.compile(resolver, None)
        # Every arm's pattern matches the subject: only this level knows its
        # type, which an untyped pattern (the else arm's, say) binds at.
        value_type = subject.get_type(resolver)
        results = [dataclasses.replace(arm, pattern=dataclasses.replace(arm.pattern, value_type=value_type))
                   .compile(resolver, expected_type) for arm in self.arms]
        arms = [arm for arm, _, _ in results]
        hints = h.merge(hints, *(ah for _, _, ah in results), arm_hints(resolver, subject, arms))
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
            errors += match_coverage.coverage_warnings(self, union_repr.told_apart(value_type, resolver), resolver)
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
        result_var = cg_p.StackVariable(result_type.generate(resolver), "result") if result_type else None
        em = _Emitter(result_type)
        em.add(subject)
        for k, arm in enumerate(self.arms):
            steps, bindings = _pattern_steps(arm.pattern, subject.result_var, value_type, resolver, f"pat{k}")
            bundle = reduce(lambda a, b: a + b, [b for b, _ in bindings]) if bindings else None
            em.arm(arm, steps, bundle, arm.body_resolver(resolver))
        em.fallback()
        return em.finish(result_var)
