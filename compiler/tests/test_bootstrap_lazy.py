"""bootstrap lazy stage — the post-monomorphisation driver segment must
produce the same AST as compiler.py:588-624: the literals segment, then the [lazy] forward-ref check and the deferred-init lowering (auto-promotion of non-static globals, thunk wrapping, LazyExpression reference rewriting) — lambda_lift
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


class TestBootstrapLazy(TestCase):
    _TIMEOUT = 2400

    @classmethod
    def setUpClass(cls):
        from tests.testutil import shared_bootstrap_binary
        cls.binary = shared_bootstrap_binary()

    @classmethod
    def tearDownClass(cls):
        pass  # the shared binary is cache-owned

    def _python_lazy(self, text: str) -> str:
        from tests.testutil import cached_reference
        return cached_reference("lazy", text,
                                lambda: self._python_lazy_uncached(text))

    def _python_lazy_uncached(self, text: str) -> str:
        return python_stage(text, "lazy")

    def test_lazy_ast_matches_python(self):
        for path in _CORPUS:
            with self.subTest(file=path.name):
                text = path.read_text()
                expected = self._python_lazy(text).splitlines()
                r = subprocess.run([self.binary, "--stage", "lazy"], input=text,
                                   capture_output=True, timeout=240, text=True,
                                   env=_RUN_ENV)
                self.assertEqual(0, r.returncode,
                                 f"{path.name}: {r.stdout[:300]}")
                got = r.stdout.splitlines()
                for i, (e, gg) in enumerate(zip(expected, got)):
                    self.assertEqual(e, gg, f"{path.name}: lazy AST "
                                            f"differs at line {i + 1}")
                self.assertEqual(len(expected), len(got),
                                 f"{path.name}: lazy AST length differs")
