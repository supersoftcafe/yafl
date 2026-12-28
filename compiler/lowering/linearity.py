"""Linear-type checking — every linear value is used exactly once.

A class marked `[linear]` (and a `<[linear] T>` type parameter) denotes a
value that must be consumed exactly once on every execution path: not zero
times (a leak), not twice (an alias / double-close).

This is a whole-program analysis run after the type-check pass, on the
converged templates (pre-monomorphisation).  It is sound (never accepts a
linearity violation) but intentionally incomplete (rejects some safe
programs — see the conservative rejections below).

Terminology:
  * obligation — a linear leaf reachable from a binding, identified by
    `(root_binding_name, field_path)`.
  * move      — a path expression whose result type carries linearity;
    consumes every obligation leaf at or under that path.
  * borrow    — a path expression whose result type is non-linear; consumes
    nothing (e.g. reading `this._io`, `r.v`, `s.pos`).
"""
from __future__ import annotations

from collections import Counter
from typing import Any

from parsing.parselib import Error
from parsing.tokenizer import LineRef

import pyast.expression as e
import pyast.match as m
import pyast.statement as s
import pyast.typespec as t
import pyast.resolver as g
import pyast.rewrite as rw
from pyast.source_files import SourceFile, scan_each_file_to_list


# An obligation is (root binding name, field-path to a linear leaf).
Path = tuple[str, ...]
Obligation = tuple[str, Path]

# The env entry of a `[linear]` function parameter: a binding whose ONE leaf
# is itself — calling it is its single use. Its function type carries no
# linearity of its own; the parameter's promise does.
_LINEAR_FN: Any = object()


def check_linearity(files: list[SourceFile], resolver: g.Resolver) -> list[Error]:
    """Entry point — return a list of linearity errors (empty if clean), each
    file checked on its own against `resolver`, the whole program's."""
    def errors_in(statements: list[s.Statement]) -> list[Error]:
        checker = _Checker(resolver)
        for statement in statements:
            checker.visit_toplevel(statement)
        checker.check_instantiations(statements)
        return checker.errors

    return scan_each_file_to_list(files, errors_in)


# ─── linearity of types ──────────────────────────────────────────────────

class _Checker:
    def __init__(self, resolver: g.Resolver):
        self.resolver = resolver
        self.errors: list[Error] = []

    # --- type helpers ----------------------------------------------------

    def _class_stmt(self, spec: t.TypeSpec) -> s.ClassStatement | None:
        if not isinstance(spec, t.ClassSpec):
            return None
        found = self.resolver.find_type(spec.name)
        if len(found) == 1 and isinstance(found[0].statement, s.ClassStatement):
            return found[0].statement
        return None

    def _is_linear_class(self, spec: t.TypeSpec) -> bool:
        cs = self._class_stmt(spec)
        return cs is not None and "linear" in cs.attributes

    def leaves(self, spec: t.TypeSpec | None, _seen: frozenset[str] = frozenset()) -> set[Path]:
        """Field-paths from a value of `spec` to its linear leaves."""
        if spec is None:
            return set()
        if spec is _LINEAR_FN:
            return {()}
        if isinstance(spec, t.GenericPlaceholderSpec):
            return {()} if spec.is_linear else set()
        if isinstance(spec, t.ClassSpec):
            if not self._is_linear_class(spec):
                return set()
            if spec.name in _seen:        # guard against recursive linear types
                return {()}
            cs = self._class_stmt(spec)
            seen = _seen | {spec.name}
            mapping = {tp.name: ct for tp, ct in zip(cs.type_params, spec.type_params)}
            out: set[Path] = set()
            for fld in cs.get_fields(self.resolver):
                ftype = fld.declared_type
                if ftype is None:
                    continue
                if mapping:
                    ftype = self._subst(ftype, mapping)
                for sub in self.leaves(ftype, seen):
                    out.add((fld.name,) + sub)
            # A linear class with no linear fields is itself the leaf.
            return out if out else {()}
        if isinstance(spec, t.TupleSpec):
            out = set()
            for entry in spec.entries:
                if entry.name is None or entry.type is None:
                    continue
                for sub in self.leaves(entry.type, _seen):
                    out.add((entry.name,) + sub)
            return out
        if isinstance(spec, t.CombinationSpec):
            # A union carrying a linear member is one linear leaf: the union
            # value must be consumed (by `match`) exactly once; the typed
            # `match` arms then bind and discharge any inner linear value.
            if any(self.carries_linearity(member, _seen) for member in spec.types):
                return {()}
            return set()
        return set()

    def _linear_bindings(self, pattern: m.MatchPattern) -> list[tuple[str, t.TypeSpec]]:
        """Every name a pattern binds at a linear type, at any depth: each owes
        its value exactly one use. A linear value is bound once — its parts,
        or the whole, not both: a pattern that binds a linear value and also
        binds a linear part of it is an error."""
        parts = [b for f in pattern.fields for b in self._linear_bindings(f.pattern)]
        spec = m.own_type(pattern)
        if not (m.binds_written_name(pattern) and self.carries_linearity(spec)):
            return parts
        if parts:
            self.errors.append(Error(pattern.line_ref,
                "a linear value is bound with a linear part of it: bind the whole or the parts, not both"))
            return parts
        return [(pattern.name, spec)]

    def carries_linearity(self, spec: t.TypeSpec | None,
                          _seen: frozenset[str] = frozenset()) -> bool:
        return bool(self.leaves(spec, _seen))

    def _subst(self, spec: t.TypeSpec, mapping: dict[str, t.TypeSpec]) -> t.TypeSpec:
        def fn(_, thing):
            if isinstance(thing, t.GenericPlaceholderSpec) and thing.name in mapping:
                return mapping[thing.name]
            return rw.UNCHANGED
        return rw.resolved(spec.search_and_replace(self.resolver, fn), spec)

    # --- structural (conservative) rejections ----------------------------

    def _check_type_position(self, spec: t.TypeSpec | None, line_ref: LineRef) -> None:
        """Reject linear types in positions the flow analysis cannot trace:
        as a container's generic argument. A linear type *inside a union*
        is allowed — the union is one obligation, discharged by `match`."""
        if spec is None:
            return
        if isinstance(spec, t.CombinationSpec):
            for member in spec.types:
                self._check_type_position(member, line_ref)
            return
        if isinstance(spec, t.ClassSpec):
            # A linear class is a leaf; do not descend (its fields were
            # validated where the class was declared). Non-linear generic
            # classes must not carry a linear argument.
            if not self._is_linear_class(spec):
                for arg in spec.type_params:
                    if self.carries_linearity(arg):
                        self.errors.append(Error(line_ref,
                            "linear type not allowed as a generic type argument"))
                    self._check_type_position(arg, line_ref)
            return
        if isinstance(spec, t.TupleSpec):
            for entry in spec.entries:
                self._check_type_position(entry.type, line_ref)
            return
        if isinstance(spec, t.CallableSpec):
            self._check_type_position(spec.parameters, line_ref)
            self._check_type_position(spec.result, line_ref)

    # --- top-level traversal --------------------------------------------

    def visit_toplevel(self, statement: s.Statement) -> None:
        if isinstance(statement, s.FunctionStatement):
            self._check_function(statement, this_type=None)
        elif isinstance(statement, s.ClassStatement):
            self._check_class(statement)
        elif isinstance(statement, s.TraitInstanceStatement):
            # A first-class instance's members are ordinary functions.
            for m in statement.statements:
                if isinstance(m, s.FunctionStatement):
                    self._check_function(m, this_type=None)
        elif isinstance(statement, s.EnumStatement):
            self._check_enum(statement)
        elif isinstance(statement, s.LetStatement):
            # A global linear value can never be discharged.
            if self.carries_linearity(statement.declared_type):
                self.errors.append(Error(statement.line_ref,
                    "linear value not allowed in a global let"))

    def _check_enum(self, enum: s.EnumStatement) -> None:
        # v1 does not trace a linear value stored in an enum variant — reject
        # it at the declaration so it cannot be leaked or aliased through the
        # enum. `_collect_data_fields` flattens fields across all variants.
        for _fname, ftype in enum._collect_data_fields():
            if self.carries_linearity(ftype):
                self.errors.append(Error(enum.line_ref,
                    "a linear value may not be stored in an enum"))
            self._check_type_position(ftype, enum.line_ref)

    def _check_class(self, cls: s.ClassStatement) -> None:
        is_linear = "linear" in cls.attributes
        for fld in cls.get_fields(self.resolver):
            if not is_linear and self.carries_linearity(fld.declared_type):
                self.errors.append(Error(cls.line_ref,
                    "a class with a linear field must be declared [linear]"))
            self._check_type_position(fld.declared_type, fld.line_ref)
        this_type = cls.get_type() if is_linear else None
        for member in cls.statements:
            if isinstance(member, s.FunctionStatement):
                self._check_function(member, this_type=this_type)

    def _check_function(self, fn: s.FunctionStatement, this_type: t.ClassSpec | None) -> None:
        parameters = fn.parameters.flatten()
        # Structural checks on the signature.
        for prm in parameters:
            self._check_type_position(prm.declared_type, prm.line_ref)
        self._check_type_position(fn.return_type, fn.line_ref)

        # [foreign] functions: the C side is unchecked; forbid linear types
        # crossing the boundary entirely.
        if "foreign" in fn.attributes:
            if any(self.carries_linearity(p.declared_type) for p in parameters) \
                    or self.carries_linearity(fn.return_type):
                self.errors.append(Error(fn.line_ref,
                    "[foreign] functions may not name a linear type"))
            return
        if fn.body is None:
            return

        # A linear parameter must be consumed exactly once — unless it is
        # explicitly opted out with `[terminal]`. `[terminal]` on the method
        # itself opts out the implicit `this` (e.g. IO.close()); `[terminal]`
        # on a parameter opts out that parameter. There is no implicit drop:
        # a function that quietly discards a linear value is an error.
        env: dict[str, t.TypeSpec] = {}
        if this_type is not None and "terminal" not in fn.attributes:
            env["this"] = this_type
        for prm in parameters:
            if (prm.declared_type is not None
                    and self.carries_linearity(prm.declared_type)
                    and "terminal" not in prm.attributes):
                env[prm.name] = prm.declared_type
            elif "linear" in prm.attributes:
                # `[linear]` function parameter: a promise to call it exactly
                # once — which lets a caller's lambda capture linear values.
                env[prm.name] = _LINEAR_FN

        body_resolver = g.ResolverData(
            fn._generic_scope(self.resolver),
            self._params_finder(parameters))
        self._analyze_scope(fn.body, env, fn.line_ref, body_resolver)

    def _analyze_scope(self, body: e.Expression, env: dict[str, t.TypeSpec],
                       line_ref: LineRef, resolver: g.Resolver) -> None:
        """Check a function/lambda body: every linear binding discharged once."""
        counts = self._count(body, env, resolver)
        for name, spec in env.items():
            self._discharge(name, self.leaves(spec), counts, line_ref, is_param=True)

    # --- the count flow analysis ----------------------------------------

    def _count(self, expr: e.Expression, env: dict[str, t.TypeSpec],
               resolver: g.Resolver) -> Counter:
        """Per-execution-path consumption of `env`'s obligations by `expr`."""
        if isinstance(expr, (e.NamedExpression, e.DotExpression)):
            if isinstance(expr, e.NamedExpression) and env.get(expr.name) is _LINEAR_FN:
                # Anything but calling it could run it zero or many times.
                self.errors.append(Error(expr.line_ref,
                    f"[linear] function '{g.bare_name(expr.name)}' may only be called"))
            return self._count_path(expr, env)

        if isinstance(expr, e.CallExpression):
            fn = expr.function
            # A method call `recv.method(args)` passes `recv` as `this`.
            # Counting the method-access DotExpression directly would treat
            # the receiver as a borrow; count the receiver itself instead.
            if isinstance(fn, e.DotExpression):
                return self._count(fn.base, env, resolver) + self._count(expr.parameter, env, resolver)
            if isinstance(fn, e.NamedExpression) and env.get(fn.name) is _LINEAR_FN:
                return self._count_path(fn, env) + self._count(expr.parameter, env, resolver)
            return (self._count(fn, env, resolver)
                    + self._count_arguments(fn, expr.parameter, env, resolver))

        if isinstance(expr, e.TupleExpression):
            total: Counter = Counter()
            for entry in expr.expressions:
                total += self._count(entry.value, env, resolver)
            return total

        if isinstance(expr, e.NewExpression):
            return self._count(expr.parameter, env, resolver)

        if isinstance(expr, e.ArrayReadExpression):
            return self._count(expr.object, env, resolver) + self._count(expr.index, env, resolver)

        if isinstance(expr, e.NewEnumExpression):
            acc: Counter = Counter()
            for arg in expr.field_args.values():
                acc += self._count(arg, env, resolver)
            return acc

        if isinstance(expr, e.BuiltinOpExpression):
            return self._count(expr.params, env, resolver)

        if isinstance(expr, e.PinSetExpression):
            return (self._count(expr.subject, env, resolver) + self._count(expr.target, env, resolver)
                    + self._count(expr.value, env, resolver))

        # ConvertExpression wraps a sub-expression to widen it into a union. It may
        # not be present this early in the pipeline, but recursing into `inner`
        # is correct whether or not it is.
        if isinstance(expr, e.ConvertExpression):
            return self._count(expr.inner, env, resolver)

        # A `??` whose subject was never settled. It survives only to be
        # reported, as the generic nothing gave a type to.
        if isinstance(expr, e.CoalesceExpression):
            return self._count(expr.subject, env, resolver) + self._count(expr.fallback, env, resolver)

        if isinstance(expr, e.TernaryExpression):
            cond = self._count(expr.condition, env, resolver)
            t_branch = self._count(expr.trueResult, env, resolver)
            f_branch = self._count(expr.falseResult, env, resolver)
            return cond + self._merge(t_branch, f_branch, expr.line_ref)

        if isinstance(expr, m.MatchExpression):
            total = self._count(expr.subject, env, resolver)
            arm_counts: list[Counter] = []
            for arm in expr.arms:
                arm_env = dict(env)
                arm_obls: list[tuple[str, set[Path]]] = []
                arm_resolver = arm.body_resolver(resolver)
                for name, spec in self._linear_bindings(arm.pattern):
                    arm_env[name] = spec
                    arm_obls.append((name, self.leaves(spec)))
                c = self._count_guarded_body(arm, arm_env, arm_resolver)
                for nm, leaves in arm_obls:
                    self._discharge(nm, leaves, c, arm.line_ref)
                    for leaf in leaves:
                        c.pop((nm, leaf), None)
                arm_counts.append(c)
            merged: Counter = Counter()
            first = True
            for c in arm_counts:
                merged = c if first else self._merge(merged, c, expr.line_ref)
                first = False
            return total + merged

        if isinstance(expr, e.BlockExpression):
            return self._count_block(expr, env, resolver)

        if isinstance(expr, e.LambdaExpression):
            self._check_capture(expr.expression, env, expr.line_ref)
            self._check_lambda(expr, resolver)
            return Counter()

        # Literals carry no linear value. Any other node is unexpected —
        # fail loudly rather than silently miss a possible consumption.
        if isinstance(expr, (e.StringExpression, e.IntegerExpression,
                             e.FloatExpression, e.BoolExpression, e.NothingExpression)):
            return Counter()
        raise AssertionError(
            f"linearity: unhandled expression node {type(expr).__name__}")

    def _count_arguments(self, fn: e.Expression, args: e.Expression,
                         env: dict[str, t.TypeSpec], resolver: g.Resolver) -> Counter:
        """A call's arguments. A lambda written directly as the argument of a
        `[linear]` function parameter runs exactly once, so it may capture
        linear values: creating it moves them, and its body must consume each
        exactly once."""
        linear_at = self._linear_parameter_positions(fn)
        if not linear_at or not isinstance(args, e.TupleExpression):
            return self._count(args, env, resolver)
        total: Counter = Counter()
        for k, entry in enumerate(args.expressions):
            lam = entry.value
            if k in linear_at and isinstance(lam, e.LambdaExpression):
                captured = self._captured(lam.expression, env)
                for name in captured:
                    total += Counter((name, leaf) for leaf in self.leaves(env[name]))
                self._check_lambda(lam, resolver, {name: env[name] for name in captured})
            else:
                total += self._count(lam, env, resolver)
        return total

    def _count_guarded_body(self, arm: m.MatchArm, env: dict[str, t.TypeSpec],
                            resolver: g.Resolver) -> Counter:
        """An arm body's counts. The lets before its guard run on two paths:
        the guard passes and the body runs, or it fails and the next arm is
        tried. So each linear binding they make is consumed once on both, by
        the lets or the guard, never by the body; and is discharged here."""
        if not arm.lets:
            return self._count(arm.body, env, resolver)
        lets_env = dict(env)
        bindings: list[tuple[str, t.TypeSpec, LineRef]] = []
        head = self._count_suffix(arm.lets, 0, lets_env, resolver, None, bindings)
        if arm.guard is not None:
            head += self._count(arm.guard, lets_env, resolver)
        body = self._count(arm.body, lets_env, resolver)
        owned = {(name, leaf) for name, spec, _ in bindings for leaf in self.leaves(spec)}
        own = self._merge(_owned(head + body, owned), _owned(head, owned), arm.line_ref)
        for name, spec, line_ref in bindings:
            self._discharge(name, self.leaves(spec), own, line_ref)
        return _not_owned(body, owned)

    def _linear_parameter_positions(self, fn: e.Expression) -> set[int]:
        if not isinstance(fn, e.NamedExpression):
            return set()
        found = self.resolver.find_data(fn.name)
        if len(found) != 1 or not isinstance(found[0].statement, s.FunctionStatement):
            return set()
        return {k for k, prm in enumerate(found[0].statement.parameters.flatten())
                if "linear" in prm.attributes}

    def _count_block(self, block: e.BlockExpression, env: dict[str, t.TypeSpec],
                     resolver: g.Resolver) -> Counter:
        resolver = g.ResolverData(resolver, block._find_locals())
        return self._count_statement_list(block.statements, env, resolver,
                                          trailing_value=block.value)

    def _count_statement_list(self, stmts: list[s.Statement],
                              env: dict[str, t.TypeSpec], resolver: g.Resolver,
                              trailing_value: e.Expression | None = None) -> Counter:
        """Count linearity uses across a list of statements forming a scope.

        Used both for `BlockExpression` (with a trailing value) and for
        `if`/`else` branches (no trailing value). Lets declared here are
        local to the scope and are discharged before returning.
        """
        local_env = dict(env)
        local_bindings: list[tuple[str, t.TypeSpec, LineRef]] = []
        total = self._count_suffix(stmts, 0, local_env, resolver, trailing_value,
                                   local_bindings)

        # Discharge every linear binding declared in this scope, then drop
        # its obligations so they don't leak into the enclosing merge.
        for name, spec, line_ref in local_bindings:
            leaves = self.leaves(spec)
            self._discharge(name, leaves, total, line_ref)
            for leaf in leaves:
                total.pop((name, leaf), None)
        return total

    @staticmethod
    def _terminates(statements: list[s.Statement]) -> bool:
        """True if `statements` always exits via `return`, so anything after it in
        the enclosing list is unreachable from this path. An `if` terminates
        only when *both* its branches do."""
        if not statements:
            return False
        last = statements[-1]
        if isinstance(last, s.ReturnStatement):
            return True
        if isinstance(last, s.IfStatement):
            return (_Checker._terminates(last.true_block)
                    and _Checker._terminates(last.false_block))
        return False

    def _count_suffix(self, stmts: list[s.Statement], i: int,
                      local_env: dict[str, t.TypeSpec], resolver: g.Resolver,
                      trailing_value: e.Expression | None,
                      local_bindings: list[tuple[str, t.TypeSpec, LineRef]]) -> Counter:
        """Per-path consumption of `stmts[i:]` (plus `trailing_value`).

        Statements run in sequence (their counts add) until an `if` whose body
        early-returns: there the statements that follow are the *else*
        continuation, reachable only from the falling-through branch, so they
        are folded into that branch and merged — never charged to a path that
        already returned. `local_bindings` collects the lets declared directly
        in this scope (before any such split) for the caller to discharge."""
        if i >= len(stmts):
            return (self._count(trailing_value, local_env, resolver)
                    if trailing_value is not None else Counter())

        stmt = stmts[i]

        def rest() -> Counter:
            return self._count_suffix(stmts, i + 1, local_env, resolver,
                                      trailing_value, local_bindings)

        if isinstance(stmt, s.FunctionStatement):
            # A nested function is its own scope; it may not capture an
            # enclosing linear binding. Returning a linear type is fine — each
            # invocation mints one obligation that the caller threads (see
            # stdlib's `?>` continuations).
            if stmt.body is not None:
                self._check_capture(stmt.body, local_env, stmt.line_ref)
            self._check_function(stmt, this_type=None)
            return rest()

        if isinstance(stmt, s.DestructureStatement):
            c = self._count(stmt.default_value, local_env, resolver) if stmt.default_value else Counter()
            for tgt in stmt.targets:
                if tgt.declared_type is not None and self.carries_linearity(tgt.declared_type):
                    local_env[tgt.name] = tgt.declared_type
                    local_bindings.append((tgt.name, tgt.declared_type, tgt.line_ref))
            return c + rest()

        if isinstance(stmt, s.LetStatement):
            # `[lazy]` lets defer their RHS into a closure that memoises the
            # result across forces. A linear value held in the stub would be
            # readable many times via repeat forces, and free variables of
            # linear type captured by the synthesised closure body fall under
            # the same "captured by a nested function or lambda" rule. Reject
            # both at declaration.
            #
            # `[future]` differs: a linear PAYLOAD makes the binding itself
            # linear (registered below), so its single read is the consumption
            # and the thunk runs exactly once (claim protocol — on the worker
            # or the reader). Under that same guarantee its linear CAPTURES
            # are consumed exactly once too, so both are sound. Without a
            # linear payload the guarantee lapses — an unread future is only a
            # warning, and on the degraded-lazy path its thunk never runs —
            # so linear captures then fall back to the lazy rejection.
            if stmt.is_deferred_init():
                payload_linear = (stmt.declared_type is not None
                                  and self.carries_linearity(stmt.declared_type))
                if payload_linear and not stmt.is_future_init():
                    self.errors.append(Error(stmt.line_ref,
                        f"[lazy] let '{stmt.name}' may not hold a "
                        f"linear value — the stub memoises across "
                        f"forces, so multiple reads would yield "
                        f"the same linear instance"))
                if stmt.default_value is not None and not (
                        stmt.is_future_init() and payload_linear):
                    self._check_capture(stmt.default_value, local_env, stmt.line_ref)
            c = self._count(stmt.default_value, local_env, resolver) if stmt.default_value else Counter()
            if stmt.declared_type is not None and self.carries_linearity(stmt.declared_type):
                local_env[stmt.name] = stmt.declared_type
                local_bindings.append((stmt.name, stmt.declared_type, stmt.line_ref))
            return c + rest()

        if isinstance(stmt, s.ReturnStatement):
            # Terminates this path; any following statements are unreachable.
            return self._count(stmt.value, local_env, resolver)

        if isinstance(stmt, s.ActionStatement):
            # A statement-expression may consume a linear binding (e.g.
            # `io.close()`) — that is fine. But a *fresh* linear value produced
            # and dropped here leaks: bind and consume it.
            c = self._count(stmt.action, local_env, resolver)
            if self._expr_is_linear(stmt.action, resolver):
                self.errors.append(Error(stmt.line_ref,
                    "linear value is discarded; bind it and consume it"))
            return c + rest()

        if isinstance(stmt, s.FieldAssignStatement):
            # The subject and the stored value are each evaluated once; storing
            # a linear value into a field moves it, exactly as passing it on.
            # An element target (an ArrayReadExpression) counts whole: its
            # subject and its index.
            subject = stmt.target.base if isinstance(stmt.target, e.DotExpression) else stmt.target
            return (self._count(subject, local_env, resolver)
                    + self._count(stmt.value, local_env, resolver) + rest())

        if isinstance(stmt, s.IfStatement):
            # The condition runs unconditionally; the branches are alternative
            # paths. Statements after the `if` continue only the branches that
            # fall through (don't return), so fold the continuation into those
            # and merge. Counting the continuation as its own scope discharges
            # its lets there, keeping the merge over outer obligations alone.
            # The `if`'s leading lets run with its condition; they are seen by
            # the branches and nothing after, so they are discharged here, over
            # each path through a branch.
            scope = stmt.scope(resolver)
            head_env = dict(local_env)
            head_bindings: list[tuple[str, t.TypeSpec, LineRef]] = []
            head = self._count_suffix(stmt.lets, 0, head_env, scope, None, head_bindings)
            head += self._count(stmt.condition, head_env, scope)
            true_scope = g.ResolverData(scope, s.local_finder(stmt.true_block))
            false_scope = g.ResolverData(scope, s.local_finder(stmt.false_block))
            true_counts = self._count_statement_list(stmt.true_block, head_env, true_scope)
            false_counts = self._count_statement_list(stmt.false_block, head_env, false_scope)
            if head_bindings:
                owned = {(name, leaf) for name, spec, _ in head_bindings for leaf in self.leaves(spec)}
                own = self._merge(_owned(head + true_counts, owned), _owned(head + false_counts, owned),
                                  stmt.line_ref)
                for name, spec, line_ref in head_bindings:
                    self._discharge(name, self.leaves(spec), own, line_ref)
                head = _not_owned(head, owned)
                true_counts, false_counts = _not_owned(true_counts, owned), _not_owned(false_counts, owned)
            cont = self._count_statement_list(stmts[i + 1:], local_env, resolver,
                                              trailing_value)
            true_path = true_counts if self._terminates(stmt.true_block) else true_counts + cont
            false_path = false_counts if self._terminates(stmt.false_block) else false_counts + cont
            return head + self._merge(true_path, false_path, stmt.line_ref)

        if isinstance(stmt, (s.ClassStatement, s.EnumStatement)):
            # A nested type declaration — check it as its own scope.
            self.visit_toplevel(stmt)
            return rest()

        if isinstance(stmt, (s.TypeAliasStatement, s.ImportStatement,
                             s.NamespaceStatement)):
            return rest()  # carries no linear-consuming expression

        # Any other statement kind could silently miss a linear use — fail
        # loudly so a new node type is handled deliberately.
        raise AssertionError(
            f"linearity: unhandled statement node {type(stmt).__name__}")

    def _count_path(self, expression: e.Expression, env: dict[str, t.TypeSpec]) -> Counter:
        resolved = _resolve_path(expression)
        if resolved is None:
            return Counter()
        root, path = resolved
        if root not in env:
            return Counter()
        leaves = self.leaves(env[root])
        # A path-expression moves every leaf that has `path` as a prefix; a path
        # that runs past a leaf (into a non-linear field) moves nothing.
        return Counter((root, leaf) for leaf in leaves if _is_prefix(path, leaf))

    # --- helpers ---------------------------------------------------------

    def _merge(self, c1: Counter, c2: Counter, line_ref: LineRef) -> Counter:
        for obl in set(c1) | set(c2):
            if c1.get(obl, 0) != c2.get(obl, 0):
                name = obl[0]
                self.errors.append(Error(line_ref,
                    f"linear value '{g.bare_name(name)}' is used inconsistently across branches"))
        return c1 if c1 else c2

    def _discharge(self, name: str, leaves: set[Path], counts: Counter,
                   line_ref: LineRef, is_param: bool = False) -> None:
        """Check one binding's obligations: each must be consumed exactly once.
        `is_param` adds a `[terminal]` hint (only a parameter can be marked)."""
        for leaf in leaves:
            n = counts.get((name, leaf), 0)
            if n > 1:
                self.errors.append(Error(line_ref,
                    f"linear value '{g.bare_name(name)}' is used {n} times; must be used once"))
            elif n == 0:
                hint = (" (mark the parameter [terminal] if this is its terminus)"
                        if is_param else "")
                self.errors.append(Error(line_ref,
                    f"linear value '{g.bare_name(name)}' is never used; it must be consumed once"
                    + hint))

    def _params_finder(self, parameters: list[s.LetStatement]):
        """A resolver scope exposing `parameters` as locals — enough for typing
        the action expressions in a body (trait data is not needed here)."""
        def finder(query: str) -> list:
            return [g.Resolved(p.name, p, g.ResolvedScope.LOCAL)
                    for p in parameters if g.name_matches(p.name, query)]
        return finder

    def _check_capture(self, body: e.Expression, env: dict[str, t.TypeSpec],
                       line_ref: LineRef) -> None:
        """A lambda / nested function must not reference an enclosing linear
        binding — it may run zero or many times, which would break linearity.

        A lambda passed to a `[linear]` parameter is the exception
        (`_count_arguments`)."""
        for name in self._captured(body, env):
            self.errors.append(Error(line_ref,
                f"linear value '{g.bare_name(name)}' captured by a nested function or lambda"))

    def _captured(self, body: e.Expression, env: dict[str, t.TypeSpec]) -> list[str]:
        """The enclosing linear bindings `body` references. A blind name scan:
        sound only because every binding is given a path-unique name before
        this pass runs, so an inner parameter can never collide with an outer
        linear binding's name."""
        captured: set[str] = set()

        def visit(_, thing):
            if isinstance(thing, e.NamedExpression) and thing.name in env:
                captured.add(thing.name)
            return rw.UNCHANGED
        body.search_and_replace(self.resolver, visit)
        return sorted(captured)

    # --- generic instantiation kind check -------------------------------

    def check_instantiations(self, statements: list[s.Statement]) -> None:
        """A linear type argument may only be bound to a `[linear]` type
        parameter. Plain `<T>` parameters and all generic classes/enums are
        unrestricted and reject linear arguments."""
        def visit(_, thing):
            if isinstance(thing, e.NamedExpression) and thing.type_params:
                self._check_instantiation(thing.name, thing.type_params,
                                          thing.line_ref, is_type=False)
            elif isinstance(thing, t.ClassSpec) and thing.type_params:
                self._check_instantiation(thing.name, thing.type_params,
                                          thing.line_ref, is_type=True)
            elif isinstance(thing, t.EnumSpec) and thing.type_params:
                self._check_instantiation(thing.root_name, thing.type_params,
                                          thing.line_ref, is_type=True)
            return rw.UNCHANGED
        for statement in statements:
            statement.search_and_replace(self.resolver, visit)

    def _check_instantiation(self, name: str, type_args: tuple[t.TypeSpec, ...],
                             line_ref: LineRef, is_type: bool) -> None:
        found = (self.resolver.find_type(name) if is_type
                 else self.resolver.find_data(name))
        if len(found) != 1:
            return
        tparams = getattr(found[0].statement, "type_params", ()) or ()
        for tp, ta in zip(tparams, type_args):
            if self.carries_linearity(ta) and "linear" not in tp.attributes:
                self.errors.append(Error(line_ref,
                    "linear type cannot be passed to an unrestricted type parameter"))

    def _check_lambda(self, lam: e.LambdaExpression, resolver: g.Resolver,
                      captured: dict[str, t.TypeSpec] | None = None) -> None:
        env: dict[str, t.TypeSpec] = dict(captured or {})
        for prm in lam.parameters.flatten():
            if (prm.declared_type is not None
                    and self.carries_linearity(prm.declared_type)
                    and "terminal" not in prm.attributes):
                env[prm.name] = prm.declared_type
        lam_resolver = g.ResolverData(resolver, lam._find_locals)
        self._analyze_scope(lam.expression, env, lam.line_ref, lam_resolver)

    def _expr_is_linear(self, expression: e.Expression, resolver: g.Resolver) -> bool:
        """True if `expression`'s result type carries linearity. Used to flag a
        fresh linear value dropped by a bare statement. Best-effort: if the
        type cannot be resolved, returns False (a documented v1 gap rather
        than a false positive)."""
        try:
            xtype = expression.get_type(resolver)
        except Exception:
            return False
        return self.carries_linearity(xtype)


# ─── path resolution ─────────────────────────────────────────────────────

def _resolve_path(expression: e.Expression) -> tuple[str, Path] | None:
    """A NamedExpression or DotExpression chain → (root name, field path)."""
    fields: list[str] = []
    while isinstance(expression, e.DotExpression):
        fields.append(expression.name)
        expression = expression.base
    if isinstance(expression, e.NamedExpression):
        return expression.name, tuple(reversed(fields))
    return None


def _is_prefix(prefix: Path, full: Path) -> bool:
    return len(prefix) <= len(full) and full[:len(prefix)] == prefix


def _owned(counts: Counter, owned: set) -> Counter:
    """The counts of the obligations in `owned`: a scope's own bindings."""
    return Counter({key: n for key, n in counts.items() if key in owned})


def _not_owned(counts: Counter, owned: set) -> Counter:
    """The counts of every obligation but those in `owned`."""
    return Counter({key: n for key, n in counts.items() if key not in owned})
