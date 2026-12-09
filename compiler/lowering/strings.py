from __future__ import annotations

from typing import Any

import pyast.statement as s
import pyast.expression as e

import pyast.resolver as g
import pyast.typespec as t
import pyast.rewrite as rw

from pyast.statement import ImportGroup
from parsing.tokenizer import LineRef


def fix_global_strings(statements: list[s.Statement]) -> list[s.Statement]:
    # Find all string literals
    def find_all_string_literals(statements: list[s.Statement]) -> set[str]:
        all_string_literals: set[str] = set()
        def find_string_literal(resolver: g.Resolver, thing: Any) -> Any:
            if isinstance(thing, e.StringExpression):
                all_string_literals.add(thing.value)
            return rw.UNCHANGED
        for x in statements:
            x.search_and_replace(g.ResolverRoot([]), find_string_literal)
        return all_string_literals
    all_string_literals = find_all_string_literals(statements)

    # Create global 'let' declarations for each unique string literal
    def create_string(index: int, value: str) -> s.LetStatement:
        line_ref = LineRef.synthetic("$strings", index + 1, 1)
        return s.LetStatement(line_ref, f"$strings::string@{index}",
                              ImportGroup(()), {}, (),
                              e.StringExpression(line_ref, value),
                              t.BuiltinSpec(line_ref, "str"))
    # Sort before numbering: all_string_literals is a set, whose iteration
    # order is hash-seed dependent — without this the per-string index (and so
    # every $strings::string@N name) differs on each compile.
    global_statements = {value: create_string(index, value) for index,value in enumerate(sorted(all_string_literals))}

    # For each string generate a global reference
    global_references = {value: e.NamedExpression(statement.line_ref, statement.name)  for value, statement in global_statements.items()}

    # Replace all strings with their global reference counterparts
    def replace_string_expression(resolver: g.Resolver, thing: Any) -> Any:
        if isinstance(thing, e.StringExpression):
            return global_references[thing.value]
        return thing
    statements = [x.search_and_replace(g.ResolverRoot([]), replace_string_expression) for x in statements]

    # Return everything
    return list(global_statements.values()) + statements
