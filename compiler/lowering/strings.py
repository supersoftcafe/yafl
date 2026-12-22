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


_STRING_FILE = "$strings"


def fix_global_strings(files: list[SourceFile]) -> list[SourceFile]:
    """Across the program, so that one value is one global: each file's
    literals rewritten, and the globals' own file ahead of the rest."""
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
    all_string_literals = scan_each_file_to_set(files, find_all_string_literals)
    if not all_string_literals:
        return files

    # Create global 'let' declarations for each unique string literal
    def create_string(index: int, value: str) -> s.LetStatement:
        line_ref = LineRef.synthetic(_STRING_FILE, index + 1, 1)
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
    root = g.ResolverRoot([])
    rewritten = each_file(files, lambda statements: [statement.search_and_replace(root, replace_string_expression)
                                                     for statement in statements])
    return [SourceFile(_STRING_FILE, list(global_statements.values()))] + rewritten
