"""Deferred-init (`[lazy]` / `[future]`) let lowering.

A `[future]` let is a `[lazy]` whose thunk is POSTED to the worker pool at
bind time (LetStatement.generate_lazy_populate emits the `future_post` call;
the runtime skips the post when the pool isn't accepting, degrading the
binding to exactly `[lazy]`). Everything in this pass — the thunk wrap, the
reference rewrite, the stub — is common to both; `is_deferred_init()` is the
predicate throughout.

For each such deferred `let [lazy] x: T = expr` (local + global), this pass:

  1. Wraps the RHS in a `() => expr` LambdaExpression so the subsequent
     lambdas pass converts it to a closure class + NewExpression.  The
     resulting default_value is a fun_t-valued expression.

  2. Rewrites every NamedExpression that resolves to the let into a
     LazyExpression at the same source location.  References then go
     through `lazy_fetch$<irmangle>` instead of reading the let's slot
     directly.

  3. LetStatement.generate (for `[lazy]` lets) allocates a Lazy$<irmangle>
     stub at the let's name, fills `flag = NULL` and `closure = <fun_t>`.

A deferred destructure is first split into simple deferred lets, one slot
per name (`_split_deferred_destructures`).

The pass runs after compile() has uniquified local names, so a single
string-equality match on `name` is enough to identify references — no
need to thread scope information.

Stub allocation at the scope's entry (`generate_statements`) lets two
`[lazy]` lets in the same scope reference each other. The let-order pass,
which runs first, has already put each scope's lets in an order that
evaluates a let before anything that needs its value, and promoted the
lets on a cycle to `[lazy]` — so a promoted let is lowered here like any
other.
"""
from __future__ import annotations

import dataclasses
import pyast.rewrite as rw
from typing import Any, Callable
from langtools import checked_cast

import pyast.expression as e
import pyast.statement as s
import pyast.resolver as g
import pyast.utils as u
import pyast.typespec as t
from pyast.source_files import SourceFile, each_file, root_resolver_of_files, scan_each_file


def _make_empty_lambda_params(line_ref) -> s.DestructureStatement:
    return s.DestructureStatement(
        line_ref     = line_ref,
        name         = "_",
        imports      = s.ImportGroup(tuple()),
        attributes   = {},
        type_params  = (),
        default_value= None,
        declared_type= t.TupleSpec(line_ref, []),
        targets      = [],
    )


def _is_literal_init(statement: s.LetStatement, resolver: g.Resolver) -> bool:
    """Can this global be emitted as a direct C static? THE decision is
    `LetStatement.static_global_plan` — the same routine global_codegen
    emits from, so promotion and emission can never disagree. It covers
    literals, tuples of literals, and constant object graphs (nested
    constructors become anonymous statics referencing each other)."""
    return statement.static_global_plan(resolver) is not None


def _promote_non_trivial_globals(statements: list[s.Statement], resolver: g.Resolver) -> list[s.Statement]:
    """Auto-mark every top-level let whose init can't be emitted as a
    direct C static (per `_is_trivial_expr`) as `[lazy]`, so it routes
    through the lazy-thunk framework instead. `resolver`: the program's."""
    out: list[s.Statement] = []
    for statement in statements:
        if (isinstance(statement, s.BindingStatement)
                and not statement.is_deferred_init()
                and statement.default_value is not None
                and statement.declared_type is not None
                and not _is_literal_init(statement, resolver)):
            new_attrs = dict(statement.attributes)
            new_attrs["lazy"] = None
            statement = dataclasses.replace(statement, attributes=new_attrs)
        out.append(statement)
    return out


def _split_deferred_destructures(statements: list[s.Statement]) -> list[s.Statement]:
    """A deferred value is one slot, so every deferred destructure — in a
    block or an `if` branch — becomes simple deferred lets: one
    holding the whole value, which keeps the destructure's own `[lazy]` or
    `[future]`, and a `[lazy]` let per name reading its field from it. Forcing
    any name forces the value once; a `[future]` value still starts at bind
    time. The holder takes the destructure's slot type (the one its codegen
    sizes), and a target that declares no type of its own takes its entry's.
    The holder is named after the names it binds, which are unique: compile()
    made each local name unique, and the inliner renames the copies it makes."""
    def deferred(statement: s.Statement) -> bool:
        return isinstance(statement, s.DestructureStatement) and statement.is_deferred_init()

    def split(statement: s.Statement) -> list[s.Statement]:
        if not deferred(statement):
            return [statement]
        line = statement.line_ref
        slot = statement.slot_type()
        entries = checked_cast(t.TupleSpec, slot).entries
        holder = s.LetStatement(line, "$destructure$" + "$".join(leaf.name for leaf in statement.flatten()),
                                statement.imports, dict(statement.attributes), (), statement.default_value, slot)
        fields = [dataclasses.replace(target, attributes={**target.attributes, "lazy": None},
                                      default_value=e.DotExpression(line, e.NamedExpression(line, holder.name),
                                                                    target.name, index),
                                      declared_type=(target.declared_type if target.declared_type is not None
                                                     else entries[index].type))
                  for index, target in enumerate(statement.targets)]
        return [holder] + [part for field in fields for part in split(field)]

    def split_all(scope: list[s.Statement]) -> list[s.Statement] | None:
        if not any(deferred(statement) for statement in scope):
            return None
        return [part for statement in scope for part in split(statement)]

    def visit(_resolver: g.Resolver, thing: Any) -> Any:
        return u.rewrite_statement_scopes(thing, split_all)

    # A top-level destructure never gets here: the parser splits it into
    # plain global lets. Nothing is resolved by name.
    return [rw.resolved(statement.search_and_replace(g.ResolverRoot([]), visit), statement)
            for statement in statements]


def lower_lazy_lets(files: list[SourceFile]) -> list[SourceFile]:
    """Rewrite every `[lazy]` let and its reference sites.  Auto-promotes
    non-literal top-level lets to `[lazy]` so all non-trivial globals
    run through the same framework as user-marked lazies. Across the
    program: a file may read another's deferred lets.

    Returns new files (input is not mutated)."""

    resolver = root_resolver_of_files(files)
    files = each_file(files, lambda statements: _split_deferred_destructures(
        _promote_non_trivial_globals(statements, resolver)))

    # Nothing below is resolved by name, so the walks need no resolver of the
    # program.
    root = g.ResolverRoot([])

    # Pass 1 — collect the unique name + declared type of every `[lazy]` let.
    # After compile() local names are uniquified (`name@hash`), so one
    # dictionary serves the whole program.
    def lazy_lets_in(statements: list[s.Statement]) -> dict[str, t.TypeSpec]:
        found: dict[str, t.TypeSpec] = {}

        def _collect(_resolver: g.Resolver, thing: Any) -> Any:
            if (isinstance(thing, s.LetStatement)
                    and thing.is_deferred_init()
                    and thing.declared_type is not None):
                found[thing.name] = thing.declared_type
            return rw.UNCHANGED

        for statement in statements:
            statement.search_and_replace(root, _collect)
        return found

    lazy_lets = {name: declared for found in scan_each_file(files, lazy_lets_in) for name, declared in found.items()}
    if not lazy_lets:
        return files

    # Pass 2 — rewrite references to LazyExpression and wrap each `[lazy]`
    # let's RHS in a `()=>expr` lambda.  Bottom-up traversal: inner
    # NamedExpressions are rewritten before the enclosing LetStatement is
    # visited, so by the time we wrap the let's RHS the references it
    # contained have already been converted (matters for lazies that read
    # other lazies).
    def _rewrite(resolver: g.Resolver, thing: Any) -> Any:
        if isinstance(thing, e.NamedExpression) and thing.name in lazy_lets:
            return e.LazyExpression(
                line_ref    = thing.line_ref,
                stub_name   = thing.name,
                target_type = lazy_lets[thing.name],
            )
        # Wrap EVERY deferred-init RHS in a nullary `() => expr` thunk so
        # forcing runs it once and memoises the value. The wrapping does not
        # care what the value is — a lambda is memoised like anything else
        # (the thunk returns the lambda's fun_t). Special-casing a lambda RHS
        # here was the function-typed-global bug: a value-lambda used directly
        # as the init closure is called with no arguments, and even a nullary
        # one would be CALLED rather than stored, memoising its result instead
        # of the function value.
        if (isinstance(thing, s.LetStatement)
                and thing.is_deferred_init()
                and thing.default_value is not None):
            T = thing.declared_type
            assert T is not None  # check() guarantees this
            wrapped = e.LambdaExpression(
                line_ref    = thing.line_ref,
                parameters  = _make_empty_lambda_params(thing.line_ref),
                expression  = thing.default_value,
                return_type = t.CallableSpec(thing.line_ref,
                                             t.TupleSpec(thing.line_ref, []),
                                             T),
            )
            return dataclasses.replace(thing, default_value=wrapped)
        return rw.UNCHANGED

    return each_file(files, lambda statements: [rw.resolved(statement.search_and_replace(root, _rewrite), statement)
                                                for statement in statements])
