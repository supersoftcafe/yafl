"""A chain of dependent lets settles in a fixed number of passes (#188).

Each statement of a block compiles against its earlier siblings as compiled in
the SAME pass, so a let's inferred type reaches the next let at once. When a
block resolved its locals against itself as it was at the start of the pass,
every hop down a chain cost one whole pass over the program — 42 s of the
self-compile went on one 17-stage pipeline — and a chain deeper than the pass
limit could not compile at all.

A `[test]` cannot see how many passes a compile took, so this one is Python.
"""
from __future__ import annotations

import compiler as c
from parsing.parser import parse
from parsing.tokenizer import tokenize
from tests.testutil import TimedTestCase as TestCase

_CONVERGE = c.__dict__["__converge"]

_PRELUDE = """
namespace Chain

class Box()

fun wrap<T>(x: T): T
  ret x

"""


def _lets(depth: int) -> str:
    """`depth` lets, each typed only through the one before it."""
    lets = "".join(f"  let b{i} = wrap(b{i - 1})\n" for i in range(1, depth + 1))
    return f"{_PRELUDE}fun chain(): Box\n  let b0 = Box()\n{lets}  ret b{depth}\n"


def _pipeline(depth: int) -> str:
    """`depth` lambda stages: each lowers to two lets, a temporary and the parameter."""
    stages = "".join(f"      |> (b) => wrap(b)\n" for _ in range(depth))
    return f"{_PRELUDE}fun chain(): Box\n  ret Box()\n{stages}"


def _passes(text: str) -> int:
    result = parse(tokenize(text, "x"))
    assert not result.errors, result.errors
    _statements, _resolver, passes = _CONVERGE(result.value)
    return passes


class TestConvergenceChain(TestCase):
    def test_a_let_chain_settles_in_passes_independent_of_its_length(self):
        self.assertEqual(_passes(_lets(2)), _passes(_lets(30)))

    def test_a_pipeline_settles_in_passes_independent_of_its_length(self):
        self.assertEqual(_passes(_pipeline(2)), _passes(_pipeline(30)))

    def test_a_chain_deeper_than_the_pass_limit_compiles(self):
        _passes(_lets(150))
