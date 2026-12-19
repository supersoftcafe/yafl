"""bootstrap exits stage — the post-monomorphisation driver segment must
produce the same AST as compiler.py:588-629: the full AST-lowering pipeline through block-exit stamping — every block tagged, every return given its ordinal — lambda_lift
(captures become parameters where the helper is only ever called),
hoist_nested (closure-vs-global strategy, mutual SCCs coalesced into one
class), then tail_loop ([tail] bodies wrapped as LoopExpression with each
tail self-call a RecurExpression; hard errors otherwise).

Telescopes on the postmono contract: same corpus, same error-printing rule,
three passes further. The dump has teeth: Loop prints its carried param names,
Recur its ordinal; hoisted globals and $mutual:: closure classes appear as
top-level statements; lifted calls carry their threaded capture arguments.
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

from tests.pipeline import python_stage

from tests.testutil import stdlib_files, TimedTestCase as TestCase
from tests.testutil import _RUN_ENV, _CLANG_BUILD_FLAGS, _STATIC_LINK

_REPO = Path(__file__).parent.parent.parent
_BOOTSTRAP = _REPO / "bootstrap"

_CORPUS = stdlib_files() \
    + sorted((_REPO / "examples").glob("*.yafl")) \
    + sorted((_REPO / "bootstrap").rglob("*.yafl")) \
    + sorted((Path(__file__).parent / "corpus_converge").glob("*.yafl"))


class TestBootstrapExits(TestCase):
    _TIMEOUT = 2400

    @classmethod
    def setUpClass(cls):
        from tests.testutil import shared_bootstrap_binary
        cls.binary = shared_bootstrap_binary()

    @classmethod
    def tearDownClass(cls):
        pass  # the shared binary is cache-owned

    def _python_exits(self, text: str) -> str:
        from tests.testutil import cached_reference
        return cached_reference("exits", text,
                                lambda: self._python_exits_uncached(text))

    def _python_exits_uncached(self, text: str) -> str:
        return python_stage(text, "exits")

    def test_exits_ast_matches_python(self):
        for path in _CORPUS:
            with self.subTest(file=path.name):
                text = path.read_text()
                expected = self._python_exits(text).splitlines()
                r = subprocess.run([self.binary, "--stage", "exits"], input=text,
                                   capture_output=True, timeout=240, text=True,
                                   env=_RUN_ENV)
                self.assertEqual(0, r.returncode,
                                 f"{path.name}: {r.stdout[:300]}")
                got = r.stdout.splitlines()
                for i, (e, gg) in enumerate(zip(expected, got)):
                    self.assertEqual(e, gg, f"{path.name}: exits AST "
                                            f"differs at line {i + 1}")
                self.assertEqual(len(expected), len(got),
                                 f"{path.name}: exits AST length differs")

    def test_whole_program_exits_matches_python(self):
        # Cross-file effects through the FULL lowering chain: hoisted-SCC
        # statement order (Tarjan pop order — found via the C contract: the
        # port emitted the stack suffix unreversed, coincidentally identical
        # on every single-file corpus name set), lambda/lift interactions,
        # lazy machinery. One concatenated text, compiled identically as "x"
        # by both sides.
        stdlib = stdlib_files()
        text = "".join(p.read_text() for p in stdlib) \
            + (_REPO / "examples" / "linenumbers.yafl").read_text()
        expected = self._python_exits(text).splitlines()
        r = subprocess.run([self.binary, "--stage", "exits"], input=text,
                           capture_output=True, timeout=300, text=True,
                           env=_RUN_ENV)
        self.assertEqual(0, r.returncode, r.stdout[:300])
        got = r.stdout.splitlines()
        for i, (e, gg) in enumerate(zip(expected, got)):
            self.assertEqual(e, gg,
                             f"whole-program exits AST differs at line {i + 1}")
        self.assertEqual(len(expected), len(got),
                         "whole-program exits AST length differs")
