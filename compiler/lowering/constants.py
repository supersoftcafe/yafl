"""Constant inlining pass.

A `let [const] NAME = literal` declaration is a name → literal alias.  At
every reference site the bare name is replaced by a fresh copy of the literal
expression, after which the const declaration itself is removed.

The literal-hoisting passes (lowering/integers.py, lowering/strings.py) run
later and naturally deduplicate any literals introduced by inlining, so a
const used in 100 places does not produce 100 copies in the emitted code.
"""
from __future__ import annotations

import dataclasses
import pyast.rewrite as rw
from typing import Any

import pyast.statement as s
import pyast.expression as e
import pyast.resolver as g


def _is_literal(expression: e.Expression | None) -> bool:
    return isinstance(expression, (e.IntegerExpression, e.FloatExpression, e.StringExpression, e.BoolExpression))


def constant_values(statements: list[s.Statement]) -> dict[str, e.Expression]:
    """Every const let's unique name in `statements`, the program's, and its
    literal value."""
    return {statement.name: statement.default_value for statement in statements
            if isinstance(statement, s.LetStatement) and "const" in statement.attributes
            and _is_literal(statement.default_value)}


def inline_constants(statements: list[s.Statement], const_values: dict[str, e.Expression]) -> list[s.Statement]:
    """One file's statements with the program's `const_values` inlined."""
    if not const_values:
        return statements

    def replace(_resolver: g.Resolver, thing: Any) -> Any:
        if isinstance(thing, e.NamedExpression) and thing.name in const_values:
            literal = const_values[thing.name]
            # Re-stamp the line_ref so error messages point at the use site, not
            # the declaration. Other fields (value, precision) carry through.
            return dataclasses.replace(literal, line_ref=thing.line_ref)
        return rw.UNCHANGED

    # One indexed collection for the whole pass — the resolver reads its
    # prebuilt index instead of rebuilding it per statement (was O(n^2)).
    resolver = g.ResolverRoot(g.as_statements(statements))
    rewritten: list[s.Statement] = []
    for stmt in statements:
        if isinstance(stmt, s.LetStatement) and stmt.name in const_values:
            continue  # drop const declarations — they live entirely as inlined uses
        rewritten.append(rw.resolved(stmt.search_and_replace(resolver, replace), stmt))
    return rewritten
