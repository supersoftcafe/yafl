"""The Python compiler's pipeline, run on one source text up to a named stage,
for the tests that compare the port's `--stage` dumps with it.

The program is a list of source files from parse onward (#253); a test's text
is one file, named "x" as the port names standard input. The stages are
compiler.py's `__iterate_and_compile` from convergence to block exits, in its
order and with its error checks; the check phase is left out, as the port's
dump modes leave it out. The parity tests share this one copy of the order
instead of keeping their own.
"""
from __future__ import annotations

import compiler as c
import lowering.ast_inline
import lowering.block_exits
import lowering.complex_enums
import lowering.constants
import lowering.field_names
import lowering.generics
import lowering.hashed
import lowering.hoist_nested
import lowering.instances
import lowering.integers
import lowering.lambda_lift
import lowering.lambdas
import lowering.let_order
import lowering.lower_lazy_lets
import lowering.simple_classes
import lowering.strings
import lowering.tail_loop
import pyast.resolver as g
import pyast.statement as s
from parsing.parser import parse
from parsing.tokenizer import tokenize
from pyast.source_files import SourceFile, each_file, program_statements, root_resolver_of_files
from tests.astdump import dump

_CONVERGE = c.__dict__["__converge"]
_PREPARED_LAYER = c.__dict__["__prepared_layer"]

# The stages a parity test can stop after, in pipeline order.
STAGES = ("generics", "postmono", "tail", "inline", "literals", "lazy", "lambdas", "simple", "exits")


def one_file(statements: list[s.Statement], name: str = "x") -> list[SourceFile]:
    """A program of one file, as the port reads standard input."""
    return [SourceFile(name, list(statements))]


def converged(statements: list[s.Statement], base: g.ResolverRoot | None = None
              ) -> tuple[list[s.Statement], g.Resolver, int]:
    """`__converge` on one file of `statements`: the converged statements, the
    resolver over them and the number of passes."""
    files, passes = _CONVERGE(one_file(statements), base)
    return program_statements(files), root_resolver_of_files(files, base), passes


def prepared(text: str) -> list[SourceFile]:
    """`text` parsed, converged and prepared for checking, as compiler.py's
    `__prepared_layer` prepares it."""
    result = parse(tokenize(text, "x"))
    assert not result.errors, "python parse errors"
    files, _passes = _CONVERGE(one_file(result.value))
    return _PREPARED_LAYER(files, None)


def python_stage(text: str, stage: str) -> str:
    """The AST after `stage`, dumped; or, when a phase on the way reports
    errors, those errors sorted, one per line, as the port prints them."""
    def printed(errors) -> str:
        return "".join(f"{error}\n" for error in sorted(set(errors)))

    stop = STAGES.index(stage)

    def dumped(files: list[SourceFile]) -> str:
        return dump(program_statements(files))

    files = prepared(text)
    files, hashed_errors, hashed = lowering.hashed.lower_hashed(files)
    if hashed_errors:
        return printed(hashed_errors)
    if hashed:
        files, _passes = _CONVERGE(files)
    files, lowered = lowering.instances.lower_trait_instances(files)
    if lowered:
        files, _passes = _CONVERGE(files)
    files = lowering.field_names.erase_field_names(files)
    files, poly_errors = lowering.generics.convert_generic_to_concrete(files)
    if poly_errors:
        return printed(poly_errors)
    unresolved = lowering.generics.report_unresolved_generic_calls(files)
    if unresolved:
        return printed(unresolved)
    if stop == STAGES.index("generics"):
        return dumped(files)

    undischarged = lowering.generics.report_undischarged_traits(files)
    if undischarged:
        return printed(undischarged)
    files, _passes = _CONVERGE(files)
    _statements, enum_errors = lowering.complex_enums.mark_complex_enums(program_statements(files))
    if enum_errors:
        return printed(enum_errors)
    files = lowering.constants.inline_constants(files)
    if stop == STAGES.index("postmono"):
        return dumped(files)

    files = each_file(files, lowering.lambda_lift.lift_captured_calls)
    files = each_file(files, lowering.hoist_nested.hoist_nested_functions)
    files, tail_errors = lowering.tail_loop.lower_tail_loops(files)
    if tail_errors:
        return printed(tail_errors)
    if stop == STAGES.index("tail"):
        return dumped(files)

    files = lowering.ast_inline.inline_ast(files, 1)
    if stop == STAGES.index("inline"):
        return dumped(files)

    files = lowering.strings.fix_global_strings(files)
    files = lowering.integers.fix_global_integers(files)
    if stop == STAGES.index("literals"):
        return dumped(files)

    files = each_file(files, lowering.let_order.order_lets)
    files = lowering.lower_lazy_lets.lower_lazy_lets(files)
    if stop == STAGES.index("lazy"):
        return dumped(files)

    files = lowering.lambdas.convert_lambdas_to_functions(files)
    if stop == STAGES.index("lambdas"):
        return dumped(files)

    files = lowering.simple_classes.lower_simple_classes(files)
    if stop == STAGES.index("simple"):
        return dumped(files)

    return dumped(each_file(files, lowering.block_exits.assign_block_exits))
