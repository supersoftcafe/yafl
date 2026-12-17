"""Nested patterns in match arms (#164): the errors a pattern can carry.

A pattern looks inside the value it matches — `name: Type(entry, …)`, each
entry positional or `field = pattern`, recursively — and an arm's own entry
list is a pattern like any other, over the subject or the tuple of subjects.
What it does at run time is checked by compiler/yafl_tests/match_patterns.yafl;
this file checks what the compiler refuses or warns about, and where.
"""
from __future__ import annotations

from tests.testutil import TimedTestCase as TestCase
from tests.testutil import compile_c_result, compile_errors


_PRELUDE = """namespace Main
import System

enum Node
  enum Empty()
  enum Seq(a: Node, b: Node)
  enum Chr(lo: Int, hi: Int)

"""


def _program(body: str) -> str:
    return _PRELUDE + body + "\nfun main(): Int\n  ret f(Empty())\n"


def _errors(body: str) -> str:
    return compile_errors(_program(body))


def _warnings(body: str) -> str:
    """What a program that compiles warns about (on stderr)."""
    r = compile_c_result(_program(body))
    assert r.c, r.stdout
    return r.stderr


class TestMatchPatternErrors(TestCase):
    def test_positional_entry_after_a_named_one(self):
        errs = _errors("fun f(n: Node): Int => match(n)\n"
                       "  (_: Chr(lo = *1, h)) => h\n"
                       "  ()                  => 0\n")
        self.assertIn("a positional entry cannot follow a named one", errs)

    def test_a_named_entry_names_a_field_of_the_value(self):
        # A tuple subject is matched field by field, like any other tuple.
        errs = _errors("fun f(n: Node): Int => g((left = 1, right = 2))\n"
                       "fun g(p: (left: Int, right: Int)): Int => match(p)\n"
                       "  (middle = m) => m\n"
                       "  ()           => 0\n")
        self.assertIn("test.yafl[11:4] - Could not find field middle", errs)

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
                       "  (_: Chr(l, lo = *1)) => l\n"
                       "  ()                  => 0\n")
        self.assertIn("this field is already matched in this pattern", errs)

    def test_a_type_the_field_cannot_hold(self):
        errs = _errors("fun f(n: Node): Int => match(n)\n"
                       "  (_: Chr(lo = _: String)) => 1\n"
                       "  ()                       => 0\n")
        self.assertIn("this pattern's type can never match the value here", errs)

    def test_a_literal_against_a_field_with_no_equality_for_it(self):
        # `*1` is `x == 1`: no `==` takes a Node and an Int, and the call is
        # refused as one written by hand would be.
        errs = _errors("fun f(n: Node): Int => match(n)\n"
                       "  (_: Seq(a = *1)) => 1\n"
                       "  ()              => 0\n")
        self.assertIn("test.yafl[10:16] - no `==` accepts arguments (Node, Int)", errs)

    def test_a_literal_of_the_wrong_kind(self):
        errs = _errors("fun f(n: Node): Int => match(n)\n"
                       "  (_: Chr(lo = *\"a\")) => 1\n"
                       "  ()                  => 0\n")
        self.assertIn("test.yafl[10:17] - no `==` accepts arguments (Int, String)", errs)

    def test_a_value_written_without_a_star(self):
        errs = _errors("fun f(n: Node): Int => match(n)\n"
                       "  (_: Chr(lo = 0)) => 1\n"
                       "  ()               => 2\n")
        self.assertIn("a value in a pattern is compared with `*`", errs)

    def test_a_name_of_another_type(self):
        errs = _errors("let LIMIT: String = \"x\"\n"
                       "fun f(n: Node): Int => match(n)\n"
                       "  (_: Chr(lo = *0 | LIMIT)) => 1\n"
                       "  ()                        => 2\n")
        self.assertIn("no `==` accepts arguments (Int, String)", errs)

    def test_a_union_is_not_narrowed_to_compare(self):
        # `*5` is `x == 5` on the value as it is: a union, not its Int.
        errs = _errors("fun f(n: Node): Int => g(1)\n"
                       "fun g(v: Int|None): Int => match(v)\n"
                       "  (*5) => 1\n"
                       "  ()   => 2\n")
        self.assertIn("no `==` accepts arguments (() | Int, Int)", errs)

    def test_a_type_without_equality(self):
        errs = _errors("class Box(v: Int)\n"
                       "let EMPTY: Box = Box(0)\n"
                       "fun f(n: Node): Int => g(Box(1))\n"
                       "fun g(b: Box): Int => match(b)\n"
                       "  (*EMPTY) => 1\n"
                       "  ()       => 2\n")
        self.assertIn("test.yafl[13:5] - no `==` accepts arguments (Box, Box)", errs)

    def test_a_missing_variant_warns(self):
        errs = _warnings("fun f(n: Node): Int => match(n)\n"
                       "  (_: Chr(l, h)) => l + h\n"
                       "  (_: Seq)       => 2\n")
        self.assertIn("warning: non-exhaustive match; missing: Main::Empty", errs)

    def test_an_arm_after_the_else_arm_warns(self):
        errs = _warnings("fun f(n: Node): Int => match(n)\n"
                       "  ()       => 1\n"
                       "  (_: Seq) => 2\n")
        self.assertIn("warning: unreachable arm", errs)

    def test_a_comparing_match_is_not_checked(self):
        # An arm that compares a value: whether the match is complete cannot
        # be told in general, so it is not checked; the final abort stops a
        # value no arm matches.
        self.assertNotIn("non-exhaustive", _warnings("fun f(n: Node): Int => match(n)\n"
                                                     "  (_: Chr(lo = *0)) => 1\n"
                                                     "  (_: Seq)          => 2\n"))


class TestMatchPatternsAccepted(TestCase):
    def test_a_member_tested_then_compared(self):
        self.assertEqual("", _errors("fun f(n: Node): Int => g(1)\n"
                                     "fun g(v: Int|None): Int => match(v)\n"
                                     "  (:Int*5)   => 1\n"
                                     "  (n: Int*6) => n\n"
                                     "  ()         => 2\n"))

    def test_a_guard_on_a_catch_all(self):
        self.assertEqual("", _errors("fun f(n: Node): Int => g(1)\n"
                                     "fun g(v: Int): Int => match(v)\n"
                                     "  (x) if x > 3 => 1\n"
                                     "  ()           => 2\n"))

    def test_a_field_binding_named_like_a_function_hides_it(self):
        # #240: `lo = env` binds at the field's type, which the first pass does
        # not know yet. The name is in scope from the start all the same, so it
        # hides `System::env` in the arm, as a parameter or a let would.
        self.assertEqual("", _errors("fun f(n: Node): Int => match(n)\n"
                                     "  (:Chr(lo = env)) => g(env)\n"
                                     "  ()               => 0\n"
                                     "fun g(v: Int): Int => v\n"))

    def test_a_tuple_binding_named_like_a_function_hides_it(self):
        self.assertEqual("", _errors("fun f(n: Node): Int => g((1, 2))\n"
                                     "fun g(v: (:Int, :Int)): Int => match(v)\n"
                                     "  ((env, _)) => env\n"))

    def test_fields_that_test_nothing_cover_their_type(self):
        # Fields that only bind cannot fail: each arm covers its type, and the
        # match is checked and found complete.
        self.assertNotIn("warning", _warnings("fun f(n: Node): Int => match(n)\n"
                                              "  (_: Chr(l, h))  => l + h\n"
                                              "  (_: Seq(a, b))  => f(a) + f(b)\n"
                                              "  (_: Empty)      => 3\n"))
