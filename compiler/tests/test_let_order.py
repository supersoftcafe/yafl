"""A let that can never be evaluated (#183): its value needs itself on every
path, alone (`let a = a + 1`) or through other lets. Like an ambiguous name, it
is an error only where something reads it — reported by `check()` at each
read from outside the cycle — and a cycle that nothing reads compiles.

The orders that DO work, cycles promoted to `[lazy]` included, are `[test]`s
in compiler/yafl_tests/let_order.yafl; this file holds only what a `[test]`
cannot check: the diagnostics, and their absence.
"""
from __future__ import annotations

from tests.testutil import TimedTestCase as TestCase
from tests.testutil import compile_errors


def _errors(body: str) -> str:
    return compile_errors("namespace Main\nimport System\n\n"
                          "fun live(n: Int): Int\n" + body +
                          "\nfun main(): Int\n  ret live(1)\n")


class TestUnevaluableLets(TestCase):
    def test_a_let_that_reads_itself_is_an_error_where_it_is_read(self):
        errs = _errors("  let a: Int = a + 1\n"
                       "  ret a + n\n")
        self.assertIn("test.yafl[6:7] - 'a' can never be evaluated: its value needs itself", errs)
        self.assertEqual(1, errs.count("can never be evaluated"), errs)

    def test_a_cycle_is_an_error_at_each_read_from_outside_it(self):
        errs = _errors("  let a: Int = b + 1\n"
                       "  let b: Int = a * 2\n"
                       "  let c = a + b\n"
                       "  ret c\n")
        self.assertIn("test.yafl[7:11] - 'a' can never be evaluated: its value needs itself, through 'b'",
                      errs)
        self.assertIn("test.yafl[7:15] - 'b' can never be evaluated: its value needs itself, through 'a'",
                      errs)
        self.assertEqual(2, errs.count("can never be evaluated"), errs)

    def test_a_read_from_a_nested_branch_is_reported(self):
        errs = _errors("  if n > 0\n"
                       "    ret a\n"
                       "  let a: Int = a + 1\n"
                       "  ret 0\n")
        self.assertIn("test.yafl[6:9] - 'a' can never be evaluated", errs)

    def test_a_cycle_inside_a_branch_is_reported(self):
        errs = _errors("  if n > 0\n"
                       "    let a: Int = b\n"
                       "    let b: Int = a\n"
                       "    ret a\n"
                       "  ret 0\n")
        self.assertIn("test.yafl[8:9] - 'a' can never be evaluated: its value needs itself, through 'b'",
                      errs)

    def test_a_cycle_nothing_reads_compiles(self):
        self.assertEqual("", _errors("  let a: Int = b + 1\n"
                                     "  let b: Int = a + 1\n"
                                     "  ret n\n"))

    def test_a_cycle_through_a_branch_is_not_an_error(self):
        # On a path where the branch is not taken the value exists: the let is
        # promoted to [lazy] instead.
        self.assertEqual("", _errors("  let a: Int = n > 0 ? n : a\n"
                                     "  ret a\n"))

    def test_a_cycle_through_a_lambda_is_not_an_error(self):
        self.assertEqual("", _errors("  let f: (:Int): Int = (k: Int) => k > 9 ? k : g(k + 1)\n"
                                     "  let g: (:Int): Int = (k: Int) => f(k * 2)\n"
                                     "  ret f(n)\n"))
