"""Lets inside expressions (#70): what a `[test]` cannot check.

A let is a statement. It is written only where a statement sequence may open
inside an expression — before the condition of an `if` or `else if`, before a
match guard, and at the start of the body of a lambda, a match arm or a
one-line function — and each is ended by `;`. Anywhere else it is a parse
error; what it binds is seen only in its own scope; and one nothing reads is
reported, as a block's is. The behaviour is checked by
compiler/yafl_tests/let_in_expressions.yafl.
"""
from __future__ import annotations

from tests.testutil import TimedTestCase as TestCase
from tests.testutil import compile_c_result, compile_errors

_HEADER = "namespace T\nimport System\n"


def _errors(body: str) -> str:
    return compile_errors(_HEADER + body)


def _warnings(body: str) -> str:
    return compile_c_result(_HEADER + body).stderr


class TestLetInExpressions(TestCase):
    def test_a_let_inside_an_operand_is_a_parse_error(self):
        # `&&` need not evaluate its right side, so a let there could bind
        # nothing: a let is not an expression.
        errors = _errors("fun main(): Int\n  let a = true\n  if a && (let x = 1; x == 1)\n    ret 1\n  ret 0\n")
        self.assertIn("test.yafl[5:", errors)

    def test_a_let_after_the_start_of_a_body_is_a_parse_error(self):
        errors = _errors("fun main(): Int\n  let f = (n: Int) => n + let m = 1; m\n  ret f(1)\n")
        self.assertIn("test.yafl[4:", errors)

    def test_a_let_before_an_expression_ends_with_a_semicolon(self):
        errors = _errors("fun main(): Int\n  let f = (n: Int) => let m = 1 m\n  ret f(1)\n")
        self.assertIn("test.yafl[4:27] - invalid let: a let before an expression ends with `;`", errors)

    def test_an_ifs_lets_are_not_seen_after_it(self):
        errors = _errors("fun main(): Int\n  if let x = 1; x > 0\n    ret x\n  ret x\n")
        self.assertIn("test.yafl[6:7] - Failed to resolve x", errors)

    def test_an_else_ifs_lets_are_not_seen_before_it(self):
        errors = _errors("fun main(): Int\n  let a = 1\n  if a > 1\n    ret y\n  else if let y = 2; y > a\n    ret y\n  ret 0\n")
        self.assertIn("test.yafl[6:9] - Failed to resolve y", errors)

    def test_a_guards_lets_are_not_seen_by_the_next_arm(self):
        errors = _errors("fun main(): Int\n  ret match(3)\n    (i) if let h = i; h > 1 => h\n    (i) => h\n")
        self.assertIn("test.yafl[6:12] - Failed to resolve h", errors)

    def test_a_cycle_among_an_ifs_lets_read_in_a_branch_is_reported(self):
        errors = _errors("fun main(): Int\n  if let a = b + 1; let b = a + 1; true\n    ret a\n  ret 0\n")
        self.assertIn("test.yafl[5:9] - 'a' can never be evaluated: its value needs itself, through 'b'", errors)

    def test_a_cycle_among_a_guards_lets_read_in_the_arm_is_reported(self):
        errors = _errors("fun main(): Int\n  ret match(3)\n    (i) if let a = b + i; let b = a; true => a\n"
                         "    (i) => i\n")
        self.assertIn("test.yafl[5:46] - 'a' can never be evaluated: its value needs itself, through 'b'", errors)

    def test_a_guards_linear_let_used_by_the_body_is_reported(self):
        # The guard may fail, so the arm's body cannot be the one to consume it.
        errors = _errors("class [linear,final] Res(x: Int)\n  fun [terminal] fin(): None\n    ret None\n"
                         "fun sink(r: Res): Int\n  let _ = r.fin()\n  ret 4\n"
                         "fun main(): Int\n  ret match(3)\n    (n) if let r = Res(n); n > 1 => sink(r)\n"
                         "    (n) => n\n")
        self.assertIn("test.yafl[11:5] - linear value 'r' is used inconsistently across branches", errors)

    def test_a_let_without_a_value_is_reported(self):
        # A let is a binding: inside a function, one without a value binds nothing.
        errors = _errors("fun main(): Int\n  let x: Int\n  ret x\n")
        self.assertIn("test.yafl[4:7] - a let inside a function must have a value", errors)

    def test_a_branchs_let_without_a_value_is_reported(self):
        errors = _errors("fun main(): Int\n  if true\n    let y: Int\n    ret y\n  ret 0\n")
        self.assertIn("test.yafl[5:9] - a let inside a function must have a value", errors)

    def test_a_leading_let_without_a_value_is_reported(self):
        errors = _errors("fun main(): Int\n  if let x: Int; true\n    ret x\n  ret 0\n")
        self.assertIn("test.yafl[4:10] - a let inside a function must have a value", errors)

    def test_a_guards_let_without_a_value_is_reported(self):
        errors = _errors("fun main(): Int\n  ret match(3)\n    (i) if let h: Int; h > i => h\n    (i) => i\n")
        self.assertIn("test.yafl[5:16] - a let inside a function must have a value", errors)

    def test_a_let_inside_a_function_with_type_parameters_is_reported(self):
        errors = _errors("fun main(): Int\n  let id<T> = 1\n  ret id\n")
        self.assertIn("test.yafl[4:7] - only a global declaration takes type parameters — a let inside a function "
                      "inherits the enclosing function's", errors)

    def test_an_unused_if_let_is_reported(self):
        warnings = _warnings("fun main(): Int\n  if let x = 1; true\n    ret 1\n  ret 0\n")
        self.assertIn("test.yafl[4:10] - warning: 'x' is never used", warnings)

    def test_an_unused_guard_let_is_reported(self):
        warnings = _warnings("fun main(): Int\n  ret match(3)\n    (i) if let h = 2; i > 1 => i\n    (i) => i\n")
        self.assertIn("test.yafl[5:16] - warning: 'h' is never used", warnings)

    def test_an_unused_body_let_is_reported(self):
        warnings = _warnings("fun main(): Int\n  let f = (n: Int) => let m = 1; n\n  ret f(1)\n")
        self.assertIn("test.yafl[4:27] - warning: 'm' is never used", warnings)
