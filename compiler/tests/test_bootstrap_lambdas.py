"""bootstrap lambdas stage — the post-monomorphisation driver segment must
produce the same AST as compiler.py:588-625: the lazy segment, then closure conversion — every lambda lifts to a global function, capturing ones to a [final] class whose fields are the captures (untyped captures stay untyped), with paths disambiguating monomorphised copies — lambda_lift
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


class TestBootstrapLambdas(TestCase):
    _TIMEOUT = 2400

    @classmethod
    def setUpClass(cls):
        from tests.testutil import shared_bootstrap_binary
        cls.binary = shared_bootstrap_binary()

    @classmethod
    def tearDownClass(cls):
        pass  # the shared binary is cache-owned

    def _python_lambdas(self, text: str) -> str:
        from tests.testutil import cached_reference
        return cached_reference("lambdas", text,
                                lambda: self._python_lambdas_uncached(text))

    def _python_lambdas_uncached(self, text: str) -> str:
        return python_stage(text, "lambdas")

    def test_lambdas_ast_matches_python(self):
        for path in _CORPUS:
            with self.subTest(file=path.name):
                text = path.read_text()
                expected = self._python_lambdas(text).splitlines()
                r = subprocess.run([self.binary, "--stage", "lambdas"], input=text,
                                   capture_output=True, timeout=240, text=True,
                                   env=_RUN_ENV)
                self.assertEqual(0, r.returncode,
                                 f"{path.name}: {r.stdout[:300]}")
                got = r.stdout.splitlines()
                for i, (e, gg) in enumerate(zip(expected, got)):
                    self.assertEqual(e, gg, f"{path.name}: lambdas AST "
                                            f"differs at line {i + 1}")
                self.assertEqual(len(expected), len(got),
                                 f"{path.name}: lambdas AST length differs")
