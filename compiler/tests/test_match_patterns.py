"""Nested patterns in match arms (#164): the errors a pattern can carry.

A pattern looks inside the value it matches — `name: Type(entry, …)`, each
entry positional or `field = pattern`, recursively — and an arm's own entry
list is a pattern like any other, over the subject or the tuple of subjects. What it does at run time is
checked by compiler/yafl_tests/match_patterns.yafl; this file checks what the
compiler refuses, and where.
"""
from __future__ import annotations

from tests.testutil import TimedTestCase as TestCase
from tests.testutil import compile_errors


_PRELUDE = """namespace Main
import System

enum Node
  enum Empty()
  enum Seq(a: Node, b: Node)
  enum Chr(lo: Int, hi: Int)

"""


def _errors(body: str) -> str:
    return compile_errors(_PRELUDE + body + "\nfun main(): Int\n  ret f(Empty())\n")


class TestMatchPatternErrors(TestCase):
    def test_positional_entry_after_a_named_one(self):
        errs = _errors("fun f(n: Node): Int => match(n)\n"
                       "  (_: Chr(lo = 1, h)) => h\n"
                       "  ()                  => 0\n")
        self.assertIn("a positional entry cannot follow a named one", errs)

    def test_a_named_entry_names_a_field_of_the_value(self):
        # A tuple subject is matched field by field, like any other tuple.
        errs = _errors("fun f(n: Node): Int => g((left = 1, right = 2))\n"
                       "fun g(p: (left: Int, right: Int)): Int => match(p)\n"
                       "  (middle = m) => m\n"
                       "  ()           => 0\n")
        self.assertIn("middle", errs)

    def test_fields_need_one_type(self):
        errs = _errors("fun f(n: Node): Int => g(n)\n"
                       "fun g(n: Node|None): Int => match(n)\n"
                       "  ((x, y)) => 1\n"
                       "  ()       => 0\n")
        self.assertIn("a pattern with fields needs one type", errs)

    def test_more_positional_entries_than_fields(self):
        errs = _errors("fun f(n: Node): Int => match(n)\n"
                       "  (_: Chr(a, b, c)) => a\n"
                       "  ()                => 0\n")
        self.assertIn("more positional entries than the type has fields", errs)

    def test_a_primitive_has_no_fields(self):
        errs = _errors("fun f(n: Node): Int => match(n)\n"
                       "  (_: Chr(lo = x: Int(y))) => y\n"
                       "  ()                       => 0\n")
        self.assertIn("this value has no fields to match", errs)

    def test_a_field_matched_twice(self):
        errs = _errors("fun f(n: Node): Int => match(n)\n"
                       "  (_: Chr(l, lo = 1)) => l\n"
                       "  ()                  => 0\n")
        self.assertIn("this field is already matched in this pattern", errs)

    def test_a_type_the_field_cannot_hold(self):
        errs = _errors("fun f(n: Node): Int => match(n)\n"
                       "  (_: Chr(lo = _: String)) => 1\n"
                       "  ()                       => 0\n")
        self.assertIn("this pattern's type can never match the value here", errs)

    def test_a_literal_against_a_field_without_a_primitive(self):
        errs = _errors("fun f(n: Node): Int => match(n)\n"
                       "  (_: Seq(a = 1)) => 1\n"
                       "  ()              => 0\n")
        self.assertIn("a literal pattern needs a primitive of the literal's type here", errs)

    def test_a_literal_of_the_wrong_kind(self):
        errs = _errors("fun f(n: Node): Int => match(n)\n"
                       "  (_: Chr(lo = \"a\")) => 1\n"
                       "  ()                  => 0\n")
        self.assertIn("literal arm type mismatch", errs)

    def test_a_refutable_field_pattern_covers_nothing(self):
        errs = _errors("fun f(n: Node): Int => match(n)\n"
                       "  (_: Chr(lo = 0)) => 1\n"
                       "  (_: Seq)         => 2\n"
                       "  (_: Empty)       => 3\n")
        self.assertIn("non-exhaustive match; missing: Main::Chr", errs)


class TestMatchPatternsAccepted(TestCase):
    def test_fields_that_test_nothing_cover_their_type(self):
        self.assertEqual("", _errors("fun f(n: Node): Int => match(n)\n"
                                     "  (_: Chr(lo = 0)) => 1\n"
                                     "  (_: Chr(l, h))   => l + h\n"
                                     "  (_: Seq(_: Empty, b)) => f(b)\n"
                                     "  (_: Seq)         => 2\n"
                                     "  (_: Empty)       => 3\n"))
