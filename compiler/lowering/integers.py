from __future__ import annotations

from typing import Any

import pyast.statement as s
import pyast.expression as e

import pyast.resolver as g
from pyast.source_files import SourceFile, each_file, scan_each_file_to_set
import pyast.typespec as t
import pyast.rewrite as rw

from pyast.statement import ImportGroup
from parsing.tokenizer import LineRef


_INTEGER_FILE = "$integers"


def fix_global_integers(files: list[SourceFile]) -> list[SourceFile]:
    """Across the program, so that one value is one global: each file's
    literals rewritten, and the globals' own file ahead of the rest."""
    # Find all integer literals
    def find_all_integer_literals(statements: list[s.Statement]) -> set[int]:
        all_integer_literals: set[int] = set()
        def find_integer_literal(resolver: g.Resolver, thing: Any) -> Any:
            if isinstance(thing, e.IntegerExpression) and thing.precision == 0:
                all_integer_literals.add(thing.value)
            return rw.UNCHANGED
        for x in statements:
            x.search_and_replace(g.ResolverRoot([]), find_integer_literal)
        return all_integer_literals
    all_integer_literals = scan_each_file_to_set(files, find_all_integer_literals)
    if not all_integer_literals:
        return files

    # Create global 'let' declarations for each unique string literal
    def create_integer(index: int, value: int) -> s.LetStatement:
        line_ref = LineRef.synthetic(_INTEGER_FILE, index + 1, 1)
        return s.LetStatement(line_ref, f"$integers::integer@{'n'if value<0 else'p'}{(0-value)if value<0 else value}",
                              ImportGroup(()), {}, (),
                              e.IntegerExpression(line_ref, value, 0),
                              t.BuiltinSpec(line_ref, "bigint"))
    # Sort before numbering, like strings.py: the set's iteration order is
    # implementation-defined — the NAMES are value-derived so never collide,
    # but the $integers line refs (index+1) would differ run to run and be
    # unportable to the bootstrap.
    global_statements = {value: create_integer(index, value) for index,value in enumerate(sorted(all_integer_literals))}

    # For each string generate a global reference
    global_references = {value: e.NamedExpression(statement.line_ref, statement.name) for value, statement in global_statements.items()}

    # Replace all strings with their global reference counterparts
    def replace_integer_expression(resolver: g.Resolver, thing: Any) -> Any:
        if isinstance(thing, e.IntegerExpression) and thing.precision == 0:
            return global_references[thing.value]
        return thing
    root = g.ResolverRoot([])
    rewritten = each_file(files, lambda statements: [statement.search_and_replace(root, replace_integer_expression)
                                                     for statement in statements])
    return [SourceFile(_INTEGER_FILE, list(global_statements.values()))] + rewritten
