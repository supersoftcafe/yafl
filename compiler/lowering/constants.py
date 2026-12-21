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
from pyast.source_files import SourceFile, each_file, program_statements


def inline_constants(files: list[SourceFile]) -> list[SourceFile]:
    """The files with every const let's literal inlined at its uses, and the
    const lets dropped."""
    def is_literal(expression: e.Expression | None) -> bool:
        return isinstance(expression, (e.IntegerExpression, e.FloatExpression, e.StringExpression,
                                       e.BoolExpression))

    # Every const let's unique name in the program, and its literal value.
    constants = {statement.name: statement.default_value for statement in program_statements(files)
                 if isinstance(statement, s.LetStatement) and "const" in statement.attributes
                 and is_literal(statement.default_value)}

    def replace(_resolver: g.Resolver, thing: Any) -> Any:
        if isinstance(thing, e.NamedExpression) and thing.name in constants:
            literal = constants[thing.name]
            # Re-stamp the line_ref so error messages point at the use site, not
            # the declaration. Other fields (value, precision) carry through.
            return dataclasses.replace(literal, line_ref=thing.line_ref)
        return rw.UNCHANGED

    def inlined(statements: list[s.Statement]) -> list[s.Statement]:
        """One file's statements: const declarations DROPPED, as they live
        entirely as inlined uses, and every other statement rewritten. Nothing
        is resolved by name, so the rewrite needs no resolver of the program."""
        return [rw.resolved(statement.search_and_replace(g.ResolverRoot([]), replace), statement)
                for statement in statements
                if not (isinstance(statement, s.LetStatement) and statement.name in constants)]

    return each_file(files, inlined) if constants else files
