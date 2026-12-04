"""Match extensions: multi-literal arms (any-of, separated by `|`) and arm guards.

`(a, b, c) => body` — one arm matching any of several literals (all the same
kind: chars are Int32, so char classification lands here). `<arm> if cond =>
body` — a guard evaluated after the arm's binding; a failing guard falls
through to the NEXT arm. Any arm may carry a guard, the else arm included.

The runtime behaviour is checked by compiler/yafl_tests/match_extensions.yafl;
these are the forms that must be rejected.
"""
from __future__ import annotations

from tests.testutil import TimedTestCase as TestCase
from tests.testutil import compile_errors


def _errors(src: str) -> str:
    return compile_errors(src)


_PRELUDE = "namespace Test\nimport System\n"


class TestMatchExtensionsErrors(TestCase):
    def test_empty_range_is_rejected(self):
        errs = _errors(_PRELUDE
            + "fun f(n: Int): Int\n"
            + "  ret match(n)\n"
            + "    (*5 .. 1) => 0\n"
            + "    ()       => 1\n"
            + "fun main(): Int\n  ret f(3)\n")
        self.assertIn("range", errs.lower())

    def test_mixed_int_float_bounds_are_rejected(self):
        errs = _errors(_PRELUDE
            + "fun f(x: Float): Int\n"
            + "  ret match(x)\n"
            + "    (*1 .. 2.0) => 0\n"
            + "    ()          => 1\n"
            + "fun main(): Int\n  ret f(1.5)\n")
        # `1 <= x` on a Float is refused as the call written by hand would be.
        self.assertIn("test.yafl[5:7]", errs)

    def test_mixed_literal_kinds_in_one_arm_are_rejected(self):
        errs = _errors(_PRELUDE
            + "fun f(n: Int): Int\n"
            + "  ret match(n)\n"
            + "    (*1 | \"a\") => 0\n"
            + "    ()         => 1\n"
            + "fun main(): Int\n  ret f(1)\n")
        self.assertIn("no `==` accepts arguments (Int, String)", errs)

    def test_a_guarded_match_is_not_checked(self):
        errs = _errors(_PRELUDE
            + "class A(x: Int)\nclass B(y: Int)\n"
            + "fun f(v: A|B): Int\n"
            + "  ret match(v)\n"
            + "    (a: A) if a.x > 0 => 0\n"
            + "    (b: B) => 1\n"
            + "fun main(): Int\n  ret f(B(1))\n")
        self.assertNotIn("non-exhaustive", errs)
