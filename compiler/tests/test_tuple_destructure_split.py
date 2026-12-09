"""A destructure of a tuple written out is split into one let per name after
parsing, in both compilers: `let (a, b) = (1, 2)` becomes `let a = 1` and
`let b = 2`, which leaves the optimiser less to see through. The shape is
checked on the tree each compiler builds (the AST dump both produce), which
must also be the same tree. What the split programs compute is checked by
compiler/yafl_tests/destructure_lets.yafl.
"""
from __future__ import annotations

import subprocess

from parsing.tokenizer import tokenize
from parsing.parser import parse
from tests.astdump import dump
from tests.testutil import TimedTestCase as TestCase
from tests.testutil import _RUN_ENV, shared_bootstrap_binary

_HDR = "namespace G\nimport System\n"


class TestTupleDestructureSplit(TestCase):
    def _tree(self, body: str) -> str:
        """The dump of `body` after the header, the same from both compilers."""
        source = _HDR + body
        result = parse(tokenize(source, "x"))
        self.assertFalse(result.errors)
        expected = dump(result.value)
        r = subprocess.run([shared_bootstrap_binary(), "--stage", "ast"], input=source, capture_output=True,
                           timeout=90, text=True, env=_RUN_ENV)
        self.assertEqual(0, r.returncode, r.stderr)
        self.assertEqual(expected, r.stdout)
        return expected

    def test_a_written_tuple_becomes_a_let_per_name(self):
        tree = self._tree("fun f(): Int\n  let (a, b) = (1, 2)\n  ret a + b\n")
        self.assertNotIn("Destructure|4:", tree)
        self.assertIn("Let|4:8:1|a@", tree)
        self.assertIn("Let|4:11:1|b@", tree)

    def test_a_nested_target_splits_again(self):
        tree = self._tree("fun f(): Int\n  let ((a, b), c) = ((1, 2), 3)\n  ret a + b + c\n")
        self.assertNotIn("Destructure|4:", tree)
        self.assertEqual(3, tree.count("Let|4:"))

    def test_lets_keep_the_destructures_attributes(self):
        tree = self._tree("fun f(): Int\n  let [lazy] (a, b) = (1, 2)\n  ret a + b\n")
        self.assertNotIn("Destructure|4:", tree)
        self.assertEqual(2, tree.count("|lazy|"))

    def test_an_entry_may_read_a_name_the_destructure_binds(self):
        # A scope's names are visible throughout it, so `a` here is the
        # destructure's own either way.
        tree = self._tree("fun f(): Int\n  let (a, b) = (1, a)\n  ret a + b\n")
        self.assertNotIn("Destructure|4:", tree)

    def test_a_spread_stays_whole(self):
        tree = self._tree("fun f(p: (:Int, :Int)): Int\n  let (a, b, c) = (0, *p)\n  ret a + b + c\n")
        self.assertIn("Destructure|4:", tree)

    def test_a_top_level_written_tuple_needs_no_holder(self):
        tree = self._tree("let (ga, gb) = (20, 1)\nfun f(): Int\n  ret ga + gb\n")
        self.assertNotIn("$destructure$", tree)
        self.assertIn("Let|3:6:2|G::ga@", tree)
        self.assertIn("Let|3:10:2|G::gb@", tree)
