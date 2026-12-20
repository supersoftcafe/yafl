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
import lowering.drops
import lowering.field_names
import lowering.generics
import lowering.hashed
import lowering.hoist_nested
import lowering.instances
import lowering.integers
import lowering.lambda_globals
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
from pyast.source_files import SourceFile, each_file, each_file_reporting, program_statements
from tests.astdump import dump

_CONVERGE = c.__dict__["__converge"]

# The stages a parity test can stop after, in pipeline order.
STAGES = ("generics", "postmono", "tail", "inline", "literals", "lazy", "lambdas", "simple", "exits")


def one_file(statements: list[s.Statement], name: str = "x") -> list[SourceFile]:
    """A program of one file, as the port reads standard input."""
    return [SourceFile(name, list(statements))]


def converged(statements: list[s.Statement], base: g.ResolverRoot | None = None
              ) -> tuple[list[s.Statement], g.Resolver, int]:
    """`__converge` on one file of `statements`: the converged statements, the
    final resolver and the number of passes."""
    files, resolver, passes = _CONVERGE(one_file(statements), base)
    return program_statements(files), resolver, passes


def prepared(text: str) -> list[SourceFile]:
    """`text` parsed, converged and prepared for checking: lambda globals
    lowered and drops inserted, re-converged when any were."""
    result = parse(tokenize(text, "x"))
    assert not result.errors, "python parse errors"
    files, _resolver, _passes = _CONVERGE(one_file(result.value))
    files = each_file(files, lowering.lambda_globals.lower_lambda_globals)
    resolver = g.ResolverRoot(program_statements(files))
    files, dropped = each_file_reporting(files, lambda statements: lowering.drops.insert_drops(statements, resolver))
    if any(dropped):
        files, _resolver, _passes = _CONVERGE(files)
    return files


def python_stage(text: str, stage: str) -> str:
    """The AST after `stage`, dumped; or, when a phase on the way reports
    errors, those errors sorted, one per line, as the port prints them."""
    def printed(errors) -> str:
        return "".join(f"{error}\n" for error in sorted(set(errors)))

    stop = STAGES.index(stage)

    def dumped(files: list[SourceFile]) -> str:
        return dump(program_statements(files))

    files = prepared(text)

    def hashed_file(statements: list[s.Statement]):
        lowered, errors, changed = lowering.hashed.lower_hashed(statements)
        return lowered, (errors, changed)

    files, hashed = each_file_reporting(files, hashed_file)
    hashed_errors = [error for errors, _changed in hashed for error in errors]
    if hashed_errors:
        return printed(hashed_errors)
    if any(changed for _errors, changed in hashed):
        files, _resolver, _passes = _CONVERGE(files)
    files, lowered = each_file_reporting(files, lowering.instances.lower_trait_instances)
    if any(lowered):
        files, _resolver, _passes = _CONVERGE(files)
    resolver = g.ResolverRoot(program_statements(files))
    files = each_file(files, lambda statements: lowering.field_names.erase_field_names(statements, resolver))
    files, poly_errors = lowering.generics.convert_generic_to_concrete(files)
    if poly_errors:
        return printed(poly_errors)
    unresolved = lowering.generics.report_unresolved_generic_calls(program_statements(files))
    if unresolved:
        return printed(unresolved)
    if stop == STAGES.index("generics"):
        return dumped(files)

    undischarged = lowering.generics.report_undischarged_traits(program_statements(files))
    if undischarged:
        return printed(undischarged)
    files, resolver, _passes = _CONVERGE(files)
    _statements, enum_errors = lowering.complex_enums.mark_complex_enums(program_statements(files))
    if enum_errors:
        return printed(enum_errors)
    constants = lowering.constants.constant_values(program_statements(files))
    files = each_file(files, lambda statements: lowering.constants.inline_constants(statements, constants))
    if stop == STAGES.index("postmono"):
        return dumped(files)

    files, tail_errors = each_file_reporting(files, lambda statements: lowering.tail_loop.lower_tail_loops(
        lowering.hoist_nested.hoist_nested_functions(lowering.lambda_lift.lift_captured_calls(statements)),
        resolver))
    tail_errors = [error for errors in tail_errors for error in errors]
    if tail_errors:
        return printed(tail_errors)
    if stop == STAGES.index("tail"):
        return dumped(files)

    files = lowering.ast_inline.inline_ast(files, 1)
    if stop == STAGES.index("inline"):
        return dumped(files)

    files = lowering.integers.fix_global_integers(lowering.strings.fix_global_strings(files))
    if stop == STAGES.index("literals"):
        return dumped(files)

    files = lowering.lower_lazy_lets.lower_lazy_lets(each_file(files, lowering.let_order.order_lets))
    if stop == STAGES.index("lazy"):
        return dumped(files)

    lambdas_resolver = g.ResolverRoot(program_statements(files))
    files = each_file(files, lambda statements: lowering.lambdas.convert_lambdas_to_functions(
        statements, lambdas_resolver))
    if stop == STAGES.index("lambdas"):
        return dumped(files)

    files = lowering.simple_classes.lower_simple_classes(files)
    if stop == STAGES.index("simple"):
        return dumped(files)

    return dumped(each_file(files, lowering.block_exits.assign_block_exits))
